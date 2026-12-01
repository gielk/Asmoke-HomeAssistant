from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from homeassistant.components.climate.const import HVACMode
from homeassistant.helpers import entity_registry as er

from custom_components.asmoke_cloud import mqtt
from custom_components.asmoke_cloud.const import (
    COOK_STATUS_MAX_AGE,
    DOMAIN,
    status_topic,
    temperatures_topic,
)


async def test_climate_turn_on_starts_smoke_with_shared_target_temperature(
    hass,
    mock_entry,
    bypass_runtime_start,
) -> None:
    mock_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    coordinator = hass.data[DOMAIN][mock_entry.entry_id]
    coordinator.async_set_updated_data({"broker_connected": True})
    coordinator.runtime.async_publish_cook_start = AsyncMock()

    entity_registry = er.async_get(hass)
    climate_entity_id = entity_registry.async_get_entity_id(
        "climate",
        DOMAIN,
        f"{coordinator.runtime.device_id}_pit_controller",
    )
    assert climate_entity_id is not None

    await hass.services.async_call(
        "climate",
        "set_hvac_mode",
        {"entity_id": climate_entity_id, "hvac_mode": "heat"},
        blocking=True,
    )

    coordinator.runtime.async_publish_cook_start.assert_awaited_once_with(
        "smoke",
        110,
    )


async def test_climate_quick_mode_uses_one_shared_target_temperature(
    hass,
    mock_entry,
    bypass_runtime_start,
) -> None:
    mock_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    coordinator = hass.data[DOMAIN][mock_entry.entry_id]
    runtime = coordinator.runtime
    runtime._handle_connect(0)
    runtime.async_publish_action = AsyncMock()

    entity_registry = er.async_get(hass)
    climate_entity_id = entity_registry.async_get_entity_id(
        "climate",
        DOMAIN,
        f"{coordinator.runtime.device_id}_pit_controller",
    )
    time_entity_id = entity_registry.async_get_entity_id(
        "number",
        DOMAIN,
        f"{coordinator.runtime.device_id}_quick_target_time",
    )

    assert climate_entity_id is not None
    assert time_entity_id is not None

    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": climate_entity_id, "temperature": 165},
        blocking=True,
    )
    await hass.services.async_call(
        "climate",
        "set_preset_mode",
        {"entity_id": climate_entity_id, "preset_mode": "quick"},
        blocking=True,
    )
    await hass.services.async_call(
        "number",
        "set_value",
        {"entity_id": time_entity_id, "value": 12},
        blocking=True,
    )

    runtime.async_publish_action.assert_not_awaited()

    await hass.services.async_call(
        "climate",
        "set_hvac_mode",
        {"entity_id": climate_entity_id, "hvac_mode": "heat"},
        blocking=True,
    )

    runtime.async_publish_action.assert_awaited_once_with(
        "Quick", {"targetTemp": 165, "targetTime": 12}
    )


@pytest.mark.parametrize(
    "cook_status_source", ["stale", "reconnected", "retained", "optimistic"]
)
async def test_climate_edits_store_draft_without_a_fresh_cook_status(
    hass,
    mock_entry,
    bypass_runtime_start,
    monkeypatch,
    cook_status_source,
) -> None:
    mock_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    coordinator = hass.data[DOMAIN][mock_entry.entry_id]
    runtime = coordinator.runtime
    runtime.async_publish_action = AsyncMock()
    runtime._handle_connect(0)
    now = 100.0
    monkeypatch.setattr(mqtt, "_monotonic", lambda: now)
    device_status_topic = status_topic(runtime.device_id)
    running = b'{"status":"RUNNING","mode":"QUICK","targetTemp":130,"targetTime":70}'
    climate_entity_id = er.async_get(hass).async_get_entity_id(
        "climate", DOMAIN, f"{runtime.device_id}_pit_controller"
    )
    assert climate_entity_id is not None

    if cook_status_source == "optimistic":
        draft_mode = "quick"
        await hass.services.async_call(
            "climate",
            "turn_on",
            {"entity_id": climate_entity_id},
            blocking=True,
        )
        runtime.async_publish_action.assert_awaited_once_with(
            "Smoke", {"targetTemp": 110}
        )
        runtime.async_publish_action.reset_mock()
    else:
        coordinator.cook_settings.mode = "quick"
        draft_mode = "smoke"
        runtime._handle_message(device_status_topic, running)
        if cook_status_source == "stale":
            now += COOK_STATUS_MAX_AGE + 1
        else:
            runtime._handle_disconnect(0)
            runtime._handle_connect(0)
            if cook_status_source == "retained":
                runtime._handle_message(device_status_topic, running, retained=True)
        runtime._handle_message(
            temperatures_topic(runtime.device_id), b'{"grillTemp1":150}'
        )
        assert runtime.snapshot()["device_online"] is True

    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": climate_entity_id, "temperature": 165},
        blocking=True,
    )
    await hass.services.async_call(
        "climate",
        "set_preset_mode",
        {"entity_id": climate_entity_id, "preset_mode": draft_mode},
        blocking=True,
    )

    runtime.async_publish_action.assert_not_awaited()
    assert coordinator.cook_settings.target_temp == 165
    assert coordinator.cook_settings.mode == draft_mode
    state = hass.states.get(climate_entity_id)
    assert state is not None
    assert state.attributes["temperature"] == 165
    assert state.attributes["preset_mode"] == draft_mode


