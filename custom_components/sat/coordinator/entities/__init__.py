from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Optional

import voluptuous as vol
from homeassistant.components.number import ATTR_MAX, ATTR_MIN, ATTR_STEP, ATTR_VALUE, SERVICE_SET_VALUE
from homeassistant.const import ATTR_ENTITY_ID, ATTR_UNIT_OF_MEASUREMENT, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN, UnitOfPressure, UnitOfTemperature
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, State, callback, split_entity_id
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.util.unit_conversion import PressureConverter, TemperatureConverter

from .. import SatDataUpdateCoordinator
from ..switch import DOMAIN_ACTIONS
from ...entry_data import EntitiesConfig, SatConfig
from ...helpers import float_value, seconds_since, timestamp
from ...types import HeaterState

_LOGGER: logging.Logger = logging.getLogger(__name__)

COMMAND_REPEAT_SECONDS = 60.0
STATE_NOTIFY_INTERVAL = timedelta(seconds=5)


class EntityUnit:
    """Convert between the unit of an entity and the unit it is controlled in."""

    @staticmethod
    def to_bar(value: float, unit: Optional[str]) -> float:
        if unit not in PressureConverter.VALID_UNITS:
            return value

        return PressureConverter.convert(value, unit, UnitOfPressure.BAR)

    @staticmethod
    def to_celsius(value: float, unit: Optional[str]) -> float:
        if unit not in TemperatureConverter.VALID_UNITS:
            return value

        return TemperatureConverter.convert(value, unit, UnitOfTemperature.CELSIUS)

    @staticmethod
    def from_celsius(value: float, unit: Optional[str]) -> float:
        if unit not in TemperatureConverter.VALID_UNITS:
            return value

        return TemperatureConverter.convert(value, UnitOfTemperature.CELSIUS, unit)


@dataclass(frozen=True, slots=True, kw_only=True)
class NumberRange:
    """Range, step and unit of a number entity."""

    step: Optional[float]
    unit: Optional[str]
    minimum: Optional[float]
    maximum: Optional[float]

    @classmethod
    def from_state(cls, state: State) -> NumberRange:
        return cls(
            unit=state.attributes.get(ATTR_UNIT_OF_MEASUREMENT),
            step=float_value(state.attributes.get(ATTR_STEP)),
            minimum=float_value(state.attributes.get(ATTR_MIN)),
            maximum=float_value(state.attributes.get(ATTR_MAX)),
        )

    def nearest(self, value: float) -> float:
        """Return the value the entity accepts that is closest to the given one."""
        if self.step is not None and self.step > 0:
            origin = self.minimum if self.minimum is not None else 0.0
            value = origin + round((value - origin) / self.step) * self.step

        if self.minimum is not None:
            value = max(self.minimum, value)

        if self.maximum is not None:
            value = min(self.maximum, value)

        return round(value, 6)

    def nearest_celsius(self, celsius: float) -> float:
        """Return the temperature the entity accepts that is closest to the given one, in its own unit."""
        return self.nearest(EntityUnit.from_celsius(celsius, self.unit))


@dataclass(frozen=True, slots=True, kw_only=True)
class EntityCommand:
    """Service call that brings an entity to a wanted state."""

    service: str
    entity_id: str
    value: Optional[float] = None

    @property
    def domain(self) -> str:
        return split_entity_id(self.entity_id)[0]

    @property
    def data(self) -> dict[str, Any]:
        if self.value is None:
            return {ATTR_ENTITY_ID: self.entity_id}

        return {ATTR_ENTITY_ID: self.entity_id, ATTR_VALUE: self.value}


@dataclass(frozen=True, slots=True, kw_only=True)
class SentCommand:
    """Command together with the moment it was sent."""

    sent_at: float
    command: EntityCommand


