"""Radiator valves of known models and what they are sent."""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import Optional, Union

from homeassistant.components.number import ATTR_VALUE, DOMAIN as NUMBER_DOMAIN, SERVICE_SET_VALUE
from homeassistant.const import ATTR_ENTITY_ID, ATTR_TEMPERATURE, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er

from .area import ATTR_SENSOR_TEMPERATURE_ID
from .entry_data import SatConfig
from .helpers import clamp, float_value, is_state_stale, timestamp
from .room_balance import MAIN_ROOM_ID
from .types import ValveControlMode

_LOGGER = logging.getLogger(__name__)

ATTR_OPTION = "option"
ATTR_OPTIONS = "options"
SELECT_DOMAIN = "select"
SERVICE_SELECT_OPTION = "select_option"

MQTT_PLATFORM = "mqtt"
CLIMATE_PROPERTY = "climate"

STEERING_EXCESS_CELSIUS = 2.0
MAXIMUM_CLOSED_SECONDS = 60 * 60

NUMBER_REFRESH_SECONDS = 15 * 60
NUMBER_MINIMUM_INTERVAL_SECONDS = 2 * 60
TEMPERATURE_URGENT_CHANGE_CELSIUS = 0.5

OPENING_SHARE_EXPONENT = 2.0
OPENING_STEP_PERCENT = 5.0
OPENING_CHANGE_PERCENT = 10.0
MINIMUM_OPENING_PERCENT = 10.0


@dataclass(frozen=True, slots=True)
class ValveSwitch:
    """Select of a valve, with the options that take a function over from the valve and the ones that give it back."""

    property: str
    engaged: tuple[str, ...]
    released: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ValveOpening:
    """Number that sets how far a valve opens, with what else has to be set for the valve to obey it."""

    property: str
    maximum: float = 100.0
    closing_property: Optional[str] = None
    switch: Optional[ValveSwitch] = None


@dataclass(frozen=True, slots=True)
class ValveModel:
    """What can be set on a radiator valve model, under the names Zigbee2MQTT gives it."""

    model_id: str
    temperature_property: Optional[str] = None
    temperature_maximum: float = 35.0
    sensor_switch: Optional[ValveSwitch] = None
    opening: Optional[ValveOpening] = None

    def matches(self, device: dr.DeviceEntry) -> bool:
        """Return whether a device is of this model."""
        return device.model_id == self.model_id or self.model_id in (device.model or "")


KNOWN_VALVE_MODELS = [
    ValveModel(
        model_id="SRTS-A01",
        temperature_maximum=55.0,
        temperature_property="external_temperature_input",
        sensor_switch=ValveSwitch(property="sensor", engaged=("external",), released=("internal",)),
    ),
    ValveModel(
        model_id="TRVZB",
        temperature_maximum=99.9,
        temperature_property="external_temperature_input",
        opening=ValveOpening(property="valve_opening_degree", closing_property="valve_closing_degree"),
        sensor_switch=ValveSwitch(property="temperature_sensor_select", engaged=("external", "remote_temperature"), released=("internal", "local_temperature")),
    ),
    ValveModel(
        model_id="BTH-RA",
        temperature_maximum=35.0,
        temperature_property="remote_temperature",
        opening=ValveOpening(property="pi_heating_demand"),
    ),
    ValveModel(
        model_id="SPZB0001",
        opening=ValveOpening(property="valve_position", maximum=255.0, switch=ValveSwitch(property="trv_mode", engaged=("1",), released=("2",))),
    ),
]


@dataclass(frozen=True, slots=True)
class Valve:
    """Recognised radiator valve, with the address and base topic Zigbee2MQTT builds its entity ids from."""

    climate_id: str
    model: ValveModel
    address: str
    base_topic: str

    def entity_id(self, hass: HomeAssistant, domain: str, valve_property: str) -> Optional[str]:
        """Return the entity that sets a property of the valve."""
        return er.async_get(hass).async_get_entity_id(domain, MQTT_PLATFORM, f"{self.address}_{valve_property}_{self.base_topic}")


class ValveFinder:
    """Recognise the radiator valve behind a climate entity through the registries."""

    @staticmethod
    def find(hass: HomeAssistant, climate_id: str) -> Optional[Valve]:
        """Return the valve of a climate entity that Zigbee2MQTT added for a known model."""
        if (entry := er.async_get(hass).async_get(climate_id)) is None or entry.platform != MQTT_PLATFORM or entry.device_id is None:
            return None

        address, separator, base_topic = entry.unique_id.partition(f"_{CLIMATE_PROPERTY}_")

        if not separator or (device := dr.async_get(hass).async_get(entry.device_id)) is None:
            return None

        if (model := next((model for model in KNOWN_VALVE_MODELS if model.matches(device)), None)) is None:
            return None

        return Valve(climate_id=climate_id, model=model, address=address, base_topic=base_topic)


