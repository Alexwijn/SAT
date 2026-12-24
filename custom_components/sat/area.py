from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import timedelta, datetime
from typing import Optional

from homeassistant.components import sensor, climate
from homeassistant.components.climate import HVACAction, HVACMode
from homeassistant.const import (
    STATE_UNKNOWN,
    STATE_UNAVAILABLE,
)
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.helpers.event import async_track_time_interval

from .const import COLD_SETPOINT, MINIMUM_SETPOINT
from .entry_data import SatConfig
from .heating_curve import HeatingCurve, RECOMMENDATION_STEADY_RANGE_CELSIUS, RECOMMENDATION_STEADY_WINDOW_SECONDS
from .helpers import event_timestamp, float_value, is_state_stale, state_age_seconds
from .pid import PID, PID_UPDATE_INTERVAL
from .temperature.history import TemperatureHistory
from .temperature.state import TemperatureState

_LOGGER = logging.getLogger(__name__)

ATTR_TEMPERATURE = "temperature"
ATTR_CURRENT_TEMPERATURE = "current_temperature"
ATTR_SENSOR_TEMPERATURE_ID = "sensor_temperature_id"
ATTR_CURRENT_VALVE_POSITION = "current_valve_position"
ATTR_HEATING_BLOCKED_BY = "heating_blocked_by"

COMFORT_BAND = 0.1
COOLING_SLOPE = 4.0
OVERSHOOT_MARGIN = 0.3
COOLING_HEADROOM = 10.0


@dataclass(frozen=True, slots=True)
class RoomDemand:
    """What the rooms together ask of the boiler, and the limit the overshooting ones put on it."""

    request: Optional[float]
    overshoot_cap: Optional[float] = None
    demand_floor: float = MINIMUM_SETPOINT

    @property
    def setpoint(self) -> float:
        """Return the request, limited by overshooting rooms but never below what the other rooms need."""
        request = self.request if self.request is not None else MINIMUM_SETPOINT

        if self.overshoot_cap is None:
            return request

        return min(request, max(self.overshoot_cap, self.demand_floor))

    def including(self, request: float, holding_target: bool = False) -> RoomDemand:
        """Return the demand with the request of the main room added."""
        combined = request if self.request is None else max(request, self.request)
        demand_floor = max(request, self.demand_floor) if holding_target else self.demand_floor

        return replace(self, request=combined, demand_floor=demand_floor)


@dataclass(frozen=True, slots=True)
class DrivingRoom:
    """Room whose PID output the boiler is asked to deliver, with what the curve advice reads from it."""

    pid: PID
    error: float
    heating_curve: HeatingCurve
    temperature_history: TemperatureHistory
    target_temperature_changed_at: Optional[float]


