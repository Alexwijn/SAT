"""Unit tests for the entities coordinator."""

from unittest.mock import patch

import pytest
from homeassistant.components.climate import HVACMode
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_mock_service

from custom_components.sat.const import (
    CONF_DEVICE,
    CONF_FAULT_CODE_ENTITY_ID,
    CONF_FAULT_ENTITY_ID,
    CONF_FLAME_ENTITY_ID,
    CONF_FLOW_TEMPERATURE_ENTITY_ID,
    CONF_HEATER_ENTITY_ID,
    CONF_HOT_WATER_ACTIVE_ENTITY_ID,
    CONF_HOT_WATER_ENABLED_ENTITY_ID,
    CONF_HOT_WATER_SETPOINT_ENTITY_ID,
    CONF_MAXIMUM_RELATIVE_MODULATION_ENTITY_ID,
    CONF_MAXIMUM_SETPOINT_ENTITY_ID,
    CONF_MINIMUM_SETPOINT,
    CONF_MODE,
    CONF_PRESSURE_ENTITY_ID,
    CONF_RELATIVE_MODULATION_ENTITY_ID,
    CONF_RETURN_TEMPERATURE_ENTITY_ID,
    CONF_SETPOINT_ENTITY_ID,
    CONF_SIMULATION,
    DOMAIN,
    MINIMUM_SETPOINT,
    OPTIONS_DEFAULTS,
)
from custom_components.sat.coordinator import SatDataUpdateCoordinatorFactory
from custom_components.sat.coordinator.entities import COMMAND_REPEAT_SECONDS, NumberRange, SatEntitiesCoordinator
from custom_components.sat.entry_data import SatConfig, SatMode
from custom_components.sat.heating_control import HeatingDemand, SatHeatingControl
from custom_components.sat.helpers import timestamp
from custom_components.sat.types import CycleControlMode, HeaterState
from tests.const import DEFAULT_USER_DATA

HEATER = "switch.boiler_heating"
SETPOINT = "number.boiler_setpoint"
FLAME = "binary_sensor.boiler_flame"
FLOW_TEMPERATURE = "sensor.boiler_flow"

MODULATING = {
    CONF_HEATER_ENTITY_ID: HEATER,
    CONF_SETPOINT_ENTITY_ID: SETPOINT,
    CONF_FLAME_ENTITY_ID: FLAME,
    CONF_FLOW_TEMPERATURE_ENTITY_ID: FLOW_TEMPERATURE,
}

EVERYTHING = {
    **MODULATING,
    CONF_FAULT_ENTITY_ID: "binary_sensor.boiler_fault",
    CONF_FAULT_CODE_ENTITY_ID: "sensor.boiler_fault_code",
    CONF_PRESSURE_ENTITY_ID: "sensor.boiler_pressure",
    CONF_RETURN_TEMPERATURE_ENTITY_ID: "sensor.boiler_return",
    CONF_RELATIVE_MODULATION_ENTITY_ID: "sensor.boiler_modulation",
    CONF_MAXIMUM_RELATIVE_MODULATION_ENTITY_ID: "number.boiler_maximum_modulation",
    CONF_MAXIMUM_SETPOINT_ENTITY_ID: "number.boiler_maximum_setpoint",
    CONF_HOT_WATER_ACTIVE_ENTITY_ID: "binary_sensor.boiler_hot_water",
    CONF_HOT_WATER_ENABLED_ENTITY_ID: "switch.boiler_hot_water",
    CONF_HOT_WATER_SETPOINT_ENTITY_ID: "number.boiler_hot_water_setpoint",
}


def _coordinator(hass, entities: dict, options: dict | None = None, data: dict | None = None) -> SatEntitiesCoordinator:
    config_data = {**DEFAULT_USER_DATA, CONF_MODE: SatMode.ENTITIES, CONF_DEVICE: SETPOINT, **entities, **(data or {})}
    config = SatConfig(entry_id="entities-test", data=config_data, options={**OPTIONS_DEFAULTS, **(options or {})})

    return SatEntitiesCoordinator(hass, config)


def _set_number(hass, entity_id: str, value, minimum: float = 20, maximum: float = 80, step: float = 1, unit: str = "°C") -> None:
    hass.states.async_set(entity_id, str(value), {"min": minimum, "max": maximum, "step": step, "unit_of_measurement": unit})


