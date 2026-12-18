"""Tests for recognised radiator valves and what they are sent."""

import json
from collections import deque
from datetime import datetime
from pathlib import Path

import pytest
from homeassistant.components.climate import HVACMode
from homeassistant.core import CoreState
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.sat
from custom_components.sat.const import (
    CONF_HEATING_SYSTEM,
    CONF_RADIATORS,
    CONF_RESIDUAL_HEAT_COMPENSATION,
    CONF_ROOMS,
    CONF_VALVE_CONTROL,
    CONF_WINDOW_DROP_DETECTION,
    DOMAIN,
)
from custom_components.sat.diagnostics import async_get_config_entry_diagnostics
from custom_components.sat.residual_heat import MINIMUM_EPISODES, ResidualHeatEpisode
from custom_components.sat.room_balance import MAIN_ROOM_ID
from custom_components.sat.temperature.state import TemperatureState
from custom_components.sat.types import HeatingSystem, ValveControlMode
from custom_components.sat.valves import (
    MAXIMUM_CLOSED_SECONDS,
    MINIMUM_OPENING_PERCENT,
    NUMBER_MINIMUM_INTERVAL_SECONDS,
    NUMBER_REFRESH_SECONDS,
    RoomValveRequest,
    ValveControl,
    ValveFinder,
    ValveOpeningShare,
)
from tests.const import DEFAULT_USER_DATA, make_config

ROOM = "climate.bedroom"
RADIATOR = "climate.kitchen"
ROOM_SENSOR = "sensor.bedroom_temperature"
MINUTE = 60.0
TARGET = 21.0
START = dt_util.as_utc(datetime(2026, 12, 1, 12, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE)).timestamp()
TRANSLATIONS = Path(custom_components.sat.__file__).parent / "translations"

AQARA = {"model_id": "SRTS-A01", "numbers": ["external_temperature_input"], "selects": {"sensor": ["internal", "external"]}}
BOSCH = {"model_id": "BTH-RA", "numbers": ["remote_temperature", "pi_heating_demand"], "selects": {}}
EUROTRONIC = {"model_id": "SPZB0001", "numbers": ["valve_position"], "selects": {"trv_mode": ["2", "1"]}}
SONOFF = {
    "model_id": "TRVZB",
    "selects": {"temperature_sensor_select": ["internal", "external"]},
    "numbers": ["external_temperature_input", "valve_opening_degree", "valve_closing_degree"],
}


def _add_valve(hass, climate_id: str, kit: dict, platform: str = "mqtt") -> None:
    object_id = climate_id.partition(".")[2]
    address = f"0x00{object_id}"

    broker = MockConfigEntry(domain="mqtt")
    broker.add_to_hass(hass)

    entities = er.async_get(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=broker.entry_id,
        identifiers={("mqtt", f"zigbee2mqtt_{address}")},
        model_id=kit.get("model_id"),
        model=kit.get("model", "Radiator thermostat"),
    )

    entities.async_get_or_create("climate", platform, f"{address}_climate_zigbee2mqtt", suggested_object_id=object_id, device_id=device.id)

    for name in kit["numbers"]:
        entities.async_get_or_create("number", platform, f"{address}_{name}_zigbee2mqtt", suggested_object_id=f"{object_id}_{name}", device_id=device.id)
        hass.states.async_set(f"number.{object_id}_{name}", "unknown")

    for name, options in kit["selects"].items():
        entities.async_get_or_create("select", platform, f"{address}_{name}_zigbee2mqtt", suggested_object_id=f"{object_id}_{name}", device_id=device.id)
        hass.states.async_set(f"select.{object_id}_{name}", options[0], {"options": options})


def _set_room(hass, temperature, climate_id: str = ROOM, sensor_id: str | None = ROOM_SENSOR, target: float = TARGET) -> None:
    attributes = {"temperature": target, "current_temperature": 19.0}

    if sensor_id is not None:
        attributes["sensor_temperature_id"] = sensor_id
        hass.states.async_set(sensor_id, str(temperature))

    hass.states.async_set(climate_id, HVACMode.HEAT, attributes)


