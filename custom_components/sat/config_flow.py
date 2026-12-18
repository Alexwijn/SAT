"""Adds config flow for SAT."""
import asyncio
import logging
from typing import Any, Optional

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.components import sensor, switch, valve, weather, binary_sensor, climate, input_boolean, input_number, number
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import callback
from homeassistant.helpers import selector, device_registry, entity_registry
from homeassistant.helpers.selector import SelectSelectorMode, SelectOptionDict
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
from homeassistant.helpers.service_info.mqtt import MqttServiceInfo
from pyotgw import OpenThermGateway
from voluptuous import Marker

from . import SatDataUpdateCoordinatorFactory
from .const import *
from .coordinator import SatDataUpdateCoordinator
from .entry_data import SatConfig, SatMode
from .helpers import calculate_default_maximum_setpoint, clamp, snake_case
from .manufacturer import ManufacturerFactory, MANUFACTURERS
from .presets import PRESET_TEMPERATURE_KEYS
from .types import HeatSource, HeatingSystem, HeatingMode, ValveControlMode
from .validators import valid_serial_device

DEFAULT_NAME = "Living Room"
CYCLES_PER_HOUR_LABELS = ["Low", "Normal", "High"]

_LOGGER = logging.getLogger(__name__)


class SatFlowHandler(config_entries.ConfigFlow, domain=DOMAIN):
    """Config flow for SAT."""
    VERSION = 14
    MINOR_VERSION = 0

    def __init__(self):
        """Initialize."""
        self.data = {}
        self.errors = {}
        self.config_entry = None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry):
        return SatOptionsFlowHandler(config_entry)

    async def async_step_user(self, _user_input: Optional[dict[str, Any]] = None):
        """Handle user flow."""
        menu_options = [
            "mosquitto",
            "esphome",
            "serial",
            "switch",
            "entities"
        ]

        if self.show_advanced_options:
            menu_options.append("simulator")

        return self.async_show_menu(step_id="user", menu_options=menu_options)

    async def async_step_dhcp(self, discovery_info: DhcpServiceInfo):
        """Handle dhcp discovery."""
        _LOGGER.debug("Discovered OTGW at [socket://%s]", discovery_info.hostname)
        self.data[CONF_DEVICE] = f"socket://{discovery_info.hostname}:25238"

        # abort if we already have exactly this gateway id/host
        # reload the integration if the host got updated
        await self.async_set_unique_id(discovery_info.hostname)
        self._abort_if_unique_id_configured(updates=self.data)

        return await self.async_step_serial()

    async def async_step_mqtt(self, discovery_info: MqttServiceInfo):
        """Handle mqtt discovery."""
        _LOGGER.debug("Discovered MQTT at [mqtt://%s]", discovery_info.topic)

        # Mapping topic prefixes to handler methods and device IDs
        topic_mapping = (
            (
                "ems-esp/",
                SatMode.MQTT_EMS,
                "ems-esp",
                self.async_step_mosquitto_ems,
            ),
            (
                "OTGW/",
                SatMode.MQTT_OPENTHERM,
                lambda topic: topic[11:],
                self.async_step_mosquitto_opentherm,
            ),
            (
                "otthing/",
                SatMode.MQTT_OTTHING,
                lambda topic: topic[:-len("/state")] if topic.endswith("/state") else topic,
                self.async_step_mosquitto_otthing,
            ),
        )

        # Check for matching prefix and handle appropriately
        for prefix, mode, device_id, step_method in topic_mapping:
            if discovery_info.topic.startswith(prefix):
                resolved_device_id = device_id(discovery_info.topic) if callable(device_id) else device_id

                _LOGGER.debug(
                    "Identified gateway type %s: %s",
                    mode[5:] if mode.startswith("mqtt_") else mode,
                    resolved_device_id,
                )

                self.data[CONF_MODE] = mode

                if mode == SatMode.MQTT_OTTHING:
                    self.data[CONF_MQTT_TOPIC] = resolved_device_id

                self.data[CONF_DEVICE] = resolved_device_id

                # Abort if the gateway is already registered, reload if necessary
                await self.async_set_unique_id(resolved_device_id)
                self._abort_if_unique_id_configured(updates=self.data)

                return await step_method()

        _LOGGER.error("Unsupported MQTT topic format: %s", discovery_info.topic)
        return self.async_abort(reason="unsupported_gateway")

    async def async_step_mosquitto(self, _user_input: Optional[dict[str, Any]] = None):
        """Entry step to select the MQTT mode and branch to a specific setup."""

        if _user_input is not None:
            self.errors = {}
            self.data.update(_user_input)

            if self.data[CONF_MODE] == SatMode.MQTT_OPENTHERM:
                return await self.async_step_mosquitto_opentherm()

            if self.data[CONF_MODE] == SatMode.MQTT_EMS:
                return await self.async_step_mosquitto_ems()

            if self.data[CONF_MODE] == SatMode.MQTT_OTTHING:
                return await self.async_step_mosquitto_otthing()

        return self.async_show_form(
            step_id="mosquitto",
            last_step=False,
            errors=self.errors,
            data_schema=vol.Schema({
                vol.Required(CONF_MODE): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        mode=SelectSelectorMode.DROPDOWN,
                        options=[
                            selector.SelectOptionDict(
                                value=SatMode.MQTT_OPENTHERM,
                                label="OpenTherm Gateway (For advanced boiler control)",
                            ),
                            selector.SelectOptionDict(
                                value=SatMode.MQTT_EMS,
                                label="EMS-ESP (For Bosch, Junkers, Buderus systems)",
                            ),
                            selector.SelectOptionDict(
                                value=SatMode.MQTT_OTTHING,
                                label="OTthing (For OTthing MQTT devices)",
                            ),
                        ]
                    )
                ),
            }),
        )

    async def async_step_mosquitto_opentherm(self, _user_input: Optional[dict[str, Any]] = None):
        """Setup specific to OpenTherm Gateway."""
        if _user_input is not None:
            self.data.update(_user_input)

            return await self.async_step_sensors()

        return self._create_mqtt_form(
            "mosquitto_opentherm",
            "OTGW",
            "otgw-XXXXXXXXXXXX",
            description_placeholders={"example_otgw_topic": "OTGW/ABCDEF"},
        )

    async def async_step_mosquitto_ems(self, _user_input: Optional[dict[str, Any]] = None):
        """Setup specific to EMS-ESP."""
        if _user_input is not None:
            self.data.update(_user_input)
            self.data[CONF_DEVICE] = "ems-esp"

            return await self.async_step_sensors()

        return self._create_mqtt_form(
            "mosquitto_ems",
            "ems-esp",
            description_placeholders={"example_ems_topic": "ems-esp/"},
        )

    async def async_step_mosquitto_otthing(self, _user_input: Optional[dict[str, Any]] = None):
        """Setup specific to OTthing MQTT telemetry."""
        if _user_input is not None:
            self.data.update(_user_input)
            self.data[CONF_MODE] = SatMode.MQTT_OTTHING
            self.data[CONF_DEVICE] = self.data.get(CONF_MQTT_TOPIC)

            return await self.async_step_sensors()

        return self.async_show_form(
            step_id="mosquitto_otthing",
            last_step=False,
            errors=self.errors,
            description_placeholders={"example_otthing_topic": "otthing/31F44C"},
            data_schema=vol.Schema({
                vol.Required(CONF_NAME, default=self.data.get(CONF_NAME, DEFAULT_NAME)): str,
                vol.Required(CONF_MQTT_TOPIC, default=self.data.get(CONF_MQTT_TOPIC)): str,
            }),
        )

    async def async_step_esphome(self, _user_input: Optional[dict[str, Any]] = None):
        if _user_input is not None:
            self.data.update(_user_input)
            self.data[CONF_MODE] = SatMode.ESPHOME

            device = device_registry.async_get(self.hass).async_get(_user_input[CONF_DEVICE])

            if device is not None:
                for entry_id in device.config_entries:
                    entry = self.hass.config_entries.async_get_entry(entry_id)
                    if entry and entry.domain == "esphome":
                        self.data[CONF_DEVICE] = entry_id
                        break
                else:
                    self.errors["base"] = "esphome_entry_not_found"
                    return await self.async_step_esphome()
            else:
                self.errors["base"] = "device_not_found"
                return await self.async_step_esphome()

            return await self.async_step_sensors()

        return self.async_show_form(
            step_id="esphome",
            last_step=False,
            data_schema=vol.Schema({
                vol.Required(CONF_NAME, default=DEFAULT_NAME): str,
                vol.Required(CONF_DEVICE, default=self.data.get(CONF_DEVICE)): selector.DeviceSelector(
                    selector.DeviceSelectorConfig(integration="esphome")
                ),
            }),
        )

    async def async_step_serial(self, _user_input: Optional[dict[str, Any]] = None):
        if _user_input is not None:
            self.errors = {}
            self.data.update(_user_input)
            self.data[CONF_MODE] = SatMode.SERIAL

            if not valid_serial_device(self.data[CONF_DEVICE]):
                self.errors["base"] = "invalid_device"
                return await self.async_step_serial()

            gateway = OpenThermGateway()

            try:
                connected = await asyncio.wait_for(gateway.connection.connect(port=self.data[CONF_DEVICE]), timeout=5)
            except asyncio.TimeoutError:
                connected = False

            if not connected:
                self.errors["base"] = "connection"
                return await self.async_step_serial()

            await gateway.disconnect()
            return await self.async_step_sensors()

        return self.async_show_form(
            step_id="serial",
            last_step=False,
            errors=self.errors,
            description_placeholders={"example_socket": "socket://otgw.local:25238"},
            data_schema=vol.Schema({
                vol.Required(CONF_NAME, default=DEFAULT_NAME): str,
                vol.Required(CONF_DEVICE, default=self.data.get(CONF_DEVICE, "socket://otgw.local:25238")): str,
            }),
        )

    async def async_step_switch(self, _user_input: Optional[dict[str, Any]] = None):
        if _user_input is not None:
            self.data.update(_user_input)
            self.data[CONF_MODE] = SatMode.SWITCH

            return await self.async_step_sensors()

        return self.async_show_form(
            step_id="switch",
            last_step=False,
            errors=self.errors,
            data_schema=vol.Schema({
                vol.Required(CONF_NAME, default=DEFAULT_NAME): str,
                vol.Required(CONF_DEVICE): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=[switch.DOMAIN, valve.DOMAIN, input_boolean.DOMAIN])
                ),
                vol.Required(CONF_MINIMUM_SETPOINT, default=50): selector.NumberSelector(
                    selector.NumberSelectorConfig(min=10, max=100, step=1)
                )
            }),
        )

    async def async_step_entities(self, _user_input: Optional[dict[str, Any]] = None):
        schema = self._create_entities_schema()
        errors = {}

        if _user_input is not None:
            self.data[CONF_MODE] = SatMode.ENTITIES
            self.data.update({str(key): _user_input.get(str(key)) for key in schema.schema})

            if not (errors := self._entities_errors()):
                if self.data[CONF_SETPOINT_ENTITY_ID] is not None:
                    self.data.pop(CONF_MINIMUM_SETPOINT)

                if self.config_entry is None:
                    self.data[CONF_DEVICE] = self.data[CONF_SETPOINT_ENTITY_ID] or self.data[CONF_HEATER_ENTITY_ID]

                return await self.async_step_sensors()

        return self.async_show_form(
            step_id="entities",
            last_step=False,
            errors=errors,
            data_schema=self.add_suggested_values_to_schema(schema, self.data),
        )

    async def async_step_simulator(self, _user_input: Optional[dict[str, Any]] = None):
        if _user_input is not None:
            self.data.update(_user_input)
            self.data[CONF_MODE] = SatMode.SIMULATOR
            self.data[CONF_DEVICE] = f"{SatMode.SIMULATOR}_{snake_case(_user_input.get(CONF_NAME))}"

            return await self.async_step_sensors()

        return self.async_show_form(
            step_id="simulator",
            last_step=False,
            errors=self.errors,
            data_schema=vol.Schema({
                vol.Required(CONF_NAME, default=DEFAULT_NAME): str,
                vol.Required(
                    CONF_SIMULATED_HEATING,
                    default=OPTIONS_DEFAULTS[CONF_SIMULATED_HEATING],
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(min=1, max=100, step=1)
                ),
                vol.Required(
                    CONF_SIMULATED_COOLING,
                    default=OPTIONS_DEFAULTS[CONF_SIMULATED_COOLING],
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(min=1, max=100, step=1)
                ),
                vol.Required(
                    CONF_MINIMUM_SETPOINT,
                    default=OPTIONS_DEFAULTS[CONF_MINIMUM_SETPOINT],
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(min=10, max=100, step=1)
                ),
                vol.Required(
                    CONF_SIMULATED_WARMING_UP,
                    default=OPTIONS_DEFAULTS[CONF_SIMULATED_WARMING_UP],
                ): selector.TimeSelector()
            }),
        )

    async def async_step_reconfigure(self, _user_input: Optional[dict[str, Any]] = None):
        self.config_entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        self.data = self.config_entry.data.copy()

        if self.data[CONF_MODE] == SatMode.ENTITIES:
            return await self.async_step_entities()

        return await self.async_step_sensors()

    async def async_step_sensors(self, _user_input: Optional[dict[str, Any]] = None):
        if self.config_entry is None:
            await self.async_set_unique_id(self.data[CONF_DEVICE], raise_on_progress=False)
            self._abort_if_unique_id_configured()

        if _user_input is not None:
            self.data.update(_user_input)

            if _user_input.get(CONF_INSIDE_SENSOR_ENTITY_ID) is None:
                self.data[CONF_INSIDE_SENSOR_ENTITY_ID] = None

            if _user_input.get(CONF_HUMIDITY_SENSOR_ENTITY_ID) is None:
                self.data[CONF_HUMIDITY_SENSOR_ENTITY_ID] = None

            if _user_input.get(CONF_WIND_SENSOR_ENTITY_ID) is None:
                self.data[CONF_WIND_SENSOR_ENTITY_ID] = []

            return await self.async_step_heating_system()

        return self.async_show_form(
            last_step=False,
            step_id="sensors",
            data_schema=self.add_suggested_values_to_schema(vol.Schema({
                vol.Optional(CONF_INSIDE_SENSOR_ENTITY_ID): selector.EntitySelector(
                    selector.EntitySelectorConfig(
                        domain=sensor.DOMAIN,
                        device_class=[sensor.SensorDeviceClass.TEMPERATURE],
                    )
                ),
                vol.Required(CONF_OUTSIDE_SENSOR_ENTITY_ID): selector.EntitySelector(
                    selector.EntitySelectorConfig(
                        domain=[sensor.DOMAIN, weather.DOMAIN],
                        multiple=True,
                    )
                ),
                vol.Optional(CONF_HUMIDITY_SENSOR_ENTITY_ID): selector.EntitySelector(
                    selector.EntitySelectorConfig(
                        domain=sensor.DOMAIN,
                        device_class=[sensor.SensorDeviceClass.HUMIDITY],
                    )
                ),
                vol.Optional(CONF_WIND_SENSOR_ENTITY_ID): selector.EntitySelector(
                    selector.EntitySelectorConfig(
                        multiple=True,
                        filter=[
                            selector.EntityFilterSelectorConfig(domain=weather.DOMAIN),
                            selector.EntityFilterSelectorConfig(domain=sensor.DOMAIN, device_class=sensor.SensorDeviceClass.WIND_SPEED),
                        ],
                    )
                ),
            }), self.data),
        )

    async def async_step_heating_system(self, _user_input: Optional[dict[str, Any]] = None):
        if _user_input is not None:
            self.data.update(_user_input)

            return await self.async_step_areas()

        return self.async_show_form(
            last_step=False,
            step_id="heating_system",
            data_schema=vol.Schema({
                vol.Required(
                    CONF_HEAT_SOURCE,
                    default=self.data.get(CONF_HEAT_SOURCE, HeatSource.BOILER),
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[
                            SelectOptionDict(
                                value=HeatSource.BOILER,
                                label="Boiler",
                            ),
                            SelectOptionDict(
                                value=HeatSource.HEAT_PUMP,
                                label="Heat Pump",
                            ),
                        ]
                    )
                ),
                vol.Required(
                    CONF_HEATING_SYSTEM,
                    default=self.data.get(CONF_HEATING_SYSTEM, OPTIONS_DEFAULTS[CONF_HEATING_SYSTEM]),
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[
                            SelectOptionDict(
                                value=HeatingSystem.RADIATORS,
                                label="Radiators",
                            ),
                            SelectOptionDict(
                                value=HeatingSystem.UNDERFLOOR,
                                label="Underfloor",
                            ),
                        ]
                    )
                )
            })
        )

    async def async_step_areas(self, _user_input: Optional[dict[str, Any]] = None):
        errors = {}

        if _user_input is not None:
            self.data.update(_user_input)

            if _user_input.get(CONF_THERMOSTAT) is None:
                self.data[CONF_THERMOSTAT] = None

            if self.data.get(CONF_INSIDE_SENSOR_ENTITY_ID) is None and not self.data.get(CONF_ROOMS):
                errors[CONF_ROOMS] = "rooms_required"
            else:
                return await self.async_step_automatic_gains()

        return self.async_show_form(
            last_step=False,
            step_id="areas",
            errors=errors,
            data_schema=self.add_suggested_values_to_schema(vol.Schema({
                vol.Optional(CONF_THERMOSTAT): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=climate.DOMAIN)
                ),
                vol.Optional(CONF_RADIATORS): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=climate.DOMAIN, multiple=True)
                ),
                vol.Optional(CONF_ROOMS): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=climate.DOMAIN, multiple=True)
                ),
            }), self.data)
        )

    async def async_step_automatic_gains(self, _user_input: Optional[dict[str, Any]] = None):
        if _user_input is not None:
            self.data.update(_user_input)

            if not self.data[CONF_AUTOMATIC_GAINS]:
                return await self.async_step_pid_controller()

            if self.data[CONF_MODE] == SatMode.SIMULATOR:
                return await self.async_step_finish()

            return await self.async_step_manufacturer()

        return self.async_show_form(
            last_step=False,
            step_id="automatic_gains",
            data_schema=vol.Schema({vol.Required(CONF_AUTOMATIC_GAINS, default=True): bool})
        )

    async def async_step_pid_controller(self, _user_input: Optional[dict[str, Any]] = None):
        self.data[CONF_AUTOMATIC_GAINS] = False

        if _user_input is not None:
            self.data.update(_user_input)

            if self.data[CONF_MODE] == SatMode.SIMULATOR:
                return await self.async_step_finish()

            return await self.async_step_manufacturer()

        return self.async_show_form(
            last_step=False,
            step_id="pid_controller",
            data_schema=vol.Schema({
                vol.Required(
                    CONF_PROPORTIONAL,
                    default=self.data.get(CONF_PROPORTIONAL, OPTIONS_DEFAULTS[CONF_PROPORTIONAL]),
                ): str,
                vol.Required(
                    CONF_INTEGRAL,
                    default=self.data.get(CONF_INTEGRAL, OPTIONS_DEFAULTS[CONF_INTEGRAL]),
                ): str,
                vol.Required(
                    CONF_DERIVATIVE,
                    default=self.data.get(CONF_DERIVATIVE, OPTIONS_DEFAULTS[CONF_DERIVATIVE]),
                ): str
            })
        )

    async def async_step_manufacturer(self, _user_input: Optional[dict[str, Any]] = None):
        if _user_input is not None:
            self.data.update(_user_input)
            return await self.async_step_finish()

        coordinator = await self.async_create_coordinator()
        await coordinator.async_setup()

        try:
            manufacturers = ManufacturerFactory.resolve_by_member_id(coordinator.member_id)
            default_manufacturer = type(manufacturers[0]).__name__ if len(manufacturers) > 0 else None
        finally:
            await coordinator.async_will_remove_from_hass()

        options = []
        for name in MANUFACTURERS:
            manufacturer = ManufacturerFactory.resolve_by_name(name)
            options.append({"value": name, "label": manufacturer.friendly_name})

        if default_manufacturer is not None:
            manufacturer_marker = vol.Required(CONF_MANUFACTURER, default=default_manufacturer)
        else:
            manufacturer_marker = vol.Required(CONF_MANUFACTURER)

        return self.async_show_form(
            last_step=True,
            step_id="manufacturer",
            data_schema=vol.Schema({
                manufacturer_marker: selector.SelectSelector(
                    selector.SelectSelectorConfig(options=options)
                )
            })
        )

    async def async_step_finish(self, _user_input: Optional[dict[str, Any]] = None):
        if self.config_entry is not None:
            return self.async_update_reload_and_abort(
                data=self.data,
                entry=self.config_entry,
                title=self.data[CONF_NAME],
                reason="reconfigure_successful",
            )

        return self.async_create_entry(
            title=self.data[CONF_NAME],
            data=self.data
        )

    async def async_create_coordinator(self) -> SatDataUpdateCoordinator:
        """Resolve the coordinator by using the factory according to the mode"""
        config = SatConfig(entry_id="config_flow", data=self.data, options=OPTIONS_DEFAULTS)
        return SatDataUpdateCoordinatorFactory().resolve(
            hass=self.hass, config=config
        )

    def _entities_errors(self) -> dict[str, str]:
        """Return what the mapped entities lack for the boiler to be controlled."""
        if self.data[CONF_SETPOINT_ENTITY_ID] is None:
            return {} if self.data[CONF_HEATER_ENTITY_ID] is not None else {"base": "heater_or_setpoint_required"}

        return {key: "required_with_setpoint" for key in (CONF_FLAME_ENTITY_ID, CONF_FLOW_TEMPERATURE_ENTITY_ID) if self.data[key] is None}

    @staticmethod
    def _create_entities_schema() -> vol.Schema:
        """Create the form that maps entities to what a boiler reports and accepts."""
        sensors = selector.EntitySelector(selector.EntitySelectorConfig(domain=sensor.DOMAIN))
        binary_sensors = selector.EntitySelector(selector.EntitySelectorConfig(domain=binary_sensor.DOMAIN))
        numbers = selector.EntitySelector(selector.EntitySelectorConfig(domain=[number.DOMAIN, input_number.DOMAIN]))
        switches = selector.EntitySelector(selector.EntitySelectorConfig(domain=[switch.DOMAIN, input_boolean.DOMAIN]))
        heaters = selector.EntitySelector(selector.EntitySelectorConfig(domain=[switch.DOMAIN, valve.DOMAIN, input_boolean.DOMAIN]))
        pressures = selector.EntitySelector(selector.EntitySelectorConfig(domain=sensor.DOMAIN, device_class=[sensor.SensorDeviceClass.PRESSURE]))
        temperatures = selector.EntitySelector(selector.EntitySelectorConfig(domain=sensor.DOMAIN, device_class=[sensor.SensorDeviceClass.TEMPERATURE]))

        return vol.Schema({
            vol.Required(CONF_NAME, default=DEFAULT_NAME): str,
            vol.Optional(CONF_HEATER_ENTITY_ID): heaters,
            vol.Optional(CONF_SETPOINT_ENTITY_ID): numbers,
            vol.Optional(CONF_FLAME_ENTITY_ID): binary_sensors,
            vol.Optional(CONF_FLOW_TEMPERATURE_ENTITY_ID): temperatures,
            vol.Optional(CONF_RETURN_TEMPERATURE_ENTITY_ID): temperatures,
            vol.Optional(CONF_RELATIVE_MODULATION_ENTITY_ID): sensors,
            vol.Optional(CONF_MAXIMUM_RELATIVE_MODULATION_ENTITY_ID): numbers,
            vol.Optional(CONF_MAXIMUM_SETPOINT_ENTITY_ID): numbers,
            vol.Optional(CONF_PRESSURE_ENTITY_ID): pressures,
            vol.Optional(CONF_HOT_WATER_ACTIVE_ENTITY_ID): binary_sensors,
            vol.Optional(CONF_HOT_WATER_ENABLED_ENTITY_ID): switches,
            vol.Optional(CONF_HOT_WATER_SETPOINT_ENTITY_ID): numbers,
            vol.Optional(CONF_FAULT_ENTITY_ID): binary_sensors,
            vol.Optional(CONF_FAULT_CODE_ENTITY_ID): sensors,
            vol.Required(CONF_MINIMUM_SETPOINT, default=50): selector.NumberSelector(
                selector.NumberSelectorConfig(min=10, max=100, step=1)
            ),
        })

    def _create_mqtt_form(self, step_id: str, default_topic: Optional[str] = None, default_device: Optional[str] = None, description_placeholders: Optional[dict[str, str]] = None):
        """Create a common MQTT configuration form."""
        schema = {vol.Required(CONF_NAME, default=DEFAULT_NAME): str}

        if default_topic and not self.data.get(CONF_MQTT_TOPIC):
            schema[vol.Required(CONF_MQTT_TOPIC, default=default_topic)] = str

        if default_device and not self.data.get(CONF_DEVICE):
            schema[vol.Required(CONF_DEVICE, default=default_device)] = str

        return self.async_show_form(
            step_id=step_id,
            last_step=False,
            description_placeholders=description_placeholders,
            data_schema=vol.Schema(schema),
        )