@dataclass(frozen=True, slots=True)
class ValveWrite:
    """Value to set on an entity of a valve."""

    entity_id: str
    value: Union[float, str]

    @property
    def domain(self) -> str:
        return self.entity_id.partition(".")[0]

    @property
    def service(self) -> str:
        return SERVICE_SELECT_OPTION if self.domain == SELECT_DOMAIN else SERVICE_SET_VALUE

    @property
    def data(self) -> dict:
        return {ATTR_ENTITY_ID: self.entity_id, (ATTR_OPTION if self.domain == SELECT_DOMAIN else ATTR_VALUE): self.value}


@dataclass(frozen=True, slots=True)
class ValveReading:
    """Whether a room sensor is named for a valve, with its temperature and the setpoint the valve regulates to."""

    sourced: bool = False
    setpoint: Optional[float] = None
    temperature: Optional[float] = None

    @property
    def steerable(self) -> bool:
        """Return whether a temperature above the setpoint can be reported in place of the real one."""
        return self.setpoint is not None and self.temperature is not None


@dataclass(frozen=True, slots=True)
class RoomValveRequest:
    """What is asked of the valves of one room: closed, or open by a percentage when there is one."""

    closed: bool = False
    opening: Optional[float] = None


@dataclass(frozen=True, slots=True)
class ValveTarget:
    """Climate entity of a valve, the room it heats and the sensor used when the climate names none."""

    room_id: str
    climate_id: str
    fallback_sensor_id: Optional[str] = None


@dataclass(frozen=True, slots=True)
class ValveStatus:
    """Recognised valve with what was last asked of it."""

    room_id: str
    climate_id: str
    model: str
    closed: bool
    opening: Optional[float]
    temperature: Optional[float]


class ValveOpeningShare:
    """Opening that gives a room its share of the heat the neediest room is supplied with."""

    @staticmethod
    def of(request: float, temperature: float, highest_request: float) -> float:
        """Return the opening percentage for a flow temperature request, next to the highest request of all rooms."""
        if request <= temperature or highest_request <= temperature:
            return 0.0

        share = min((request - temperature) / (highest_request - temperature), 1.0)

        return max(MINIMUM_OPENING_PERCENT, round(100.0 * share ** OPENING_SHARE_EXPONENT, 1))


class ValveNumber:
    """Number of a valve with the value it was last sent."""

    def __init__(self, hass: HomeAssistant, entity_id: str, urgent_change: float) -> None:
        self._hass = hass
        self._entity_id = entity_id
        self._urgent_change = urgent_change
        self._value: Optional[float] = None
        self._sent_at: Optional[float] = None

    def write(self, value: float, now: float) -> Optional[ValveWrite]:
        """Return the write of a value that is new or due for a repeat, unless the number cannot take it."""
        if (state := self._hass.states.get(self._entity_id)) is None or state.state == STATE_UNAVAILABLE:
            return None

        if self._value is not None and not self._is_due(value, now):
            return None

        self._value, self._sent_at = value, now

        return ValveWrite(entity_id=self._entity_id, value=value)

    def _is_due(self, value: float, now: float) -> bool:
        elapsed = now - self._sent_at

        if (change := round(abs(value - self._value), 3)) == 0:
            return elapsed >= NUMBER_REFRESH_SECONDS

        return change >= self._urgent_change or elapsed >= NUMBER_MINIMUM_INTERVAL_SECONDS