def _control(hass, mode: ValveControlMode, data: dict | None = None) -> ValveControl:
    return ValveControl(hass, make_config(data=data or {CONF_ROOMS: [ROOM]}, options={CONF_VALVE_CONTROL: mode}))


async def _update(hass, control: ValveControl, now: float, request: RoomValveRequest | None = None, room_id: str = ROOM) -> None:
    control.update({room_id: request} if request is not None else {}, now)
    await hass.async_block_till_done()


@pytest.fixture
def sent(hass) -> list[dict]:
    """Record every value set on a valve, and let a select take the option it is given."""
    writes: list[dict] = []

    async def handle(call) -> None:
        entity_id = call.data["entity_id"]
        writes.append({entity_id: call.data["option" if call.domain == "select" else "value"]})

        if call.domain == "select":
            hass.states.async_set(entity_id, call.data["option"], hass.states.get(entity_id).attributes)

    hass.services.async_register("number", "set_value", handle)
    hass.services.async_register("select", "select_option", handle)

    return writes


@pytest.mark.parametrize(("kit", "model_id"), [
    (AQARA, "SRTS-A01"),
    (SONOFF, "TRVZB"),
    (BOSCH, "BTH-RA"),
    (EUROTRONIC, "SPZB0001"),
    ({**AQARA, "model_id": None, "model": "Smart radiator thermostat E1 (SRTS-A01)"}, "SRTS-A01"),
])
async def test_known_models_are_recognised(hass, kit, model_id):
    _add_valve(hass, ROOM, kit)

    valve = ValveFinder.find(hass, ROOM)

    assert valve.model.model_id == model_id
    assert valve.entity_id(hass, "number", kit["numbers"][0]) == f"number.bedroom_{kit['numbers'][0]}"


async def test_other_devices_are_left_alone(hass):
    _add_valve(hass, ROOM, {**AQARA, "model_id": "TS0601"})
    _add_valve(hass, RADIATOR, AQARA, platform="zha")

    assert ValveFinder.find(hass, ROOM) is None
    assert ValveFinder.find(hass, RADIATOR) is None
    assert ValveFinder.find(hass, "climate.unknown") is None


async def test_valve_is_sent_the_room_temperature_and_told_to_use_it(hass, sent):
    _add_valve(hass, ROOM, AQARA)
    _set_room(hass, 19.3)
    control = _control(hass, ValveControlMode.TEMPERATURE)

    await _update(hass, control, START)

    assert sent == [{"select.bedroom_sensor": "external"}, {"number.bedroom_external_temperature_input": 19.3}]
    assert [(status.model, status.temperature, status.closed) for status in control.statuses] == [("SRTS-A01", 19.3, False)]


async def test_temperature_is_sent_again_once_the_valve_uses_the_room_sensor(hass, sent):
    _add_valve(hass, ROOM, AQARA)
    _set_room(hass, 19.3)
    control = _control(hass, ValveControlMode.TEMPERATURE)
    await _update(hass, control, START)
    sent.clear()

    await _update(hass, control, START + 5)
    await _update(hass, control, START + 10)

    assert sent == [{"number.bedroom_external_temperature_input": 19.3}]


async def test_valve_that_fell_back_to_its_own_sensor_is_sent_the_temperature_again(hass, sent):
    _add_valve(hass, ROOM, AQARA)
    _set_room(hass, 19.3)
    hass.states.async_set("select.bedroom_sensor", "external", {"options": ["internal", "external"]})
    control = _control(hass, ValveControlMode.TEMPERATURE)
    await _update(hass, control, START)

    hass.states.async_set("select.bedroom_sensor", "internal", {"options": ["internal", "external"]})
    await _update(hass, control, START + 5)
    await _update(hass, control, START + 10)
    await _update(hass, control, START + 15)

    assert sent == [
        {"number.bedroom_external_temperature_input": 19.3},
        {"select.bedroom_sensor": "external"},
        {"number.bedroom_external_temperature_input": 19.3},
    ]