def _set_modulating_states(hass, setpoint: float = 40, flow_temperature: float = 35.5) -> None:
    hass.states.async_set(HEATER, STATE_ON)
    hass.states.async_set(FLAME, STATE_ON)
    hass.states.async_set(FLOW_TEMPERATURE, str(flow_temperature), {"unit_of_measurement": "°C"})
    _set_number(hass, SETPOINT, setpoint)


# ── Identity ──────────────────────────────────────────────────────────────────


def test_factory_resolves_the_entities_mode(hass):
    config = SatConfig(entry_id="factory", data={**DEFAULT_USER_DATA, CONF_MODE: SatMode.ENTITIES, CONF_DEVICE: HEATER, CONF_HEATER_ENTITY_ID: HEATER}, options={**OPTIONS_DEFAULTS})

    assert isinstance(SatDataUpdateCoordinatorFactory.resolve(hass, config), SatEntitiesCoordinator)


def test_identity(hass):
    coordinator = _coordinator(hass, MODULATING)

    assert coordinator.id == SETPOINT
    assert coordinator.type == "Entities"
    assert coordinator.member_id == -1


# ── Capabilities ──────────────────────────────────────────────────────────────


def test_heater_alone_supports_no_setpoint_management(hass):
    coordinator = _coordinator(hass, {CONF_HEATER_ENTITY_ID: HEATER})

    assert coordinator.supports_setpoint_management is False
    assert coordinator.supports_hot_water_management is False
    assert coordinator.supports_relative_modulation is False
    assert coordinator.supports_maximum_setpoint_management is False
    assert coordinator.supports_hot_water_setpoint_management is False
    assert coordinator.supports_relative_modulation_management is False


def test_capabilities_follow_the_mapped_entities(hass):
    coordinator = _coordinator(hass, EVERYTHING)

    assert coordinator.supports_setpoint_management is True
    assert coordinator.supports_hot_water_management is True
    assert coordinator.supports_relative_modulation is True
    assert coordinator.supports_maximum_setpoint_management is True
    assert coordinator.supports_hot_water_setpoint_management is True
    assert coordinator.supports_relative_modulation_management is True


def test_heater_alone_reports_the_configured_temperature_as_setpoint(hass):
    coordinator = _coordinator(hass, {CONF_HEATER_ENTITY_ID: HEATER}, data={CONF_MINIMUM_SETPOINT: 50})

    assert coordinator.setpoint == 50
    assert coordinator.maximum_setpoint == 50


# ── State reading ─────────────────────────────────────────────────────────────


