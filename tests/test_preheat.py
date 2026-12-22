"""Tests for learning how long rooms take to recover."""

from collections import deque
from datetime import datetime, timedelta, timezone
from math import ceil
from pathlib import Path
from typing import Optional

import pytest
import voluptuous as vol
from homeassistant.components.automation.config import AUTOMATION_BLUEPRINT_SCHEMA
from homeassistant.components.blueprint.models import Blueprint, BlueprintInputs
from homeassistant.components.climate import HVACMode, PRESET_COMFORT, PRESET_SLEEP
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.template import Template
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from homeassistant.util.yaml import load_yaml_dict
from pytest_homeassistant_custom_component.common import async_mock_service

import custom_components.sat
from custom_components.sat.const import CONF_HEATING_SYSTEM, CONF_OUTSIDE_SENSOR_ENTITY_ID, CONF_ROOMS, DOMAIN, SERVICE_ESTIMATE_PREHEAT, SIGNAL_DEMAND_CONTROL_UPDATED
from custom_components.sat.diagnostics import async_get_config_entry_diagnostics
from custom_components.sat.preheat import PreheatEstimate, PreheatEvaluator, PreheatMonitor, PreheatRate, RecoveryEpisode, RoomRecoveryTracker
from custom_components.sat.presets import PRESET_TEMPERATURE_KEYS
from custom_components.sat.room_balance import BoilerObservation, MAIN_ROOM_ID, RoomObservation, RoomSignalReading
from custom_components.sat.types import HeatingSystem

ROOM = "climate.bedroom"
WEATHER = "weather.home"
HOUR = 3600.0
READY = datetime(2026, 12, 18, 7, 0, tzinfo=timezone.utc)


def _boiler(eligible: bool = True, flame_active: bool = True, outside_temperature: float = 5.0) -> BoilerObservation:
    return BoilerObservation(eligible=eligible, heating=True, flame_active=flame_active, flow_temperature=50.0, outside_temperature=outside_temperature)


def _room(shortfall, room_id: str = ROOM, **kwargs) -> RoomObservation:
    return RoomObservation(room_id=room_id, shortfall=shortfall, **kwargs)


def _episode(rate: float, outside: float = 5.0, room_id: str = ROOM) -> RecoveryEpisode:
    return RecoveryEpisode(date="2026-11-01", room_id=room_id, degrees=2.0, rate_per_hour=rate, outside_temperature=outside)


def test_known_recovery_gives_the_right_rate():
    tracker = RoomRecoveryTracker()

    assert tracker.update(_boiler(), _room(2.0), 0.0) is None
    assert tracker.update(_boiler(), _room(1.0), HOUR) is None

    episode = tracker.update(_boiler(outside_temperature=3.0), _room(0.0), 2 * HOUR)

    assert episode.rate_per_hour == 1.0
    assert episode.degrees == 2.0
    assert episode.outside_temperature == 4.0


def test_flame_gaps_keep_the_recovery():
    tracker = RoomRecoveryTracker()

    tracker.update(_boiler(), _room(2.0), 0.0)
    tracker.update(_boiler(flame_active=False), _room(1.0), HOUR)

    assert tracker.update(_boiler(), _room(0.0), 2 * HOUR) is not None


@pytest.mark.parametrize(("boiler", "room"), [
    (_boiler(eligible=False), _room(1.0)),
    (_boiler(), _room(1.0, signals=RoomSignalReading(window_open=True))),
    (_boiler(), _room(1.0, signals=RoomSignalReading(valve_alarm=True))),
    (_boiler(), _room(None)),
])
def test_interruption_discards_the_recovery(boiler, room):
    tracker = RoomRecoveryTracker()

    tracker.update(_boiler(), _room(2.0), 0.0)
    tracker.update(boiler, room, HOUR)

    assert tracker.update(_boiler(), _room(0.0), 2 * HOUR) is None