async def test_temperature_is_only_sent_again_when_it_is_worth_it(hass, sent):
    _add_valve(hass, ROOM, AQARA)
    _set_room(hass, 19.3)
    hass.states.async_set("select.bedroom_sensor", "external", {"options": ["internal", "external"]})
    control = _control(hass, ValveControlMode.TEMPERATURE)
    await _update(hass, control, START)
    sent.clear()

    await _update(hass, control, START + MINUTE)
    assert sent == []

    _set_room(hass, 19.4)
    await _update(hass, control, START + MINUTE)
    assert sent == []

    await _update(hass, control, START + NUMBER_MINIMUM_INTERVAL_SECONDS)
    assert sent == [{"number.bedroom_external_temperature_input": 19.4}]

    _set_room(hass, 20.0)
    await _update(hass, control, START + NUMBER_MINIMUM_INTERVAL_SECONDS + 1)
    assert sent[-1] == {"number.bedroom_external_temperature_input": 20.0}

    await _update(hass, control, START + NUMBER_MINIMUM_INTERVAL_SECONDS + NUMBER_REFRESH_SECONDS)
    assert len(sent) == 2

    await _update(hass, control, START + NUMBER_MINIMUM_INTERVAL_SECONDS + NUMBER_REFRESH_SECONDS + 1)
    assert sent[2:] == [{"number.bedroom_external_temperature_input": 20.0}]


async def test_valve_without_a_named_sensor_is_left_alone(hass, sent):
    _add_valve(hass, ROOM, AQARA)
    _set_room(hass, 19.3, sensor_id=None)
    hass.states.async_set("select.bedroom_sensor", "external", {"options": ["internal", "external"]})
    control = _control(hass, ValveControlMode.STEERING)

    await _update(hass, control, START, RoomValveRequest(closed=True))

    assert sent == []
    assert control.is_closed(ROOM) is False
    assert len(control.statuses) == 1


async def test_valve_goes_back_to_its_own_sensor_when_the_room_sensor_is_lost(hass, sent):
    _add_valve(hass, ROOM, AQARA)
    _set_room(hass, 19.3)
    control = _control(hass, ValveControlMode.TEMPERATURE)
    await _update(hass, control, START)
    sent.clear()

    hass.states.async_set(ROOM_SENSOR, "unavailable")
    await _update(hass, control, START + MINUTE)
    await _update(hass, control, START + 2 * MINUTE)

    assert sent == [{"select.bedroom_sensor": "internal"}]

    hass.states.async_set(ROOM_SENSOR, "19.5")
    await _update(hass, control, START + 3 * MINUTE)

    assert sent[1:] == [{"select.bedroom_sensor": "external"}, {"number.bedroom_external_temperature_input": 19.5}]


async def test_radiator_of_the_main_room_is_sent_the_main_sensor(hass, sent):
    _add_valve(hass, RADIATOR, BOSCH)
    _set_room(hass, None, climate_id=RADIATOR, sensor_id=None)
    hass.states.async_set("sensor.test_inside_sensor", "20.4")
    control = _control(hass, ValveControlMode.TEMPERATURE, {CONF_RADIATORS: [RADIATOR]})

    await _update(hass, control, START)

    assert sent == [{"number.kitchen_remote_temperature": 20.4}]
    assert control.statuses[0].room_id == MAIN_ROOM_ID


async def test_nothing_is_sent_while_valve_control_is_off(hass, sent):
    _add_valve(hass, ROOM, AQARA)
    _set_room(hass, 19.3)
    control = _control(hass, ValveControlMode.OFF)

    await _update(hass, control, START, RoomValveRequest(closed=True))

    assert sent == []
    assert control.statuses == []


