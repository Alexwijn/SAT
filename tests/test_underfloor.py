"""Tests for the underfloor heating system."""

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.sat.config_flow import SatFlowHandler
from custom_components.sat.const import CONF_CYCLES_PER_HOUR, CONF_HEAT_SOURCE, CONF_HEATING_SYSTEM, CONF_MAXIMUM_SETPOINT, DOMAIN
from custom_components.sat.types import HeatSource, HeatingSystem
from tests.const import DEFAULT_USER_DATA, make_config

UNDERFLOOR = {CONF_HEATING_SYSTEM: HeatingSystem.UNDERFLOOR}
HEAT_PUMP_UNDERFLOOR = {**UNDERFLOOR, CONF_HEAT_SOURCE: HeatSource.HEAT_PUMP}


def test_underfloor_defaults_to_fifty_degrees():
    assert make_config(data=UNDERFLOOR).limits.maximum_setpoint == 50


@pytest.mark.parametrize(("configured", "expected"), [(45, 45), (55, 55), (60, 55), (80, 55)])
def test_underfloor_caps_the_maximum_setpoint(configured, expected):
    assert make_config(data=UNDERFLOOR, options={CONF_MAXIMUM_SETPOINT: configured}).limits.maximum_setpoint == expected


def test_underfloor_caps_a_maximum_setpoint_stored_in_the_entry_data():
    assert make_config(data={**UNDERFLOOR, CONF_MAXIMUM_SETPOINT: 70}).limits.maximum_setpoint == 55


def test_radiators_keep_a_high_maximum_setpoint():
    assert make_config(options={CONF_MAXIMUM_SETPOINT: 80}).limits.maximum_setpoint == 80


def test_heat_pump_on_underfloor_can_run_one_cycle_per_hour():
    assert make_config(data=HEAT_PUMP_UNDERFLOOR, options={CONF_CYCLES_PER_HOUR: 1}).pwm.cycles_per_hour == 1


async def _options_schema(hass, step: str, data: dict, options: dict) -> dict:
    entry = MockConfigEntry(domain=DOMAIN, version=SatFlowHandler.VERSION, data={**DEFAULT_USER_DATA, **data}, options=options)
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": step})

    return result["data_schema"].schema


async def _maximum_setpoint_field(hass, data: dict, options: dict):
    schema = await _options_schema(hass, "general", data, options)

    return next(item for item in schema.items() if str(item[0]) == CONF_MAXIMUM_SETPOINT)


async def _cycles_per_hour_field(hass, data: dict, options: dict):
    schema = await _options_schema(hass, "system_configuration", data, options)

    return next(item for item in schema.items() if str(item[0]) == CONF_CYCLES_PER_HOUR)


async def test_general_options_limit_the_maximum_setpoint_of_underfloor(hass):
    marker, selector = await _maximum_setpoint_field(hass, UNDERFLOOR, {CONF_MAXIMUM_SETPOINT: 70})

    assert marker.default() == 55
    assert selector.config["max"] == 55


async def test_general_options_leave_the_maximum_setpoint_of_radiators_open(hass):
    marker, selector = await _maximum_setpoint_field(hass, {}, {CONF_MAXIMUM_SETPOINT: 70})

    assert marker.default() == 70
    assert selector.config["max"] == 100


async def test_system_configuration_offers_underfloor_a_low_setting(hass):
    marker, selector = await _cycles_per_hour_field(hass, UNDERFLOOR, {})

    assert marker.default() == "4"
    assert [option["value"] for option in selector.config["options"]] == ["2", "3", "4"]
    assert [option["label"] for option in selector.config["options"]] == ["Low (2x per hour)", "Normal (3x per hour)", "High (4x per hour)"]


async def test_system_configuration_offers_a_heat_pump_on_underfloor_one_cycle(hass):
    marker, selector = await _cycles_per_hour_field(hass, HEAT_PUMP_UNDERFLOOR, {})

    assert marker.default() == "3"
    assert [option["value"] for option in selector.config["options"]] == ["1", "2", "3"]


async def test_system_configuration_raises_a_low_setting_that_radiators_do_not_offer(hass):
    marker, selector = await _cycles_per_hour_field(hass, {}, {CONF_CYCLES_PER_HOUR: 2})

    assert marker.default() == "3"
    assert [option["label"] for option in selector.config["options"]] == ["Normal (3x per hour)", "High (4x per hour)"]
