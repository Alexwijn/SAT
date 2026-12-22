"""Tests for rooms that stay cold while heated and rooms that keep warming unasked."""

import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Optional

import pytest
from homeassistant.components.climate import HVACAction, HVACMode
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

import custom_components.sat
from custom_components.sat.const import CONF_HEATING_SYSTEM, CONF_ROOMS, DOMAIN
from custom_components.sat.diagnostics import async_get_config_entry_diagnostics
from custom_components.sat.heating_failure import (
    HeatingFailureMonitor,
    NOT_WARMING_SECONDS,
    RoomHeatingFailureTracker,
    UNWANTED_HEAT_SECONDS,
)
from custom_components.sat.room_balance import BoilerObservation, MAIN_ROOM_ID, RoomObservation, RoomSignalReading
from custom_components.sat.types import HeatingFailure, HeatingSystem

ROOM = "climate.bedroom"
MINUTE = 60.0
TARGET = 21.0
START = dt_util.as_utc(datetime(2026, 12, 1, 22, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE)).timestamp()
TRANSLATIONS = Path(custom_components.sat.__file__).parent / "translations"

with_a_room = pytest.mark.parametrize(
    ("domains", "data", "options", "config"),
    [([], {CONF_HEATING_SYSTEM: HeatingSystem.RADIATORS, CONF_ROOMS: [ROOM]}, {}, {})],
)


def _boiler(**kwargs) -> BoilerObservation:
    return BoilerObservation(**{"eligible": True, "heating": True, "flame_active": True, "flow_temperature": 50.0, "enabled": True, "sun_below_horizon": True, **kwargs})


def _room(temperature: Optional[float], room_id: str = ROOM, **kwargs) -> RoomObservation:
    shortfall = round(TARGET - temperature, 2) if temperature is not None else None

    return RoomObservation(**{"room_id": room_id, "temperature": temperature, "shortfall": shortfall, **kwargs})


def _follow(tracker: RoomHeatingFailureTracker, temperatures: list[float], *, boiler: Optional[BoilerObservation] = None, start: float = START, **kwargs) -> Optional[HeatingFailure]:
    failure = None

    for index, temperature in enumerate(temperatures):
        failure = tracker.update(boiler or _boiler(), _room(temperature, **kwargs), start + index * MINUTE)

    return failure


def _minutes(seconds: float) -> int:
    return int(seconds / MINUTE)


def test_cold_room_that_does_not_warm_through_two_hours_of_heating_fails():
    tracker = RoomHeatingFailureTracker(ROOM)

    assert _follow(tracker, [19.0] * _minutes(NOT_WARMING_SECONDS)) is None
    assert _follow(tracker, [19.0] * 2, start=START + NOT_WARMING_SECONDS) is HeatingFailure.NOT_WARMING