async def test_climate_temperature_updates_confirmed_quick_mode_and_duration(
    hass,
    mock_entry,
    bypass_runtime_start,
) -> None:
    mock_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    coordinator = hass.data[DOMAIN][mock_entry.entry_id]
    coordinator.cook_settings.mode = "smoke"
    coordinator.cook_settings.target_time = 12
    runtime = coordinator.runtime
    runtime.async_publish_action = AsyncMock()
    runtime._handle_connect(0)
    runtime._handle_message(
        status_topic(runtime.device_id),
        b'{"status":"RUNNING","mode":"QUICK","targetTemp":130,"targetTime":70}',
    )
    climate_entity_id = er.async_get(hass).async_get_entity_id(
        "climate", DOMAIN, f"{runtime.device_id}_pit_controller"
    )
    assert climate_entity_id is not None

    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": climate_entity_id, "temperature": 165},
        blocking=True,
    )

    runtime.async_publish_action.assert_awaited_once_with(
        "Quick", {"targetTemp": 165, "targetTime": 70}
    )


async def test_climate_turn_off_publishes_stop(
    hass,
    mock_entry,
    bypass_runtime_start,
) -> None:
    mock_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    coordinator = hass.data[DOMAIN][mock_entry.entry_id]
    coordinator.async_set_updated_data(
        {
            "broker_connected": True,
            "mode": "SMOKE",
            "target_temp": 130,
            "ignition_status": True,
        }
    )
    coordinator.runtime.async_publish_stop = AsyncMock()

    entity_registry = er.async_get(hass)
    climate_entity_id = entity_registry.async_get_entity_id(
        "climate",
        DOMAIN,
        f"{coordinator.runtime.device_id}_pit_controller",
    )
    assert climate_entity_id is not None

    await hass.services.async_call(
        "climate",
        "set_hvac_mode",
        {"entity_id": climate_entity_id, "hvac_mode": "off"},
        blocking=True,
    )

    coordinator.runtime.async_publish_stop.assert_awaited_once_with()


async def test_climate_turn_off_service_publishes_stop(
    hass,
    mock_entry,
    bypass_runtime_start,
) -> None:
    mock_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    coordinator = hass.data[DOMAIN][mock_entry.entry_id]
    coordinator.async_set_updated_data({"broker_connected": True, "mode": "SMOKE"})
    coordinator.runtime.async_publish_stop = AsyncMock()

    entity_registry = er.async_get(hass)
    climate_entity_id = entity_registry.async_get_entity_id(
        "climate",
        DOMAIN,
        f"{coordinator.runtime.device_id}_pit_controller",
    )
    assert climate_entity_id is not None

    await hass.services.async_call(
        "climate",
        "turn_off",
        {"entity_id": climate_entity_id},
        blocking=True,
    )

    coordinator.runtime.async_publish_stop.assert_awaited_once_with()


async def test_climate_idle_status_keeps_hvac_off_with_sticky_mode(
    hass,
    mock_entry,
    bypass_runtime_start,
) -> None:
    mock_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    coordinator = hass.data[DOMAIN][mock_entry.entry_id]
    coordinator.runtime._apply_status_payload(
        {
            "status": "idle",
            "mode": "QUICK",
            "ignitionStatus": 0,
            "targetTemp": 160,
        }
    )
    coordinator.async_set_updated_data(
        {
            **coordinator.runtime.snapshot(),
            "broker_connected": True,
        }
    )
    await hass.async_block_till_done()

    entity_registry = er.async_get(hass)
    climate_entity_id = entity_registry.async_get_entity_id(
        "climate",
        DOMAIN,
        f"{coordinator.runtime.device_id}_pit_controller",
    )
    assert climate_entity_id is not None

    state = hass.states.get(climate_entity_id)

    assert state is not None
    assert state.state == HVACMode.OFF
    assert state.attributes["reported_mode"] == "QUICK"
    assert state.attributes["reported_status"] == "idle"


async def test_climate_target_temperature_step_matches_vendor_app(
    hass,
    mock_entry,
    bypass_runtime_start,
) -> None:
    mock_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    coordinator = hass.data[DOMAIN][mock_entry.entry_id]
    coordinator.async_set_updated_data({"broker_connected": True})

    entity_registry = er.async_get(hass)
    climate_entity_id = entity_registry.async_get_entity_id(
        "climate",
        DOMAIN,
        f"{coordinator.runtime.device_id}_pit_controller",
    )
    assert climate_entity_id is not None

    state = hass.states.get(climate_entity_id)
    assert state is not None
    assert state.attributes["target_temp_step"] == 10


async def test_mode_specific_target_temperature_numbers_are_not_created(
    hass,
    mock_entry,
    bypass_runtime_start,
) -> None:
    mock_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    coordinator = hass.data[DOMAIN][mock_entry.entry_id]
    entity_registry = er.async_get(hass)

    assert entity_registry.async_get_entity_id(
        "climate",
        DOMAIN,
        f"{coordinator.runtime.device_id}_pit_controller",
    ) is not None
    assert entity_registry.async_get_entity_id(
        "number",
        DOMAIN,
        f"{coordinator.runtime.device_id}_quick_target_time",
    ) is not None
    assert entity_registry.async_get_entity_id(
        "number",
        DOMAIN,
        f"{coordinator.runtime.device_id}_smoke_target_temperature",
    ) is None
    assert entity_registry.async_get_entity_id(
        "number",
        DOMAIN,
        f"{coordinator.runtime.device_id}_quick_target_temperature",
    ) is None
