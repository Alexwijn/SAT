"""Tests for the residual heat each room keeps giving off after a recovery."""

import json
from collections import deque
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Optional

import pytest
from homeassistant.components.climate import HVACMode
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

import custom_components.sat
from custom_components.sat.const import CONF_HEATING_SYSTEM, CONF_RESIDUAL_HEAT_COMPENSATION, CONF_ROOMS
from custom_components.sat.diagnostics import async_get_config_entry_diagnostics
from custom_components.sat.residual_heat import (
    MAXIMUM_OFFSET_CELSIUS,
    MAXIMUM_RISE_CELSIUS,
    MINIMUM_EPISODES,
    PEAK_MAXIMUM_SECONDS,
    PEAK_STALL_SECONDS,
    RECENT_EPISODES,
    RECOVERY_STALL_SECONDS,
    ResidualHeat,
    ResidualHeatEpisode,
    ResidualHeatMonitor,
    RoomResidualHeatTracker,
)
from custom_components.sat.room_balance import BoilerObservation, MAIN_ROOM_ID, RoomObservation, RoomSignalReading
from custom_components.sat.temperature.state import TemperatureState
from custom_components.sat.types import HeatingSystem
from tests.const import make_config

ROOM = "climate.bedroom"
MINUTE = 60.0
TARGET = 21.0
START = dt_util.as_utc(datetime(2026, 12, 1, 12, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE)).timestamp()
TRANSLATIONS = Path(custom_components.sat.__file__).parent / "translations"


def _setup(compensate: bool):
    return pytest.mark.parametrize(
        ("domains", "data", "options", "config"),
        [([], {CONF_HEATING_SYSTEM: HeatingSystem.RADIATORS, CONF_ROOMS: [ROOM]}, {CONF_RESIDUAL_HEAT_COMPENSATION: compensate}, {})],
    )


def _boiler(**kwargs) -> BoilerObservation:
    return BoilerObservation(**{"eligible": True, "heating": True, "flame_active": True, "flow_temperature": 50.0, "enabled": True, **kwargs})


def _room(temperature: Optional[float], target: float = TARGET, room_id: str = ROOM, **kwargs) -> RoomObservation:
    shortfall = round(target - temperature, 2) if temperature is not None else None

    return RoomObservation(**{"room_id": room_id, "temperature": temperature, "shortfall": shortfall, **kwargs})


def _episode(rise: float, minutes: float = 20.0, room_id: str = ROOM) -> ResidualHeatEpisode:
    return ResidualHeatEpisode(date="2026-12-01", room_id=room_id, rise=rise, minutes=minutes)


def _follow(tracker: RoomResidualHeatTracker, temperatures: list[float], offset: float = 0.0, step: float = 5 * MINUTE, start: float = START) -> list[Optional[ResidualHeatEpisode]]:
    return [tracker.update(_room(temperature), offset, start + index * step) for index, temperature in enumerate(temperatures)]


def test_warming_after_a_recovery_is_measured_from_where_it_let_go():
    episodes = _follow(RoomResidualHeatTracker(), [19.0, 20.0, 20.9, 21.2, 21.4, 21.3])

    assert episodes[:-1] == [None] * 5
    assert episodes[-1].rise == 0.5
    assert episodes[-1].minutes == 10.0
    assert episodes[-1].room_id == ROOM


def test_an_offset_lets_go_earlier():
    episodes = _follow(RoomResidualHeatTracker(), [19.0, 20.0, 20.5, 20.8, 21.0, 20.9], offset=0.4)

    assert episodes[-1].rise == 0.5
    assert episodes[-1].minutes == 10.0


def test_a_room_that_stops_warming_ends_the_episode():
    steps = int(PEAK_STALL_SECONDS / (5 * MINUTE))
    episodes = _follow(RoomResidualHeatTracker(), [19.0, 20.9] + [20.9] * steps)

    assert episodes[:-1] == [None] * (steps + 1)
    assert episodes[-1].rise == 0.0
    assert episodes[-1].minutes == 0.0


def test_a_room_that_keeps_warming_is_followed_for_a_limited_time():
    step = 20 * MINUTE
    steps = int(PEAK_MAXIMUM_SECONDS / step)
    temperatures = [19.0, 20.9] + [round(20.9 + 0.1 * index, 1) for index in range(1, steps + 1)]

    episodes = _follow(RoomResidualHeatTracker(), temperatures, step=step)

    assert episodes[:-1] == [None] * (steps + 1)
    assert episodes[-1].rise == round(0.1 * steps, 2)