class SatEntitiesCoordinator(SatDataUpdateCoordinator):
    """Manage a boiler that is read and commanded through Home Assistant entities."""

    def __init__(self, hass: HomeAssistant, config: SatConfig) -> None:
        super().__init__(hass, config)

        self._sent: dict[str, SentCommand] = {}
        self._unsubscribe: list[CALLBACK_TYPE] = []
        self._entities: EntitiesConfig = config.entities
        self._heater_state: HeaterState = HeaterState.OFF

    @property
    def id(self) -> str:
        return str(self._config.device)

    @property
    def type(self) -> str:
        return "Entities"

    @property
    def member_id(self) -> Optional[int]:
        return -1

    @property
    def available(self) -> bool:
        return all(self._state(entity_id) is not None for entity_id in self._entities.required)

    @property
    def supports_setpoint_management(self):
        return self._entities.setpoint_entity_id is not None

    @property
    def supports_hot_water_management(self) -> bool:
        return self._entities.hot_water_enabled_entity_id is not None

    @property
    def supports_maximum_setpoint_management(self):
        return self._entities.maximum_setpoint_entity_id is not None

    @property
    def supports_hot_water_setpoint_management(self):
        return self._entities.hot_water_setpoint_entity_id is not None

    @property
    def supports_relative_modulation(self):
        return self._entities.relative_modulation_entity_id is not None and super().supports_relative_modulation

    @property
    def supports_relative_modulation_management(self):
        return self._entities.maximum_relative_modulation_entity_id is not None

    @property
    def active(self) -> bool:
        if self._entities.heater_entity_id is None:
            return self._heater_state == HeaterState.ON

        return self._is_on(self._entities.heater_entity_id) or False

    @property
    def flame_active(self) -> bool:
        if self._entities.flame_entity_id is None:
            return self.active

        return self._is_on(self._entities.flame_entity_id) or False

    @property
    def hot_water_active(self) -> bool:
        return self._is_on(self._entities.hot_water_active_entity_id) or False

    @property
    def hot_water_enabled(self) -> Optional[bool]:
        return self._is_on(self._entities.hot_water_enabled_entity_id)

    @property
    def fault_active(self) -> Optional[bool]:
        return self._is_on(self._entities.fault_entity_id)

    @property
    def fault_code(self) -> Optional[int]:
        if (code := self._number(self._entities.fault_code_entity_id)) is None:
            return None

        return int(code)

    @property
    def setpoint(self) -> Optional[float]:
        if self._entities.setpoint_entity_id is None:
            return self.minimum_setpoint

        if (value := self._temperature(self._entities.setpoint_entity_id)) is None:
            return None

        if self._requested_setpoint is not None and self._held_setpoint(self._requested_setpoint) == value:
            return self._requested_setpoint

        return value

    @property
    def maximum_setpoint(self) -> float:
        if self._entities.setpoint_entity_id is None:
            return self.minimum_setpoint

        return super().maximum_setpoint

    @property
    def maximum_setpoint_value(self) -> Optional[float]:
        if self._entities.maximum_setpoint_entity_id is None:
            return super().maximum_setpoint_value

        return self._temperature(self._entities.maximum_setpoint_entity_id)

    @property
    def hot_water_setpoint(self) -> Optional[float]:
        return self._temperature(self._entities.hot_water_setpoint_entity_id)

    @property
    def minimum_hot_water_setpoint(self) -> float:
        if (number_range := self._number_range(self._entities.hot_water_setpoint_entity_id)) is None or number_range.minimum is None:
            return super().minimum_hot_water_setpoint

        return EntityUnit.to_celsius(number_range.minimum, number_range.unit)

    @property
    def maximum_hot_water_setpoint(self) -> float:
        if (number_range := self._number_range(self._entities.hot_water_setpoint_entity_id)) is None or number_range.maximum is None:
            return super().maximum_hot_water_setpoint

        return EntityUnit.to_celsius(number_range.maximum, number_range.unit)

    @property
    def boiler_temperature(self) -> Optional[float]:
        return self._temperature(self._entities.flow_temperature_entity_id)

    @property
    def return_temperature(self) -> Optional[float]:
        return self._temperature(self._entities.return_temperature_entity_id)

    @property
    def boiler_pressure(self) -> Optional[float]:
        if (state := self._state(self._entities.pressure_entity_id)) is None or (value := float_value(state.state)) is None:
            return None

        return EntityUnit.to_bar(value, state.attributes.get(ATTR_UNIT_OF_MEASUREMENT))

    @property
    def relative_modulation_value(self) -> Optional[float]:
        return self._number(self._entities.relative_modulation_entity_id)

    @property
    def maximum_relative_modulation_value(self) -> Optional[float]:
        return self._number(self._entities.maximum_relative_modulation_entity_id)

    async def async_added_to_hass(self, hass: HomeAssistant) -> None:
        self._stop_listening()

        self._unsubscribe = [
            async_track_state_change_event(hass, self._entities.mapped, self._on_update),
            async_track_time_interval(hass, self._on_update, STATE_NOTIFY_INTERVAL, cancel_on_shutdown=True),
        ]

        await super().async_added_to_hass(hass)

    async def async_will_remove_from_hass(self) -> None:
        self._stop_listening()

        await super().async_will_remove_from_hass()

    async def async_set_heater_state(self, state: HeaterState) -> None:
        self._heater_state = state
        await self._async_switch(self._entities.heater_entity_id, state == HeaterState.ON)

        await super().async_set_heater_state(state)

    async def async_set_control_setpoint(self, value: float) -> None:
        await self._async_set_temperature(self._entities.setpoint_entity_id, value)

        await super().async_set_control_setpoint(value)

    async def async_set_control_max_setpoint(self, value: float) -> None:
        await self._async_set_temperature(self._entities.maximum_setpoint_entity_id, value)

        await super().async_set_control_max_setpoint(value)

    async def async_set_control_hot_water_setpoint(self, value: float) -> None:
        await self._async_set_temperature(self._entities.hot_water_setpoint_entity_id, value)

        await super().async_set_control_hot_water_setpoint(value)

    async def async_set_hot_water_enabled(self, enabled: bool) -> None:
        await self._async_switch(self._entities.hot_water_enabled_entity_id, enabled)

        await super().async_set_hot_water_enabled(enabled)

    async def async_set_control_max_relative_modulation(self, value: int) -> None:
        if (number_range := self._number_range(self._entities.maximum_relative_modulation_entity_id)) is not None:
            await self._async_set_number(self._entities.maximum_relative_modulation_entity_id, number_range.nearest(float(value)))

        await super().async_set_control_max_relative_modulation(value)

    def _stop_listening(self) -> None:
        unsubscribe, self._unsubscribe = self._unsubscribe, []

        for remove in unsubscribe:
            remove()

    @callback
    def _on_update(self, _trigger=None) -> None:
        self.async_notify_listeners()

    def _state(self, entity_id: Optional[str]) -> Optional[State]:
        """Return the state of an entity, unless it is not mapped or holds no value."""
        if entity_id is None or (state := self.hass.states.get(entity_id)) is None:
            return None

        return None if state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN) else state

    def _is_on(self, entity_id: Optional[str]) -> Optional[bool]:
        if (state := self._state(entity_id)) is None:
            return None

        if (actions := DOMAIN_ACTIONS.get(state.domain)) is not None:
            return state.state == actions.active_state

        return state.state == STATE_ON

    def _number(self, entity_id: Optional[str]) -> Optional[float]:
        if (state := self._state(entity_id)) is None:
            return None

        return float_value(state.state)

    def _temperature(self, entity_id: Optional[str]) -> Optional[float]:
        if (state := self._state(entity_id)) is None or (value := float_value(state.state)) is None:
            return None

        return round(EntityUnit.to_celsius(value, state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)), 6)

    def _number_range(self, entity_id: Optional[str]) -> Optional[NumberRange]:
        if (state := self._state(entity_id)) is None:
            return None

        return NumberRange.from_state(state)

    def _held_setpoint(self, celsius: float) -> float:
        """Return the temperature the setpoint entity holds once it is commanded with the given one."""
        if (number_range := self._number_range(self._entities.setpoint_entity_id)) is None:
            return celsius

        return round(EntityUnit.to_celsius(number_range.nearest_celsius(celsius), number_range.unit), 6)

    async def _async_set_temperature(self, entity_id: Optional[str], celsius: float) -> None:
        if (number_range := self._number_range(entity_id)) is None:
            return

        await self._async_set_number(entity_id, number_range.nearest_celsius(celsius))

    async def _async_set_number(self, entity_id: str, value: float) -> None:
        if self._number(entity_id) == value:
            return

        await self._async_send(EntityCommand(entity_id=entity_id, service=SERVICE_SET_VALUE, value=value))

    async def _async_switch(self, entity_id: Optional[str], on: bool) -> None:
        if entity_id is None or (actions := DOMAIN_ACTIONS.get(split_entity_id(entity_id)[0])) is None:
            return

        if self._is_on(entity_id) is on:
            return

        await self._async_send(EntityCommand(entity_id=entity_id, service=actions.turn_on_service if on else actions.turn_off_service))

    async def _async_send(self, command: EntityCommand) -> None:
        if self._config.simulation.enabled or self._sent_recently(command):
            return

        self._sent[command.entity_id] = SentCommand(command=command, sent_at=timestamp())

        try:
            await self.hass.services.async_call(command.domain, command.service, command.data, blocking=True)
        except (HomeAssistantError, vol.Invalid) as error:
            _LOGGER.warning("Could not call %s.%s for %s: %s", command.domain, command.service, command.entity_id, error)

    def _sent_recently(self, command: EntityCommand) -> bool:
        """Return whether the same command went out too recently to repeat it."""
        if (sent := self._sent.get(command.entity_id)) is None or sent.command != command:
            return False

        return seconds_since(sent.sent_at) < COMMAND_REPEAT_SECONDS