def test_raised_target_discards_the_recovery():
    tracker = RoomRecoveryTracker()

    tracker.update(_boiler(), _room(2.0), 0.0)
    tracker.update(_boiler(), _room(2.6), HOUR)

    assert tracker.update(_boiler(), _room(0.0), 2 * HOUR) is None


def test_recovery_past_the_limit_is_discarded():
    tracker = RoomRecoveryTracker()

    tracker.update(_boiler(), _room(2.0), 0.0)

    assert tracker.update(_boiler(), _room(0.0), 13 * HOUR) is None


def test_small_shortfall_does_not_start_a_recovery():
    tracker = RoomRecoveryTracker()

    tracker.update(_boiler(), _room(0.9), 0.0)

    assert tracker.update(_boiler(), _room(0.0), HOUR) is None


def test_same_band_is_preferred():
    episodes = [_episode(1.0, outside=6.0)] * 3 + [_episode(3.0, outside=-4.0)] * 3

    assert PreheatEvaluator.rate(episodes, 7.0) == PreheatRate(episodes=3, rate_per_hour=1.0)
    assert PreheatEvaluator.rate(episodes, -2.0) == PreheatRate(episodes=3, rate_per_hour=3.0)


def test_nearest_usable_band_is_used():
    episodes = [_episode(1.0, outside=6.0)] * 3 + [_episode(9.0, outside=-4.0)] * 2

    assert PreheatEvaluator.rate(episodes, -3.0).rate_per_hour == 1.0


def test_overall_median_is_used_when_no_band_is_usable():
    episodes = [_episode(1.0, outside=6.0), _episode(2.0, outside=-4.0), _episode(3.0, outside=14.0)]

    assert PreheatEvaluator.rate(episodes, 5.0) == PreheatRate(episodes=3, rate_per_hour=2.0)


def test_unknown_outside_temperature_uses_the_overall_median():
    assert PreheatEvaluator.rate([_episode(1.0)] * 3, None).rate_per_hour == 1.0


def test_too_few_episodes_give_no_rate():
    assert PreheatEvaluator.rate([_episode(1.0)] * 2, 5.0) is None


def test_lead_time_includes_the_margin_and_rounds_up():
    rate = PreheatRate(episodes=3, rate_per_hour=1.0)

    assert rate.lead_minutes(2.0) == 132
    assert rate.lead_minutes(0.0) == 0
    assert rate.lead_minutes(-1.0) == 0


def test_monitor_keeps_rooms_apart():
    monitor = PreheatMonitor("entry")

    monitor.observe(_boiler(), [_room(2.0), _room(1.0, room_id=MAIN_ROOM_ID)], 0.0)
    monitor.observe(_boiler(), [_room(0.0), _room(0.0, room_id=MAIN_ROOM_ID)], HOUR)

    assert monitor.episodes(ROOM)[0].rate_per_hour == 2.0
    assert monitor.episodes(MAIN_ROOM_ID)[0].rate_per_hour == 1.0


SETUP = pytest.mark.parametrize(
    ("domains", "data", "options", "config"),
    [([], {CONF_HEATING_SYSTEM: HeatingSystem.RADIATORS, CONF_ROOMS: [ROOM], CONF_OUTSIDE_SENSOR_ENTITY_ID: ["sensor.test_outside_sensor", WEATHER]}, {}, {})],
)


@pytest.fixture
async def room_states(hass):
    hass.states.async_set(ROOM, HVACMode.HEAT, {"temperature": 21.0, "current_temperature": 18.0})
    hass.states.async_set("sensor.test_inside_sensor", "19.0")
    hass.states.async_set("sensor.test_outside_sensor", "5.0")
    hass.states.async_set(WEATHER, "cloudy", {"temperature": 5.0})


async def _estimate(hass, climate, **data):
    response = await hass.services.async_call(
        DOMAIN, SERVICE_ESTIMATE_PREHEAT, {"entity_id": climate.entity_id, **data}, blocking=True, return_response=True
    )

    return response[climate.entity_id]


