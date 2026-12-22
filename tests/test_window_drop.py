"""Tests for open windows recognised from a sudden drop in room temperature."""

from datetime import datetime
from typing import Optional

import pytest
from homeassistant.components.climate import HVACMode, PRESET_ACTIVITY, PRESET_HOME
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.sat.const import CONF_HEATING_SYSTEM, CONF_ROOMS, CONF_WINDOW_DROP_DETECTION, CONF_WINDOW_MINIMUM_OPEN_TIME, DOMAIN
from custom_components.sat.diagnostics import async_get_config_entry_diagnostics
from custom_components.sat.room_balance import MAIN_ROOM_ID
from custom_components.sat.temperature.state import TemperatureState
from custom_components.sat.types import HeatingSystem
from custom_components.sat.window_drop import DROP_WINDOW_SECONDS, MAXIMUM_OPEN_SECONDS, RoomWindowDropTracker, WindowDropMonitor
from tests.const import DEFAULT_USER_DATA, make_config

ROOM = "climate.bedroom"
MINUTE = 60.0
TARGET = 21.0
START = dt_util.as_utc(datetime(2026, 12, 1, 12, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE)).timestamp()


def _setup(detect: bool):
    return pytest.mark.parametrize(
        ("domains", "data", "options", "config"),
        [([], {CONF_HEATING_SYSTEM: HeatingSystem.RADIATORS, CONF_ROOMS: [ROOM]}, {CONF_WINDOW_DROP_DETECTION: detect, CONF_WINDOW_MINIMUM_OPEN_TIME: "00:00:00"}, {})],
    )


def _state(temperature: float, changed_at: float, target: float = TARGET) -> TemperatureState:
    changed = dt_util.utc_from_timestamp(changed_at)

    return TemperatureState(entity_id=ROOM, current=temperature, setpoint=target, last_reported=changed, last_updated=changed, last_changed=changed)


def _follow(tracker: RoomWindowDropTracker, temperatures: list[float], *, interval: float = MINUTE, start: float = START, target: float = TARGET) -> float:
    now = start

    for index, temperature in enumerate(temperatures):
        now = start + index * interval
        tracker.update(_state(temperature, now, target), now)

    return now


def test_a_sudden_drop_below_the_target_opens_the_window():
    tracker = RoomWindowDropTracker()

    _follow(tracker, [20.0, 19.9, 19.7])
    assert not tracker.is_open

    _follow(tracker, [19.5], start=START + 3 * MINUTE)
    assert tracker.is_open


def test_a_slow_drop_is_no_open_window():
    tracker = RoomWindowDropTracker()

    _follow(tracker, [20.0, 19.9, 19.8, 19.7, 19.6, 19.5, 19.4], interval=DROP_WINDOW_SECONDS / 3)

    assert not tracker.is_open


def test_a_drop_above_the_target_is_no_open_window():
    tracker = RoomWindowDropTracker()

    _follow(tracker, [23.0, 22.4, 21.8], target=TARGET)

    assert not tracker.is_open


def test_a_step_from_a_sensor_that_reports_rarely_is_no_open_window():
    tracker = RoomWindowDropTracker()
    tracker.update(_state(20.0, START), START)

    for minute in range(1, 61):
        tracker.update(_state(20.0, START), START + minute * MINUTE)

    tracker.update(_state(19.4, START + 61 * MINUTE), START + 61 * MINUTE)
    assert not tracker.is_open

    tracker.update(_state(18.8, START + 65 * MINUTE), START + 65 * MINUTE)
    assert tracker.is_open


def test_the_window_closes_once_the_room_warms_again():
    tracker = RoomWindowDropTracker()
    now = _follow(tracker, [20.0, 19.4, 19.1, 19.2])
    assert tracker.is_open

    tracker.update(_state(19.3, now + MINUTE), now + MINUTE)

    assert not tracker.is_open


def test_the_window_closes_after_the_longest_pause():
    tracker = RoomWindowDropTracker()
    now = _follow(tracker, [20.0, 19.4])

    tracker.update(_state(19.4, now), now + MAXIMUM_OPEN_SECONDS - MINUTE)
    assert tracker.is_open

    tracker.update(_state(19.4, now), now + MAXIMUM_OPEN_SECONDS)
    assert not tracker.is_open


def test_a_closed_window_needs_a_new_drop_to_open_again():
    tracker = RoomWindowDropTracker()
    now = _follow(tracker, [20.0, 19.4, 19.6])
    assert not tracker.is_open

    tracker.update(_state(19.5, now + MINUTE), now + MINUTE)
    assert not tracker.is_open

    tracker.update(_state(19.0, now + 2 * MINUTE), now + 2 * MINUTE)
    assert tracker.is_open


@pytest.mark.parametrize(("enabled", "is_open"), [(True, True), (False, False)])
def test_monitor_only_recognises_windows_while_enabled(enabled, is_open):
    monitor = WindowDropMonitor(enabled)

    assert monitor.observe(ROOM, _state(20.0, START), START) is False
    assert monitor.observe(ROOM, _state(19.4, START + MINUTE), START + MINUTE) is is_open
    assert monitor.is_open(ROOM) is is_open
    assert monitor.is_open(MAIN_ROOM_ID) is False