class Area:
    """Represents a single climate-controlled area."""

    def __init__(self, config: SatConfig, entity_id: str) -> None:
        self._time_interval = None
        self._sensor_handler = None

        self._entity_id: str = entity_id
        self._hass: Optional[HomeAssistant] = None
        self._sensor_id: Optional[str] = config.room_sensors.get(entity_id)
        self._sensor_max_value_age: float = config.sensors.sensor_max_value_age_seconds
        self._climate_valve_offset: float = config.limits.climate_valve_offset

        # Create controllers.
        self.heating_curve: HeatingCurve = HeatingCurve.from_config(config)
        self.pid: PID = PID.from_config(self.heating_curve, config)
        self.window_open: bool = False
        self.valve_closed: bool = False
        self.residual_heat_offset: float = 0.0
        self._temperature_history: TemperatureHistory = TemperatureHistory()
        self._target_temperature: Optional[float] = None
        self._target_temperature_changed_at: Optional[float] = None

        _LOGGER.debug("Area %s initialized", self._entity_id)

    @property
    def id(self) -> str:
        """Return the entity id of this area."""
        return self._entity_id

    @property
    def climate_state(self) -> Optional[State]:
        """Retrieve the current state of the climate entity."""
        if (self._hass is None) or (state := self._hass.states.get(self._entity_id)) is None:
            return None

        return state if state.state not in [STATE_UNKNOWN, STATE_UNAVAILABLE, HVACMode.OFF] else None

    def sensor_state(self) -> Optional[State]:
        """Return the source state used to calculate the current temperature."""
        if (self._hass is None) or (climate_state := self.climate_state) is None:
            return None

        # Check if there is an overridden sensor temperature
        if (sensor_temperature_id := self._room_sensor_id(climate_state)) is not None:
            sensor_state = self._hass.states.get(sensor_temperature_id)
            if sensor_state and sensor_state.state not in [STATE_UNKNOWN, STATE_UNAVAILABLE, HVACMode.OFF]:
                if not is_state_stale(sensor_state, self._sensor_max_value_age):
                    return sensor_state

                _LOGGER.debug("Area sensor %s stale for %s (age=%.1fs > %.1fs)", sensor_temperature_id, self._entity_id, state_age_seconds(sensor_state), self._sensor_max_value_age)

        if is_state_stale(climate_state, self._sensor_max_value_age):
            _LOGGER.debug("Area climate %s stale for %s (age=%.1fs > %.1fs)", self._entity_id, self._entity_id, state_age_seconds(climate_state), self._sensor_max_value_age)
            return None

        return climate_state

    def _room_sensor_id(self, climate_state: State) -> Optional[str]:
        """Return the sensor chosen for the room, or else the one its climate entity names."""
        return self._sensor_id or climate_state.attributes.get(ATTR_SENSOR_TEMPERATURE_ID)

    @property
    def current_temperature(self) -> Optional[float]:
        """Retrieve the current temperature, overridden by a sensor if set."""
        if (state := self.sensor_state()) is None:
            return None

        if sensor.DOMAIN in state.entity_id:
            return float_value(state.state)

        if climate.DOMAIN in state.entity_id:
            return float_value(state.attributes.get("current_temperature"))

        return None

    @property
    def room_temperature(self) -> Optional[float]:
        """Retrieve the temperature of the room from its sensor or its climate entity."""
        if (self._hass is None) or (state := self._hass.states.get(self._entity_id)) is None:
            return None

        if state.state in [STATE_UNKNOWN, STATE_UNAVAILABLE]:
            return None

        if (sensor_temperature_id := self._room_sensor_id(state)) is not None:
            sensor_state = self._hass.states.get(sensor_temperature_id)
            if sensor_state and sensor_state.state not in [STATE_UNKNOWN, STATE_UNAVAILABLE]:
                return float_value(sensor_state.state)

        return float_value(state.attributes.get(ATTR_CURRENT_TEMPERATURE))

    @property
    def unreachable(self) -> bool:
        """Return whether the room cannot be read, which a room that is switched off still can."""
        if (self._hass is None) or (state := self._hass.states.get(self._entity_id)) is None:
            return True

        if state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return True

        return state.state != HVACMode.OFF and self.current_temperature is None

    @property
    def target_temperature(self) -> Optional[float]:
        """Retrieve the target temperature from the climate entity."""
        if (self._hass is None) or (state := self.climate_state) is None:
            return None

        return float_value(state.attributes.get("temperature"))

    @property
    def temperature_state(self) -> Optional[TemperatureState]:
        """Calculate the temperature state."""
        if (sensor_state := self.sensor_state()) is None:
            return None

        target_temperature = self.target_temperature
        current_temperature = self.current_temperature

        if target_temperature is None or current_temperature is None:
            return None

        return TemperatureState(
            entity_id=self._entity_id,
            setpoint=target_temperature,
            current=current_temperature,
            last_reported=sensor_state.last_reported,
            last_updated=sensor_state.last_updated,
            last_changed=sensor_state.last_changed,
        )

    @property
    def valve_position(self) -> Optional[float]:
        """Retrieve the valve position from the climate entity."""
        if (self._hass is None) or (climate_state := self.climate_state) is None:
            return None

        if ATTR_CURRENT_VALVE_POSITION not in climate_state.attributes:
            return None

        raw_value = climate_state.attributes.get(ATTR_CURRENT_VALVE_POSITION)

        try:
            return float_value(raw_value)
        except (TypeError, ValueError):
            _LOGGER.debug("Invalid valve position for %s: %r", self.id, raw_value)
            return None

    @property
    def driving_room(self) -> Optional[DrivingRoom]:
        """Return this area as the room the boiler heats for."""
        if (temperature_state := self.temperature_state) is None:
            return None

        return DrivingRoom(
            pid=self.pid,
            error=temperature_state.error,
            heating_curve=self.heating_curve,
            temperature_history=self._temperature_history,
            target_temperature_changed_at=self._target_temperature_changed_at,
        )

    @property
    def is_steady(self) -> bool:
        """Return whether the room temperature has settled, wherever it settled relative to the target."""
        return self._temperature_history.is_steady(RECOMMENDATION_STEADY_WINDOW_SECONDS, RECOMMENDATION_STEADY_RANGE_CELSIUS)

    @property
    def is_blocked(self) -> bool:
        """Return whether the climate entity reports that its heating is blocked."""
        return (climate_state := self.climate_state) is not None and Area.reports_block(climate_state)

    @staticmethod
    def reports_block(state: State) -> bool:
        """Return whether a climate state names a reason that blocks its heating."""
        return bool(state.attributes.get(ATTR_HEATING_BLOCKED_BY))

    @property
    def is_calling(self) -> bool:
        """Return whether the climate entity itself is asking for heat."""
        if (climate_state := self.climate_state) is None or Area.reports_block(climate_state):
            return False

        if (hvac_action := climate_state.attributes.get("hvac_action")) is not None:
            return hvac_action == HVACAction.HEATING

        target_temperature = float_value(climate_state.attributes.get(ATTR_TEMPERATURE))
        current_temperature = float_value(climate_state.attributes.get(ATTR_CURRENT_TEMPERATURE))

        if target_temperature is None or current_temperature is None:
            return False

        return target_temperature >= current_temperature + self._climate_valve_offset

    @property
    def weight(self) -> Optional[float]:
        """Room heating demand weight in range [0, 2]."""
        target_temperature = self.target_temperature
        current_temperature = self.current_temperature

        if target_temperature is None or current_temperature is None:
            return None

        delta = target_temperature - current_temperature
        effective_delta = max(delta - 0.2, 0.0)

        raw_weight = effective_delta * 1.0
        clamped_weight = max(0.0, min(raw_weight, 2.0))

        return round(clamped_weight, 3)

    @property
    def requires_heat(self) -> bool:
        """Determine if this area should influence heating arbitration."""
        if self.climate_state is None or self.is_blocked or self.window_open or self.valve_closed:
            return False

        valve_position = self.valve_position
        if valve_position is not None:
            return valve_position >= 10.0

        if not self.pid.available:
            return False

        return self.pid.output > COLD_SETPOINT

    async def async_added_to_hass(self, hass: HomeAssistant, device_id) -> None:
        """Run when the area is added to Home Assistant."""
        self._hass = hass

        await self.pid.async_added_to_hass(hass, self._entity_id, device_id)

        self._time_interval = async_track_time_interval(
            self._hass, self.control_pid, timedelta(seconds=PID_UPDATE_INTERVAL), cancel_on_shutdown=True
        )

    async def async_will_remove_from_hass(self) -> None:
        """Run when the area is about to be removed."""
        if self._time_interval is not None:
            self._time_interval()
            self._time_interval = None

    @callback
    def control_pid(self, _time: Optional[datetime] = None) -> None:
        """Update the PID controller with the current error and heating curve."""
        if (temperature_state := self.temperature_state) is None:
            _LOGGER.debug("Skipping control loop for %s because the temperature is not available.", self._entity_id)
            return

        now = event_timestamp(_time)

        if temperature_state.setpoint != self._target_temperature:
            self._target_temperature = temperature_state.setpoint
            self._target_temperature_changed_at = now

        self.pid.update(temperature_state.lowered_by(self.residual_heat_offset))
        self._temperature_history.record(temperature_state.error, now)