class SatOptionsFlowHandler(config_entries.OptionsFlow):
    """Config flow options handler."""

    def __init__(self, config_entry: ConfigEntry):
        self._config_entry = config_entry
        self._options = dict(config_entry.options)
        self._room: Optional[str] = None

    @property
    def _rooms_only(self) -> bool:
        return self._config_entry.data.get(CONF_INSIDE_SENSOR_ENTITY_ID) is None

    async def async_step_init(self, _user_input: Optional[dict[str, Any]] = None):
        menu_options = ["general", "presets", "system_configuration"]

        if len(self._config_entry.data.get(CONF_ROOMS) or []) > 0:
            menu_options.insert(2, "room_presets")

        if self._config_entry.data.get(CONF_ROOMS) or self._config_entry.data.get(CONF_RADIATORS):
            menu_options.insert(menu_options.index("system_configuration"), "room_sensors")

        if self.show_advanced_options:
            menu_options.append("advanced")

        return self.async_show_menu(
            step_id="init",
            menu_options=menu_options
        )

    async def async_step_general(self, _user_input: Optional[dict[str, Any]] = None):
        if _user_input is not None:
            return await self.update_options(_user_input)

        schema = {}
        options = await self.get_options()

        heating_system = SatConfig(entry_id=self._config_entry.entry_id, data=self._config_entry.data, options=options).heating_system
        default_maximum_setpoint = calculate_default_maximum_setpoint(heating_system)
        maximum_setpoint = min(float(options.get(CONF_MAXIMUM_SETPOINT, default_maximum_setpoint)), heating_system.maximum_setpoint)

        if len(self._config_entry.data.get(CONF_ROOMS, [])) > 0 and not self._rooms_only:
            schema[vol.Required(CONF_HEATING_MODE, default=str(options[CONF_HEATING_MODE]))] = selector.SelectSelector(
                selector.SelectSelectorConfig(mode=SelectSelectorMode.DROPDOWN, options=[
                    selector.SelectOptionDict(value=HeatingMode.COMFORT, label="Comfort"),
                    selector.SelectOptionDict(value=HeatingMode.ECO, label="Eco"),
                ])
            )

        schema[vol.Required(CONF_MAXIMUM_SETPOINT, default=maximum_setpoint)] = selector.NumberSelector(
            selector.NumberSelectorConfig(min=10, max=heating_system.maximum_setpoint, step=1, unit_of_measurement="°C")
        )

        schema[vol.Required(CONF_HEATING_CURVE_COEFFICIENT, default=options[CONF_HEATING_CURVE_COEFFICIENT])] = selector.NumberSelector(
            selector.NumberSelectorConfig(min=0.1, max=12, step=0.1)
        )

        if not options[CONF_AUTOMATIC_GAINS]:
            schema[vol.Required(CONF_PROPORTIONAL, default=options[CONF_PROPORTIONAL])] = str
            schema[vol.Required(CONF_INTEGRAL, default=options[CONF_INTEGRAL])] = str
            schema[vol.Required(CONF_DERIVATIVE, default=options[CONF_DERIVATIVE])] = str

        entities = entity_registry.async_get(self.hass)
        window_id = entities.async_get_entity_id(binary_sensor.DOMAIN, DOMAIN, f"{self.config_entry.entry_id}-window-sensor")

        schema[vol.Optional(CONF_WINDOW_SENSORS, default=options[CONF_WINDOW_SENSORS])] = selector.EntitySelector(
            selector.EntitySelectorConfig(
                multiple=True,
                domain=binary_sensor.DOMAIN,
                exclude_entities=[window_id] if window_id else [],
                device_class=[
                    binary_sensor.BinarySensorDeviceClass.DOOR,
                    binary_sensor.BinarySensorDeviceClass.WINDOW,
                    binary_sensor.BinarySensorDeviceClass.GARAGE_DOOR
                ]
            )
        )

        schema[vol.Required(CONF_WINDOW_DROP_DETECTION, default=options[CONF_WINDOW_DROP_DETECTION])] = bool

        return self.async_show_form(step_id="general", data_schema=vol.Schema(schema))

    async def async_step_presets(self, _user_input: Optional[dict[str, Any]] = None):
        if _user_input is not None:
            return await self.update_options(_user_input)

        options = await self.get_options()
        schema_entries: list[tuple[Marker, Any]] = [
            (
                vol.Required(CONF_HOME_TEMPERATURE, default=options[CONF_HOME_TEMPERATURE]),
                selector.NumberSelector(selector.NumberSelectorConfig(min=5, max=35, step=0.5, unit_of_measurement="°C")),
            ),
            (
                vol.Required(CONF_COMFORT_TEMPERATURE, default=options[CONF_COMFORT_TEMPERATURE]),
                selector.NumberSelector(selector.NumberSelectorConfig(min=5, max=35, step=0.5, unit_of_measurement="°C")),
            ),
            (
                vol.Required(CONF_SLEEP_TEMPERATURE, default=options[CONF_SLEEP_TEMPERATURE]),
                selector.NumberSelector(selector.NumberSelectorConfig(min=5, max=35, step=0.5, unit_of_measurement="°C")),
            ),
            (
                vol.Required(CONF_AWAY_TEMPERATURE, default=options[CONF_AWAY_TEMPERATURE]),
                selector.NumberSelector(selector.NumberSelectorConfig(min=5, max=35, step=0.5, unit_of_measurement="°C")),
            ),
            (
                vol.Required(CONF_ACTIVITY_TEMPERATURE, default=options[CONF_ACTIVITY_TEMPERATURE]),
                selector.NumberSelector(selector.NumberSelectorConfig(min=5, max=35, step=0.5, unit_of_measurement="°C")),
            ),
        ]

        if not self._rooms_only:
            schema_entries.append((vol.Required(CONF_SYNC_CLIMATES_WITH_PRESET, default=options[CONF_SYNC_CLIMATES_WITH_PRESET]), bool))
            schema_entries.append((vol.Required(CONF_PUSH_SETPOINT_TO_THERMOSTAT, default=options[CONF_PUSH_SETPOINT_TO_THERMOSTAT]), bool))

        return self.async_show_form(
            step_id="presets",
            data_schema=vol.Schema({key: value for key, value in schema_entries})
        )

    async def async_step_room_presets(self, _user_input: Optional[dict[str, Any]] = None):
        if _user_input is not None:
            self._room = _user_input[CONF_ROOM]
            return await self.async_step_room_preset()

        rooms = self._config_entry.data.get(CONF_ROOMS) or []

        return self.async_show_form(
            step_id="room_presets",
            data_schema=vol.Schema({
                vol.Required(CONF_ROOM): selector.SelectSelector(selector.SelectSelectorConfig(
                    mode=SelectSelectorMode.DROPDOWN,
                    options=[selector.SelectOptionDict(value=room, label=self._room_name(room)) for room in rooms],
                )),
            }),
        )

    async def async_step_room_preset(self, _user_input: Optional[dict[str, Any]] = None):
        options = await self.get_options()
        room_presets = {room: dict(settings or {}) for room, settings in (options.get(CONF_ROOM_PRESETS) or {}).items()}

        if _user_input is not None:
            own = set(_user_input.get(CONF_ROOM_PRESET_OWN) or [])

            room_presets[self._room] = {
                CONF_ROOM_PRESET_FIXED: bool(_user_input.get(CONF_ROOM_PRESET_FIXED)),
                CONF_ROOM_PRESET_TEMPERATURES: {
                    preset: float(_user_input[key]) for preset, key in PRESET_TEMPERATURE_KEYS.items() if preset in own and _user_input.get(key) is not None
                },
            }

            return await self.update_options({CONF_ROOM_PRESETS: room_presets})

        current = room_presets.get(self._room) or {}
        temperatures = current.get(CONF_ROOM_PRESET_TEMPERATURES) or {}

        defaults = {preset: temperatures.get(preset, float(options[key])) for preset, key in PRESET_TEMPERATURE_KEYS.items()}

        schema = {
            vol.Required(CONF_ROOM_PRESET_FIXED, default=bool(current.get(CONF_ROOM_PRESET_FIXED))): bool,
            vol.Required(CONF_ROOM_PRESET_OWN, default=[preset for preset in PRESET_TEMPERATURE_KEYS if preset in temperatures]): selector.SelectSelector(
                selector.SelectSelectorConfig(multiple=True, mode=SelectSelectorMode.LIST, translation_key="room_preset", options=list(PRESET_TEMPERATURE_KEYS))
            ),
        }

        for preset, key in PRESET_TEMPERATURE_KEYS.items():
            schema[vol.Required(key, default=defaults[preset])] = selector.NumberSelector(selector.NumberSelectorConfig(min=5, max=35, step=0.5, unit_of_measurement="°C"))

        return self.async_show_form(
            step_id="room_preset",
            data_schema=vol.Schema(schema),
            description_placeholders={"room": self._room_name(self._room)},
        )

    async def async_step_room_sensors(self, _user_input: Optional[dict[str, Any]] = None):
        labels = self._room_labels()

        if _user_input is not None:
            return await self.update_options({CONF_ROOM_SENSORS: {climate_id: _user_input[label] for label, climate_id in labels.items() if _user_input.get(label)}})

        sensors = (await self.get_options()).get(CONF_ROOM_SENSORS) or {}

        return self.async_show_form(
            step_id="room_sensors",
            data_schema=vol.Schema({
                vol.Optional(label, description={"suggested_value": sensors.get(climate_id)}): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=sensor.DOMAIN, device_class=sensor.SensorDeviceClass.TEMPERATURE)
                )
                for label, climate_id in labels.items()
            }),
        )

    def _room_labels(self) -> dict[str, str]:
        """Return the climate entities of the radiators and rooms, by the name each is listed under."""
        climates = list(dict.fromkeys([*(self._config_entry.data.get(CONF_RADIATORS) or []), *(self._config_entry.data.get(CONF_ROOMS) or [])]))
        names = [self._room_name(climate_id) for climate_id in climates]

        return {(name if names.count(name) == 1 else f"{name} ({climate_id})"): climate_id for name, climate_id in zip(names, climates)}

    def _room_name(self, entity_id: str) -> str:
        state = self.hass.states.get(entity_id)

        return state.name if state is not None else entity_id


    async def async_step_system_configuration(self, _user_input: Optional[dict[str, Any]] = None):
        if _user_input is not None:
            return await self.update_options(_user_input)

        options = await self.get_options()

        schema_entries: list[tuple[Marker, Any]] = []

        config = SatConfig(entry_id=self._config_entry.entry_id, data=self._config_entry.data, options=options)
        choices = config.heating_system.cycles_per_hour_choices
        highest_cycles_per_hour = config.heat_source.highest_cycles_per_hour_choice
        lowest_cycles_per_hour = highest_cycles_per_hour - choices + 1
        cycles_per_hour = int(clamp(int(options[CONF_CYCLES_PER_HOUR]), lowest_cycles_per_hour, highest_cycles_per_hour))

        schema_entries.append((
            vol.Required(CONF_CYCLES_PER_HOUR, default=str(cycles_per_hour)),
            selector.SelectSelector(selector.SelectSelectorConfig(mode=SelectSelectorMode.DROPDOWN, options=[
                selector.SelectOptionDict(value=str(lowest_cycles_per_hour + index), label=f"{label} ({lowest_cycles_per_hour + index}x per hour)")
                for index, label in enumerate(CYCLES_PER_HOUR_LABELS[-choices:])
            ])),
        ))

        schema_entries.append((vol.Required(CONF_SYNC_CLIMATES_WITH_MODE, default=options[CONF_SYNC_CLIMATES_WITH_MODE]), bool))
        schema_entries.append((vol.Required(CONF_SENSOR_MAX_VALUE_AGE, default=options[CONF_SENSOR_MAX_VALUE_AGE]), selector.TimeSelector()))

        schema_entries.append((vol.Required(CONF_WINDOW_MINIMUM_OPEN_TIME, default=options[CONF_WINDOW_MINIMUM_OPEN_TIME]), selector.TimeSelector()))
        schema_entries.append((vol.Required(CONF_WINDOW_MINIMUM_CLOSED_TIME, default=options[CONF_WINDOW_MINIMUM_CLOSED_TIME]), selector.TimeSelector()))
        schema_entries.append((
            vol.Required(CONF_FROST_PROTECTION_TEMPERATURE, default=options[CONF_FROST_PROTECTION_TEMPERATURE]),
            selector.NumberSelector(selector.NumberSelectorConfig(min=0, max=10, step=0.5, unit_of_measurement="°C")),
        ))

        return self.async_show_form(
            step_id="system_configuration",
            data_schema=vol.Schema({key: value for key, value in schema_entries})
        )

    async def async_step_advanced(self, _user_input: Optional[dict[str, Any]] = None):
        if _user_input is not None:
            return await self.update_options(_user_input)

        options = await self.get_options()
        schema_entries: list[tuple[Marker, Any]] = [
            (vol.Required(CONF_SIMULATION, default=options[CONF_SIMULATION]), bool),
            (vol.Required(CONF_ERROR_MONITORING, default=options[CONF_ERROR_MONITORING]), bool),
        ]

        if not self._rooms_only:
            schema_entries.append((vol.Required(CONF_THERMAL_COMFORT, default=options[CONF_THERMAL_COMFORT]), bool))

        schema_entries.append((vol.Required(CONF_RESIDUAL_HEAT_COMPENSATION, default=options[CONF_RESIDUAL_HEAT_COMPENSATION]), bool))

        if self._config_entry.data.get(CONF_ROOMS) or self._config_entry.data.get(CONF_RADIATORS):
            schema_entries.append((
                vol.Required(CONF_VALVE_CONTROL, default=str(options[CONF_VALVE_CONTROL])),
                selector.SelectSelector(selector.SelectSelectorConfig(
                    mode=SelectSelectorMode.DROPDOWN,
                    translation_key=CONF_VALVE_CONTROL,
                    options=[ValveControlMode.OFF, ValveControlMode.TEMPERATURE, ValveControlMode.STEERING, ValveControlMode.OPENING],
                )),
            ))

        schema_entries.append((vol.Required(CONF_SOLAR_GAIN_COMPENSATION, default=options[CONF_SOLAR_GAIN_COMPENSATION]), bool))
        schema_entries.append((vol.Required(CONF_SOLAR_GAIN_FREEZE_INTEGRAL, default=options[CONF_SOLAR_GAIN_FREEZE_INTEGRAL]), bool))

        supports_modulation = self._config_entry.data.get(CONF_MODE) in [SatMode.MQTT_OPENTHERM, SatMode.SERIAL, SatMode.SIMULATOR]
        if supports_modulation or self._config_entry.data.get(CONF_SETPOINT_ENTITY_ID) is not None:
            schema_entries.append((vol.Required(CONF_FORCE_PULSE_WIDTH_MODULATION, default=options[CONF_FORCE_PULSE_WIDTH_MODULATION]), bool))

        if not self._rooms_only:
            schema_entries.append((
                vol.Required(CONF_TARGET_TEMPERATURE_STEP, default=options[CONF_TARGET_TEMPERATURE_STEP]),
                selector.NumberSelector(selector.NumberSelectorConfig(min=0.1, max=1, step=0.05)),
            ))
        schema_entries.append((
            vol.Required(CONF_CLIMATE_VALVE_OFFSET, default=options[CONF_CLIMATE_VALVE_OFFSET]),
            selector.NumberSelector(selector.NumberSelectorConfig(min=-1, max=1, step=0.1)),
        ))
        schema_entries.append((
            vol.Required(CONF_SOLAR_GAIN_MIN_ELEVATION, default=options[CONF_SOLAR_GAIN_MIN_ELEVATION]),
            selector.NumberSelector(selector.NumberSelectorConfig(min=-10, max=90, step=1, unit_of_measurement="°")),
        ))
        schema_entries.append((
            vol.Required(CONF_SOLAR_GAIN_MIN_RISE_PER_HOUR, default=options[CONF_SOLAR_GAIN_MIN_RISE_PER_HOUR]),
            selector.NumberSelector(selector.NumberSelectorConfig(min=0.0, max=4.0, step=0.1, unit_of_measurement="°C/h")),
        ))
        schema_entries.append((
            vol.Required(CONF_SOLAR_GAIN_SETPOINT_OFFSET_CELSIUS, default=options[CONF_SOLAR_GAIN_SETPOINT_OFFSET_CELSIUS]),
            selector.NumberSelector(selector.NumberSelectorConfig(min=0.0, max=10.0, step=0.1, unit_of_measurement="°C")),
        ))

        if supports_modulation:
            schema_entries.append((
                vol.Required(CONF_MAXIMUM_RELATIVE_MODULATION, default=options[CONF_MAXIMUM_RELATIVE_MODULATION]),
                selector.NumberSelector(selector.NumberSelectorConfig(min=0, max=100, step=1)),
            ))
            schema_entries.append((
                vol.Required(CONF_MINIMUM_CONSUMPTION, default=options[CONF_MINIMUM_CONSUMPTION]),
                selector.NumberSelector(selector.NumberSelectorConfig(min=0, max=8, step=0.1)),
            ))
            schema_entries.append((
                vol.Required(CONF_MAXIMUM_CONSUMPTION, default=options[CONF_MAXIMUM_CONSUMPTION]),
                selector.NumberSelector(selector.NumberSelectorConfig(min=0, max=8, step=0.1)),
            ))
            schema_entries.append((
                vol.Required(CONF_FLAME_OFF_SETPOINT_OFFSET_CELSIUS, default=options[CONF_FLAME_OFF_SETPOINT_OFFSET_CELSIUS]),
                selector.NumberSelector(selector.NumberSelectorConfig(min=0, max=30, step=0.5)),
            ))
            schema_entries.append((
                vol.Required(CONF_MODULATION_SUPPRESSION_DELAY_SECONDS, default=options[CONF_MODULATION_SUPPRESSION_DELAY_SECONDS]),
                selector.NumberSelector(selector.NumberSelectorConfig(min=0, max=120, step=1)),
            ))
            schema_entries.append((
                vol.Required(CONF_MODULATION_SUPPRESSION_OFFSET_CELSIUS, default=options[CONF_MODULATION_SUPPRESSION_OFFSET_CELSIUS]),
                selector.NumberSelector(selector.NumberSelectorConfig(min=0, max=10, step=0.1)),
            ))

        schema_entries.append((
            vol.Required(CONF_FLOW_SETPOINT_OFFSET_CELSIUS, default=options[CONF_FLOW_SETPOINT_OFFSET_CELSIUS]),
            selector.NumberSelector(selector.NumberSelectorConfig(min=0, max=10, step=0.1)),
        ))
        schema_entries.append((
            vol.Required(CONF_MINIMUM_BOILER_PRESSURE, default=options[CONF_MINIMUM_BOILER_PRESSURE]),
            selector.NumberSelector(selector.NumberSelectorConfig(min=0, max=4, step=0.1, unit_of_measurement="bar")),
        ))
        schema_entries.append((
            vol.Required(CONF_MAXIMUM_BOILER_PRESSURE, default=options[CONF_MAXIMUM_BOILER_PRESSURE]),
            selector.NumberSelector(selector.NumberSelectorConfig(min=0, max=4, step=0.1, unit_of_measurement="bar")),
        ))
        schema_entries.append((
            vol.Required(CONF_MAXIMUM_PRESSURE_DROP_RATE, default=options[CONF_MAXIMUM_PRESSURE_DROP_RATE]),
            selector.NumberSelector(selector.NumberSelectorConfig(min=0, max=3, step=0.05, unit_of_measurement="bar/h")),
        ))
        schema_entries.append((
            vol.Required(CONF_PRESSURE_MAX_VALUE_AGE, default=options[CONF_PRESSURE_MAX_VALUE_AGE]), selector.TimeSelector()
        ))

        schema: dict[Marker, Any] = {key: value for key, value in schema_entries}

        return self.async_show_form(
            step_id="advanced",
            data_schema=vol.Schema(schema)
        )

    async def update_options(self, _user_input):
        self._options.update(_user_input)
        return self.async_create_entry(title=self._config_entry.data[CONF_NAME], data=self._options)

    async def get_options(self):
        options = OPTIONS_DEFAULTS.copy()
        options.update(self._options)

        return options