@pytest.mark.parametrize(("mode", "reported", "closed"), [
    (ValveControlMode.OPENING, TARGET + 2.0, True),
    (ValveControlMode.STEERING, TARGET + 2.0, True),
    (ValveControlMode.TEMPERATURE, 20.6, False),
])
async def test_room_is_closed_by_reporting_a_temperature_above_its_setpoint(hass, sent, mode, reported, closed):
    _add_valve(hass, ROOM, AQARA)
    _set_room(hass, 20.6)
    control = _control(hass, mode)

    await _update(hass, control, START, RoomValveRequest(closed=True))

    assert sent[-1] == {"number.bedroom_external_temperature_input": reported}
    assert control.is_closed(ROOM) is closed
    assert control.closes(ROOM) is closed

    await _update(hass, control, START + MINUTE, RoomValveRequest())

    assert sent[-1] == {"number.bedroom_external_temperature_input": 20.6}
    assert control.is_closed(ROOM) is False


async def test_room_is_not_held_closed_for_longer_than_an_hour(hass, sent):
    _add_valve(hass, ROOM, AQARA)
    _set_room(hass, 20.6)
    control = _control(hass, ValveControlMode.STEERING)

    await _update(hass, control, START, RoomValveRequest(closed=True))
    await _update(hass, control, START + MAXIMUM_CLOSED_SECONDS - MINUTE, RoomValveRequest(closed=True))
    assert control.is_closed(ROOM) is True

    await _update(hass, control, START + MAXIMUM_CLOSED_SECONDS, RoomValveRequest(closed=True))
    assert control.is_closed(ROOM) is False
    assert sent[-1] == {"number.bedroom_external_temperature_input": 20.6}

    await _update(hass, control, START + MAXIMUM_CLOSED_SECONDS + MINUTE, RoomValveRequest(closed=True))
    assert control.is_closed(ROOM) is False

    await _update(hass, control, START + MAXIMUM_CLOSED_SECONDS + 2 * MINUTE, RoomValveRequest())
    await _update(hass, control, START + MAXIMUM_CLOSED_SECONDS + 3 * MINUTE, RoomValveRequest(closed=True))
    assert control.is_closed(ROOM) is True


async def test_opening_is_set_through_both_degrees_of_a_valve_that_has_them(hass, sent):
    _add_valve(hass, ROOM, SONOFF)
    _set_room(hass, 20.0)
    control = _control(hass, ValveControlMode.OPENING)

    await _update(hass, control, START, RoomValveRequest(opening=42.0))

    assert sent == [
        {"select.bedroom_temperature_sensor_select": "external"},
        {"number.bedroom_external_temperature_input": 20.0},
        {"number.bedroom_valve_opening_degree": 40},
        {"number.bedroom_valve_closing_degree": 60},
    ]
    assert control.statuses[0].opening == 40.0

    sent.clear()
    await _update(hass, control, START + MINUTE, RoomValveRequest(opening=48.0))
    assert sent == [{"number.bedroom_external_temperature_input": 20.0}]

    sent.clear()

    await _update(hass, control, START + 2 * MINUTE, RoomValveRequest(opening=61.0))
    assert sent == [{"number.bedroom_valve_opening_degree": 60}, {"number.bedroom_valve_closing_degree": 40}]

    await _update(hass, control, START + 3 * MINUTE, RoomValveRequest(closed=True, opening=61.0))
    assert sent[2:] == [{"number.bedroom_valve_opening_degree": 0}, {"number.bedroom_valve_closing_degree": 100}]
    assert control.is_closed(ROOM) is True
    assert sent.count({"number.bedroom_external_temperature_input": 20.0}) == 0


