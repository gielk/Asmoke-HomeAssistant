from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import import_module
from json import JSONDecodeError
from time import monotonic as _monotonic
from math import isfinite
from typing import Any

from homeassistant.const import (
    CONF_DEVICE_ID,
    CONF_HOST,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_USERNAME,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .const import (
    ACTIVE_STATUS_VALUES,
    CONF_DEBUG_LOGGING,
    CONF_KEEPALIVE,
    CONF_OFFLINE_TIMEOUT,
    COOK_STATUS_MAX_AGE,
    DEFAULT_KEEPALIVE,
    DEFAULT_OFFLINE_TIMEOUT,
    INACTIVE_STATUS_VALUES,
    action_topic,
    roast_topic,
    result_topic,
    status_topic,
    temperatures_topic,
)

_LOGGER = logging.getLogger(__name__)
_MQTT_MODULE: Any | None = None


class AsmokeConnectionError(HomeAssistantError):
    """Raised when the broker cannot be reached."""


class AsmokeAuthenticationError(AsmokeConnectionError):
    """Raised when broker authentication is rejected."""


def _mqtt_module() -> Any:
    global _MQTT_MODULE

    if _MQTT_MODULE is not None:
        return _MQTT_MODULE

    try:
        _MQTT_MODULE = import_module("paho.mqtt.client")
    except ModuleNotFoundError as err:
        raise AsmokeConnectionError(
            "paho-mqtt is not available yet; restart Home Assistant and try again"
        ) from err

    return _MQTT_MODULE


async def _async_mqtt_module() -> Any:
    if _MQTT_MODULE is not None:
        return _MQTT_MODULE

    return await asyncio.to_thread(_mqtt_module)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _normalize_bool(value: Any) -> bool | None:
    if value is None:
        return None

    if isinstance(value, bool):
        return value

    if isinstance(value, float) and not isfinite(value):
        return None

    if isinstance(value, (int, float)):
        return value != 0

    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "on", "true", "yes", "active", "online"}:
            return True
        if normalized in {"0", "off", "false", "no", "inactive", "offline"}:
            return False

    return None


def _normalize_string(value: Any) -> str | None:
    if value is None:
        return None

    normalized = str(value).strip()
    return normalized or None


def _normalize_int(value: Any) -> int | None:
    if value is None or value == "" or isinstance(value, bool):
        return None

    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _derive_cook_active(status: str | None) -> bool | None:
    if status is None:
        return None

    normalized_status = status.strip().upper()
    if normalized_status in ACTIVE_STATUS_VALUES:
        return True
    if normalized_status in INACTIVE_STATUS_VALUES:
        return False
    return None


def _decode_raw_payload(payload: bytes) -> Any:
    text = payload.decode("utf-8", errors="replace")

    try:
        return json.loads(text)
    except JSONDecodeError:
        return text


