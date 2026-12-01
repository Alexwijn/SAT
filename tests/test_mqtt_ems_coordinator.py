"""Unit tests for the EMS MQTT coordinator."""

import json
from unittest.mock import AsyncMock

import pytest

from custom_components.sat.const import CONF_DEVICE, CONF_MODE, CONF_MQTT_TOPIC, MINIMUM_SETPOINT, OPTIONS_DEFAULTS
from custom_components.sat.coordinator.mqtt.ems import (
    DATA_BOILER_CAPACITY,
    DATA_BOILER_DATA,
    DATA_BOILER_TEMPERATURE,
    DATA_CENTRAL_HEATING,
    DATA_CONTROL_SETPOINT,
    DATA_DHW_ENABLE,
    DATA_DHW_SETPOINT,
    DATA_FLAME_ACTIVE,
    DATA_MAX_REL_MOD_LEVEL_SETTING,
    DATA_REL_MIN_MOD_LEVEL,
    DATA_REL_MOD_LEVEL,
    DATA_RETURN_TEMPERATURE,
    SatEmsMqttCoordinator,
)
from custom_components.sat.entry_data import SatConfig, SatMode
from custom_components.sat.types import HeaterState
from tests.const import DEFAULT_USER_DATA


def _make_config():
    data = {**DEFAULT_USER_DATA, CONF_MODE: SatMode.MQTT_EMS, CONF_DEVICE: "ems-esp", CONF_MQTT_TOPIC: "ems-esp"}
    return SatConfig(entry_id="ems-test", data=data, options={**OPTIONS_DEFAULTS})


@pytest.fixture
def coordinator(hass, monkeypatch):
    monkeypatch.setattr("custom_components.sat.coordinator.mqtt.Store", lambda *a, **kw: AsyncMock())
    return SatEmsMqttCoordinator(hass, _make_config())


# ── Identity ──────────────────────────────────────────────────────────────────


def test_type(coordinator):
    assert coordinator.type == "Energy Management System (via mqtt)"


def test_id(coordinator):
    assert coordinator.id == "ems-esp"


# ── State reading ─────────────────────────────────────────────────────────────


def test_active(coordinator):
    coordinator.data.update({DATA_CENTRAL_HEATING: "on"})
    assert coordinator.active is True
    coordinator.data.update({DATA_CENTRAL_HEATING: "off"})
    assert coordinator.active is False


def test_flame_active(coordinator):
    coordinator.data.update({DATA_FLAME_ACTIVE: "on"})
    assert coordinator.flame_active is True


def test_hot_water_active(coordinator):
    coordinator.data.update({DATA_DHW_ENABLE: "on"})
    assert coordinator.hot_water_active is True


def test_hot_water_active_prefers_nested_status(coordinator):
    coordinator.data.update({"dhw/tapwateractive": "off", DATA_DHW_ENABLE: "on"})
    assert coordinator.hot_water_active is False

    coordinator.data.update({"dhw/tapwateractive": "on"})
    assert coordinator.hot_water_active is True


def test_normalize_payload_flattens_nested_sections(coordinator):
    payload = {"curflowtemp": 45.2, "dhw": {"seltemp": 48.5, "tapwateractive": "on"}}

    normalized = coordinator._normalize_payload("boiler_data", payload)

    assert normalized["curflowtemp"] == 45.2
    assert normalized["dhw/seltemp"] == 48.5
    assert normalized["dhw/tapwateractive"] == "on"


def test_setpoint(coordinator):
    coordinator.data.update({DATA_CONTROL_SETPOINT: 55.0})
    assert coordinator.setpoint == 55.0


def test_hot_water_setpoint(coordinator):
    coordinator.data.update({DATA_DHW_SETPOINT: 48.5})
    assert coordinator.hot_water_setpoint == 48.5


def test_boiler_temperature(coordinator):
    coordinator.data.update({DATA_BOILER_TEMPERATURE: 45.2})
    assert coordinator.boiler_temperature == 45.2


def test_return_temperature(coordinator):
    coordinator.data.update({DATA_RETURN_TEMPERATURE: 38.1})
    assert coordinator.return_temperature == 38.1


def test_relative_modulation(coordinator):
    coordinator.data.update({DATA_REL_MOD_LEVEL: 78})
    assert coordinator.relative_modulation_value == 78.0


def test_boiler_capacity(coordinator):
    coordinator.data.update({DATA_BOILER_CAPACITY: 24})
    assert coordinator.boiler_capacity == 24.0


def test_min_max_modulation(coordinator):
    coordinator.data.update({DATA_REL_MIN_MOD_LEVEL: 20, DATA_MAX_REL_MOD_LEVEL_SETTING: 100})
    assert coordinator.minimum_relative_modulation_value == 20.0
    assert coordinator.maximum_relative_modulation_value == 100.0


def test_member_id_not_supported(coordinator):
    assert coordinator.member_id is None


