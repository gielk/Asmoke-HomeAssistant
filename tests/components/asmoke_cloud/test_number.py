from __future__ import annotations

from unittest.mock import AsyncMock

from homeassistant.helpers import entity_registry as er

from custom_components.asmoke_cloud import mqtt
from custom_components.asmoke_cloud.const import (
    COOK_STATUS_MAX_AGE,
    DOMAIN,
    status_topic,
)


def _report_active_quick_cook(runtime) -> None:
    runtime._handle_connect(0)
    runtime._handle_message(
        status_topic(runtime.device_id),
        b'{"status":"RUNNING","mode":"QUICK","targetTime":70}',
    )


async def test_quick_target_time_number_shows_live_runtime_value_during_active_quick(
    hass,
    mock_entry,
    bypass_runtime_start,
) -> None:
    mock_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    coordinator = hass.data[DOMAIN][mock_entry.entry_id]
    coordinator.cook_settings.target_time = 12
    _report_active_quick_cook(coordinator.runtime)
    await hass.async_block_till_done()

    entity_registry = er.async_get(hass)
    entity_id = entity_registry.async_get_entity_id(
        "number",
        DOMAIN,
        f"{coordinator.runtime.device_id}_quick_target_time",
    )
    assert entity_id is not None

    state = hass.states.get(entity_id)
    assert state is not None
    assert int(float(state.state)) == 70


async def test_quick_target_time_number_publishes_live_update_during_active_quick(
    hass,
    mock_entry,
    bypass_runtime_start,
) -> None:
    mock_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    coordinator = hass.data[DOMAIN][mock_entry.entry_id]
    _report_active_quick_cook(coordinator.runtime)
    coordinator.runtime.async_publish_action = AsyncMock()
    await hass.async_block_till_done()

    entity_registry = er.async_get(hass)
    entity_id = entity_registry.async_get_entity_id(
        "number",
        DOMAIN,
        f"{coordinator.runtime.device_id}_quick_target_time",
    )
    assert entity_id is not None

    await hass.services.async_call(
        "number",
        "set_value",
        {"entity_id": entity_id, "value": 71},
        blocking=True,
    )

    coordinator.runtime.async_publish_action.assert_awaited_once_with(
        "Quick", {"targetTime": 71}
    )
    assert coordinator.cook_settings.target_time == 71

    state = hass.states.get(entity_id)
    assert state is not None
    assert int(float(state.state)) == 71


async def test_quick_target_time_stores_draft_when_cook_status_is_stale(
    hass,
    mock_entry,
    bypass_runtime_start,
    monkeypatch,
) -> None:
    mock_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    coordinator = hass.data[DOMAIN][mock_entry.entry_id]
    runtime = coordinator.runtime
    runtime.async_publish_action = AsyncMock()
    now = 100.0
    monkeypatch.setattr(mqtt, "_monotonic", lambda: now)
    _report_active_quick_cook(runtime)
    now += COOK_STATUS_MAX_AGE + 1
    entity_id = er.async_get(hass).async_get_entity_id(
        "number", DOMAIN, f"{runtime.device_id}_quick_target_time"
    )
    assert entity_id is not None

    await hass.services.async_call(
        "number",
        "set_value",
        {"entity_id": entity_id, "value": 25},
        blocking=True,
    )

    runtime.async_publish_action.assert_not_awaited()
    assert coordinator.cook_settings.target_time == 25
    assert runtime.snapshot()["target_time"] == 70
    state = hass.states.get(entity_id)
    assert state is not None
    assert int(float(state.state)) == 25