def _forecast_at(moment: datetime, temperature: float) -> dict:
    return {"datetime": moment.isoformat(), "temperature": temperature}


@SETUP
async def test_service_estimates_the_main_thermostat(room_states, hass, climate, demand_control, domains, data, options, config):
    demand_control.preheat._episodes = deque([_episode(1.0, room_id=MAIN_ROOM_ID)] * 3)

    result = await _estimate(hass, climate, target_temperature=21.0)

    assert result["rate_per_hour"] == 1.0
    assert result["episodes"] == 3
    assert result["lead_minutes"] == ceil(2 * 60 * 1.1)
    assert result["start_time"] is None
    assert result["forecast_used"] is False


@SETUP
async def test_service_estimates_a_room_with_a_start_time(room_states, hass, climate, demand_control, domains, data, options, config):
    demand_control.preheat._episodes = deque([_episode(2.0)] * 3)
    ready = dt_util.now().replace(microsecond=0) + timedelta(hours=8)

    result = await _estimate(hass, climate, target_temperature=21.0, room=ROOM, ready_time=ready.isoformat())

    assert result["lead_minutes"] == ceil(1.5 * 60 * 1.1)
    assert dt_util.parse_datetime(result["start_time"]) == ready - timedelta(minutes=result["lead_minutes"])


@SETUP
async def test_service_reads_a_ready_time_without_timezone_as_local(room_states, hass, climate, demand_control, domains, data, options, config):
    demand_control.preheat._episodes = deque([_episode(2.0)] * 3)
    ready = dt_util.now().replace(microsecond=0, tzinfo=None) + timedelta(hours=8)

    result = await _estimate(hass, climate, target_temperature=21.0, room=ROOM, ready_time=ready.isoformat())

    expected = ready.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE) - timedelta(minutes=result["lead_minutes"])
    assert dt_util.parse_datetime(result["start_time"]) == expected


@SETUP
async def test_service_treats_an_empty_room_as_the_main_thermostat(room_states, hass, climate, demand_control, domains, data, options, config):
    demand_control.preheat._episodes = deque([_episode(1.0, room_id=MAIN_ROOM_ID)] * 3)

    assert (await _estimate(hass, climate, target_temperature=21.0, room=""))["rate_per_hour"] == 1.0


def _blueprint() -> dict:
    return load_yaml_dict(str(Path(custom_components.sat.__file__).parents[2] / "blueprints/automation/sat/adaptive_preheat.yaml"))


def _render(hass, template: str, **variables):
    return Template(template, hass).async_render(variables)


def test_blueprint_keeps_existing_inputs_and_adds_the_new_ones():
    inputs = _blueprint()["blueprint"]["input"]

    assert {"climate_entity", "ready_time", "target_temperature", "fallback_rate", "calendar_entity", "room_entity", "preset", "weekdays"} == set(inputs)
    assert inputs["preset"]["default"] == ""
    assert inputs["room_entity"]["default"] == ""
    assert inputs["calendar_entity"]["default"] == ""
    assert inputs["weekdays"]["default"] == ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def test_blueprint_offers_every_preset_with_a_temperature():
    options = _blueprint()["blueprint"]["input"]["preset"]["selector"]["select"]["options"]

    assert {option["value"] for option in options} == set(PRESET_TEMPERATURE_KEYS)


@pytest.mark.parametrize("offset", [timedelta(hours=-1), timedelta(hours=1), timedelta(minutes=-1), timedelta(hours=23)])
async def test_blueprint_ready_time_is_its_next_occurrence(hass, offset):
    ready = _blueprint()["variables"]["ready"]
    wanted = (dt_util.now() + offset).replace(second=0, microsecond=0)

    result = dt_util.parse_datetime(str(_render(hass, ready, calendar_entity="", ready_time=wanted.strftime("%H:%M:%S"))))

    assert (result.hour, result.minute) == (wanted.hour, wanted.minute)
    assert timedelta(0) < result - dt_util.now() <= timedelta(days=1)


