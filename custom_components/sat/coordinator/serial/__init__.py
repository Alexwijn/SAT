from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable, Optional

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from pyotgw import OpenThermGateway, vars as gw_vars
from pyotgw.vars import *
from serial import SerialException

from .. import SatDataUpdateCoordinator
from ...entry_data import SatConfig
from ...helpers import float_value
from ...types import HeaterState

_LOGGER: logging.Logger = logging.getLogger(__name__)

# Sensors
TRANSLATE_SOURCE = {
    gw_vars.OTGW: None,
    gw_vars.BOILER: "Device",
    gw_vars.THERMOSTAT: "Thermostat",
}


class SatSerialCoordinator(SatDataUpdateCoordinator):
    """Class to manage to fetch data from the OTGW Gateway using pyotgw."""

    def __init__(self, hass: HomeAssistant, config: SatConfig) -> None:
        """Initialize."""
        super().__init__(hass, config)
        self.async_set_updated_data(DEFAULT_STATUS)

        self._port: str = str(self._config.device)
        self._api: OpenThermGateway = OpenThermGateway()

        async def _publish(data: dict) -> None:
            self.async_set_updated_data(data)

        self._publish_callback = _publish
        self._api.subscribe(self._publish_callback)

    @property
    def id(self) -> str:
        return self._port

    @property
    def type(self) -> str:
        return "OpenThermGateway (via serial)"

    @property
    def active(self) -> bool:
        return bool(self.get(DATA_MASTER_CH_ENABLED) or False)

    @property
    def hot_water_active(self) -> bool:
        return bool(self.get(DATA_SLAVE_DHW_ACTIVE) or False)

    @property
    def supports_hot_water_management(self) -> bool:
        return True

    @property
    def fault_active(self) -> Optional[bool]:
        if (fault := self.get(DATA_SLAVE_FAULT_IND)) is None:
            return None

        return bool(fault)

    @property
    def fault_code(self) -> Optional[int]:
        if (code := self.get(DATA_SLAVE_OEM_FAULT)) is None:
            return None

        return int(code)

    @property
    def hot_water_enabled(self) -> Optional[bool]:
        if (enabled := self.get(DATA_MASTER_DHW_ENABLED)) is None:
            return None

        return bool(enabled)

    @property
    def supports_setpoint_management(self) -> bool:
        return True

    @property
    def supports_hot_water_setpoint_management(self):
        return True

    @property
    def supports_maximum_setpoint_management(self) -> bool:
        return True

    @property
    def supports_relative_modulation(self) -> bool:
        return True

    @property
    def setpoint(self) -> Optional[float]:
        if (setpoint := self.get(DATA_CONTROL_SETPOINT)) is not None:
            return float(setpoint)

        return None

    @property
    def hot_water_setpoint(self) -> Optional[float]:
        if (setpoint := self.get(DATA_DHW_SETPOINT)) is not None:
            return float(setpoint)

        return super().hot_water_setpoint

    @property
    def boiler_temperature(self) -> Optional[float]:
        if (value := self.get(DATA_CH_WATER_TEMP)) is not None:
            return float(value)

        return super().boiler_temperature

    @property
    def return_temperature(self) -> Optional[float]:
        if (value := float_value(self.get(DATA_RETURN_WATER_TEMP))) is not None and value > 0:
            return value

        return super().return_temperature

    @property
    def boiler_pressure(self) -> Optional[float]:
        if (value := self.get(DATA_CH_WATER_PRESS)) is not None:
            return float(value)

        return super().boiler_pressure

    @property
    def minimum_hot_water_setpoint(self) -> float:
        if (setpoint := self.get(DATA_SLAVE_DHW_MIN_SETP)) is not None:
            return float(setpoint)

        return super().minimum_hot_water_setpoint

    @property
    def maximum_hot_water_setpoint(self) -> float:
        if (setpoint := self.get(DATA_SLAVE_DHW_MAX_SETP)) is not None:
            return float(setpoint)

        return super().maximum_hot_water_setpoint

    @property
    def relative_modulation_value(self) -> Optional[float]:
        if (value := self.get(DATA_REL_MOD_LEVEL)) is not None:
            return float(value)

        return super().relative_modulation_value

    @property
    def boiler_capacity(self) -> Optional[float]:
        if (value := self.get(DATA_SLAVE_MAX_CAPACITY)) is not None:
            return float(value)

        return super().boiler_capacity

    @property
    def minimum_relative_modulation_value(self) -> Optional[float]:
        if (value := self.get(DATA_SLAVE_MIN_MOD_LEVEL)) is not None:
            return float(value)

        return super().minimum_relative_modulation_value

    @property
    def maximum_relative_modulation_value(self) -> Optional[float]:
        if (value := self.get(DATA_SLAVE_MAX_RELATIVE_MOD)) is not None:
            return float(value)

        return super().maximum_relative_modulation_value

    @property
    def member_id(self) -> Optional[int]:
        if (value := self.get(DATA_SLAVE_MEMBERID)) is not None:
            return int(value)

        return None

    @property
    def flame_active(self) -> bool:
        return bool(self.get(DATA_SLAVE_FLAME_ON))

    def get(self, key: str) -> Optional[Any]:
        """Get the value for the given `key` from the boiler data."""
        return self.data[BOILER].get(key)

    async def async_connect(self) -> SatSerialCoordinator:
        try:
            await self._api.connect(port=self._port, timeout=5)
        except (asyncio.TimeoutError, ConnectionError, SerialException, IndexError, ValueError) as exception:
            await self._graceful_disconnect()
            raise ConfigEntryNotReady(f"Could not connect to gateway at {self._port}: {exception}") from exception

        return self

    async def async_setup(self) -> None:
        await self.async_connect()

    async def async_will_remove_from_hass(self) -> None:
        if self._publish_callback is not None:
            try:
                self._api.unsubscribe(self._publish_callback)
            except Exception:  # pragma: no cover - best effort cleanup
                _LOGGER.debug("Failed to unsubscribe serial listener", exc_info=True)
            finally:
                self._publish_callback = None

        await self._graceful_disconnect()
        await super().async_will_remove_from_hass()

    async def async_set_control_setpoint(self, value: float) -> None:
        await self._async_send(self._api.set_control_setpoint, value)

        await super().async_set_control_setpoint(value)

    async def async_set_control_hot_water_setpoint(self, value: float) -> None:
        await self._async_send(self._api.set_dhw_setpoint, value)

        await super().async_set_control_hot_water_setpoint(value)

    async def async_set_hot_water_enabled(self, enabled: bool) -> None:
        await self._async_send(self._api.set_hot_water_ovrd, 1 if enabled else 0)

        await super().async_set_hot_water_enabled(enabled)

    async def async_set_control_thermostat_setpoint(self, value: float) -> None:
        await self._async_send(self._api.set_target_temp, value)

        await super().async_set_control_thermostat_setpoint(value)

    async def async_set_heater_state(self, state: HeaterState) -> None:
        await self._async_send(self._api.set_ch_enable_bit, 1 if state == HeaterState.ON else 0)

        await super().async_set_heater_state(state)

    async def async_set_control_max_relative_modulation(self, value: int) -> None:
        await self._async_send(self._api.set_max_relative_mod, value)

        await super().async_set_control_max_relative_modulation(value)

    async def async_set_control_max_setpoint(self, value: float) -> None:
        await self._async_send(self._api.set_max_ch_setpoint, value)

        await super().async_set_control_max_setpoint(value)

    async def _async_release(self) -> None:
        """Hand the boiler back to the thermostat on the gateway."""
        await self._async_send(self._api.set_control_setpoint, 0)
        await self._async_send(self._api.set_max_relative_mod, "-")

    async def _async_send(self, command: Callable[[Any], Awaitable[Any]], value: Any) -> None:
        """Send a command to the gateway, unless SAT is simulating."""
        if self._config.simulation.enabled:
            return

        try:
            await command(value)
        except ValueError as error:
            _LOGGER.warning("Gateway at %s gave an unreadable reply to %s(%s): %r", self._port, command.__name__, value, str(error))

    async def _graceful_disconnect(self) -> None:
        try:
            await self._api.disconnect()
        except Exception:  # pragma: no cover - best effort cleanup
            _LOGGER.debug("Error while disconnecting serial gateway", exc_info=True)