async def test_opening_is_handed_back_once_when_there_is_none_to_ask(hass, sent):
    _add_valve(hass, ROOM, SONOFF)
    _set_room(hass, 20.0, sensor_id=None)
    control = _control(hass, ValveControlMode.OPENING)

    await _update(hass, control, START)
    await _update(hass, control, START + MINUTE)

    assert sent == [{"number.bedroom_valve_opening_degree": 100.0}, {"number.bedroom_valve_closing_degree": 100.0}]

    await _update(hass, control, START + 2 * MINUTE, RoomValveRequest(opening=30.0))
    await _update(hass, control, START + 3 * MINUTE)

    assert sent[2:] == [
        {"number.bedroom_valve_opening_degree": 30},
        {"number.bedroom_valve_closing_degree": 70},
        {"number.bedroom_valve_opening_degree": 100.0},
        {"number.bedroom_valve_closing_degree": 100.0},
    ]


@pytest.mark.parametrize("mode", [ValveControlMode.TEMPERATURE, ValveControlMode.STEERING])
async def test_opening_is_never_touched_in_the_other_modes(hass, sent, mode):
    _add_valve(hass, ROOM, SONOFF)
    _set_room(hass, 20.0, sensor_id=None)
    control = _control(hass, mode)

    await _update(hass, control, START, RoomValveRequest(opening=30.0))
    await control.async_release()

    assert sent == []


async def test_valve_with_a_mode_for_it_is_switched_before_it_is_positioned(hass, sent):
    _add_valve(hass, ROOM, EUROTRONIC)
    _set_room(hass, 20.0, sensor_id=None)
    control = _control(hass, ValveControlMode.OPENING)

    await _update(hass, control, START, RoomValveRequest(opening=50.0))
    assert sent == [{"select.bedroom_trv_mode": "1"}, {"number.bedroom_valve_position": 128}]

    await control.async_release()
    assert sent[2:] == [{"select.bedroom_trv_mode": "2"}]
    assert control.statuses == []


async def test_valve_that_cannot_be_positioned_right_now_is_closed_through_its_temperature(hass, sent):
    _add_valve(hass, ROOM, SONOFF)
    _set_room(hass, 20.6)
    hass.states.async_set("number.bedroom_valve_opening_degree", "unavailable")
    control = _control(hass, ValveControlMode.OPENING)

    await _update(hass, control, START, RoomValveRequest(closed=True, opening=50.0))

    assert sent == [{"select.bedroom_temperature_sensor_select": "external"}, {"number.bedroom_external_temperature_input": TARGET + 2.0}]
    assert control.is_closed(ROOM) is True


async def test_release_hands_a_fed_valve_back_to_its_own_sensor(hass, sent):
    _add_valve(hass, ROOM, AQARA)
    _set_room(hass, 19.3)
    control = _control(hass, ValveControlMode.STEERING)
    await _update(hass, control, START, RoomValveRequest(closed=True))
    sent.clear()

    await control.async_release()

    assert sent == [{"select.bedroom_sensor": "internal"}]
    assert control.is_closed(ROOM) is False


async def test_valves_are_left_as_they_are_when_home_assistant_stops(hass, sent):
    _add_valve(hass, ROOM, AQARA)
    _set_room(hass, 19.3)
    control = _control(hass, ValveControlMode.TEMPERATURE)
    await _update(hass, control, START)
    sent.clear()

    hass.set_state(CoreState.stopping)
    await control.async_release()

    assert sent == []


async def test_valve_that_is_offline_is_sent_nothing(hass, sent):
    _add_valve(hass, ROOM, AQARA)
    _set_room(hass, 19.3)
    hass.states.async_set("number.bedroom_external_temperature_input", "unavailable")
    control = _control(hass, ValveControlMode.STEERING)

    await _update(hass, control, START, RoomValveRequest(closed=True))

    assert sent == []
    assert control.is_closed(ROOM) is False