async def test_blueprint_ready_day_is_the_weekday_of_the_ready_time(hass):
    ready_day = _blueprint()["variables"]["ready_day"]

    assert _render(hass, ready_day, ready="2026-12-18T07:00:00+01:00") == "fri"
    assert _render(hass, ready_day, ready="2026-12-20T00:30:00+01:00") == "sun"


async def test_blueprint_only_runs_on_the_chosen_days(hass):
    condition = _blueprint()["conditions"][0]["value_template"]
    ready = (dt_util.now() + timedelta(hours=2)).isoformat()

    assert _render(hass, condition, ready=ready, ready_day="sat", weekdays=["sat", "sun"]) is True
    assert _render(hass, condition, ready=ready, ready_day="fri", weekdays=["sat", "sun"]) is False


async def test_blueprint_switches_the_thermostat_to_the_preset_and_sets_a_room_to_its_temperature(hass):
    choice = _blueprint()["actions"][3]
    condition = choice["choose"][0]["conditions"][0]["value_template"]

    assert _render(hass, condition, preset="comfort", room_entity="") is True
    assert _render(hass, condition, preset="comfort", room_entity=ROOM) is False
    assert _render(hass, condition, preset="", room_entity="") is False

    assert choice["choose"][0]["sequence"][0]["action"] == "climate.set_preset_mode"
    assert choice["default"][0]["action"] == "climate.set_temperature"
    assert choice["default"][0]["data"]["temperature"] == "{{ target }}"


async def test_blueprint_ready_time_comes_from_the_calendar_or_the_clock(hass):
    ready = _blueprint()["variables"]["ready"]

    assert dt_util.parse_datetime(str(_render(hass, ready, calendar_entity="", ready_time="07:00:00"))).hour == 7

    hass.states.async_set("calendar.home", "off", {"start_time": "2030-01-02 16:30:00"})
    result = dt_util.parse_datetime(str(_render(hass, ready, calendar_entity="calendar.home", ready_time="07:00:00")))

    assert (result.year, result.hour, result.minute) == (2030, 16, 30)


async def test_blueprint_falls_back_without_an_event(hass):
    ready = _blueprint()["variables"]["ready"]
    hass.states.async_set("calendar.home", "off", {})

    assert dt_util.parse_datetime(str(_render(hass, ready, calendar_entity="calendar.home", ready_time="07:00:00"))).hour == 7


async def test_blueprint_lead_uses_the_learned_estimate_or_the_fallback(hass):
    lead = _blueprint()["actions"][1]["variables"]["lead_minutes"]
    climate_entity = "climate.sat"

    learned = _render(hass, lead, climate_entity=climate_entity, response={climate_entity: {"lead_minutes": 45}}, deficit=2.0, fallback_rate=1.0)
    fallback = _render(hass, lead, climate_entity=climate_entity, response={climate_entity: {"lead_minutes": None}}, deficit=2.0, fallback_rate=1.0)

    assert learned == 45
    assert fallback == 120


async def test_blueprint_deficit_is_never_negative_and_handles_a_missing_reading(hass):
    deficit = _blueprint()["actions"][1]["variables"]["deficit"]

    hass.states.async_set("climate.room", "heat", {"current_temperature": 18.0})
    assert _render(hass, deficit, target_entity="climate.room", target=20.0) == 2.0
    assert _render(hass, deficit, target_entity="climate.room", target=15.0) == 0
    assert _render(hass, deficit, target_entity="climate.room", target=None) == 0

    hass.states.async_set("climate.room", "heat", {})
    assert _render(hass, deficit, target_entity="climate.room", target=20.0) == 0