def test_an_implausible_rise_is_dropped():
    tracker = RoomResidualHeatTracker()

    assert _follow(tracker, [19.0, 20.9, 20.9 + MAXIMUM_RISE_CELSIUS + 0.5, 20.9]) == [None] * 4
    assert tracker.active is False


def test_a_small_shortfall_is_no_recovery():
    tracker = RoomResidualHeatTracker()

    assert _follow(tracker, [20.5, 20.9, 21.2, 21.0]) == [None] * 4
    assert tracker.active is False


def test_a_changed_target_starts_over():
    tracker = RoomResidualHeatTracker()

    tracker.update(_room(19.0), 0.0, START)
    assert tracker.active is True

    tracker.update(_room(19.2, target=22.0), 0.0, START + MINUTE)
    assert tracker.active is False

    tracker.update(_room(19.4, target=22.0), 0.0, START + 2 * MINUTE)
    assert tracker.active is True


def test_a_stalled_recovery_stops_being_active_and_ignores_the_offset():
    tracker = RoomResidualHeatTracker()
    stalled = [19.5] * (int(RECOVERY_STALL_SECONDS / (5 * MINUTE)) + 1)

    assert _follow(tracker, [19.0] + stalled, offset=0.4) == [None] * (len(stalled) + 1)
    assert tracker.active is False

    start = START + (len(stalled) + 1) * 5 * MINUTE
    waiting = [20.5] * (int(PEAK_STALL_SECONDS / (5 * MINUTE)) + 2)
    assert _follow(tracker, waiting, offset=0.4, start=start) == [None] * len(waiting)

    episodes = _follow(tracker, [20.9, 21.1, 21.0], offset=0.4, start=start + len(waiting) * 5 * MINUTE)
    assert episodes[-1].rise == 0.2


@pytest.mark.parametrize(("rise", "offset"), [(None, 0.0), (0.0, 0.0), (0.15, 0.0), (0.3, 0.2), (0.6, 0.5), (1.4, MAXIMUM_OFFSET_CELSIUS)])
def test_offset_leaves_room_to_arrive_and_stays_small(rise, offset):
    assert ResidualHeat(episodes=5, rise=rise).offset == offset


def test_monitor_learns_from_enough_episodes():
    monitor = ResidualHeatMonitor("entry", True)
    monitor._episodes = deque([_episode(0.5, 10.0), _episode(0.7, 30.0)])

    assert monitor.learned(ROOM) == ResidualHeat(episodes=2)

    monitor._episodes.append(_episode(0.6, 20.0))
    monitor._episodes.append(_episode(1.9, 90.0, room_id=MAIN_ROOM_ID))

    assert monitor.learned(ROOM) == ResidualHeat(episodes=MINIMUM_EPISODES, rise=0.6, minutes=20.0)
    assert monitor.learned(MAIN_ROOM_ID) == ResidualHeat(episodes=1)


def test_monitor_follows_the_most_recent_episodes():
    monitor = ResidualHeatMonitor("entry", True)
    monitor._episodes = deque([_episode(1.5)] * RECENT_EPISODES + [_episode(0.3)] * RECENT_EPISODES)

    assert monitor.learned(ROOM).rise == 0.3
    assert monitor.learned(ROOM).episodes == RECENT_EPISODES


@pytest.mark.parametrize(("compensate", "offset"), [(True, 0.5), (False, 0.0)])
def test_offset_applies_only_during_a_recovery_and_when_switched_on(compensate, offset):
    monitor = ResidualHeatMonitor("entry", compensate)
    monitor._episodes = deque([_episode(0.6)] * MINIMUM_EPISODES)

    assert monitor.offset(ROOM) == 0.0

    monitor.observe(_boiler(), [_room(20.5)], START)
    assert monitor.offset(ROOM) == 0.0

    monitor.observe(_boiler(), [_room(19.0)], START + MINUTE)
    assert monitor.offset(ROOM) == offset