@pytest.mark.parametrize(("request_", "temperature", "highest", "opening"), [
    (50.0, 20.0, 50.0, 100.0),
    (60.0, 20.0, 50.0, 100.0),
    (35.0, 20.0, 50.0, 25.0),
    (41.2, 20.0, 50.0, 49.9),
    (21.0, 20.0, 50.0, MINIMUM_OPENING_PERCENT),
    (20.0, 20.0, 50.0, 0.0),
    (10.0, 20.0, 50.0, 0.0),
    (30.0, 20.0, 18.0, 0.0),
])
def test_opening_follows_the_share_of_the_highest_request(request_, temperature, highest, opening):
    assert ValveOpeningShare.of(request_, temperature, highest) == opening


def test_valve_control_is_off_unless_chosen():
    assert make_config().valve_control is ValveControlMode.OFF
    assert make_config(options={CONF_VALVE_CONTROL: "steering"}).valve_control is ValveControlMode.STEERING


@pytest.mark.parametrize(("data", "offered"), [
    ({CONF_ROOMS: [ROOM], CONF_RADIATORS: []}, True),
    ({CONF_ROOMS: [], CONF_RADIATORS: [RADIATOR]}, True),
    ({CONF_ROOMS: [], CONF_RADIATORS: []}, False),
])
async def test_advanced_options_offer_valve_control_when_there_are_valves(hass, data, offered):
    entry = MockConfigEntry(domain=DOMAIN, data={**DEFAULT_USER_DATA, **data}, options={})
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "advanced"})

    assert (CONF_VALVE_CONTROL in {str(key) for key in result["data_schema"].schema}) is offered


def test_every_language_names_the_option_and_its_choices():
    for file in sorted(TRANSLATIONS.glob("*.json")):
        translations = json.loads(file.read_text(encoding="utf-8"))
        step = translations["options"]["step"]["advanced"]

        assert step["data"][CONF_VALVE_CONTROL], file.stem
        assert set(translations["selector"][CONF_VALVE_CONTROL]["options"]) == {mode.value for mode in ValveControlMode}, file.stem


def _setup(mode: ValveControlMode):
    options = {CONF_VALVE_CONTROL: mode, CONF_RESIDUAL_HEAT_COMPENSATION: True, CONF_WINDOW_DROP_DETECTION: True}

    return pytest.mark.parametrize(
        ("domains", "data", "options", "config"),
        [([], {CONF_HEATING_SYSTEM: HeatingSystem.RADIATORS, CONF_ROOMS: [ROOM]}, options, {})],
    )


@pytest.fixture
async def aqara_valve(hass):
    _add_valve(hass, ROOM, AQARA)


@pytest.fixture
async def room_states(hass):
    _set_room(hass, 19.0)
    hass.states.async_set("sensor.test_inside_sensor", "20.0")
    hass.states.async_set("sensor.test_outside_sensor", "5.0")


def _learn(demand_control, rise: float = 0.6) -> None:
    demand_control.residual_heat._episodes = deque([ResidualHeatEpisode(date="2026-11-30", room_id=ROOM, rise=rise, minutes=20.0)] * MINIMUM_EPISODES)


async def _observe(hass, demand_control, now: float) -> None:
    changed = dt_util.utc_from_timestamp(now)
    main = TemperatureState(entity_id="climate.test", current=20.0, setpoint=TARGET, last_reported=changed, last_updated=changed, last_changed=changed)

    demand_control._record_room_observations(now, main)
    await hass.async_block_till_done()


@_setup(ValveControlMode.STEERING)
async def test_room_that_residual_heat_will_carry_is_closed_and_stops_asking(aqara_valve, room_states, hass, climate, demand_control, sent, domains, data, options, config):
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    _learn(demand_control)
    area = demand_control.areas.get(ROOM)

    demand_control.heating_curve.update(TARGET, 5.0)
    area.heating_curve.update(TARGET, 5.0)
    area.control_pid()

    await _observe(hass, demand_control, START)
    assert area.requires_heat is True

    _set_room(hass, 20.6)
    await _observe(hass, demand_control, START + 30 * MINUTE)

    assert sent[-1] == {"number.bedroom_external_temperature_input": TARGET + 2.0}
    assert area.valve_closed is True
    assert area.requires_heat is False

    _set_room(hass, 21.0)
    await _observe(hass, demand_control, START + 40 * MINUTE)

    assert sent[-1] == {"number.bedroom_external_temperature_input": 21.0}
    assert area.valve_closed is False