def test_monitor_reports_each_change_once_and_closes_a_room_it_cannot_read():
    monitor = WindowDropMonitor(True)
    monitor.observe(ROOM, _state(20.0, START), START)

    assert monitor.observe(ROOM, _state(19.4, START + MINUTE), START + MINUTE) is True
    assert monitor.observe(ROOM, _state(19.4, START + MINUTE), START + 2 * MINUTE) is False
    assert monitor.observe(ROOM, None, START + 3 * MINUTE) is True
    assert monitor.is_open(ROOM) is False


def test_detection_is_off_unless_switched_on():
    assert make_config().window_drop_detection is False
    assert make_config(options={CONF_WINDOW_DROP_DETECTION: True}).window_drop_detection is True


async def test_general_options_offer_the_detection(hass):
    entry = MockConfigEntry(domain=DOMAIN, data=DEFAULT_USER_DATA, options={})
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "general"})

    assert CONF_WINDOW_DROP_DETECTION in {str(key) for key in result["data_schema"].schema}


@pytest.fixture
async def room_states(hass):
    hass.states.async_set(ROOM, HVACMode.HEAT, {"temperature": TARGET, "current_temperature": 20.0})
    hass.states.async_set("sensor.test_inside_sensor", "20.0")
    hass.states.async_set("sensor.test_outside_sensor", "5.0")


def _room_temperature(hass, temperature: Optional[float]) -> None:
    hass.states.async_set(ROOM, HVACMode.HEAT, {"temperature": TARGET, "current_temperature": temperature})


@_setup(True)
async def test_room_with_an_open_window_stops_asking_for_heat(room_states, hass, climate, demand_control, entry, domains, data, options, config):
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    area = demand_control.areas.get(ROOM)
    sensor_id = er.async_get(hass).async_get_entity_id("binary_sensor", "sat", f"{entry.entry_id}-{ROOM}-open-window")

    demand_control.heating_curve.update(TARGET, 5.0)
    area.heating_curve.update(TARGET, 5.0)
    area.control_pid()
    demand_control.control_pid()

    assert area.requires_heat is True
    assert hass.states.get(sensor_id).state == "off"

    _room_temperature(hass, 19.4)
    demand_control.control_pid()
    await hass.async_block_till_done()

    assert area.window_open is True
    assert area.requires_heat is False
    assert hass.states.get(sensor_id).state == "on"
    assert demand_control._room_signals(ROOM).window_open is True

    _room_temperature(hass, 19.6)
    demand_control.control_pid()
    await hass.async_block_till_done()

    assert area.window_open is False
    assert area.requires_heat is True
    assert hass.states.get(sensor_id).state == "off"


@_setup(True)
async def test_open_window_is_taken_back_when_the_rooms_are_no_longer_observed(room_states, hass, climate, demand_control, domains, data, options, config):
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    demand_control.control_pid()

    _room_temperature(hass, 19.4)
    demand_control.control_pid()
    assert demand_control.areas.get(ROOM).window_open is True

    hass.states.async_set("sensor.test_inside_sensor", "unavailable")
    demand_control.control_pid()

    assert demand_control.areas.get(ROOM).window_open is False


@_setup(True)
async def test_drop_in_the_main_room_pauses_heating_until_it_recovers(room_states, hass, climate, demand_control, domains, data, options, config):
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    await climate.async_set_preset_mode(PRESET_HOME)
    await climate.async_set_temperature(temperature=TARGET)
    demand_control._fail_safe.update(None, 1000.0)
    demand_control.control_pid()

    hass.states.async_set("sensor.test_inside_sensor", "19.4")
    demand_control.control_pid()
    await hass.async_block_till_done()

    assert demand_control.window_drop.is_open(MAIN_ROOM_ID) is True
    assert climate.preset_mode == PRESET_ACTIVITY
    assert climate.extra_state_attributes["heating_blocked_by"] == "window"

    hass.states.async_set("sensor.test_inside_sensor", "19.6")
    demand_control.control_pid()
    await hass.async_block_till_done()

    assert demand_control.window_drop.is_open(MAIN_ROOM_ID) is False
    assert climate.preset_mode != PRESET_ACTIVITY
    assert climate.extra_state_attributes["heating_blocked_by"] != "window"


@_setup(False)
async def test_without_the_option_nothing_is_recognised_and_no_sensor_exists(room_states, hass, climate, demand_control, entry, domains, data, options, config):
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    registry = er.async_get(hass)
    demand_control.control_pid()

    _room_temperature(hass, 19.4)
    hass.states.async_set("sensor.test_inside_sensor", "19.4")
    demand_control.control_pid()
    await hass.async_block_till_done()

    assert demand_control.areas.get(ROOM).window_open is False
    assert climate.preset_mode != PRESET_ACTIVITY
    assert registry.async_get_entity_id("binary_sensor", "sat", f"{entry.entry_id}-{ROOM}-open-window") is None
    assert registry.async_get_entity_id("binary_sensor", "sat", f"{entry.entry_id}-{MAIN_ROOM_ID}-open-window") is None


@_setup(True)
async def test_diagnostics_list_the_open_windows(room_states, hass, climate, demand_control, entry, domains, data, options, config):
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    demand_control.control_pid()

    _room_temperature(hass, 19.4)
    demand_control.control_pid()

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert diagnostics["climate"]["open_windows"] == [ROOM]