def test_monitor_records_a_recovery_and_lets_go_earlier_once_it_has_learned():
    monitor = ResidualHeatMonitor("entry", True)

    for index, temperature in enumerate([19.0, 20.0, 20.9, 21.3, 21.5, 21.4]):
        monitor.observe(_boiler(), [_room(temperature)], START + index * 5 * MINUTE)

    today = dt_util.as_local(dt_util.utc_from_timestamp(START)).date().isoformat()

    assert monitor.episodes(ROOM) == [ResidualHeatEpisode(date=today, room_id=ROOM, rise=0.6, minutes=10.0)]
    assert monitor.offset(ROOM) == 0.0

    monitor._episodes = deque(monitor.episodes(ROOM) * MINIMUM_EPISODES)

    for index, temperature in enumerate([19.0, 20.0, 20.4, 20.8, 21.0, 20.9]):
        monitor.observe(_boiler(), [_room(temperature)], START + 3600 + index * 5 * MINUTE)

    assert monitor.episodes(ROOM)[-1].rise == 0.6
    assert monitor.offset(ROOM) == 0.0


@pytest.mark.parametrize(("boiler", "room"), [
    (_boiler(enabled=False), _room(20.0)),
    (_boiler(solar_gain=True), _room(20.0)),
    (_boiler(), _room(None)),
    (_boiler(), _room(20.0, signals=RoomSignalReading(window_open=True))),
    (_boiler(), _room(20.0, signals=RoomSignalReading(valve_alarm=True))),
])
def test_an_interruption_drops_the_recovery(boiler, room):
    monitor = ResidualHeatMonitor("entry", True)
    monitor._episodes = deque([_episode(0.6)] * MINIMUM_EPISODES)

    monitor.observe(_boiler(), [_room(19.0)], START)
    monitor.observe(boiler, [room], START + 5 * MINUTE)
    assert monitor.offset(ROOM) == 0.0

    for index, temperature in enumerate([20.9, 21.4, 21.3]):
        monitor.observe(_boiler(), [_room(temperature)], START + (index + 2) * 5 * MINUTE)

    assert len(monitor.episodes(ROOM)) == MINIMUM_EPISODES


async def test_episodes_survive_a_restart(hass):
    monitor = ResidualHeatMonitor("entry", True)
    await monitor.async_added_to_hass(hass)

    monitor._episodes = deque([_episode(0.6)] * MINIMUM_EPISODES)
    await monitor.async_save_data()

    restored = ResidualHeatMonitor("entry", True)
    await restored.async_added_to_hass(hass)

    assert restored.learned(ROOM).rise == 0.6


@pytest.mark.parametrize(("current", "offset", "error"), [(19.0, 0.5, 1.5), (20.8, 0.5, 0.0), (21.0, 0.5, 0.0), (21.3, 0.5, -0.3), (19.0, 0.0, 2.0)])
def test_lowered_setpoint_never_asks_for_less_than_holding_the_target(current, offset, error):
    now = dt_util.utcnow()
    state = TemperatureState(entity_id=ROOM, current=current, setpoint=TARGET, last_updated=now, last_changed=now, last_reported=now)

    assert state.lowered_by(offset).error == error
    assert state.lowered_by(offset).current == current


def test_compensation_is_off_unless_switched_on():
    assert make_config().residual_heat_compensation is False
    assert make_config(options={CONF_RESIDUAL_HEAT_COMPENSATION: True}).residual_heat_compensation is True


def test_every_language_describes_the_option():
    for path in sorted(TRANSLATIONS.glob("*.json")):
        step = json.loads(path.read_text(encoding="utf-8"))["options"]["step"]["advanced"]

        assert step["data"][CONF_RESIDUAL_HEAT_COMPENSATION]
        assert step["data_description"][CONF_RESIDUAL_HEAT_COMPENSATION]


@pytest.fixture
async def room_states(hass):
    hass.states.async_set(ROOM, HVACMode.HEAT, {"temperature": TARGET, "current_temperature": 19.0})
    hass.states.async_set("sensor.test_inside_sensor", "20.0")
    hass.states.async_set("sensor.test_outside_sensor", "5.0")


def _learn(demand_control, rise: float = 0.6) -> None:
    demand_control.residual_heat._episodes = deque([_episode(rise), _episode(rise, room_id=MAIN_ROOM_ID)] * MINIMUM_EPISODES)


@pytest.mark.parametrize(("domains", "data", "options", "config", "offset"), [
    ([], {CONF_HEATING_SYSTEM: HeatingSystem.RADIATORS, CONF_ROOMS: [ROOM]}, {CONF_RESIDUAL_HEAT_COMPENSATION: True}, {}, 0.5),
    ([], {CONF_HEATING_SYSTEM: HeatingSystem.RADIATORS, CONF_ROOMS: [ROOM]}, {CONF_RESIDUAL_HEAT_COMPENSATION: False}, {}, 0.0),
    ([], {CONF_HEATING_SYSTEM: HeatingSystem.RADIATORS, CONF_ROOMS: [ROOM]}, {}, {}, 0.0),
])
async def test_recovering_room_is_handed_its_offset(room_states, hass, climate, demand_control, domains, data, options, config, offset):
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    _learn(demand_control)

    demand_control._record_room_observations(START, SimpleNamespace(error=2.0, current=19.0))

    assert demand_control.areas.get(ROOM).residual_heat_offset == offset
    assert demand_control.residual_heat.offset(MAIN_ROOM_ID) == offset


