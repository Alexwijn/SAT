"""Unit tests for the OpenTherm MQTT coordinator."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.sat.const import CONF_DEVICE, CONF_MODE, CONF_MQTT_TOPIC, CONF_SIMULATION, OPTIONS_DEFAULTS
from custom_components.sat.coordinator.mqtt.opentherm import (
    DATA_BOILER_CAPACITY,
    DATA_BOILER_TEMPERATURE,
    DATA_CENTRAL_HEATING,
    DATA_CENTRAL_HEATING_WATER_PRESSURE,
    DATA_CONTROL_SETPOINT,
    DATA_DHW_ENABLE,
    DATA_DHW_SETPOINT,
    DATA_DHW_SETPOINT_MAXIMUM,
    DATA_DHW_SETPOINT_MINIMUM,
    DATA_FAULT,
    DATA_FLAME_ACTIVE,
    DATA_MAXIMUM_CONTROL_SETPOINT,
    DATA_MAX_REL_MOD_LEVEL_SETTING,
    DATA_OEM_FAULT_CODE,
    DATA_REL_MIN_MOD_LEVEL,
    DATA_REL_MIN_MOD_LEVEL_LEGACY,
    DATA_REL_MOD_LEVEL,
    DATA_RETURN_TEMPERATURE,
    DATA_SLAVE_MEMBERID,
    SatOpenThermMqttCoordinator,
)
from custom_components.sat.entry_data import SatConfig, SatMode
from custom_components.sat.heating_control import SatHeatingControl
from custom_components.sat.helpers import timestamp
from custom_components.sat.types import HeaterState
from custom_components.sat.manufacturer import ManufacturerFactory
from tests.const import DEFAULT_USER_DATA


def _make_config():
    data = {**DEFAULT_USER_DATA, CONF_MODE: SatMode.MQTT_OPENTHERM, CONF_DEVICE: "otgw-1234", CONF_MQTT_TOPIC: "OTGW"}
    return SatConfig(entry_id="opentherm-test", data=data, options={**OPTIONS_DEFAULTS})


@pytest.fixture
def coordinator(hass, monkeypatch):
    monkeypatch.setattr("custom_components.sat.coordinator.mqtt.Store", lambda *a, **kw: AsyncMock())
    c = SatOpenThermMqttCoordinator(hass, _make_config())
    return c


# ── Identity ──────────────────────────────────────────────────────────────────


def test_type(coordinator):
    assert coordinator.type == "OpenThermGateway (via mqtt)"


def test_id(coordinator):
    assert coordinator.id == "otgw-1234"


# ── State reading from data dict ─────────────────────────────────────────────


def test_active_on(coordinator):
    coordinator.data.update({DATA_CENTRAL_HEATING: "ON"})
    assert coordinator.active is True


def test_active_off(coordinator):
    coordinator.data.update({DATA_CENTRAL_HEATING: "OFF"})
    assert coordinator.active is False


def test_flame_active(coordinator):
    coordinator.data.update({DATA_FLAME_ACTIVE: "ON"})
    assert coordinator.flame_active is True


def test_hot_water_active(coordinator):
    coordinator.data.update({DATA_DHW_ENABLE: "ON"})
    assert coordinator.hot_water_active is True


def test_setpoint(coordinator):
    coordinator.data.update({DATA_CONTROL_SETPOINT: "55.0"})
    assert coordinator.setpoint == 55.0


def test_setpoint_none(coordinator):
    assert coordinator.setpoint is None


def test_hot_water_setpoint(coordinator):
    coordinator.data.update({DATA_DHW_SETPOINT: "48.5"})
    assert coordinator.hot_water_setpoint == 48.5


def test_maximum_setpoint_value(coordinator):
    coordinator.data.update({DATA_MAXIMUM_CONTROL_SETPOINT: "75"})
    assert coordinator.maximum_setpoint_value == 75.0


def test_boiler_temperature(coordinator):
    coordinator.data.update({DATA_BOILER_TEMPERATURE: "45.2"})
    assert coordinator.boiler_temperature == 45.2


def test_return_temperature(coordinator):
    coordinator.data.update({DATA_RETURN_TEMPERATURE: "38.1"})
    assert coordinator.return_temperature == 38.1


def test_boiler_pressure(coordinator):
    coordinator.data.update({DATA_CENTRAL_HEATING_WATER_PRESSURE: "1.5"})
    assert coordinator.boiler_pressure == 1.5


def test_relative_modulation_value(coordinator):
    coordinator.data.update({DATA_REL_MOD_LEVEL: "78"})
    assert coordinator.relative_modulation_value == 78.0


def test_boiler_capacity(coordinator):
    coordinator.data.update({DATA_BOILER_CAPACITY: "24"})
    assert coordinator.boiler_capacity == 24.0


def test_minimum_relative_modulation(coordinator):
    coordinator.data.update({DATA_REL_MIN_MOD_LEVEL: "20"})
    assert coordinator.minimum_relative_modulation_value == 20.0


def test_minimum_relative_modulation_legacy(coordinator):
    coordinator.data.update({DATA_REL_MIN_MOD_LEVEL_LEGACY: "18"})
    assert coordinator.minimum_relative_modulation_value == 18.0


def test_maximum_relative_modulation(coordinator):
    coordinator.data.update({DATA_MAX_REL_MOD_LEVEL_SETTING: "100"})
    assert coordinator.maximum_relative_modulation_value == 100.0


def test_member_id(coordinator):
    coordinator.data.update({DATA_SLAVE_MEMBERID: "95"})
    assert coordinator.member_id == 95


def test_member_id_none(coordinator):
    assert coordinator.member_id is None


def test_fault_unknown_until_reported(coordinator):
    assert coordinator.fault_active is None
    assert coordinator.fault_code is None


def test_fault_reported(coordinator):
    coordinator._process_message_payload(DATA_FAULT, "ON")
    coordinator._process_message_payload(DATA_OEM_FAULT_CODE, "42")
    assert coordinator.fault_active is True
    assert coordinator.fault_code == 42


def test_fault_cleared(coordinator):
    coordinator._process_message_payload(DATA_FAULT, "OFF")
    assert coordinator.fault_active is False


def test_fault_topics_are_tracked(coordinator):
    assert {DATA_FAULT, DATA_OEM_FAULT_CODE} <= set(coordinator.get_tracked_entities())


def test_dhw_setpoint_bounds(coordinator):
    coordinator.data.update({DATA_DHW_SETPOINT_MINIMUM: "35", DATA_DHW_SETPOINT_MAXIMUM: "65"})
    assert coordinator.minimum_hot_water_setpoint == 35.0
    assert coordinator.maximum_hot_water_setpoint == 65.0


# ── Capabilities ──────────────────────────────────────────────────────────────


def test_capabilities(coordinator):
    assert coordinator.supports_setpoint_management is True
    assert coordinator.supports_hot_water_setpoint_management is True
    assert coordinator.supports_maximum_setpoint_management is True
    assert coordinator.supports_relative_modulation is True


# ── Commands ──────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_set_control_setpoint(coordinator, monkeypatch):
    calls = []
    monkeypatch.setattr(coordinator, "_publish_command", AsyncMock(side_effect=lambda *a, **kw: calls.append(a)))

    await coordinator.async_set_control_setpoint(42.5)

    assert ("CS=42.5",) in calls
    assert ("PM=25",) in calls


@pytest.mark.asyncio
async def test_set_hot_water_setpoint(coordinator, monkeypatch):
    calls = []
    monkeypatch.setattr(coordinator, "_publish_command", AsyncMock(side_effect=lambda *a, **kw: calls.append(a)))

    await coordinator.async_set_control_hot_water_setpoint(48.0)

    assert ("SW=48.0",) in calls


@pytest.mark.asyncio
async def test_set_heater_state_on(coordinator, monkeypatch):
    calls = []
    monkeypatch.setattr(coordinator, "_publish_command", AsyncMock(side_effect=lambda *a, **kw: calls.append(a)))

    await coordinator.async_set_heater_state(HeaterState.ON)

    assert ("CH=1",) in calls


@pytest.mark.asyncio
async def test_set_heater_state_off(coordinator, monkeypatch):
    calls = []
    monkeypatch.setattr(coordinator, "_publish_command", AsyncMock(side_effect=lambda *a, **kw: calls.append(a)))

    await coordinator.async_set_heater_state(HeaterState.OFF)

    assert ("CH=0",) in calls


@pytest.mark.asyncio
async def test_set_max_relative_modulation(coordinator, monkeypatch):
    calls = []
    monkeypatch.setattr(coordinator, "_publish_command", AsyncMock(side_effect=lambda *a, **kw: calls.append(a)))

    await coordinator.async_set_control_max_relative_modulation(80)

    assert ("MM=80",) in calls


@pytest.mark.asyncio
async def test_set_max_setpoint(coordinator, monkeypatch):
    calls = []
    monkeypatch.setattr(coordinator, "_publish_command", AsyncMock(side_effect=lambda *a, **kw: calls.append(a)))

    await coordinator.async_set_control_max_setpoint(70.0)

    assert ("SH=70.0",) in calls


@pytest.mark.asyncio
async def test_set_thermostat_setpoint(coordinator, monkeypatch):
    calls = []
    monkeypatch.setattr(coordinator, "_publish_command", AsyncMock(side_effect=lambda *a, **kw: calls.append(a)))

    await coordinator.async_set_control_thermostat_setpoint(21.0)

    assert ("TC=21.0",) in calls


# ── Topic construction ────────────────────────────────────────────────────────


def test_subscription_topic(coordinator):
    assert coordinator._get_topic_for_subscription("flame") == "OTGW/value/otgw-1234/flame"


def test_publishing_topic(coordinator):
    assert coordinator._get_topic_for_publishing() == "OTGW/set/otgw-1234/command"


# ── Message processing ────────────────────────────────────────────────────────


def test_process_message_updates_data(coordinator):
    coordinator._process_message_payload(DATA_BOILER_TEMPERATURE, "52.3")
    assert coordinator.data.get(DATA_BOILER_TEMPERATURE) == 52.3


def test_process_message_json_payload(coordinator):
    coordinator._process_message_payload(DATA_BOILER_TEMPERATURE, json.dumps(45.2))
    assert coordinator.data.get(DATA_BOILER_TEMPERATURE) == 45.2


async def test_set_control_setpoint_is_formatted_with_one_decimal(coordinator, monkeypatch):
    calls = []
    monkeypatch.setattr(coordinator, "_publish_command", AsyncMock(side_effect=lambda *a, **kw: calls.append(a)))

    await coordinator.async_set_control_setpoint(56.602000000000004)
    await coordinator.async_set_control_hot_water_setpoint(50)
    await coordinator.async_set_control_max_setpoint(65.0)

    assert ("CS=56.6",) in calls
    assert ("SW=50.0",) in calls
    assert ("SH=65.0",) in calls


async def test_requested_setpoint_is_remembered(coordinator, monkeypatch):
    monkeypatch.setattr(coordinator, "_publish_command", AsyncMock())

    assert coordinator._requested_setpoint is None

    await coordinator.async_set_control_setpoint(42.5)

    assert coordinator._requested_setpoint == 42.5


@pytest.mark.parametrize(
    ("manufacturer", "commands"),
    [
        (None, ["CS=0", "MM=T"]),
        ("Immergas", ["CS=0", "TP=11:12=80", "MM=T"]),
    ],
)
async def test_release_hands_back_to_the_thermostat(coordinator, monkeypatch, manufacturer, commands):
    if manufacturer is not None:
        monkeypatch.setattr(type(coordinator), "manufacturer", property(lambda self: ManufacturerFactory.resolve_by_name(manufacturer)))

    calls = []
    monkeypatch.setattr(coordinator, "_publish_command", AsyncMock(side_effect=lambda *a, **kw: calls.append(a[0])))
    coordinator._mark_online()

    await coordinator.async_release()

    assert calls == commands
    assert coordinator.released is True


async def test_only_static_values_are_restored(coordinator):
    coordinator._store.async_load = AsyncMock(return_value={DATA_SLAVE_MEMBERID: 8, DATA_FLAME_ACTIVE: "ON", DATA_BOILER_TEMPERATURE: 60.0})

    await coordinator.async_setup()

    assert dict(coordinator.data) == {DATA_SLAVE_MEMBERID: 8}


async def test_only_static_values_are_saved(coordinator):
    coordinator.data.update({DATA_SLAVE_MEMBERID: 8, DATA_FLAME_ACTIVE: "ON"})
    coordinator._store.async_save = AsyncMock()

    await coordinator.async_will_remove_from_hass()

    coordinator._store.async_save.assert_awaited_once_with({DATA_SLAVE_MEMBERID: 8})


def _message(payload, retain=False):
    return SimpleNamespace(payload=payload, retain=retain)


async def test_not_available_until_a_live_message(coordinator):
    handler = coordinator._create_message_handler(DATA_BOILER_TEMPERATURE)

    assert coordinator.available is False

    handler(_message("55", retain=True))

    assert coordinator.available is False

    handler(_message("56"))

    assert coordinator.available is True


async def test_simulation_is_always_available(hass, monkeypatch, coordinator):
    data = {**DEFAULT_USER_DATA, CONF_MODE: SatMode.MQTT_OPENTHERM, CONF_DEVICE: "otgw", CONF_MQTT_TOPIC: "OTGW"}
    simulated = SatOpenThermMqttCoordinator(hass, SatConfig(entry_id="simulated", data=data, options={**OPTIONS_DEFAULTS, CONF_SIMULATION: True}))

    assert simulated.available is True


async def test_retained_online_makes_the_gateway_available(coordinator):
    coordinator._handle_availability_message(_message("online", retain=True))

    assert coordinator.available is True


async def test_offline_makes_the_gateway_unavailable(coordinator):
    coordinator._create_message_handler(DATA_BOILER_TEMPERATURE)(_message("56"))
    coordinator._handle_availability_message(_message("offline"))

    assert coordinator.available is False


async def test_a_gateway_outage_does_not_end_the_cycle(hass, coordinator, monkeypatch):
    clock = {"now": timestamp() - 600.0}
    monkeypatch.setattr("custom_components.sat.heating_control.event_timestamp", lambda time: clock["now"])

    monkeypatch.setattr(coordinator, "async_notify_listeners", lambda force=True: coordinator.async_update_listeners())

    heating_control = SatHeatingControl(hass, coordinator, coordinator._config)
    coordinator.async_add_listener(heating_control._handle_coordinator_update)
    flame = coordinator._create_message_handler(DATA_FLAME_ACTIVE)
    temperature = coordinator._create_message_handler(DATA_BOILER_TEMPERATURE)

    flame(_message("ON"))
    for offset in range(60, 180, 20):
        clock["now"] = timestamp() - 600.0 + offset
        temperature(_message("45"))

    clock["now"] += 20
    coordinator._handle_availability_message(_message("offline"))

    clock["now"] += 300
    flame(_message("OFF"))
    clock["now"] += 60
    temperature(_message("40"))

    assert heating_control.last_cycle is None


async def test_return_resends_boot_commands_and_settings(hass, coordinator, monkeypatch):
    calls = []
    monkeypatch.setattr(coordinator, "_publish_command", AsyncMock(side_effect=lambda *a, **kw: calls.append(a[0])))

    await coordinator.async_set_control_hot_water_setpoint(48.0)
    await coordinator.async_set_control_hot_water_setpoint(50.0)
    await coordinator.async_set_control_max_setpoint(60.0)
    calls.clear()

    coordinator._handle_availability_message(_message("offline"))
    coordinator._handle_availability_message(_message("online"))
    await hass.async_block_till_done()

    assert calls[:3] == ["PM=3", "PM=15", "PM=48"]
    assert calls[-2:] == ["SW=50.0", "SH=60.0"]


async def test_online_without_an_outage_resends_nothing(hass, coordinator, monkeypatch):
    calls = []
    monkeypatch.setattr(coordinator, "_publish_command", AsyncMock(side_effect=lambda *a, **kw: calls.append(a[0])))

    coordinator._handle_availability_message(_message("online"))
    coordinator._handle_availability_message(_message("online"))
    await hass.async_block_till_done()

    assert calls == []


async def test_availability_is_read_from_the_root_of_the_gateway(coordinator):
    assert coordinator._get_topic_for_availability() == f"{coordinator._topic}/value/{coordinator.id}"


async def test_failed_publish_is_raised(coordinator, monkeypatch):
    monkeypatch.setattr("custom_components.sat.coordinator.mqtt.mqtt.async_publish", AsyncMock(side_effect=HomeAssistantError("not connected")))

    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_control_setpoint(40.0)

    assert coordinator._requested_setpoint is None


async def test_failed_resynchronization_is_repeated_on_return(hass, coordinator, monkeypatch):
    monkeypatch.setattr(coordinator, "_publish_command", AsyncMock(side_effect=HomeAssistantError("not connected")))

    await coordinator.async_resynchronize()

    calls = []
    monkeypatch.setattr(coordinator, "_publish_command", AsyncMock(side_effect=lambda *a, **kw: calls.append(a[0])))

    coordinator._handle_availability_message(_message("online"))
    await hass.async_block_till_done()

    assert calls[:3] == ["PM=3", "PM=15", "PM=48"]