class ValveDriver:
    """Turn what is wanted of one valve into the writes that have not been sent yet."""

    def __init__(self, hass: HomeAssistant, valve: Valve, mode: ValveControlMode) -> None:
        self._hass = hass
        self._mode = mode
        self._valve = valve
        self._closes: bool = False
        self._engaging: bool = False
        self._opening: Optional[float] = None
        self._positioned: Optional[bool] = None
        self._temperature: Optional[float] = None
        self._numbers: dict[str, ValveNumber] = {}

    @property
    def valve(self) -> Valve:
        return self._valve

    @property
    def closes(self) -> bool:
        """Return whether the valve is being held closed."""
        return self._closes

    @property
    def opening(self) -> Optional[float]:
        """Return the opening percentage the valve was last sent."""
        return self._opening

    @property
    def temperature(self) -> Optional[float]:
        """Return the room temperature the valve was last sent."""
        return self._temperature

    def plan(self, reading: ValveReading, request: RoomValveRequest, now: float) -> list[ValveWrite]:
        """Return the writes that bring the valve to what its room asks, and remember them as sent."""
        control = self._valve.model.opening
        opening = 0.0 if request.closed else request.opening
        regulates = self._is_available(self._valve.model.temperature_property)
        positions = self._mode == ValveControlMode.OPENING and control is not None and self._is_available(control.property)
        steers = request.closed and not positions and regulates and reading.steerable and self._mode != ValveControlMode.TEMPERATURE

        self._closes = request.closed and (positions or steers)
        writes: list[ValveWrite] = []

        if regulates and reading.sourced:
            writes.extend(self._feed(reading.setpoint + STEERING_EXCESS_CELSIUS if steers else reading.temperature, now))

        if positions and opening is not None:
            writes.extend(self._position(opening, now))
        elif positions and self._positioned is not False:
            writes.extend(self._unposition(now))

        return writes

    def release(self, now: float) -> list[ValveWrite]:
        """Return the writes that hand the valve back to its own sensor and its own control."""
        self._closes = False
        writes = self._feed(None, now) if self._temperature is not None else []

        return [*writes, *(self._unposition(now) if self._positioned else [])]

    def _feed(self, temperature: Optional[float], now: float) -> list[ValveWrite]:
        model = self._valve.model

        if temperature is None:
            self._engaging = False
            self._temperature = None
            self._forget(model.temperature_property)

            return self._compact([self._select(model.sensor_switch, False)])

        switch = self._select(model.sensor_switch, True)

        if self._engaging and switch is None:
            self._forget(model.temperature_property)

        self._engaging = switch is not None
        self._temperature = clamp(round(temperature, 1), 0.0, model.temperature_maximum)

        return self._compact([switch, self._write(model.temperature_property, self._temperature, now)])

    def _unposition(self, now: float) -> list[ValveWrite]:
        """Return the writes that leave the opening to the valve again."""
        control = self._valve.model.opening

        self._opening = None
        self._positioned = False
        self._forget(control.property)
        self._forget(control.closing_property)

        return self._compact([
            self._select(control.switch, False),
            self._write(control.property, control.maximum, now) if control.closing_property is not None else None,
            self._write(control.closing_property, control.maximum, now),
        ])

    def _position(self, opening: float, now: float) -> list[ValveWrite]:
        control = self._valve.model.opening

        self._positioned = True
        self._opening = self._settled(opening)

        return self._compact([
            self._select(control.switch, True),
            self._write(control.property, round(self._opening / 100.0 * control.maximum), now),
            self._write(control.closing_property, round((100.0 - self._opening) / 100.0 * control.maximum), now),
        ])

    def _settled(self, opening: float) -> float:
        """Return the opening in steps, kept where it is while it moves less than a valve should be moved for."""
        if 0.0 < opening < 100.0 and self._opening is not None and abs(opening - self._opening) < OPENING_CHANGE_PERCENT:
            return self._opening

        return clamp(round(opening / OPENING_STEP_PERCENT) * OPENING_STEP_PERCENT, 0.0, 100.0)

    def _is_available(self, valve_property: Optional[str]) -> bool:
        if valve_property is None or (entity_id := self._valve.entity_id(self._hass, NUMBER_DOMAIN, valve_property)) is None:
            return False

        return (state := self._hass.states.get(entity_id)) is not None and state.state != STATE_UNAVAILABLE

    def _write(self, valve_property: Optional[str], value: float, now: float) -> Optional[ValveWrite]:
        if valve_property is None or (entity_id := self._valve.entity_id(self._hass, NUMBER_DOMAIN, valve_property)) is None:
            return None

        urgent_change = TEMPERATURE_URGENT_CHANGE_CELSIUS if valve_property == self._valve.model.temperature_property else 0.0

        return self._numbers.setdefault(entity_id, ValveNumber(self._hass, entity_id, urgent_change)).write(value, now)

    def _forget(self, valve_property: Optional[str]) -> None:
        if valve_property is not None and (entity_id := self._valve.entity_id(self._hass, NUMBER_DOMAIN, valve_property)) is not None:
            self._numbers.pop(entity_id, None)

    def _select(self, switch: Optional[ValveSwitch], engaged: bool) -> Optional[ValveWrite]:
        """Return the write that moves a select to the wanted side, by the option name its firmware knows."""
        if switch is None or (entity_id := self._valve.entity_id(self._hass, SELECT_DOMAIN, switch.property)) is None:
            return None

        if (state := self._hass.states.get(entity_id)) is None or state.state == STATE_UNAVAILABLE:
            return None

        wanted = switch.engaged if engaged else switch.released
        offered = state.attributes.get(ATTR_OPTIONS) or []

        if state.state in wanted or (option := next((option for option in wanted if option in offered), None)) is None:
            return None

        return ValveWrite(entity_id=entity_id, value=option)

    @staticmethod
    def _compact(writes: list[Optional[ValveWrite]]) -> list[ValveWrite]:
        return [write for write in writes if write is not None]


