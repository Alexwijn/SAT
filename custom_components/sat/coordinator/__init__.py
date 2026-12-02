from __future__ import annotations

import asyncio
import logging
from abc import abstractmethod
from typing import Optional

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from ..const import COMMAND_TIMEOUT_SECONDS, DOMAIN, MINIMUM_SETPOINT
from ..device import DeviceCapabilities, DeviceState
from ..entry_data import SatConfig, SatMode
from ..helpers import calculate_default_maximum_setpoint
from ..manufacturer import Manufacturer, ManufacturerFactory
from ..manufacturers.geminox import Geminox
from ..manufacturers.ideal import Ideal
from ..manufacturers.intergas import Intergas
from ..manufacturers.nefit import Nefit
from ..types import HeaterState

_LOGGER: logging.Logger = logging.getLogger(__name__)


class SatData(dict):
    _is_dirty: bool = False

    def __setitem__(self, key, value):
        if self.get(key) != value:
            self._is_dirty = True

        super().__setitem__(key, value)

    def update(self, other: dict, **kwargs):
        for key, value in {**other, **kwargs}.items():
            if self.get(key) != value:
                self._is_dirty = True

            super().__setitem__(key, value)

    def __delitem__(self, key):
        self._is_dirty = True
        super().__delitem__(key)

    def reset_dirty(self):
        self._is_dirty = False

    def is_dirty(self) -> bool:
        return self._is_dirty


class SatDataUpdateCoordinatorFactory:
    @staticmethod
    def resolve(hass: HomeAssistant, config: SatConfig) -> SatDataUpdateCoordinator:
        if config.mode == SatMode.FAKE:
            from .fake import SatFakeCoordinator
            return SatFakeCoordinator(hass=hass, config=config)

        if config.mode == SatMode.SIMULATOR:
            from .simulator import SatSimulatorCoordinator
            return SatSimulatorCoordinator(hass=hass, config=config)

        if config.mode == SatMode.SWITCH:
            from .switch import SatSwitchCoordinator
            return SatSwitchCoordinator(hass=hass, config=config)

        if config.mode == SatMode.ENTITIES:
            from .entities import SatEntitiesCoordinator
            return SatEntitiesCoordinator(hass=hass, config=config)

        if config.mode == SatMode.ESPHOME:
            from .esphome import SatEspHomeCoordinator
            return SatEspHomeCoordinator(hass=hass, config=config)

        if config.mode == SatMode.MQTT_EMS:
            from .mqtt.ems import SatEmsMqttCoordinator
            return SatEmsMqttCoordinator(hass=hass, config=config)

        if config.mode == SatMode.MQTT_OPENTHERM:
            from .mqtt.opentherm import SatOpenThermMqttCoordinator
            return SatOpenThermMqttCoordinator(hass=hass, config=config)

        if config.mode == SatMode.MQTT_OTTHING:
            from .mqtt.otthing import SatOtthingMqttCoordinator
            return SatOtthingMqttCoordinator(hass=hass, config=config)

        if config.mode == SatMode.SERIAL:
            from .serial import SatSerialCoordinator
            return SatSerialCoordinator(hass=hass, config=config)

        raise ValueError(f"Invalid mode[{config.mode}]")