async def test_blueprint_target_comes_from_the_estimate(hass):
    target = _blueprint()["actions"][1]["variables"]["target"]

    assert _render(hass, target, climate_entity="climate.sat", response={"climate.sat": {"target_temperature": 20.5}}) == 20.5
    assert _render(hass, target, climate_entity="climate.sat", response={"climate.sat": {"target_temperature": None}}) is None


async def _run_blueprint(hass, climate, ready: datetime, **inputs) -> None:
    blueprint = Blueprint(_blueprint(), path="adaptive_preheat.yaml", expected_domain="automation", schema=AUTOMATION_BLUEPRINT_SCHEMA)
    inputs = {"climate_entity": climate.entity_id, "ready_time": ready.strftime("%H:%M:%S"), **inputs}
    config = BlueprintInputs(blueprint, {"use_blueprint": {"path": "adaptive_preheat.yaml", "input": inputs}}).async_substitute()

    assert await async_setup_component(hass, "automation", {"automation": {**config, "triggers": [], "id": "preheat", "alias": "preheat"}})
    await hass.services.async_call("automation", "trigger", {"entity_id": "automation.preheat", "skip_condition": False}, blocking=True)
    await hass.async_block_till_done()


@SETUP
async def test_blueprint_switches_to_the_preset_once_the_lead_time_is_reached(room_states, hass, climate, demand_control, domains, data, options, config):
    demand_control.preheat._episodes = deque([_episode(1.0, room_id=MAIN_ROOM_ID)] * 3)

    await _run_blueprint(hass, climate, dt_util.now() + timedelta(minutes=30), preset=PRESET_COMFORT)

    assert climate.preset_mode == PRESET_COMFORT
    assert climate.target_temperature == 20.0


@SETUP
async def test_blueprint_waits_until_the_lead_time_is_reached(room_states, hass, climate, demand_control, domains, data, options, config):
    demand_control.preheat._episodes = deque([_episode(1.0, room_id=MAIN_ROOM_ID)] * 3)

    await _run_blueprint(hass, climate, dt_util.now() + timedelta(hours=8), preset=PRESET_COMFORT)

    assert climate.preset_mode != PRESET_COMFORT


@SETUP
async def test_blueprint_skips_a_day_that_is_not_chosen(room_states, hass, climate, demand_control, domains, data, options, config):
    demand_control.preheat._episodes = deque([_episode(1.0, room_id=MAIN_ROOM_ID)] * 3)
    ready = dt_util.now() + timedelta(minutes=30)
    other_days = [day for index, day in enumerate(["mon", "tue", "wed", "thu", "fri", "sat", "sun"]) if index != ready.weekday()]

    await _run_blueprint(hass, climate, ready, preset=PRESET_COMFORT, weekdays=other_days)

    assert climate.preset_mode != PRESET_COMFORT


@SETUP
async def test_blueprint_sets_a_room_to_its_target_temperature(room_states, hass, climate, demand_control, domains, data, options, config):
    demand_control.preheat._episodes = deque([_episode(1.0)] * 3)
    calls = async_mock_service(hass, "climate", "set_temperature")

    await _run_blueprint(hass, climate, dt_util.now() + timedelta(minutes=30), room_entity=ROOM, target_temperature=21.0)

    assert [(call.data["entity_id"], call.data["temperature"]) for call in calls] == [([ROOM], 21.0)]


@SETUP
async def test_blueprint_sets_a_room_to_what_the_preset_means_there(room_states, hass, climate, demand_control, domains, data, options, config):
    demand_control.preheat._episodes = deque([_episode(1.0)] * 3)
    hass.states.async_set(ROOM, HVACMode.HEAT, {"temperature": 12.0, "current_temperature": 12.0})
    calls = async_mock_service(hass, "climate", "set_temperature")

    await _run_blueprint(hass, climate, dt_util.now() + timedelta(minutes=30), room_entity=ROOM, preset=PRESET_SLEEP)

    assert [(call.data["entity_id"], call.data["temperature"]) for call in calls] == [([ROOM], 15.0)]
    assert climate.preset_mode != PRESET_SLEEP