class ValveControl:
    """Send every recognised valve its room temperature and, when allowed, close or position it."""

    def __init__(self, hass: HomeAssistant, config: SatConfig) -> None:
        self._hass = hass
        self._mode = config.valve_control
        self._room_sensors = config.room_sensors
        self._statuses: list[ValveStatus] = []
        self._closed_since: dict[str, float] = {}
        self._drivers: dict[str, ValveDriver] = {}
        self._sensor_max_value_age = config.sensors.sensor_max_value_age_seconds

        self._targets = [
            *(ValveTarget(room_id=MAIN_ROOM_ID, climate_id=climate_id, fallback_sensor_id=config.sensors.inside_sensor_entity_id) for climate_id in config.radiators),
            *(ValveTarget(room_id=climate_id, climate_id=climate_id) for climate_id in config.rooms),
        ]

    @property
    def mode(self) -> ValveControlMode:
        return self._mode

    @property
    def statuses(self) -> list[ValveStatus]:
        """Return every recognised valve with what it was last asked."""
        return list(self._statuses)

    def is_closed(self, room_id: str) -> bool:
        """Return whether a valve of the room is being held closed."""
        return any(status.closed for status in self._statuses if status.room_id == room_id)

    def closes(self, climate_id: str) -> bool:
        """Return whether the valve of a climate entity is being held closed."""
        return (driver := self._drivers.get(climate_id)) is not None and driver.closes

    @callback
    def update(self, requests: dict[str, RoomValveRequest], now: float) -> None:
        """Send every recognised valve what the request of its room asks for."""
        if self._mode == ValveControlMode.OFF:
            return

        writes: list[ValveWrite] = []
        statuses: list[ValveStatus] = []
        held = {room_id: self._holds(room_id, requests.get(room_id), now) for room_id in {target.room_id for target in self._targets}}

        for target in self._targets:
            if (driver := self._driver(target.climate_id)) is None:
                continue

            request = requests.get(target.room_id) or RoomValveRequest()
            writes.extend(driver.plan(self._reading(target), replace(request, closed=held[target.room_id]), now))

            statuses.append(ValveStatus(
                closed=driver.closes,
                opening=driver.opening,
                room_id=target.room_id,
                climate_id=target.climate_id,
                temperature=driver.temperature,
                model=driver.valve.model.model_id,
            ))

        self._statuses = statuses

        if writes:
            self._hass.async_create_task(self._async_send(writes))

    async def async_release(self) -> None:
        """Hand every valve back to its own sensor and its own control, unless Home Assistant is stopping."""
        if self._hass.is_stopping:
            return

        now = timestamp()
        self._statuses = []

        await self._async_send([write for driver in self._drivers.values() for write in driver.release(now)])

    def _holds(self, room_id: str, request: Optional[RoomValveRequest], now: float) -> bool:
        """Return whether a room is to be closed, which ends by itself when it has been asked for too long."""
        if request is None or not request.closed:
            self._closed_since.pop(room_id, None)
            return False

        return (now - self._closed_since.setdefault(room_id, now)) < MAXIMUM_CLOSED_SECONDS

    def _driver(self, climate_id: str) -> Optional[ValveDriver]:
        if (valve := ValveFinder.find(self._hass, climate_id)) is None:
            self._drivers.pop(climate_id, None)
            return None

        if (driver := self._drivers.get(climate_id)) is None or driver.valve != valve:
            driver = self._drivers[climate_id] = ValveDriver(self._hass, valve, self._mode)

        return driver

    def _reading(self, target: ValveTarget) -> ValveReading:
        if (climate_state := self._hass.states.get(target.climate_id)) is None:
            return ValveReading()

        named_sensor_id = self._room_sensors.get(target.climate_id) or climate_state.attributes.get(ATTR_SENSOR_TEMPERATURE_ID)

        if (sensor_id := named_sensor_id or target.fallback_sensor_id) is None:
            return ValveReading()

        setpoint = float_value(climate_state.attributes.get(ATTR_TEMPERATURE))

        if (state := self._hass.states.get(sensor_id)) is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return ValveReading(sourced=True, setpoint=setpoint)

        if is_state_stale(state, self._sensor_max_value_age):
            return ValveReading(sourced=True, setpoint=setpoint)

        return ValveReading(sourced=True, setpoint=setpoint, temperature=float_value(state.state))

    async def _async_send(self, writes: list[ValveWrite]) -> None:
        for write in writes:
            try:
                await self._hass.services.async_call(write.domain, write.service, write.data, blocking=True)
            except Exception:
                _LOGGER.exception("Failed to set %s to %s.", write.entity_id, write.value)