def _extract_grill_type(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None

    grill = payload.get("grill")
    if not isinstance(grill, dict):
        return None

    return _normalize_string(grill.get("type"))


def _extract_firmware_version(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None

    candidates = [payload]
    for key in ("bbq", "grill", "device"):
        nested = payload.get(key)
        if isinstance(nested, dict):
            candidates.append(nested)

    for candidate in candidates:
        for key in (
            "firmwareVersion",
            "firmware_version",
            "fwVersion",
            "fw_version",
            "softwareVersion",
            "swVersion",
        ):
            version = _normalize_string(candidate.get(key))
            if version is not None:
                return version

    return None


def _default_client_id(device_id: str, entry_id: str) -> str:
    return f"ha_asmoke_{device_id.lower()}_{entry_id[:8]}"


async def async_validate_broker_connection(config: Mapping[str, Any]) -> None:
    await asyncio.to_thread(_validate_broker_connection, dict(config))


def _validate_broker_connection(config: dict[str, Any]) -> None:
    mqtt = _mqtt_module()
    username = str(config.get(CONF_USERNAME, "")).strip()
    password = str(config.get(CONF_PASSWORD, "")).strip()
    host = str(config.get(CONF_HOST, "")).strip()

    if not host:
        raise AsmokeConnectionError("Missing MQTT host")

    if not username or not password:
        raise AsmokeAuthenticationError("Missing MQTT credentials")

    event = threading.Event()
    result: dict[str, Any] = {"rc": None, "error": None}

    client = mqtt.Client(
        client_id=f"ha_validate_{int(time.time())}",
        protocol=mqtt.MQTTv311,
    )
    client.username_pw_set(username=username, password=password)

    def on_connect(
        _client: mqtt.Client,
        _userdata: Any,
        _flags: dict[str, Any],
        rc: int,
        _properties: Any = None,
    ) -> None:
        result["rc"] = rc
        event.set()

    def on_disconnect(
        _client: Any,
        _userdata: Any,
        rc: int,
        _properties: Any = None,
    ) -> None:
        if result["rc"] is None and rc != 0:
            result["error"] = rc
            event.set()

    client.on_connect = on_connect
    client.on_disconnect = on_disconnect

    try:
        client.connect(
            host,
            int(config.get(CONF_PORT, 1883)),
            int(config.get(CONF_KEEPALIVE, DEFAULT_KEEPALIVE)),
        )
        client.loop_start()

        if not event.wait(10):
            raise AsmokeConnectionError("Timed out while waiting for MQTT CONNACK")
    except OSError as err:
        raise AsmokeConnectionError(str(err)) from err
    finally:
        try:
            client.disconnect()
        except OSError:
            pass
        client.loop_stop()

    if result["rc"] in {4, 5}:
        raise AsmokeAuthenticationError("Broker rejected username or password")

    if result["rc"] not in {0, None}:
        raise AsmokeConnectionError(f"Broker returned MQTT rc={result['rc']}")

    if result["error"] is not None:
        raise AsmokeConnectionError(f"Broker disconnected with rc={result['error']}")


@dataclass(frozen=True, slots=True)
class AsmokeActiveCook:
    """An active cook confirmed by a live status message."""

    received_at: float
    mode: str | None
    target_time: int | None


class AsmokeMqttRuntime:
    """Handle vendor MQTT connectivity and local device state."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        data: Mapping[str, Any],
        options: Mapping[str, Any],
    ) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self.device_id = str(data[CONF_DEVICE_ID])
        self.name = str(data.get(CONF_NAME) or f"Asmoke {self.device_id}")
        self.host = str(data[CONF_HOST])
        self.port = int(data[CONF_PORT])
        self.username = str(data[CONF_USERNAME])
        self.password = str(data[CONF_PASSWORD])
        self.keepalive = int(data.get(CONF_KEEPALIVE, DEFAULT_KEEPALIVE))
        self.offline_timeout = int(
            options.get(CONF_OFFLINE_TIMEOUT, DEFAULT_OFFLINE_TIMEOUT)
        )
        self.debug_logging = bool(options.get(CONF_DEBUG_LOGGING, False))
        self.client_id = _default_client_id(self.device_id, self.entry_id)

        self._client: Any | None = None
        self._started = False
        self._telemetry_since_connect = False
        self._active_cook: AsmokeActiveCook | None = None
        self._stop_requested = False
        self._cook_command_lock = asyncio.Lock()
        self._update_callback: Callable[[dict[str, Any]], None] | None = None
        self._state: dict[str, Any] = {
            "device_id": self.device_id,
            "friendly_name": self.name,
            "broker_connected": False,
            "device_online": False,
            "last_error": None,
            "last_message_at": None,
            "last_message_topic": None,
            "last_telemetry_at": None,
            "message_count": 0,
            "messages_by_topic": {},
            "client_id": self.client_id,
            "subscribed_topics": self._subscription_topics(),
            "grill_type": None,
            "firmware_version": None,
            "grill_temp_1": None,
            "grill_temp_2": None,
            "probe_a_temp": None,
            "probe_b_temp": None,
            "battery_level": None,
            "roast_progress": None,
            "status": None,
            "cook_active": None,
            "target_temp": None,
            "target_time": None,
            "mode": None,
            "wifi_status": None,
            "wifi_connected": None,
            "ignition_status": None,
            "last_result_message": None,
            "status_payload": {},
            "temperatures_payload": {},
            "result_payload": {},
        }

    def set_update_callback(self, callback: Callable[[dict[str, Any]], None]) -> None:
        self._update_callback = callback

    @property
    def active_cook(self) -> AsmokeActiveCook | None:
        """Return the active cook only while the device's confirmation is fresh."""
        cook = self._active_cook
        if (
            cook is not None
            and self._state["broker_connected"]
            and not self._stop_requested
            and _monotonic() - cook.received_at <= min(COOK_STATUS_MAX_AGE, self.offline_timeout)
        ):
            return cook
        return None

    def _subscription_topics(self) -> list[str]:
        return [
            status_topic(self.device_id),
            temperatures_topic(self.device_id),
            result_topic(self.device_id),
            roast_topic(self.device_id),
        ]

    async def async_start(self) -> None:
        if self._started:
            return

        mqtt = await _async_mqtt_module()
        client = mqtt.Client(client_id=self.client_id, protocol=mqtt.MQTTv311)
        client.username_pw_set(username=self.username, password=self.password)
        client.reconnect_delay_set(min_delay=5, max_delay=60)
        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message

        if self.debug_logging:
            client.enable_logger(_LOGGER)

        client.connect_async(self.host, self.port, self.keepalive)
        client.loop_start()

        self._client = client
        self._started = True
        self._push_update()

    async def async_stop(self) -> None:
        if not self._started or self._client is None:
            return

        client = self._client
        self._client = None
        self._started = False

        await asyncio.to_thread(client.disconnect)
        await asyncio.to_thread(client.loop_stop)

        self._handle_disconnect(0)

    async def async_publish_action(
        self,
        command: str,
        data: Mapping[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = {"type": "action", "command": command}
        if data:
            payload["data"] = dict(data)

        await self.async_publish_json(action_topic(self.device_id), payload)

    async def async_publish_cook_start(
        self,
        mode: str,
        target_temp: int,
        target_time: int | None = None,
        probe_temp: int | None = None,
        ingredient_category: str | None = None,
        k_value: str | None = None,
        *,
        live_update: bool = False,
        expected_mode: str | None = None,
    ) -> bool:
        normalized_mode = str(mode).strip().lower()
        async with self._cook_command_lock:
            if live_update:
                cook = self.active_cook
                if cook is None or (expected_mode is not None and cook.mode != expected_mode):
                    return False
                if normalized_mode == cook.mode == "quick":
                    target_time = cook.target_time
                    if target_time is None:
                        return False
                if normalized_mode != cook.mode:
                    self._active_cook = None
            else:
                self._active_cook = None

            await self._async_publish_cook_start(
                normalized_mode, target_temp, target_time, probe_temp, ingredient_category, k_value
            )
            if not live_update:
                self._stop_requested = False
            return True

    async def _async_publish_cook_start(
        self,
        mode: str,
        target_temp: int,
        target_time: int | None,
        probe_temp: int | None,
        ingredient_category: str | None,
        k_value: str | None,
    ) -> None:
        if mode == "smoke":
            await self.async_publish_action(
                "Smoke",
                {"targetTemp": int(target_temp)},
            )
            return

        if mode == "quick":
            if target_time is None:
                raise ValueError("target_time is required for quick mode")

            await self.async_publish_action(
                "Quick",
                {
                    "targetTemp": int(target_temp),
                    "targetTime": int(target_time),
                },
            )
            return

        if mode == "roast":
            if target_time is None:
                raise ValueError("target_time is required for roast mode")
            if probe_temp is None:
                raise ValueError("probe_temp is required for roast mode")
            if ingredient_category is None:
                raise ValueError("ingredient_category is required for roast mode")
            if k_value is None:
                raise ValueError("k_value is required for roast mode")

            await self.async_publish_action(
                "Roast",
                {
                    "targetTemp": int(target_temp),
                    "targetTime": int(target_time),
                    "probeTemp": int(probe_temp),
                    "kValue": str(k_value),
                    "ingredientCategory": str(ingredient_category),
                },
            )
            return

        raise ValueError(f"Unsupported cook mode: {mode}")

    async def async_publish_stop(self) -> None:
        async with self._cook_command_lock:
            self._stop_requested = True
            self._active_cook = None
            await self.async_publish_action("Stop")

    async def async_publish_smoke_target_temp(self, target_temp: int) -> bool:
        return await self.async_publish_cook_start(
            "smoke", target_temp, live_update=True, expected_mode="smoke"
        )

    async def async_publish_quick_target_time(self, target_time: int) -> bool:
        async with self._cook_command_lock:
            cook = self.active_cook
            if cook is None or cook.mode != "quick":
                return False
            await self.async_publish_action("Quick", {"targetTime": int(target_time)})
            return True

    async def async_publish_json(self, topic: str, payload: Mapping[str, Any]) -> None:
        if self._client is None:
            raise AsmokeConnectionError("MQTT client is not running")

        message = json.dumps(payload, separators=(",", ":"))
        info = await asyncio.to_thread(self._client.publish, topic, message, 0, False)

        if info.rc != 0:
            raise AsmokeConnectionError(f"MQTT publish failed with rc={info.rc}")

    def snapshot(self) -> dict[str, Any]:
        snapshot = deepcopy(self._state)
        last_telemetry_at: datetime | None = snapshot["last_telemetry_at"]
        snapshot["subscribed_topics"] = self._subscription_topics()
        snapshot["offline_timeout"] = self.offline_timeout
        snapshot["broker_host"] = self.host
        snapshot["broker_port"] = self.port
        snapshot["device_online"] = bool(
            snapshot["broker_connected"]
            and self._telemetry_since_connect
            and last_telemetry_at
            and (_utcnow() - last_telemetry_at).total_seconds() <= self.offline_timeout
        )
        return snapshot

    def diagnostics_snapshot(self) -> dict[str, Any]:
        snapshot = self.snapshot()
        for key in ("last_message_at", "last_telemetry_at"):
            if snapshot[key] is not None:
                snapshot[key] = snapshot[key].isoformat()
        return snapshot

    def _push_update(self) -> None:
        if self._update_callback is not None:
            self._update_callback(self.snapshot())

    def _on_connect(
        self,
        _client: Any,
        _userdata: Any,
        _flags: dict[str, Any],
        rc: int,
        _properties: Any = None,
    ) -> None:
        self.hass.loop.call_soon_threadsafe(self._handle_connect, rc)

    def _on_disconnect(
        self,
        _client: Any,
        _userdata: Any,
        rc: int,
        _properties: Any = None,
    ) -> None:
        self.hass.loop.call_soon_threadsafe(self._handle_disconnect, rc)

    def _on_message(
        self,
        _client: Any,
        _userdata: Any,
        message: Any,
    ) -> None:
        self.hass.loop.call_soon_threadsafe(
            self._handle_message,
            message.topic,
            bytes(message.payload),
            message.retain,
        )

    def _handle_connect(self, rc: int) -> None:
        self._telemetry_since_connect = False
        self._active_cook = None
        self._state["broker_connected"] = rc == 0
        self._state["last_error"] = None if rc == 0 else f"mqtt_rc_{rc}"

        if rc == 0 and self._client is not None:
            for topic in self._subscription_topics():
                self._client.subscribe(topic, qos=0)

        self._push_update()

    def _handle_disconnect(self, rc: int) -> None:
        self._telemetry_since_connect = False
        self._active_cook = None
        self._state["broker_connected"] = False
        if rc != 0:
            self._state["last_error"] = f"disconnect_rc_{rc}"
        self._push_update()

    def _handle_message(
        self, topic: str, payload: bytes, retained: bool = False
    ) -> None:
        decoded_payload = self._decode_payload(payload)

        if self.debug_logging:
            _LOGGER.debug("Received Asmoke MQTT message on %s: %s", topic, decoded_payload)

        received_at = _utcnow()
        self._state["last_message_at"] = received_at
        self._state["last_message_topic"] = topic
        self._state["message_count"] += 1
        self._state["messages_by_topic"][topic] = (
            self._state["messages_by_topic"].get(topic, 0) + 1
        )

        live = not retained and self._state["broker_connected"]
        telemetry = False
        if topic == status_topic(self.device_id):
            telemetry = self._apply_status_payload(decoded_payload)
            if telemetry and live:
                self._update_active_cook()
        elif topic == temperatures_topic(self.device_id):
            telemetry = self._apply_temperatures_payload(decoded_payload)
        elif topic == result_topic(self.device_id):
            self._apply_result_payload(decoded_payload)

        if telemetry and live:
            self._state["last_telemetry_at"] = received_at
            self._telemetry_since_connect = True

        self._push_update()

    def _update_active_cook(self) -> None:
        active = self._state["cook_active"]
        if active is False:
            self._stop_requested = False
        if active is not True or self._stop_requested:
            self._active_cook = None
            return

        mode = _normalize_string(self._state["mode"])
        self._active_cook = AsmokeActiveCook(
            _monotonic(), mode.lower() if mode else None, self._state["target_time"]
        )

    def _decode_payload(self, payload: bytes) -> Any:
        return _decode_raw_payload(payload)

    def _apply_status_payload(self, payload: Any) -> bool:
        if not isinstance(payload, dict):
            return False

        grill = payload.get("grill") if isinstance(payload.get("grill"), dict) else {}
        firmware_version = _extract_firmware_version(payload)
        grill_type = _extract_grill_type(payload)
        raw_status = payload.get("status")
        mode = payload.get("mode")

        ignition = _normalize_bool(payload.get("ignitionStatus"))
        if ignition is None:
            ignition = _normalize_bool(raw_status)

        values = {
            "battery_level": _normalize_int(payload.get("batteryLevel")),
            "roast_progress": _normalize_int(payload.get("roastProgress")),
            "target_temp": _normalize_int(
                payload.get("targetTemp", grill.get("targetTemp"))
            ),
            "target_time": _normalize_int(
                payload.get("targetTime", grill.get("targetTime"))
            ),
            "wifi_connected": _normalize_bool(payload.get("wifiStatus")),
            "ignition_status": ignition,
        }

        has_temperatures = self._apply_temperatures_payload(payload.get("temperatures"))
        has_status_text = any(
            isinstance(value, str) and value.strip() for value in (raw_status, mode)
        )
        has_telemetry = has_temperatures or has_status_text or any(
            value is not None for value in values.values()
        )
        if has_telemetry or grill_type is not None or firmware_version is not None:
            self._state["status_payload"] = payload
        if grill_type is not None:
            self._state["grill_type"] = grill_type
        if firmware_version is not None:
            self._state["firmware_version"] = firmware_version
        if has_telemetry:
            normalized_status = _normalize_string(raw_status)
            self._state.update(
                values,
                status=normalized_status,
                cook_active=_derive_cook_active(normalized_status),
                mode=mode,
                wifi_status=payload.get("wifiStatus"),
            )
        return has_telemetry

    def _apply_temperatures_payload(self, payload: Any) -> bool:
        if not isinstance(payload, dict):
            return False

        grill_temp_1 = _normalize_int(payload.get("grillTemp1"))
        grill_temp_2 = _normalize_int(payload.get("grillTemp2"))
        probe_a_temp = _normalize_int(payload.get("probeATemp"))
        probe_b_temp = _normalize_int(payload.get("probeBTemp"))
        if all(
            value is None
            for value in (grill_temp_1, grill_temp_2, probe_a_temp, probe_b_temp)
        ):
            return False

        self._state["temperatures_payload"] = payload
        self._state["grill_temp_1"] = grill_temp_1
        self._state["grill_temp_2"] = grill_temp_2
        self._state["probe_a_temp"] = None if probe_a_temp == 499 else probe_a_temp
        self._state["probe_b_temp"] = None if probe_b_temp == 499 else probe_b_temp
        return True

    def _apply_result_payload(self, payload: Any) -> None:
        self._state["result_payload"] = payload if isinstance(payload, dict) else {"raw": payload}

        if isinstance(payload, dict):
            self._state["last_result_message"] = payload.get("message")
        elif isinstance(payload, str):
            self._state["last_result_message"] = payload