@SETUP
async def test_service_rejects_an_unknown_room(room_states, hass, climate, domains, data, options, config):
    with pytest.raises(ServiceValidationError):
        await _estimate(hass, climate, target_temperature=21.0, room="climate.unknown")


@SETUP
async def test_service_without_an_estimate_returns_nulls(room_states, hass, climate, domains, data, options, config):
    result = await _estimate(hass, climate, target_temperature=21.0, ready_time=dt_util.now().isoformat())

    assert result["episodes"] == 0
    assert result["rate_per_hour"] is None
    assert result["lead_minutes"] is None
    assert result["start_time"] is None


@SETUP
async def test_service_with_no_deficit_gives_zero_lead(room_states, hass, climate, demand_control, domains, data, options, config):
    demand_control.preheat._episodes = deque([_episode(1.0, room_id=MAIN_ROOM_ID)] * 3)

    assert (await _estimate(hass, climate, target_temperature=15.0))["lead_minutes"] == 0


@SETUP
async def test_forecast_selects_the_band_for_the_ready_time(room_states, hass, climate, demand_control, domains, data, options, config):
    ready = dt_util.now().replace(microsecond=0) + timedelta(hours=8)
    forecast = [_forecast_at(ready - timedelta(hours=6), 20.0), _forecast_at(ready, -6.0), _forecast_at(ready + timedelta(hours=6), 20.0)]

    async_mock_service(hass, "weather", "get_forecasts", response={WEATHER: {"forecast": forecast}}, supports_response=SupportsResponse.ONLY)
    demand_control.preheat._episodes = deque([_episode(1.0, outside=5.0, room_id=MAIN_ROOM_ID)] * 3 + [_episode(0.5, outside=-7.0, room_id=MAIN_ROOM_ID)] * 3)

    result = await _estimate(hass, climate, target_temperature=21.0, ready_time=ready.isoformat())

    assert result["forecast_used"] is True
    assert result["outside_temperature"] == -6.0
    assert result["rate_per_hour"] == 0.5


@SETUP
async def test_forecast_too_far_from_the_ready_time_is_not_used(room_states, hass, climate, domains, data, options, config):
    ready = dt_util.now().replace(microsecond=0) + timedelta(hours=8)

    async_mock_service(hass, "weather", "get_forecasts", response={WEATHER: {"forecast": [_forecast_at(ready - timedelta(hours=6), -6.0)]}}, supports_response=SupportsResponse.ONLY)

    result = await _estimate(hass, climate, target_temperature=21.0, ready_time=ready.isoformat())

    assert result["forecast_used"] is False
    assert result["outside_temperature"] == 5.0


@SETUP
async def test_forecast_failure_falls_back_to_the_current_temperature(room_states, hass, climate, domains, data, options, config):
    result = await _estimate(hass, climate, target_temperature=21.0, ready_time=dt_util.now().isoformat())

    assert result["forecast_used"] is False
    assert result["outside_temperature"] == 5.0


@SETUP
async def test_diagnostics_include_the_learned_bands(room_states, hass, climate, demand_control, entry, domains, data, options, config):
    demand_control.preheat._episodes = deque([_episode(1.0, outside=6.0)] * 3)

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert diagnostics["climate"]["preheat"][ROOM]["episodes"] == 3
    assert diagnostics["climate"]["preheat"][ROOM]["bands"][5] == {"episodes": 3, "rate_per_hour": 1.0}
    assert diagnostics["climate"]["preheat"][MAIN_ROOM_ID]["episodes"] == 0


@SETUP
async def test_service_estimates_the_main_thermostat_for_a_preset(room_states, hass, climate, demand_control, domains, data, options, config):
    demand_control.preheat._episodes = deque([_episode(1.0, room_id=MAIN_ROOM_ID)] * 3)

    result = await _estimate(hass, climate, preset=PRESET_COMFORT, target_temperature=30.0)

    assert result["target_temperature"] == 20.0
    assert result["lead_minutes"] == ceil(1 * 60 * 1.1)