def test_room_that_warms_slowly_does_not_fail():
    tracker = RoomHeatingFailureTracker(ROOM)
    temperatures = [round(17.0 + 0.2 * (minute // 100), 1) for minute in range(400)]

    assert _follow(tracker, temperatures) is None


def test_progress_is_measured_from_the_coldest_moment():
    tracker = RoomHeatingFailureTracker(ROOM)
    falling = [19.0] * 60 + [18.6] * 60

    assert _follow(tracker, falling) is None
    assert _follow(tracker, [18.8] * 90, start=START + 120 * MINUTE) is None


def test_time_without_heating_does_not_count():
    tracker = RoomHeatingFailureTracker(ROOM)

    assert _follow(tracker, [19.0] * 300, boiler=_boiler(heating=False)) is None
    assert _follow(tracker, [19.0] * 60, start=START + 300 * MINUTE) is None


@pytest.mark.parametrize("room", [
    {"signals": RoomSignalReading(window_open=True)},
    {"signals": RoomSignalReading(valve_alarm=True)},
])
def test_open_window_or_valve_alarm_is_no_heating_failure(room):
    tracker = RoomHeatingFailureTracker(ROOM)

    assert _follow(tracker, [19.0] * 200, **room) is None


def test_room_close_to_its_target_does_not_fail():
    tracker = RoomHeatingFailureTracker(ROOM)

    assert _follow(tracker, [20.2] * 300) is None


def test_failure_ends_once_the_room_warms():
    tracker = RoomHeatingFailureTracker(ROOM)

    assert _follow(tracker, [19.0] * 125) is HeatingFailure.NOT_WARMING
    assert _follow(tracker, [19.2], start=START + 125 * MINUTE) is None


def test_switching_the_heating_off_ends_a_failure():
    tracker = RoomHeatingFailureTracker(ROOM)
    _follow(tracker, [19.0] * 125)

    assert _follow(tracker, [19.0], boiler=_boiler(enabled=False, heating=False), start=START + 125 * MINUTE) is None
    assert _follow(tracker, [19.0] * 60, start=START + 126 * MINUTE) is None


def test_room_that_keeps_warming_above_its_target_at_night_fails():
    tracker = RoomHeatingFailureTracker(ROOM)
    warming = [22.2] * 30 + [22.4] * 20 + [22.6] * 15

    assert _follow(tracker, warming[:_minutes(UNWANTED_HEAT_SECONDS)]) is None
    assert _follow(tracker, warming) is HeatingFailure.UNWANTED_HEAT


def test_room_that_cools_from_above_its_target_does_not_fail():
    tracker = RoomHeatingFailureTracker(ROOM)

    assert _follow(tracker, [23.0] * 40 + [22.8] * 40 + [22.6] * 40) is None


@pytest.mark.parametrize("boiler", [{"sun_below_horizon": False}, {"solar_gain": True}, {"heating": False}])
def test_warming_by_the_sun_or_without_the_boiler_is_no_failure(boiler):
    tracker = RoomHeatingFailureTracker(ROOM)

    assert _follow(tracker, [22.2] * 30 + [22.8] * 60, boiler=_boiler(**boiler)) is None


def test_main_room_warming_above_its_target_is_no_failure():
    tracker = RoomHeatingFailureTracker(MAIN_ROOM_ID)

    assert _follow(tracker, [22.2] * 30 + [22.8] * 60, room_id=MAIN_ROOM_ID) is None


def test_monitor_names_the_rooms_whose_failure_changed():
    monitor = HeatingFailureMonitor()
    changes = [monitor.observe(_boiler(), [_room(19.0), _room(20.5, room_id=MAIN_ROOM_ID)], START + minute * MINUTE) for minute in range(125)]

    assert [rooms for rooms in changes if rooms] == [[ROOM]]
    assert monitor.failure(ROOM) is HeatingFailure.NOT_WARMING
    assert monitor.failure(MAIN_ROOM_ID) is None

    assert monitor.observe(_boiler(), [_room(19.3)], START + 125 * MINUTE) == [ROOM]
    assert monitor.failure(ROOM) is None


def test_every_language_describes_both_failures():
    for file in sorted(TRANSLATIONS.glob("*.json")):
        issues = json.loads(file.read_text(encoding="utf-8"))["issues"]

        for failure in HeatingFailure:
            assert "{room}" in issues[failure.value]["title"], file.stem
            assert "{room}" in issues[failure.value]["description"], file.stem
            assert "{name}" in issues[failure.value]["description"], file.stem


@pytest.fixture
async def room_states(hass):
    hass.states.async_set(ROOM, HVACMode.HEAT, {"temperature": TARGET, "current_temperature": 19.0, "friendly_name": "Bedroom"})
    hass.states.async_set("sensor.test_inside_sensor", "20.0")
    hass.states.async_set("sensor.test_outside_sensor", "5.0")


def _issue(hass, entry, failure: HeatingFailure, room_id: str):
    return ir.async_get(hass).async_get_issue(DOMAIN, f"{failure.value}_{entry.entry_id}_{room_id}")


@with_a_room
async def test_failing_room_raises_a_repair_issue_until_it_warms(room_states, hass, climate, demand_control, entry, domains, data, options, config, monkeypatch):
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    monkeypatch.setattr(type(demand_control), "hvac_action", property(lambda self: HVACAction.HEATING))

    for minute in range(125):
        demand_control._record_room_observations(START + minute * MINUTE, SimpleNamespace(error=0.2, current=20.8))

    issue = _issue(hass, entry, HeatingFailure.NOT_WARMING, ROOM)

    assert issue is not None
    assert issue.translation_key == "room_not_warming"
    assert issue.translation_placeholders["room"] == "Bedroom"
    assert _issue(hass, entry, HeatingFailure.NOT_WARMING, MAIN_ROOM_ID) is None
    assert _issue(hass, entry, HeatingFailure.UNWANTED_HEAT, ROOM) is None

    hass.states.async_set(ROOM, HVACMode.HEAT, {"temperature": TARGET, "current_temperature": 19.3, "friendly_name": "Bedroom"})
    demand_control._record_room_observations(START + 125 * MINUTE, SimpleNamespace(error=0.2, current=20.8))

    assert _issue(hass, entry, HeatingFailure.NOT_WARMING, ROOM) is None


@with_a_room
async def test_main_room_that_does_not_warm_is_named_after_the_thermostat(room_states, hass, climate, demand_control, entry, domains, data, options, config, monkeypatch):
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    monkeypatch.setattr(type(demand_control), "hvac_action", property(lambda self: HVACAction.HEATING))

    for minute in range(125):
        demand_control._record_room_observations(START + minute * MINUTE, SimpleNamespace(error=2.0, current=19.0))

    assert _issue(hass, entry, HeatingFailure.NOT_WARMING, MAIN_ROOM_ID).translation_placeholders["room"] == demand_control._config.name


@with_a_room
async def test_unloading_withdraws_the_repair_issues(room_states, hass, climate, demand_control, entry, domains, data, options, config, monkeypatch):
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    monkeypatch.setattr(type(demand_control), "hvac_action", property(lambda self: HVACAction.HEATING))

    for minute in range(125):
        demand_control._record_room_observations(START + minute * MINUTE, SimpleNamespace(error=0.2, current=20.8))

    assert _issue(hass, entry, HeatingFailure.NOT_WARMING, ROOM) is not None

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert _issue(hass, entry, HeatingFailure.NOT_WARMING, ROOM) is None


@with_a_room
async def test_diagnostics_include_the_heating_failures(room_states, hass, climate, demand_control, entry, domains, data, options, config):
    demand_control.heating_failure._failures[ROOM] = HeatingFailure.UNWANTED_HEAT

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert diagnostics["climate"]["heating_failure"] == {MAIN_ROOM_ID: None, ROOM: HeatingFailure.UNWANTED_HEAT}
