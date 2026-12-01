from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, EntityCategory
from homeassistant.helpers import entity_registry as er

from custom_components.asmoke_cloud import mqtt
from custom_components.asmoke_cloud.const import (
    DOMAIN,
    result_topic,
    status_topic,
    temperatures_topic,
)


async def test_sensor_state_updates_from_runtime(hass, mock_entry, bypass_runtime_start) -> None:
    mock_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    coordinator = hass.data[DOMAIN][mock_entry.entry_id]
    coordinator.async_set_updated_data(
        {
            **coordinator.runtime.snapshot(),
            "broker_connected": True,
            "grill_temp_1": 135,
        }
    )
    await hass.async_block_till_done()

    state = hass.states.get("sensor.asmoke_backyard_grill_temperature_1")

    assert state is not None
    assert state.state == "135"


async def test_probe_temp_499_is_treated_as_disconnected(
    hass,
    mock_entry,
    bypass_runtime_start,
) -> None:
    mock_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    coordinator = hass.data[DOMAIN][mock_entry.entry_id]
    coordinator.runtime._apply_temperatures_payload(
        {
            "grillTemp1": 135,
            "grillTemp2": 159,
            "probeATemp": 499,
            "probeBTemp": 499,
        }
    )
    coordinator.async_set_updated_data(
        {
            **coordinator.runtime.snapshot(),
            "broker_connected": True,
        }
    )
    await hass.async_block_till_done()

    probe_a_state = hass.states.get("sensor.asmoke_backyard_probe_a_temperature")
    probe_b_state = hass.states.get("sensor.asmoke_backyard_probe_b_temperature")

    assert probe_a_state is not None
    assert probe_b_state is not None
    assert probe_a_state.state == "unavailable"
    assert probe_b_state.state == "unavailable"


async def test_device_online_tracks_live_telemetry(
    hass, mock_entry, bypass_runtime_start, monkeypatch
) -> None:
    now = datetime(2026, 1, 1, 12, tzinfo=UTC)
    monkeypatch.setattr(mqtt, "_utcnow", lambda: now)
    mock_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    last_telemetry = "sensor.asmoke_backyard_last_live_telemetry"
    registry = er.async_get(hass)
    registry_entry = registry.async_get(last_telemetry)
    assert registry_entry.entity_category == EntityCategory.DIAGNOSTIC
    assert registry_entry.disabled_by == er.RegistryEntryDisabler.INTEGRATION
    assert hass.states.get(last_telemetry) is None

    registry.async_update_entity(last_telemetry, disabled_by=None)
    assert await hass.config_entries.async_reload(mock_entry.entry_id)
    await hass.async_block_till_done()

    coordinator = hass.data[DOMAIN][mock_entry.entry_id]
    runtime = coordinator.runtime
    status = status_topic(runtime.device_id)
    temperatures = temperatures_topic(runtime.device_id)
    online = "binary_sensor.asmoke_backyard_device_online"
    assert hass.states.get(last_telemetry).state == STATE_UNAVAILABLE

    runtime._handle_connect(0)
    runtime._on_message(
        None, None, SimpleNamespace(topic=status, payload=b'{"status":"IDLE"}', retain=True)
    )
    await hass.async_block_till_done()
    assert hass.states.get(online).state == STATE_OFF
    assert runtime.snapshot()["last_telemetry_at"] is None

    runtime._handle_message(
        status, b'{"status":"RUNNING","temperatures":{"grillTemp1":120}}'
    )
    first_telemetry = now
    assert hass.states.get(online).state == STATE_ON
    assert hass.states.get(last_telemetry).state == first_telemetry.isoformat()
    assert hass.states.get(last_telemetry).attributes["device_class"] == "timestamp"

    now += timedelta(seconds=1)
    runtime._handle_disconnect(7)
    assert hass.states.get(online).state == STATE_OFF
    assert hass.states.get(last_telemetry).state == first_telemetry.isoformat()
    runtime._handle_connect(0)
    assert hass.states.get(online).state == STATE_OFF
    assert runtime.snapshot()["last_telemetry_at"] == first_telemetry

    for topic, payload in (
        (status, b"not-json"),
        (status, b"{}"),
        (status, b'{"unknownField":"value"}'),
        (status, b'{"status":[],"mode":1,"wifiStatus":1e309}'),
        (status, b'{"temperatures":{"grillTemp1":"invalid"}}'),
        (status, b'{"grill":{"type":"test model"},"firmwareVersion":"test version"}'),
        (temperatures, b'{"grillTemp1":1e309,"grillTemp2":true}'),
        ("unrelated", b'{"status":"IDLE"}'),
        (result_topic(runtime.device_id), b'{"message":"received"}'),
    ):
        runtime._handle_message(topic, payload)
        assert hass.states.get(online).state == STATE_OFF
        snapshot = runtime.snapshot()
        assert snapshot["last_telemetry_at"] == first_telemetry
        assert snapshot["status"] == "RUNNING"
        assert snapshot["grill_temp_1"] == 120

    assert runtime.snapshot()["grill_type"] == "test model"
    assert runtime.snapshot()["firmware_version"] == "test version"
    assert runtime.diagnostics_snapshot()["last_message_at"] == now.isoformat()
    runtime._handle_message(temperatures, b'{"grillTemp1":135}')
    last_live = now
    assert hass.states.get(online).state == STATE_ON
    assert runtime.diagnostics_snapshot()["last_telemetry_at"] == last_live.isoformat()

    now += timedelta(seconds=runtime.offline_timeout + 1)
    await coordinator.async_refresh()
    assert hass.states.get(online).state == STATE_OFF
    assert hass.states.get(last_telemetry).state == last_live.isoformat()