@SETUP
async def test_service_estimates_a_room_for_what_the_preset_means_there(room_states, hass, climate, demand_control, domains, data, options, config):
    demand_control.preheat._episodes = deque([_episode(1.0)] * 3)

    result = await _estimate(hass, climate, preset=PRESET_SLEEP, room=ROOM)

    assert result["target_temperature"] == climate._room_presets.target(ROOM, PRESET_SLEEP) == 15.0
    assert result["lead_minutes"] == 0


@SETUP
async def test_service_ignores_an_empty_preset(room_states, hass, climate, domains, data, options, config):
    assert (await _estimate(hass, climate, preset="", target_temperature=21.0))["target_temperature"] == 21.0


@SETUP
async def test_service_needs_a_target_temperature_or_a_preset(room_states, hass, climate, domains, data, options, config):
    with pytest.raises(ServiceValidationError):
        await _estimate(hass, climate)


@SETUP
async def test_service_rejects_an_unknown_preset(room_states, hass, climate, domains, data, options, config):
    with pytest.raises(vol.Invalid):
        await _estimate(hass, climate, preset="boost")


def _estimate_for(ready: datetime, lead_minutes: Optional[int]) -> PreheatEstimate:
    return PreheatEstimate(episodes=3, forecast_used=False, ready_time=ready, lead_minutes=lead_minutes, rate_per_hour=1.0, target_temperature=21.0)


def test_estimate_starts_the_lead_time_before_the_ready_time():
    estimate = _estimate_for(READY, 90)

    assert estimate.start_time == READY - timedelta(minutes=90)
    assert estimate.due(READY - timedelta(minutes=91)) is False
    assert estimate.due(READY - timedelta(minutes=90)) is True
    assert estimate.due(READY) is False


def test_estimate_without_a_lead_time_has_no_start_time():
    estimate = _estimate_for(READY, None)

    assert estimate.start_time is None
    assert estimate.due(READY - timedelta(minutes=1)) is False


def test_estimate_of_a_warm_room_is_never_due():
    assert _estimate_for(READY, 0).due(READY - timedelta(minutes=1)) is False


def test_monitor_forgets_an_estimate_without_a_ready_time():
    monitor = PreheatMonitor("entry")
    monitor.remember(ROOM, PreheatEstimate(episodes=3, forecast_used=False, lead_minutes=90), READY)

    assert monitor.estimate(ROOM, READY) is None


def test_monitor_keeps_an_estimate_until_its_ready_time():
    monitor = PreheatMonitor("entry")
    monitor.remember(ROOM, _estimate_for(READY, 90), READY - timedelta(hours=4))

    assert monitor.estimate(ROOM, READY - timedelta(minutes=1)).started_at is None
    assert monitor.estimate(MAIN_ROOM_ID, READY - timedelta(minutes=1)) is None
    assert monitor.estimate(ROOM, READY) is None


def test_monitor_remembers_when_the_heating_became_due():
    monitor = PreheatMonitor("entry")
    started = READY - timedelta(minutes=90)

    monitor.remember(ROOM, _estimate_for(READY, 90), started)
    monitor.remember(ROOM, _estimate_for(READY, 60), started + timedelta(minutes=5))

    assert monitor.estimate(ROOM, started + timedelta(minutes=5)).started_at == started


def test_monitor_starts_over_for_another_ready_time():
    monitor = PreheatMonitor("entry")
    later = READY + timedelta(days=1)

    monitor.remember(ROOM, _estimate_for(READY, 90), READY - timedelta(minutes=90))
    monitor.remember(ROOM, _estimate_for(later, 90), READY - timedelta(minutes=30))

    assert monitor.estimate(ROOM, READY - timedelta(minutes=30)).started_at is None