# ── Capabilities ──────────────────────────────────────────────────────────────


def test_capabilities(coordinator):
    assert coordinator.supports_setpoint_management is True
    assert coordinator.supports_hot_water_setpoint_management is True
    assert coordinator.supports_maximum_setpoint_management is True


# ── Commands ──────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_set_control_setpoint(coordinator, monkeypatch):
    calls = []
    monkeypatch.setattr(coordinator, "_publish_command", AsyncMock(side_effect=lambda *a, **kw: calls.append(a)))

    await coordinator.async_set_control_setpoint(42.5)

    assert len(calls) == 1
    payload = json.loads(calls[0][0])
    assert payload == {"cmd": "selflowtemp", "value": 42}


@pytest.mark.asyncio
async def test_set_control_setpoint_minimum_sends_zero(coordinator, monkeypatch):
    """When setpoint is 10 (minimum), EMS sends value 0 to disable."""
    calls = []
    monkeypatch.setattr(coordinator, "_publish_command", AsyncMock(side_effect=lambda *a, **kw: calls.append(a)))

    await coordinator.async_set_control_setpoint(10)

    payload = json.loads(calls[0][0])
    assert payload["value"] == 0


@pytest.mark.asyncio
async def test_set_hot_water_setpoint(coordinator, monkeypatch):
    calls = []
    monkeypatch.setattr(coordinator, "_publish_command", AsyncMock(side_effect=lambda *a, **kw: calls.append(a)))

    await coordinator.async_set_control_hot_water_setpoint(48.0)

    payload = json.loads(calls[0][0])
    assert payload == {"cmd": "dhw/seltemp", "value": 48.0}


@pytest.mark.asyncio
async def test_set_heater_state_on(coordinator, monkeypatch):
    calls = []
    monkeypatch.setattr(coordinator, "_publish_command", AsyncMock(side_effect=lambda *a, **kw: calls.append(a)))

    await coordinator.async_set_heater_state(HeaterState.ON)

    assert calls == []


@pytest.mark.asyncio
async def test_set_heater_state_off(coordinator, monkeypatch):
    calls = []
    monkeypatch.setattr(coordinator, "_publish_command", AsyncMock(side_effect=lambda *a, **kw: calls.append(a)))

    await coordinator.async_set_heater_state(HeaterState.OFF)

    assert calls == []


@pytest.mark.asyncio
async def test_set_max_relative_modulation(coordinator, monkeypatch):
    calls = []
    monkeypatch.setattr(coordinator, "_publish_command", AsyncMock(side_effect=lambda *a, **kw: calls.append(a)))

    await coordinator.async_set_control_max_relative_modulation(80)

    payload = json.loads(calls[0][0])
    assert payload == {"cmd": "burnmaxpower", "value": 80}


@pytest.mark.asyncio
async def test_set_max_relative_modulation_floor(coordinator, monkeypatch):
    """EMS enforces a minimum of 20 for max modulation."""
    calls = []
    monkeypatch.setattr(coordinator, "_publish_command", AsyncMock(side_effect=lambda *a, **kw: calls.append(a)))

    await coordinator.async_set_control_max_relative_modulation(10)

    payload = json.loads(calls[0][0])
    assert payload["value"] == 20


@pytest.mark.asyncio
async def test_set_max_setpoint(coordinator, monkeypatch):
    calls = []
    monkeypatch.setattr(coordinator, "_publish_command", AsyncMock(side_effect=lambda *a, **kw: calls.append(a)))

    await coordinator.async_set_control_max_setpoint(70.0)

    payload = json.loads(calls[0][0])
    assert payload == {"cmd": "heatingtemp", "value": 70.0}


# ── Topic construction ────────────────────────────────────────────────────────


def test_subscription_topic(coordinator):
    assert coordinator._get_topic_for_subscription("boiler_data") == "ems-esp/boiler_data"


def test_publishing_topic(coordinator):
    assert coordinator._get_topic_for_publishing() == "ems-esp/boiler"


# ── Payload normalization ─────────────────────────────────────────────────────


def test_normalize_dict_payload(coordinator):
    payload = {"curflowtemp": 45.2, "burngas": "on"}
    result = coordinator._normalize_payload("boiler_data", payload)
    assert result == payload


def test_normalize_scalar_payload(coordinator):
    result = coordinator._normalize_payload("some_key", "value")
    assert result == {"some_key": "value"}


def _commands(monkeypatch, coordinator) -> list:
    calls = []
    monkeypatch.setattr(coordinator, "_publish_command", AsyncMock(side_effect=lambda *a, **kw: calls.append(json.loads(a[0]))))
    return calls


async def test_heater_state_does_not_toggle_heating_activated(coordinator, monkeypatch):
    calls = _commands(monkeypatch, coordinator)

    await coordinator.async_set_heater_state(HeaterState.OFF)
    await coordinator.async_set_heater_state(HeaterState.ON)

    assert calls == []