class Areas:
    """Container for multiple Area instances."""

    def __init__(self, areas: list[Area]) -> None:
        """Initialize Areas with multiple Area instances using shared config data."""
        self._areas: list[Area] = areas

    @staticmethod
    def from_config(config: SatConfig) -> "Areas":
        return Areas([Area(config, entity_id) for entity_id in config.rooms])

    @property
    def unreachable(self) -> bool:
        """Return whether there are rooms and none of them can be read."""
        return bool(self._areas) and all(area.unreachable for area in self._areas)

    @property
    def pids(self) -> "Areas._PIDs":
        """Return an interface to reset PID controllers for all areas."""
        return Areas._PIDs(self._areas)

    @property
    def heating_curves(self) -> "Areas._HeatingCurves":
        """Return an interface to update heating curves for all areas."""
        return Areas._HeatingCurves(self._areas)

    def get(self, entity_id: str) -> Optional[Area]:
        """Return the Area instance for a given entity id, if present."""
        for area in self._areas:
            if area.id == entity_id:
                return area

        return None

    def ids(self) -> list[str]:
        """Return all configured entity ids."""
        return [area.id for area in self._areas]

    def items(self) -> list[Area]:
        """Return all Area instances."""
        return list(self._areas)

    async def async_added_to_hass(self, hass: HomeAssistant, device_id: Optional[str]) -> None:
        """Call async_added_to_hass for all areas."""
        for area in self._areas:
            await area.async_added_to_hass(hass, device_id)

    def control_pid(self) -> None:
        """Update the PID controller of every area with its current temperature state."""
        for area in self._areas:
            area.control_pid()

    class _HeatingCurves:
        """Helper for interacting with heating curves of all areas."""

        def __init__(self, areas: list[Area]):
            self._areas = areas

        def update(self, outside_temperature: float) -> None:
            for area in self._areas:
                if area.target_temperature is not None:
                    area.heating_curve.update(area.target_temperature, outside_temperature)

    class _PIDs:
        """Helper for interacting with PID controllers of all areas."""

        def __init__(self, areas: list[Area], percentile: float = 0.75, headroom: float = 5.0):
            self._areas: list[Area] = areas
            self._headroom: float = headroom
            self._percentile: float = percentile

        @property
        def output(self) -> float:
            """Aggregate PID output + count for areas that are calling for heat."""
            area_count = 0
            outputs: list[float] = []

            for area in self._areas:
                if not area.pid.available or not area.requires_heat:
                    continue

                try:
                    value = area.pid.output
                except Exception as exception:
                    _LOGGER.warning("Failed to compute PID output for area %s: %s", area.id, exception)
                    continue

                area_count += 1
                outputs.append(value)

            if not outputs:
                return MINIMUM_SETPOINT

            outputs.sort()
            index = max(0, min(len(outputs) - 1, int(len(outputs) * self._percentile)))
            baseline = outputs[index]

            allowed = baseline + self._headroom
            chosen = min(outputs[-1], allowed)

            return round(chosen, 1)

        @property
        def overshoot_cap(self) -> Optional[float]:
            """Compute a cooling-driven cap based on overshooting rooms."""
            caps: list[float] = []

            for area in self._areas:
                if not area.pid.available or not area.requires_heat:
                    continue

                if (temperature_state := area.temperature_state) is None:
                    continue

                if temperature_state.error >= -OVERSHOOT_MARGIN:
                    continue

                # Degrees above target (positive number)
                degrees_over = -temperature_state.error

                # Start from a “max allowed in cooling” and pull it down with overshoot severity.
                caps.append(COLD_SETPOINT + COOLING_HEADROOM - COOLING_SLOPE * degrees_over)

            if not caps:
                return None

            # The strictest cap wins: we take the minimum.
            cap = min(caps)

            # Ensure we never go below the minimum.
            cap = max(COLD_SETPOINT, cap)

            return round(cap, 1)

        @property
        def demand(self) -> RoomDemand:
            """Return what the rooms together ask of the boiler."""
            return RoomDemand(request=self.output, overshoot_cap=self.overshoot_cap, demand_floor=self.demand_floor)

        @property
        def demand_floor(self) -> float:
            """Return the highest output among the rooms that are not overshooting their target."""
            outputs = [
                area.pid.output
                for area in self._areas
                if area.pid.available and area.requires_heat and (state := area.temperature_state) is not None and state.error >= -OVERSHOOT_MARGIN
            ]

            return max(outputs, default=MINIMUM_SETPOINT)

        def reset(self, entity_id: Optional[str] = None) -> None:
            for area in self._areas:
                if entity_id is None or entity_id == area.id:
                    area.pid.reset()