def _preheat_sensor(hass, entry, room_id: str):
    return hass.states.get(er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}-{room_id}-preheat-rate"))


@SETUP
async def test_sensor_is_unknown_until_a_rate_is_learned(room_states, hass, entry, demand_control, domains, data, options, config):
    async_dispatcher_send(hass, SIGNAL_DEMAND_CONTROL_UPDATED, demand_control._coordinator.id)
    await hass.async_block_till_done()

    state = _preheat_sensor(hass, entry, ROOM)

    assert state.state == "unknown"
    assert state.attributes["episodes"] == 0
    assert state.attributes["bands"] == []
    assert state.attributes["preheating"] is False
    assert state.attributes["start_time"] is None
    assert state.attributes["ready_time"] is None


@SETUP
async def test_sensor_shows_the_learned_rate_of_each_room(room_states, hass, entry, demand_control, domains, data, options, config):
    demand_control.preheat._episodes = deque([_episode(1.5, outside=6.0)] * 3 + [_episode(0.8, outside=6.0, room_id=MAIN_ROOM_ID)] * 3)

    async_dispatcher_send(hass, SIGNAL_DEMAND_CONTROL_UPDATED, demand_control._coordinator.id)
    await hass.async_block_till_done()

    room, main = _preheat_sensor(hass, entry, ROOM), _preheat_sensor(hass, entry, MAIN_ROOM_ID)

    assert float(room.state) == 1.5
    assert float(main.state) == 0.8
    assert room.attributes["unit_of_measurement"] == "°C/h"
    assert room.attributes["bands"] == [{"from": 5, "to": 10, "episodes": 3, "rate_per_hour": 1.5}]


@SETUP
async def test_sensor_shows_the_latest_estimate(room_states, hass, entry, climate, demand_control, domains, data, options, config):
    demand_control.preheat._episodes = deque([_episode(2.0)] * 3)
    ready = dt_util.now().replace(microsecond=0) + timedelta(hours=8)

    result = await _estimate(hass, climate, target_temperature=21.0, room=ROOM, ready_time=ready.isoformat())
    async_dispatcher_send(hass, SIGNAL_DEMAND_CONTROL_UPDATED, demand_control._coordinator.id)
    await hass.async_block_till_done()

    state = _preheat_sensor(hass, entry, ROOM)

    assert state.attributes["preheating"] is False
    assert state.attributes["target_temperature"] == 21.0
    assert state.attributes["ready_time"] == ready.isoformat()
    assert state.attributes["start_time"] == result["start_time"]
    assert state.attributes["lead_minutes"] == result["lead_minutes"]


@SETUP
async def test_sensor_reports_preheating_once_the_start_time_has_come(room_states, hass, entry, climate, demand_control, domains, data, options, config):
    demand_control.preheat._episodes = deque([_episode(2.0)] * 3)
    ready = dt_util.now().replace(microsecond=0) + timedelta(minutes=30)

    await _estimate(hass, climate, target_temperature=21.0, room=ROOM, ready_time=ready.isoformat())
    async_dispatcher_send(hass, SIGNAL_DEMAND_CONTROL_UPDATED, demand_control._coordinator.id)
    await hass.async_block_till_done()

    state = _preheat_sensor(hass, entry, ROOM)

    assert state.attributes["preheating"] is True
    assert dt_util.parse_datetime(state.attributes["start_time"]) <= dt_util.now()


async def test_episodes_survive_a_reload(hass):
    monitor = PreheatMonitor("entry")
    await monitor.async_added_to_hass(hass)

    monitor.observe(_boiler(), [_room(2.0)], 0.0)
    monitor.observe(_boiler(), [_room(0.0)], HOUR)
    await monitor.async_save_data()

    restored = PreheatMonitor("entry")
    await restored.async_added_to_hass(hass)

    assert restored.episodes(ROOM)[0].rate_per_hour == 2.0
