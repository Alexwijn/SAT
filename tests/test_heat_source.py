"""Tests for the heat source setting."""

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.sat.config_flow import SatFlowHandler
from custom_components.sat.const import CONF_CYCLES_PER_HOUR, CONF_HEAT_SOURCE, CONF_HEATING_SYSTEM, DOMAIN
from custom_components.sat.types import HeatSource, HeatingSystem
from tests.const import DEFAULT_USER_DATA, make_config

HEAT_PUMP = {CONF_HEAT_SOURCE: HeatSource.HEAT_PUMP}


def test_boiler_allows_short_runs():
    assert HeatSource.BOILER.minimum_on_time_seconds == 180
    assert HeatSource.BOILER.maximum_cycles_per_hour == 10


def test_heat_pump_needs_long_runs():
    assert HeatSource.HEAT_PUMP.minimum_on_time_seconds == 600
    assert HeatSource.HEAT_PUMP.maximum_cycles_per_hour == 3


def test_entries_without_a_heat_source_are_boilers():
    assert make_config().heat_source is HeatSource.BOILER


def test_boiler_keeps_the_configured_cycles_per_hour():
    config = make_config(options={CONF_CYCLES_PER_HOUR: 4}).pwm

    assert config.cycles_per_hour == 4
    assert config.minimum_on_time_seconds == 180


@pytest.mark.parametrize(("configured", "expected"), [(2, 2), (3, 3), (4, 3)])
def test_heat_pump_limits_the_cycles_per_hour(configured, expected):
    config = make_config(data=HEAT_PUMP, options={CONF_CYCLES_PER_HOUR: configured}).pwm

    assert config.cycles_per_hour == expected
    assert config.minimum_on_time_seconds == 600


async def _migrated_entry(hass, heating_system: str) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, version=13, data={**DEFAULT_USER_DATA, CONF_HEATING_SYSTEM: heating_system}, options={})
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    return entry


async def test_migration_turns_a_heat_pump_system_into_a_heat_source(hass):
    entry = await _migrated_entry(hass, "heat_pump")

    assert entry.version == SatFlowHandler.VERSION
    assert entry.data[CONF_HEAT_SOURCE] == HeatSource.HEAT_PUMP
    assert entry.data[CONF_HEATING_SYSTEM] == HeatingSystem.RADIATORS


@pytest.mark.parametrize("heating_system", [HeatingSystem.RADIATORS, HeatingSystem.UNDERFLOOR])
async def test_migration_leaves_other_systems_alone(hass, heating_system):
    entry = await _migrated_entry(hass, heating_system)

    assert entry.version == SatFlowHandler.VERSION
    assert CONF_HEAT_SOURCE not in entry.data
    assert entry.data[CONF_HEATING_SYSTEM] == heating_system


async def _cycles_per_hour_selector(hass, data: dict, options: dict):
    entry = MockConfigEntry(domain=DOMAIN, version=SatFlowHandler.VERSION, data={**DEFAULT_USER_DATA, **data}, options=options)
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "system_configuration"})

    return next(item for item in result["data_schema"].schema.items() if str(item[0]) == CONF_CYCLES_PER_HOUR)


async def test_system_configuration_offers_a_boiler_three_or_four_cycles(hass):
    marker, selector = await _cycles_per_hour_selector(hass, {}, {})

    assert marker.default() == "4"
    assert [option["value"] for option in selector.config["options"]] == ["3", "4"]


async def test_system_configuration_offers_a_heat_pump_two_or_three_cycles(hass):
    marker, selector = await _cycles_per_hour_selector(hass, HEAT_PUMP, {})

    assert marker.default() == "3"
    assert [option["value"] for option in selector.config["options"]] == ["2", "3"]


async def test_system_configuration_keeps_the_cycles_a_heat_pump_was_given(hass):
    marker, _ = await _cycles_per_hour_selector(hass, HEAT_PUMP, {CONF_CYCLES_PER_HOUR: 2})

    assert marker.default() == "2"