def test_reads_every_mapped_entity(hass):
    coordinator = _coordinator(hass, EVERYTHING)
    _set_modulating_states(hass)

    hass.states.async_set("binary_sensor.boiler_fault", STATE_ON)
    hass.states.async_set("sensor.boiler_fault_code", "133")
    hass.states.async_set("sensor.boiler_pressure", "1.6", {"unit_of_measurement": "bar"})
    hass.states.async_set("sensor.boiler_return", "30.5", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.boiler_modulation", "42")
    hass.states.async_set("binary_sensor.boiler_hot_water", STATE_OFF)
    hass.states.async_set("switch.boiler_hot_water", STATE_ON)
    _set_number(hass, "number.boiler_maximum_modulation", 100, minimum=0, maximum=100)
    _set_number(hass, "number.boiler_maximum_setpoint", 70)
    _set_number(hass, "number.boiler_hot_water_setpoint", 55, minimum=35, maximum=65)

    assert coordinator.active is True
    assert coordinator.flame_active is True
    assert coordinator.setpoint == 40
    assert coordinator.boiler_temperature == 35.5
    assert coordinator.return_temperature == 30.5
    assert coordinator.boiler_pressure == 1.6
    assert coordinator.relative_modulation_value == 42
    assert coordinator.maximum_relative_modulation_value == 100
    assert coordinator.maximum_setpoint_value == 70
    assert coordinator.hot_water_active is False
    assert coordinator.hot_water_enabled is True
    assert coordinator.hot_water_setpoint == 55
    assert coordinator.minimum_hot_water_setpoint == 35
    assert coordinator.maximum_hot_water_setpoint == 65
    assert coordinator.fault_active is True
    assert coordinator.fault_code == 133


def test_unmapped_entities_fall_back_to_the_defaults(hass):
    coordinator = _coordinator(hass, MODULATING)
    _set_modulating_states(hass)

    assert coordinator.return_temperature is None
    assert coordinator.boiler_pressure is None
    assert coordinator.relative_modulation_value is None
    assert coordinator.hot_water_active is False
    assert coordinator.hot_water_enabled is None
    assert coordinator.hot_water_setpoint is None
    assert coordinator.minimum_hot_water_setpoint == 30
    assert coordinator.maximum_hot_water_setpoint == 60
    assert coordinator.maximum_setpoint_value == coordinator.maximum_setpoint
    assert coordinator.fault_active is None
    assert coordinator.fault_code is None


@pytest.mark.parametrize("state", [STATE_UNAVAILABLE, STATE_UNKNOWN, "not a number"])
def test_unusable_states_read_as_missing(hass, state):
    coordinator = _coordinator(hass, MODULATING)
    _set_modulating_states(hass)
    hass.states.async_set(FLOW_TEMPERATURE, state)

    assert coordinator.boiler_temperature is None


def test_flame_follows_the_heater_when_no_flame_entity_is_mapped(hass):
    coordinator = _coordinator(hass, {CONF_HEATER_ENTITY_ID: HEATER})

    hass.states.async_set(HEATER, STATE_ON)
    assert coordinator.flame_active is True

    hass.states.async_set(HEATER, STATE_OFF)
    assert coordinator.flame_active is False


def test_valve_heater_is_active_while_open(hass):
    coordinator = _coordinator(hass, {CONF_HEATER_ENTITY_ID: "valve.boiler"})

    hass.states.async_set("valve.boiler", "open")
    assert coordinator.active is True

    hass.states.async_set("valve.boiler", "closed")
    assert coordinator.active is False


async def test_without_a_heater_entity_the_commanded_state_is_active(hass):
    coordinator = _coordinator(hass, {CONF_SETPOINT_ENTITY_ID: SETPOINT, CONF_FLAME_ENTITY_ID: FLAME, CONF_FLOW_TEMPERATURE_ENTITY_ID: FLOW_TEMPERATURE})

    assert coordinator.active is False

    await coordinator.async_set_heater_state(HeaterState.ON)
    assert coordinator.active is True

    await coordinator.async_set_heater_state(HeaterState.OFF)
    assert coordinator.active is False


def test_temperatures_and_pressure_are_converted(hass):
    coordinator = _coordinator(hass, {**MODULATING, CONF_PRESSURE_ENTITY_ID: "sensor.boiler_pressure"})
    _set_modulating_states(hass)

    hass.states.async_set(FLOW_TEMPERATURE, "104", {"unit_of_measurement": "°F"})
    hass.states.async_set("sensor.boiler_pressure", "150", {"unit_of_measurement": "kPa"})

    assert coordinator.boiler_temperature == 40
    assert coordinator.boiler_pressure == pytest.approx(1.5)


# ── Availability ──────────────────────────────────────────────────────────────


def test_available_when_every_required_entity_has_a_state(hass):
    coordinator = _coordinator(hass, EVERYTHING)
    _set_modulating_states(hass)

    assert coordinator.available is True


@pytest.mark.parametrize("entity_id", [HEATER, SETPOINT, FLAME, FLOW_TEMPERATURE])
def test_unavailable_when_a_required_entity_is_unavailable(hass, entity_id):
    coordinator = _coordinator(hass, MODULATING)
    _set_modulating_states(hass)
    hass.states.async_set(entity_id, STATE_UNAVAILABLE)

    assert coordinator.available is False


def test_unavailable_when_a_required_entity_does_not_exist(hass):
    coordinator = _coordinator(hass, MODULATING)

    assert coordinator.available is False


def test_optional_entities_do_not_affect_availability(hass):
    coordinator = _coordinator(hass, {**MODULATING, CONF_PRESSURE_ENTITY_ID: "sensor.boiler_pressure"})
    _set_modulating_states(hass)
    hass.states.async_set("sensor.boiler_pressure", STATE_UNAVAILABLE)

    assert coordinator.available is True


# ── Number range ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("value", "nearest"), [(45.4, 45), (45.5, 46), (10, 20), (95, 80)])
def test_number_range_rounds_to_the_step_within_the_range(value, nearest):
    assert NumberRange(step=1, unit="°C", minimum=20, maximum=80).nearest(value) == nearest


def test_number_range_counts_steps_from_the_minimum():
    assert NumberRange(step=2, unit="°C", minimum=21, maximum=81).nearest(44.2) == 45


def test_number_range_without_attributes_keeps_the_value():
    assert NumberRange(step=None, unit=None, minimum=None, maximum=None).nearest(45.4) == 45.4


def test_number_range_converts_celsius_to_the_unit_of_the_entity():
    assert NumberRange(step=1, unit="°F", minimum=50, maximum=180).nearest_celsius(40.2) == 104


# ── Commands ──────────────────────────────────────────────────────────────────


async def test_setpoint_is_rounded_to_the_step_of_the_entity(hass):
    coordinator = _coordinator(hass, MODULATING)
    _set_modulating_states(hass, setpoint=40)
    calls = async_mock_service(hass, "number", "set_value")

    await coordinator.async_set_control_setpoint(45.4)

    assert len(calls) == 1
    assert calls[0].data == {"entity_id": SETPOINT, "value": 45}


async def test_setpoint_is_kept_within_the_range_of_the_entity(hass):
    coordinator = _coordinator(hass, MODULATING)
    _set_modulating_states(hass, setpoint=40)
    calls = async_mock_service(hass, "number", "set_value")

    await coordinator.async_set_control_setpoint(MINIMUM_SETPOINT)

    assert calls[0].data["value"] == 20


async def test_setpoint_is_written_in_the_unit_of_the_entity(hass):
    coordinator = _coordinator(hass, MODULATING)
    _set_modulating_states(hass)
    _set_number(hass, SETPOINT, 100, minimum=50, maximum=180, unit="°F")
    calls = async_mock_service(hass, "number", "set_value")

    await coordinator.async_set_control_setpoint(45)

    assert calls[0].data["value"] == 113
    assert coordinator.setpoint == pytest.approx(37.777778)


async def test_input_number_is_commanded_through_its_own_domain(hass):
    coordinator = _coordinator(hass, {**MODULATING, CONF_SETPOINT_ENTITY_ID: "input_number.boiler_setpoint"})
    _set_modulating_states(hass)
    _set_number(hass, "input_number.boiler_setpoint", 40)
    calls = async_mock_service(hass, "input_number", "set_value")

    await coordinator.async_set_control_setpoint(45)

    assert calls[0].data == {"entity_id": "input_number.boiler_setpoint", "value": 45}


async def test_setpoint_the_entity_already_holds_is_not_written(hass):
    coordinator = _coordinator(hass, MODULATING)
    _set_modulating_states(hass, setpoint=45)
    calls = async_mock_service(hass, "number", "set_value")

    await coordinator.async_set_control_setpoint(45.4)

    assert len(calls) == 0


async def test_same_setpoint_is_not_repeated_while_the_entity_lags(hass):
    coordinator = _coordinator(hass, MODULATING)
    _set_modulating_states(hass, setpoint=40)
    calls = async_mock_service(hass, "number", "set_value")

    await coordinator.async_set_control_setpoint(45)
    await coordinator.async_set_control_setpoint(45)
    await coordinator.async_set_control_setpoint(45.2)

    assert len(calls) == 1


async def test_another_setpoint_is_written_at_once(hass):
    coordinator = _coordinator(hass, MODULATING)
    _set_modulating_states(hass, setpoint=40)
    calls = async_mock_service(hass, "number", "set_value")

    await coordinator.async_set_control_setpoint(45)
    await coordinator.async_set_control_setpoint(50)

    assert [call.data["value"] for call in calls] == [45, 50]


async def test_same_setpoint_is_repeated_once_the_entity_keeps_lagging(hass):
    coordinator = _coordinator(hass, MODULATING)
    _set_modulating_states(hass, setpoint=40)
    calls = async_mock_service(hass, "number", "set_value")

    with patch("custom_components.sat.coordinator.entities.seconds_since", return_value=COMMAND_REPEAT_SECONDS):
        await coordinator.async_set_control_setpoint(45)
        await coordinator.async_set_control_setpoint(45)

    assert len(calls) == 2


async def test_setpoint_reads_as_requested_when_the_entity_holds_its_rounding(hass):
    coordinator = _coordinator(hass, MODULATING)
    _set_modulating_states(hass, setpoint=40)
    async_mock_service(hass, "number", "set_value")

    await coordinator.async_set_control_setpoint(45.4)
    _set_number(hass, SETPOINT, 45)

    assert coordinator.setpoint == 45.4


async def test_setpoint_reads_as_requested_when_the_entity_holds_its_minimum(hass):
    coordinator = _coordinator(hass, MODULATING)
    _set_modulating_states(hass, setpoint=20)

    await coordinator.async_set_control_setpoint(MINIMUM_SETPOINT)

    assert coordinator.setpoint == MINIMUM_SETPOINT


async def test_setpoint_reads_as_held_when_the_entity_did_not_follow(hass):
    coordinator = _coordinator(hass, MODULATING)
    _set_modulating_states(hass, setpoint=40)
    async_mock_service(hass, "number", "set_value")

    await coordinator.async_set_control_setpoint(45.4)

    assert coordinator.setpoint == 40


@pytest.mark.parametrize(("domain", "turn_on_service", "turn_off_service"), [
    ("switch", "turn_on", "turn_off"),
    ("input_boolean", "turn_on", "turn_off"),
    ("valve", "open_valve", "close_valve"),
])
async def test_heater_state_calls_the_services_of_the_domain(hass, domain, turn_on_service, turn_off_service):
    coordinator = _coordinator(hass, {CONF_HEATER_ENTITY_ID: f"{domain}.heater"})
    hass.states.async_set(f"{domain}.heater", "closed" if domain == "valve" else STATE_OFF)

    turn_on_calls = async_mock_service(hass, domain, turn_on_service)
    turn_off_calls = async_mock_service(hass, domain, turn_off_service)

    await coordinator.async_set_heater_state(HeaterState.ON)

    assert len(turn_off_calls) == 0
    assert len(turn_on_calls) == 1
    assert turn_on_calls[0].data == {"entity_id": f"{domain}.heater"}

    hass.states.async_set(f"{domain}.heater", "open" if domain == "valve" else STATE_ON)
    await coordinator.async_set_heater_state(HeaterState.OFF)

    assert len(turn_on_calls) == 1
    assert len(turn_off_calls) == 1


async def test_heater_already_in_the_wanted_state_is_not_switched(hass):
    coordinator = _coordinator(hass, MODULATING)
    _set_modulating_states(hass)
    calls = async_mock_service(hass, "switch", "turn_on")

    await coordinator.async_set_heater_state(HeaterState.ON)

    assert len(calls) == 0


async def test_maximum_relative_modulation_is_written(hass):
    coordinator = _coordinator(hass, EVERYTHING)
    _set_number(hass, "number.boiler_maximum_modulation", 100, minimum=0, maximum=100, unit="%")
    calls = async_mock_service(hass, "number", "set_value")

    await coordinator.async_set_control_max_relative_modulation(0)

    assert calls[0].data == {"entity_id": "number.boiler_maximum_modulation", "value": 0}


async def test_hot_water_and_maximum_setpoint_are_written(hass):
    coordinator = _coordinator(hass, EVERYTHING)
    _set_number(hass, "number.boiler_maximum_setpoint", 70)
    _set_number(hass, "number.boiler_hot_water_setpoint", 55, minimum=35, maximum=65)
    hass.states.async_set("switch.boiler_hot_water", STATE_ON)

    number_calls = async_mock_service(hass, "number", "set_value")
    switch_calls = async_mock_service(hass, "switch", "turn_off")

    await coordinator.async_set_control_max_setpoint(60)
    await coordinator.async_set_control_hot_water_setpoint(50)
    await coordinator.async_set_hot_water_enabled(False)

    assert [call.data for call in number_calls] == [
        {"entity_id": "number.boiler_maximum_setpoint", "value": 60},
        {"entity_id": "number.boiler_hot_water_setpoint", "value": 50},
    ]
    assert switch_calls[0].data == {"entity_id": "switch.boiler_hot_water"}


async def test_unmapped_commands_call_no_service(hass):
    coordinator = _coordinator(hass, {CONF_HEATER_ENTITY_ID: HEATER})
    hass.states.async_set(HEATER, STATE_ON)
    calls = async_mock_service(hass, "number", "set_value")

    await coordinator.async_set_control_setpoint(45)
    await coordinator.async_set_control_max_setpoint(60)
    await coordinator.async_set_control_hot_water_setpoint(50)
    await coordinator.async_set_control_max_relative_modulation(100)
    await coordinator.async_set_hot_water_enabled(True)

    assert len(calls) == 0


async def test_simulation_calls_no_service(hass):
    coordinator = _coordinator(hass, MODULATING, options={CONF_SIMULATION: True})
    _set_modulating_states(hass, setpoint=40)
    hass.states.async_set(HEATER, STATE_OFF)

    number_calls = async_mock_service(hass, "number", "set_value")
    switch_calls = async_mock_service(hass, "switch", "turn_on")

    await coordinator.async_set_control_setpoint(45)
    await coordinator.async_set_heater_state(HeaterState.ON)

    assert len(number_calls) == 0
    assert len(switch_calls) == 0


async def test_failing_service_does_not_raise(hass, caplog):
    coordinator = _coordinator(hass, MODULATING)
    _set_modulating_states(hass, setpoint=40)

    with patch("homeassistant.core.ServiceRegistry.async_call", side_effect=HomeAssistantError("rejected")):
        await coordinator.async_set_control_setpoint(45)

    assert "Could not call number.set_value for number.boiler_setpoint" in caplog.text


async def test_release_lowers_the_setpoint_and_switches_the_heater_off(hass):
    coordinator = _coordinator(hass, MODULATING)
    _set_modulating_states(hass, setpoint=45)

    number_calls = async_mock_service(hass, "number", "set_value")
    switch_calls = async_mock_service(hass, "switch", "turn_off")

    await coordinator.async_release()

    assert number_calls[0].data["value"] == 20
    assert len(switch_calls) == 1
    assert coordinator.released is True


# ── Control ───────────────────────────────────────────────────────────────────


async def test_entry_sets_up_and_unloads(hass):
    hass.states.async_set("sensor.test_inside_sensor", "18")
    hass.states.async_set("sensor.test_outside_sensor", "3")
    _set_modulating_states(hass)

    async_mock_service(hass, "number", "set_value")
    async_mock_service(hass, "switch", "turn_off")

    entry = MockConfigEntry(domain=DOMAIN, data={**DEFAULT_USER_DATA, CONF_MODE: SatMode.ENTITIES, CONF_DEVICE: SETPOINT, **EVERYTHING}, options={}, version=13)
    await hass.config_entries.async_add(entry)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert isinstance(hass.data[DOMAIN][entry.entry_id].coordinator, SatEntitiesCoordinator)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_heating_control_commands_the_setpoint_and_the_heater(hass):
    coordinator = _coordinator(hass, MODULATING)
    _set_modulating_states(hass, setpoint=20, flow_temperature=30)
    hass.states.async_set(HEATER, STATE_OFF)

    number_calls = async_mock_service(hass, "number", "set_value")
    switch_calls = async_mock_service(hass, "switch", "turn_on")

    heating_control = SatHeatingControl(hass=hass, coordinator=coordinator, config=coordinator._config)
    await heating_control.update(HeatingDemand(timestamp=timestamp(), valves_open=True, hvac_mode=HVACMode.HEAT, outside_temperature=5.0, requested_setpoint=45.4))

    assert heating_control.control_mode is CycleControlMode.CONTINUOUS
    assert number_calls[0].data == {"entity_id": SETPOINT, "value": 45}
    assert len(switch_calls) == 1


async def test_heating_control_cycles_a_heater_without_a_setpoint(hass):
    coordinator = _coordinator(hass, {CONF_HEATER_ENTITY_ID: HEATER}, data={CONF_MINIMUM_SETPOINT: 50})
    hass.states.async_set(HEATER, STATE_OFF)
    async_mock_service(hass, "switch", "turn_on")

    heating_control = SatHeatingControl(hass=hass, coordinator=coordinator, config=coordinator._config)
    await heating_control.update(HeatingDemand(timestamp=timestamp(), valves_open=True, hvac_mode=HVACMode.HEAT, outside_temperature=5.0, requested_setpoint=32.0))

    assert heating_control.pwm_state.enabled is True
    assert heating_control.control_mode is CycleControlMode.PWM


# ── Updates ───────────────────────────────────────────────────────────────────


async def test_state_changes_of_mapped_entities_notify_listeners(hass):
    coordinator = _coordinator(hass, MODULATING)
    _set_modulating_states(hass)
    await coordinator.async_added_to_hass(hass)

    with patch.object(coordinator, "async_notify_listeners") as notify:
        hass.states.async_set(FLOW_TEMPERATURE, "41", {"unit_of_measurement": "°C"})
        await hass.async_block_till_done()

    assert notify.call_count == 1

    await coordinator.async_will_remove_from_hass()

    with patch.object(coordinator, "async_notify_listeners") as notify:
        hass.states.async_set(FLOW_TEMPERATURE, "42", {"unit_of_measurement": "°C"})
        await hass.async_block_till_done()

    assert notify.call_count == 0
