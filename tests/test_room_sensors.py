"""Tests for the temperature sensor chosen for a room."""

import json
from pathlib import Path

import pytest
from homeassistant.components.climate import HVACMode
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.sat
from custom_components.sat.area import ATTR_SENSOR_TEMPERATURE_ID, Area
from custom_components.sat.config_flow import SatOptionsFlowHandler
from custom_components.sat.const import CONF_RADIATORS, CONF_ROOM_SENSORS, CONF_ROOMS, CONF_VALVE_CONTROL, DOMAIN
from custom_components.sat.types import ValveControlMode
from custom_components.sat.valves import ValveControl, ValveTarget
from tests.const import DEFAULT_USER_DATA, make_config

ROOM = "climate.bedroom"
RADIATOR = "climate.kitchen"
CHOSEN = "sensor.bedroom_air"
NAMED = "sensor.bedroom_valve"
TRANSLATIONS = Path(custom_components.sat.__file__).parent / "translations"


def _flow(hass, data: dict, options: dict | None = None) -> SatOptionsFlowHandler:
    entry = MockConfigEntry(domain=DOMAIN, data={**DEFAULT_USER_DATA, **data}, options=options or {})
    entry.add_to_hass(hass)

    flow = SatOptionsFlowHandler(entry)
    flow.hass = hass

    return flow


def _suggested(result) -> dict:
    return {marker.schema: (marker.description or {}).get("suggested_value") for marker in result["data_schema"].schema}


def test_no_room_has_a_sensor_unless_chosen():
    assert make_config().room_sensors == {}
    assert make_config(options={CONF_ROOM_SENSORS: {ROOM: CHOSEN}}).room_sensors == {ROOM: CHOSEN}


@pytest.mark.parametrize(("room_sensors", "attributes", "temperature"), [
    ({ROOM: CHOSEN}, {ATTR_SENSOR_TEMPERATURE_ID: NAMED}, 20.4),
    ({ROOM: CHOSEN}, {}, 20.4),
    ({}, {ATTR_SENSOR_TEMPERATURE_ID: NAMED}, 19.7),
    ({RADIATOR: CHOSEN}, {}, 19.0),
    ({}, {}, 19.0),
])
async def test_room_reads_the_chosen_sensor_before_the_named_one_and_the_climate(hass, room_sensors, attributes, temperature):
    hass.states.async_set(CHOSEN, "20.4")
    hass.states.async_set(NAMED, "19.7")
    hass.states.async_set(ROOM, HVACMode.HEAT, {"temperature": 21.0, "current_temperature": 19.0, **attributes})

    area = Area(make_config(data={CONF_ROOMS: [ROOM]}, options={CONF_ROOM_SENSORS: room_sensors}), ROOM)
    await area.async_added_to_hass(hass, "device.test")

    assert area.current_temperature == temperature
    assert area.room_temperature == temperature
    assert area.temperature_state.current == temperature

    await area.async_will_remove_from_hass()


async def test_room_falls_back_to_the_climate_when_the_chosen_sensor_is_lost(hass):
    hass.states.async_set(CHOSEN, "unavailable")
    hass.states.async_set(ROOM, HVACMode.HEAT, {"temperature": 21.0, "current_temperature": 19.0})

    area = Area(make_config(data={CONF_ROOMS: [ROOM]}, options={CONF_ROOM_SENSORS: {ROOM: CHOSEN}}), ROOM)
    await area.async_added_to_hass(hass, "device.test")

    assert area.current_temperature == 19.0

    await area.async_will_remove_from_hass()


@pytest.mark.parametrize(("room_sensors", "attributes", "temperature"), [
    ({ROOM: CHOSEN}, {ATTR_SENSOR_TEMPERATURE_ID: NAMED}, 20.4),
    ({}, {ATTR_SENSOR_TEMPERATURE_ID: NAMED}, 19.7),
    ({}, {}, None),
])
async def test_valve_is_sent_the_chosen_sensor_before_the_named_one(hass, room_sensors, attributes, temperature):
    hass.states.async_set(CHOSEN, "20.4")
    hass.states.async_set(NAMED, "19.7")
    hass.states.async_set(ROOM, HVACMode.HEAT, {"temperature": 21.0, "current_temperature": 19.0, **attributes})

    control = ValveControl(hass, make_config(data={CONF_ROOMS: [ROOM]}, options={CONF_ROOM_SENSORS: room_sensors, CONF_VALVE_CONTROL: ValveControlMode.TEMPERATURE}))
    reading = control._reading(ValveTarget(room_id=ROOM, climate_id=ROOM))

    assert reading.temperature == temperature
    assert reading.sourced is (temperature is not None)


@pytest.mark.parametrize(("data", "offered"), [
    ({CONF_ROOMS: [ROOM], CONF_RADIATORS: []}, True),
    ({CONF_ROOMS: [], CONF_RADIATORS: [RADIATOR]}, True),
    ({CONF_ROOMS: [], CONF_RADIATORS: []}, False),
])
async def test_options_menu_offers_room_sensors_when_there_are_climates(hass, data, offered):
    entry = MockConfigEntry(domain=DOMAIN, data={**DEFAULT_USER_DATA, **data}, options={})
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    menu_options = [option for option in result["menu_options"] if option != "advanced"]

    assert ("room_sensors" in menu_options) is offered
    assert menu_options[-1] == "system_configuration"


async def test_options_flow_lists_every_climate_by_name_with_its_sensor(hass):
    hass.states.async_set(ROOM, HVACMode.HEAT, {"friendly_name": "Bedroom"})
    flow = _flow(hass, {CONF_ROOMS: [ROOM], CONF_RADIATORS: [RADIATOR]}, {CONF_ROOM_SENSORS: {ROOM: CHOSEN}})

    result = await flow.async_step_room_sensors()

    assert result["step_id"] == "room_sensors"
    assert _suggested(result) == {RADIATOR: None, "Bedroom": CHOSEN}


async def test_options_flow_stores_the_chosen_sensors_and_forgets_the_cleared_ones(hass):
    hass.states.async_set(ROOM, HVACMode.HEAT, {"friendly_name": "Bedroom"})
    flow = _flow(hass, {CONF_ROOMS: [ROOM], CONF_RADIATORS: [RADIATOR]}, {CONF_ROOM_SENSORS: {ROOM: CHOSEN, "climate.removed": NAMED}})

    result = await flow.async_step_room_sensors({RADIATOR: NAMED})

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_ROOM_SENSORS] == {RADIATOR: NAMED}


async def test_climates_with_the_same_name_are_told_apart(hass):
    hass.states.async_set(ROOM, HVACMode.HEAT, {"friendly_name": "Radiator"})
    hass.states.async_set(RADIATOR, HVACMode.HEAT, {"friendly_name": "Radiator"})
    flow = _flow(hass, {CONF_ROOMS: [ROOM], CONF_RADIATORS: [RADIATOR]})

    result = await flow.async_step_room_sensors({f"Radiator ({ROOM})": CHOSEN})

    assert result["data"][CONF_ROOM_SENSORS] == {ROOM: CHOSEN}


def test_every_language_describes_the_step():
    for file in sorted(TRANSLATIONS.glob("*.json")):
        step = json.loads(file.read_text(encoding="utf-8"))["options"]["step"]

        assert step["init"]["menu_options"]["room_sensors"], file.stem
        assert step["room_sensors"]["title"], file.stem
        assert step["room_sensors"]["description"], file.stem