@_setup(ValveControlMode.STEERING)
async def test_room_with_a_recognised_open_window_is_closed(aqara_valve, room_states, hass, climate, demand_control, sent, domains, data, options, config):
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    _set_room(hass, 20.0)
    demand_control.control_pid()

    _set_room(hass, 19.4)
    demand_control.control_pid()
    await hass.async_block_till_done()

    assert demand_control.areas.get(ROOM).window_open is True
    assert sent[-1] == {"number.bedroom_external_temperature_input": TARGET + 2.0}
    assert demand_control.valves.is_closed(ROOM) is True


@_setup(ValveControlMode.STEERING)
async def test_valves_keep_their_real_temperature_when_the_control_loop_cannot_run(aqara_valve, room_states, hass, climate, demand_control, sent, domains, data, options, config):
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    _set_room(hass, 20.0)
    demand_control.control_pid()

    _set_room(hass, 19.4)
    demand_control.control_pid()
    await hass.async_block_till_done()
    assert demand_control.valves.is_closed(ROOM) is True

    hass.states.async_set("sensor.test_inside_sensor", "unavailable")
    demand_control.control_pid()
    await hass.async_block_till_done()

    assert sent[-1] == {"number.bedroom_external_temperature_input": 19.4}
    assert demand_control.valves.is_closed(ROOM) is False
    assert demand_control.areas.get(ROOM).valve_closed is False


@_setup(ValveControlMode.OPENING)
async def test_rooms_are_opened_by_their_share_of_the_highest_request(room_states, hass, climate, demand_control, domains, data, options, config):
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    area = demand_control.areas.get(ROOM)

    demand_control.heating_curve.update(TARGET, 5.0)
    area.heating_curve.update(TARGET, 5.0)
    area.control_pid()

    requests = demand_control._valve_requests(None)
    assert requests == {ROOM: RoomValveRequest(closed=False, opening=100.0)}

    await climate.async_set_hvac_mode(HVACMode.OFF)
    assert demand_control._valve_requests(None) == {}


@_setup(ValveControlMode.TEMPERATURE)
async def test_sensor_and_diagnostics_show_the_recognised_valves(aqara_valve, room_states, hass, climate, demand_control, coordinator, entry, sent, domains, data, options, config):
    sensor_id = er.async_get(hass).async_get_entity_id("sensor", "sat", f"{entry.entry_id}-valve-control")

    await _observe(hass, demand_control, START)
    coordinator.async_update_listeners()
    await hass.async_block_till_done()

    state = hass.states.get(sensor_id)
    assert state.state == "1"
    assert state.attributes["mode"] == "temperature"
    assert state.attributes["valves"] == [{"room_id": ROOM, "climate_id": ROOM, "model": "SRTS-A01", "closed": False, "opening": None, "temperature": 19.0}]

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["climate"]["valves"]["mode"] == "temperature"
    assert diagnostics["climate"]["valves"]["recognised"][0]["model"] == "SRTS-A01"


@_setup(ValveControlMode.TEMPERATURE)
async def test_unloading_hands_the_valves_back(aqara_valve, room_states, hass, climate, demand_control, entry, sent, domains, data, options, config):
    await _observe(hass, demand_control, START)
    sent.clear()

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert sent == [{"select.bedroom_sensor": "internal"}]


@pytest.mark.parametrize(("domains", "data", "options", "config"), [([], {CONF_ROOMS: [ROOM]}, {}, {})])
async def test_no_valve_sensor_exists_while_valve_control_is_off(room_states, hass, climate, entry, domains, data, options, config):
    assert er.async_get(hass).async_get_entity_id("sensor", "sat", f"{entry.entry_id}-valve-control") is None