async def test_control_setpoint_is_sent_as_whole_degrees(coordinator, monkeypatch):
    calls = _commands(monkeypatch, coordinator)

    await coordinator.async_set_control_setpoint(51.9)
    await coordinator.async_set_control_setpoint(MINIMUM_SETPOINT)

    assert calls == [{"cmd": "selflowtemp", "value": 52}, {"cmd": "selflowtemp", "value": 0}]


async def test_reported_setpoint_maps_back_to_requested_value(coordinator, monkeypatch):
    _commands(monkeypatch, coordinator)

    await coordinator.async_set_control_setpoint(51.9)
    coordinator.data.update({DATA_CONTROL_SETPOINT: 52})

    assert coordinator.setpoint == 51.9

    coordinator.data.update({DATA_CONTROL_SETPOINT: 0})

    assert coordinator.setpoint == MINIMUM_SETPOINT

    coordinator.data.update({DATA_CONTROL_SETPOINT: 48})

    assert coordinator.setpoint == 48.0


async def test_max_relative_modulation_respects_boiler_minimum_power(coordinator, monkeypatch):
    calls = _commands(monkeypatch, coordinator)

    await coordinator.async_set_control_max_relative_modulation(0)
    coordinator.data.update({DATA_REL_MIN_MOD_LEVEL: 31})
    await coordinator.async_set_control_max_relative_modulation(0)
    await coordinator.async_set_control_max_relative_modulation(80)

    assert [call["value"] for call in calls] == [20, 31, 80]


def test_hot_water_active_detects_charging_and_boolean_payloads(coordinator):
    coordinator.data.update({"dhw/charging": True})
    assert coordinator.hot_water_active is True

    coordinator.data.update({"dhw/charging": False, "tapwateractive": "OFF"})
    assert coordinator.hot_water_active is False

    coordinator.data.update({"tapwateractive": "on"})
    assert coordinator.hot_water_active is True


async def test_maximum_power_is_not_written_again_while_unchanged(coordinator, monkeypatch):
    calls = _commands(monkeypatch, coordinator)

    await coordinator.async_set_control_max_relative_modulation(100)
    await coordinator.async_set_control_max_relative_modulation(100)
    coordinator.data.update({"burnmaxpower": 100})
    await coordinator.async_set_control_max_relative_modulation(100)

    assert calls == [{"cmd": "burnmaxpower", "value": 100}]


async def test_maximum_power_is_written_again_when_the_boiler_reports_another(coordinator, monkeypatch):
    calls = _commands(monkeypatch, coordinator)

    await coordinator.async_set_control_max_relative_modulation(100)
    coordinator.data.update({"burnmaxpower": 60})
    await coordinator.async_set_control_max_relative_modulation(100)

    assert calls == [{"cmd": "burnmaxpower", "value": 100}] * 2


async def test_release_switches_heating_off_and_restores_the_power(coordinator, monkeypatch):
    calls = _commands(monkeypatch, coordinator)
    await coordinator.async_set_control_max_relative_modulation(100)
    calls.clear()

    await coordinator.async_release()

    assert calls == [{"cmd": "selflowtemp", "value": 0}, {"cmd": "burnmaxpower", "value": 100}]


async def test_released_boiler_keeps_receiving_the_off_setpoint(coordinator, monkeypatch):
    calls = _commands(monkeypatch, coordinator)
    coordinator._mark_online()
    await coordinator.async_release()
    calls.clear()

    await coordinator.async_release()
    await coordinator.async_release()

    assert coordinator.released is True
    assert calls == [{"cmd": "selflowtemp", "value": 0}] * 2


async def test_nothing_is_restored_from_the_store(coordinator):
    coordinator._store.async_load = AsyncMock(return_value={"burngas": "on", "slave": {"status": {"flame": True}}})

    await coordinator.async_setup()

    assert dict(coordinator.data) == {}


async def test_control_setpoint_skipped_during_hot_water(coordinator, monkeypatch):
    calls = _commands(monkeypatch, coordinator)
    coordinator.data.update({"dhw/tapwateractive": "on"})

    await coordinator.async_set_control_setpoint(42.0)

    assert calls == []
    assert coordinator._requested_setpoint == 42.0


async def test_control_setpoint_published_when_hot_water_only_enabled(coordinator, monkeypatch):
    calls = _commands(monkeypatch, coordinator)
    coordinator.data.update({DATA_DHW_ENABLE: "on"})

    await coordinator.async_set_control_setpoint(42.0)

    assert calls == [{"cmd": "selflowtemp", "value": 42}]


async def test_release_publishes_off_during_hot_water(coordinator, monkeypatch):
    calls = _commands(monkeypatch, coordinator)
    coordinator.data.update({"dhw/tapwateractive": "on"})

    await coordinator.async_release()

    assert calls == [{"cmd": "selflowtemp", "value": 0}, {"cmd": "burnmaxpower", "value": 100}]
