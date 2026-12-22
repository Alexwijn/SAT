"""Tests for the repair issue of a radiator valve that reports it is not calibrated."""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Optional

import pytest
from homeassistant.components.climate import HVACMode
from homeassistant.helpers import device_registry as dr, entity_registry as er, issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.sat
from custom_components.sat.const import CONF_HEATING_SYSTEM, CONF_RADIATORS, CONF_ROOMS, DOMAIN
from custom_components.sat.room_balance import RoomSignals
from custom_components.sat.types import HeatingSystem

ROOM = "climate.bedroom"
RADIATOR = "climate.kitchen"
START = 1_800_000_000.0
TRANSLATIONS = Path(custom_components.sat.__file__).parent / "translations"

with_valves = pytest.mark.parametrize(
    ("domains", "data", "options", "config"),
    [([], {CONF_HEATING_SYSTEM: HeatingSystem.RADIATORS, CONF_ROOMS: [ROOM], CONF_RADIATORS: [RADIATOR]}, {}, {})],
)


def _calibration_id(climate_id: str) -> str:
    return f"binary_sensor.{climate_id.partition('.')[2]}_radiator_calibrated"


def _add_valve(hass, climate_id: str, calibrated: Optional[str]) -> None:
    name = climate_id.partition(".")[2]
    source = MockConfigEntry(domain="mqtt")
    source.add_to_hass(hass)

    device = dr.async_get(hass).async_get_or_create(config_entry_id=source.entry_id, identifiers={("mqtt", f"zigbee2mqtt_{name}")})
    registry = er.async_get(hass)

    assert registry.async_get_or_create("climate", "mqtt", f"{name}_climate_zigbee2mqtt", suggested_object_id=name, device_id=device.id).entity_id == climate_id

    if calibrated is None:
        return

    registry.async_get_or_create("binary_sensor", "mqtt", f"{name}_calibrated_zigbee2mqtt", suggested_object_id=f"{name}_radiator_calibrated", device_id=device.id)
    hass.states.async_set(_calibration_id(climate_id), calibrated)


def _issue(hass, entry, climate_id: str):
    return ir.async_get(hass).async_get_issue(DOMAIN, f"valve_not_calibrated_{entry.entry_id}_{climate_id}")


def _observe(demand_control, minute: int = 0) -> None:
    demand_control._record_room_observations(START + minute * 60, SimpleNamespace(error=0.2, current=20.8))


@pytest.fixture
async def valves(hass):
    _add_valve(hass, ROOM, "on")
    _add_valve(hass, RADIATOR, "on")


@pytest.fixture
async def room_states(hass, valves):
    hass.states.async_set(ROOM, HVACMode.HEAT, {"temperature": 21.0, "current_temperature": 20.0, "friendly_name": "Bedroom"})
    hass.states.async_set(RADIATOR, HVACMode.HEAT, {"temperature": 21.0, "current_temperature": 20.0, "friendly_name": "Kitchen"})
    hass.states.async_set("sensor.test_inside_sensor", "20.0")
    hass.states.async_set("sensor.test_outside_sensor", "5.0")


@pytest.mark.parametrize(("calibrated", "uncalibrated"), [
    ("off", True),
    ("on", False),
    ("unknown", False),
    ("unavailable", False),
    (None, False),
])
async def test_valve_counts_as_uncalibrated_only_while_it_says_so(hass, calibrated, uncalibrated):
    _add_valve(hass, ROOM, calibrated)

    assert RoomSignals.read(hass, ROOM).valve_uncalibrated is uncalibrated


@with_valves
async def test_uncalibrated_valve_of_a_room_raises_a_repair_issue_until_it_is_calibrated(room_states, hass, climate, demand_control, entry, domains, data, options, config):
    _observe(demand_control)

    assert _issue(hass, entry, ROOM) is None

    hass.states.async_set(_calibration_id(ROOM), "off")
    _observe(demand_control, 1)

    issue = _issue(hass, entry, ROOM)

    assert issue is not None
    assert issue.translation_key == "valve_not_calibrated"
    assert issue.translation_placeholders == {"name": demand_control._config.name, "room": "Bedroom"}
    assert _issue(hass, entry, RADIATOR) is None

    hass.states.async_set(_calibration_id(ROOM), "on")
    _observe(demand_control, 2)

    assert _issue(hass, entry, ROOM) is None


@with_valves
async def test_uncalibrated_valve_of_a_main_room_radiator_raises_a_repair_issue(room_states, hass, climate, demand_control, entry, domains, data, options, config):
    hass.states.async_set(_calibration_id(RADIATOR), "off")
    _observe(demand_control)

    assert _issue(hass, entry, RADIATOR).translation_placeholders["room"] == "Kitchen"
    assert _issue(hass, entry, ROOM) is None


@with_valves
async def test_valve_that_stops_reporting_has_its_repair_issue_withdrawn(room_states, hass, climate, demand_control, entry, domains, data, options, config):
    hass.states.async_set(_calibration_id(ROOM), "off")
    _observe(demand_control)

    hass.states.async_set(_calibration_id(ROOM), "unavailable")
    _observe(demand_control, 1)

    assert _issue(hass, entry, ROOM) is None


@with_valves
async def test_unloading_withdraws_the_repair_issue(room_states, hass, climate, demand_control, entry, domains, data, options, config):
    hass.states.async_set(_calibration_id(ROOM), "off")
    _observe(demand_control)

    assert _issue(hass, entry, ROOM) is not None

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert _issue(hass, entry, ROOM) is None


def test_every_language_describes_the_issue():
    for file in sorted(TRANSLATIONS.glob("*.json")):
        issue = json.loads(file.read_text(encoding="utf-8"))["issues"]["valve_not_calibrated"]

        assert "{room}" in issue["title"], file.stem
        assert "{room}" in issue["description"], file.stem
        assert "{name}" in issue["description"], file.stem