@_setup(True)
async def test_offset_is_taken_back_when_the_rooms_are_no_longer_observed(room_states, hass, climate, demand_control, domains, data, options, config):
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    _learn(demand_control)

    demand_control._record_room_observations(START, SimpleNamespace(error=2.0, current=19.0))
    assert demand_control.areas.get(ROOM).residual_heat_offset == 0.5

    hass.states.async_set("sensor.test_inside_sensor", "unavailable")
    demand_control.control_pid()

    assert demand_control.areas.get(ROOM).residual_heat_offset == 0.0


@_setup(True)
async def test_room_controller_aims_lower_while_its_offset_applies(room_states, hass, climate, demand_control, domains, data, options, config):
    area = demand_control.areas.get(ROOM)
    area.heating_curve.update(TARGET, 5.0)

    area.control_pid()
    assert area.pid.last_error == 2.0

    area.residual_heat_offset = 0.5
    area.control_pid()
    assert area.pid.last_error == 1.5

    hass.states.async_set(ROOM, HVACMode.HEAT, {"temperature": TARGET, "current_temperature": 20.8})
    area.control_pid()
    assert area.pid.last_error == 0.0

    hass.states.async_set(ROOM, HVACMode.HEAT, {"temperature": TARGET, "current_temperature": 21.4})
    area.control_pid()
    assert area.pid.last_error == -0.4


@_setup(True)
async def test_main_controller_aims_lower_while_its_offset_applies(room_states, hass, climate, demand_control, domains, data, options, config):
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    await climate.async_set_temperature(temperature=22.0)
    _learn(demand_control)

    demand_control.control_pid()
    assert demand_control.pid.last_error == 2.0

    demand_control.control_pid()
    assert demand_control.residual_heat.offset(MAIN_ROOM_ID) == 0.5
    assert demand_control.pid.last_error == 1.5


@_setup(False)
async def test_main_controller_is_left_alone_without_the_option(room_states, hass, climate, demand_control, domains, data, options, config):
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    await climate.async_set_temperature(temperature=22.0)
    _learn(demand_control)

    demand_control.control_pid()
    demand_control.control_pid()

    assert demand_control.pid.last_error == 2.0


@_setup(True)
async def test_sensor_shows_what_each_room_has_learned(room_states, hass, climate, demand_control, coordinator, entry, domains, data, options, config):
    registry = er.async_get(hass)
    room_id = registry.async_get_entity_id("sensor", "sat", f"{entry.entry_id}-{ROOM}-residual-heat")
    main_id = registry.async_get_entity_id("sensor", "sat", f"{entry.entry_id}-{MAIN_ROOM_ID}-residual-heat")

    assert hass.states.get(room_id).state == "unknown"
    assert hass.states.get(main_id).state == "unknown"
    assert hass.states.get(room_id).attributes["episodes"] == 0

    demand_control.residual_heat._episodes = deque([_episode(0.6, 25.0)] * MINIMUM_EPISODES)
    coordinator.async_update_listeners()
    await hass.async_block_till_done()

    state = hass.states.get(room_id)
    assert float(state.state) == 0.6
    assert state.attributes["offset"] == 0.5
    assert state.attributes["minutes"] == 25.0
    assert state.attributes["episodes"] == MINIMUM_EPISODES
    assert state.attributes["compensating"] is False
    assert state.attributes["unit_of_measurement"] == "°C"
    assert hass.states.get(main_id).state == "unknown"


@_setup(True)
async def test_diagnostics_include_the_residual_heat(room_states, hass, climate, demand_control, entry, domains, data, options, config):
    demand_control.residual_heat._episodes = deque([_episode(0.6)] * MINIMUM_EPISODES)

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert diagnostics["climate"]["residual_heat"][ROOM] == {"episodes": MINIMUM_EPISODES, "rise": 0.6, "minutes": 20.0}
    assert diagnostics["climate"]["residual_heat"][MAIN_ROOM_ID]["rise"] is None