class SatDataUpdateCoordinator(DataUpdateCoordinator):
    def __init__(self, hass: HomeAssistant, config: SatConfig) -> None:
        """Initialize."""
        super().__init__(hass, _LOGGER, name=DOMAIN)
        self.data: SatData = SatData()

        self._hass_notify_debouncer = Debouncer(
            hass=self.hass,
            logger=_LOGGER,
            cooldown=0.2,
            immediate=False,
            function=self.async_update_listeners,
        )

        self._config: SatConfig = config
        self._released: bool = False
        self._requested_setpoint: Optional[float] = None
        self._manufacturer: Optional[Manufacturer] = None

        if self._config.manufacturer is not None:
            self._manufacturer = ManufacturerFactory.resolve_by_name(self._config.manufacturer)

    @property
    @abstractmethod
    def id(self) -> str:
        """Expose the unique device identifier."""
        pass

    @property
    @abstractmethod
    def type(self) -> str:
        """Expose the device backend type."""
        pass

    @property
    def available(self) -> bool:
        """Whether the device can currently be read and commanded."""
        return True

    @property
    def released(self) -> bool:
        """Whether the boiler has been released and not commanded since."""
        return self._released

    @property
    def capabilities(self) -> DeviceCapabilities:
        """Describe setpoint capabilities for this device."""
        return DeviceCapabilities(
            minimum_setpoint=self.minimum_setpoint,
            maximum_setpoint=self.maximum_setpoint_value,
        )

    @property
    def state(self) -> DeviceState:
        """Build a boiler state snapshot from coordinator signals."""
        return DeviceState(
            flame_active=self.flame_active,
            hot_water_active=self.hot_water_active,
            central_heating=self.active,

            setpoint=self.setpoint,
            flow_temperature=self.boiler_temperature,
            return_temperature=self.return_temperature,
            relative_modulation_level=self.relative_modulation_value,
            max_modulation_level=self.maximum_relative_modulation_value,
        )

    @property
    def manufacturer(self) -> Optional[Manufacturer]:
        """Report the detected manufacturer, if any."""
        return self._manufacturer

    @property
    @abstractmethod
    def setpoint(self) -> Optional[float]:
        """Current boiler setpoint reported by the device."""
        pass

    @property
    @abstractmethod
    def active(self) -> bool:
        """Whether the device is actively heating."""
        pass

    @property
    @abstractmethod
    def member_id(self) -> Optional[int]:
        """Member id used to infer manufacturer for some devices."""
        pass

    @property
    def flame_active(self) -> bool:
        """Expose flame activity; defaults to active."""
        return self.active

    @property
    def hot_water_active(self) -> bool:
        """Whether domestic hot water is active."""
        return False

    @property
    def hot_water_setpoint(self) -> Optional[float]:
        """Domestic hot water setpoint, if supported."""
        return None

    @property
    def boiler_temperature(self) -> Optional[float]:
        """Current boiler flow temperature."""
        return None

    @property
    def return_temperature(self) -> Optional[float]:
        """Current boiler return temperature."""
        return None

    @property
    def boiler_pressure(self) -> Optional[float]:
        """Current boiler pressure."""
        return None

    @property
    def minimum_hot_water_setpoint(self) -> float:
        """Minimum supported hot water setpoint."""
        return 30

    @property
    def maximum_hot_water_setpoint(self) -> float:
        """Maximum supported hot water setpoint."""
        return 60

    @property
    def relative_modulation_value(self) -> Optional[float]:
        """Current relative modulation level."""
        return None

    @property
    def minimum_setpoint_value(self) -> Optional[float]:
        """Expose the effective minimum setpoint value."""
        return self.minimum_setpoint

    @property
    def maximum_setpoint_value(self) -> Optional[float]:
        """Expose the effective maximum setpoint value."""
        return self.maximum_setpoint

    @property
    def boiler_capacity(self) -> Optional[float]:
        """Nominal boiler capacity in kW (if available)."""
        return None

    @property
    def minimum_boiler_capacity(self) -> Optional[float]:
        """Minimum boiler capacity at minimum modulation."""
        if (minimum_relative_modulation_value := self.minimum_relative_modulation_value) is None:
            return None

        if (boiler_capacity := self.boiler_capacity) is None:
            return None

        if boiler_capacity == 0:
            return 0

        return boiler_capacity * (minimum_relative_modulation_value / 100)

    @property
    def boiler_power(self) -> Optional[float]:
        """Estimate current boiler power output."""
        if (boiler_capacity := self.boiler_capacity) is None:
            return None

        if (minimum_boiler_capacity := self.minimum_boiler_capacity) is None:
            return None

        if (relative_modulation_value := self.relative_modulation_value) is None:
            return None

        if not self.flame_active:
            return 0

        return minimum_boiler_capacity + ((boiler_capacity - minimum_boiler_capacity) * (relative_modulation_value / 100))

    @property
    def minimum_relative_modulation_value(self) -> Optional[float]:
        """Minimum supported relative modulation value."""
        return None

    @property
    def maximum_relative_modulation_value(self) -> Optional[float]:
        """Maximum supported relative modulation value."""
        return None

    @property
    def minimum_setpoint(self) -> float:
        """Return the minimum setpoint temperature before the device starts to overshoot."""
        return max(self._config.limits.minimum_setpoint, MINIMUM_SETPOINT)

    @property
    def maximum_setpoint(self) -> float:
        """Return the maximum setpoint temperature that the device can support."""
        default_maximum_setpoint = calculate_default_maximum_setpoint(self._config.heating_system)
        maximum_setpoint = self._config.limits.maximum_setpoint

        if maximum_setpoint is None:
            return float(default_maximum_setpoint)

        return float(maximum_setpoint)

    @property
    def supports_setpoint_management(self):
        """Returns whether the device supports setting a boiler setpoint.

        This property is used to determine whether the coordinator can send a setpoint to the device.
        If a device doesn't support setpoint management, the coordinator won't be able to control the temperature.
        """
        return False

    @property
    def supports_hot_water_setpoint_management(self):
        """Returns whether the device supports setting a hot water setpoint.

        This property is used to determine whether the coordinator can send a setpoint to the device.
        If a device doesn't support setpoint management, the coordinator won't be able to control the temperature.
        """
        return False

    @property
    def supports_hot_water_management(self) -> bool:
        """Returns whether the device supports enabling and disabling domestic hot water."""
        return False

    @property
    def fault_active(self) -> Optional[bool]:
        """Return whether the device reports a fault, if known."""
        return None

    @property
    def fault_code(self) -> Optional[int]:
        """Return the OEM fault code reported by the device, if any."""
        return None

    @property
    def hot_water_enabled(self) -> Optional[bool]:
        """Return whether domestic hot water is currently enabled, if known."""
        return None

    @property
    def supports_relative_modulation(self):
        """Returns whether the device supports having relative modulation value.

        This property is used to determine whether the coordinator can retrieve the relative modulation value from the device.
        If a device doesn't support the relative modulation value, the coordinator won't be able to retrieve the value.
        """
        if isinstance(self.manufacturer, (Ideal, Intergas, Geminox, Nefit)):
            return False

        return True

    @property
    def supports_relative_modulation_management(self):
        """Returns whether the device supports setting a relative modulation value.

        This property is used to determine whether the coordinator can send a relative modulation value to the device.
        If a device doesn't support relative modulation management, the coordinator won't be able to control the value.
        """
        return True

    @property
    def supports_maximum_setpoint_management(self):
        """Returns whether the device supports setting a maximum setpoint.

        This property is used to determine whether the coordinator can send a maximum setpoint to the device.
        If a device doesn't support maximum setpoint management, the coordinator won't be able to control the value.
        """
        return False

    async def async_setup(self) -> None:
        """Perform setup when the integration is about to be added to Home Assistant."""
        pass

    async def async_added_to_hass(self, hass: HomeAssistant) -> None:
        """Perform setup when the integration is added to Home Assistant."""
        pass

    async def async_will_remove_from_hass(self) -> None:
        """Run when an entity is removed from hass."""
        self._hass_notify_debouncer.async_cancel()

    async def async_release(self) -> None:
        """Release the boiler once, until it is commanded again, and keep it released."""
        async with asyncio.timeout(COMMAND_TIMEOUT_SECONDS):
            if self._released:
                await self._async_keep_released()
                return

            await self._async_release()

        self._released = self.available

    async def _async_release(self) -> None:
        """Switch heating off, as there is no thermostat to hand the boiler back to."""
        await self.async_set_control_setpoint(MINIMUM_SETPOINT)
        await self.async_set_control_max_relative_modulation(self._config.pwm.maximum_relative_modulation)
        await self.async_set_heater_state(HeaterState.OFF)

    async def _async_keep_released(self) -> None:
        """Refresh the release for devices that forget it when it is not repeated."""

    async def async_control_heating_loop(self, timestamp: float) -> None:
        """Hook for device-specific loop updates."""

        # Backfill manufacturer from member_id when not set (deprecated path).
        if self._manufacturer is None and self.member_id is not None:
            manufacturers = ManufacturerFactory.resolve_by_member_id(self.member_id)
            self._manufacturer = manufacturers[0] if len(manufacturers) > 0 else None

    async def async_set_heater_state(self, state: HeaterState) -> None:
        """Set the state of the device heater."""
        self._released = False
        _LOGGER.info("Set central heater state %s", state)

    async def async_set_control_setpoint(self, value: float) -> None:
        """Control the boiler setpoint temperature for the device."""
        self._released = False
        self._requested_setpoint = value

        if self.supports_setpoint_management:
            _LOGGER.info("Set control boiler setpoint to %.1f°C", value)

    async def async_set_control_hot_water_setpoint(self, value: float) -> None:
        """Control the DHW setpoint temperature for the device."""
        if self.supports_hot_water_setpoint_management:
            _LOGGER.info("Set control hot water setpoint to %.1f°C", value)

    async def async_set_hot_water_enabled(self, enabled: bool) -> None:
        """Control whether the device may heat domestic hot water."""
        if self.supports_hot_water_management:
            _LOGGER.info("Set hot water enabled %s", enabled)

    async def async_set_control_max_setpoint(self, value: float) -> None:
        """Control the maximum setpoint temperature for the device."""
        if self.supports_maximum_setpoint_management:
            _LOGGER.info("Set maximum setpoint to %.1f°C", value)

    async def async_set_control_max_relative_modulation(self, value: int) -> None:
        """Control the maximum relative modulation for the device."""
        if self.supports_relative_modulation_management:
            _LOGGER.info("Set maximum relative modulation to %d%%", value)

    async def async_set_control_thermostat_setpoint(self, value: float) -> None:
        """Control the setpoint temperature for the thermostat."""
        pass

    @callback
    def async_notify_listeners(self, force: bool = True) -> None:
        """Notify listeners that the data has changed."""
        if not force and not self.data.is_dirty():
            return

        if not self._listeners:
            self.data.reset_dirty()
            return

        self.data.reset_dirty()
        self.hass.async_create_task(self._hass_notify_debouncer.async_call())

    @callback
    def async_set_updated_data(self, data: dict) -> None:
        """Update the internal data store with new values."""
        self.data.update(data)
        self.async_notify_listeners(False)


