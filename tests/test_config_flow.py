import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from homeassistant.config_entries import SOURCE_USER
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.sat.config_flow import SatFlowHandler
from custom_components.sat.const import (
    CONF_AUTOMATIC_GAINS,
    CONF_DEVICE,
    CONF_FLAME_ENTITY_ID,
    CONF_FLAME_OFF_SETPOINT_OFFSET_CELSIUS,
    CONF_FLOW_TEMPERATURE_ENTITY_ID,
    CONF_FORCE_PULSE_WIDTH_MODULATION,
    CONF_HEAT_SOURCE,
    CONF_HEATER_ENTITY_ID,
    CONF_HEATING_SYSTEM,
    CONF_INSIDE_SENSOR_ENTITY_ID,
    CONF_MANUFACTURER,
    CONF_MINIMUM_SETPOINT,
    CONF_MODE,
    CONF_MODULATION_SUPPRESSION_DELAY_SECONDS,
    CONF_MODULATION_SUPPRESSION_OFFSET_CELSIUS,
    CONF_NAME,
    CONF_OUTSIDE_SENSOR_ENTITY_ID,
    CONF_OVERSHOOT_PROTECTION,
    CONF_PRESSURE_ENTITY_ID,
    CONF_RESIDUAL_HEAT_COMPENSATION,
    CONF_SETPOINT_ENTITY_ID,
    CONF_WIND_SENSOR_ENTITY_ID,
    DOMAIN,
    OPTIONS_DEFAULTS,
)
from custom_components.sat.entry_data import SatConfig, SatMode
from custom_components.sat.types import HeatSource, HeatingSystem
from tests.const import DEFAULT_USER_DATA, make_config

SENSORS = {CONF_INSIDE_SENSOR_ENTITY_ID: "sensor.inside", CONF_OUTSIDE_SENSOR_ENTITY_ID: ["weather.home"]}

HEATER_ENTITIES = {CONF_NAME: "Test", CONF_HEATER_ENTITY_ID: "switch.boiler_heating", CONF_MINIMUM_SETPOINT: 55}

MODULATING_ENTITIES = {
    CONF_NAME: "Test",
    CONF_MINIMUM_SETPOINT: 50,
    CONF_FLAME_ENTITY_ID: "binary_sensor.boiler_flame",
    CONF_HEATER_ENTITY_ID: "switch.boiler_heating",
    CONF_SETPOINT_ENTITY_ID: "number.boiler_setpoint",
    CONF_FLOW_TEMPERATURE_ENTITY_ID: "sensor.boiler_flow",
}


def _sensors_flow(hass) -> SatFlowHandler:
    flow_handler = SatFlowHandler()
    flow_handler.hass = hass
    flow_handler.config_entry = SimpleNamespace(entry_id="existing")
    flow_handler.data = {**DEFAULT_USER_DATA}

    return flow_handler


async def test_create_coordinator(hass):
    flow_handler = SatFlowHandler()
    flow_handler.data = {
        "name": "Test",
        "mode": SatMode.FAKE,
        "device": "test_device",
    }

    await flow_handler.async_create_coordinator()


async def test_sensors_step_stores_the_wind_sensors(hass):
    flow_handler = _sensors_flow(hass)

    await flow_handler.async_step_sensors({**SENSORS, CONF_WIND_SENSOR_ENTITY_ID: ["sensor.wind_speed", "weather.home"]})

    assert flow_handler.data[CONF_WIND_SENSOR_ENTITY_ID] == ["sensor.wind_speed", "weather.home"]


async def test_sensors_step_clears_removed_wind_sensors(hass):
    flow_handler = _sensors_flow(hass)
    flow_handler.data[CONF_WIND_SENSOR_ENTITY_ID] = ["sensor.wind_speed"]

    await flow_handler.async_step_sensors(SENSORS)

    assert flow_handler.data[CONF_WIND_SENSOR_ENTITY_ID] == []
    assert SatConfig(entry_id="flow", data=flow_handler.data, options=OPTIONS_DEFAULTS).sensors.wind_sensor_entity_id == []


def test_existing_entries_without_wind_sensors_have_none():
    assert make_config().sensors.wind_sensor_entity_id == []


async def test_user_menu_offers_the_simulator(hass):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})

    assert result["menu_options"][-1] == "simulator"


async def test_new_entry_enables_overshoot_protection(hass):
    flow = hass.config_entries.flow

    with patch("custom_components.sat.async_setup_entry", return_value=True):
        result = await flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        result = await flow.async_configure(result["flow_id"], {"next_step_id": "simulator"})
        result = await flow.async_configure(result["flow_id"], {CONF_NAME: "Test"})
        result = await flow.async_configure(result["flow_id"], SENSORS)
        result = await flow.async_configure(result["flow_id"], {CONF_HEATING_SYSTEM: HeatingSystem.RADIATORS})
        result = await flow.async_configure(result["flow_id"], {})
        result = await flow.async_configure(result["flow_id"], {CONF_AUTOMATIC_GAINS: True})
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert CONF_OVERSHOOT_PROTECTION not in result["data"]
    assert SatConfig(entry_id="flow", data=result["data"], options=OPTIONS_DEFAULTS).overshoot_protection is True


def test_entries_that_disabled_overshoot_protection_keep_it_disabled():
    assert make_config(data={CONF_OVERSHOOT_PROTECTION: False}).overshoot_protection is False


async def test_manufacturer_step_does_not_release_the_boiler(hass):
    flow_handler = _sensors_flow(hass)

    with patch("custom_components.sat.coordinator.SatDataUpdateCoordinator.async_release") as release:
        await flow_handler.async_step_manufacturer()

    release.assert_not_called()


async def test_system_configuration_offers_the_window_close_delay(hass):
    entry = MockConfigEntry(domain=DOMAIN, data=DEFAULT_USER_DATA, options={})
    await hass.config_entries.async_add(entry)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "system_configuration"})

    defaults = {str(key): key.default() for key in result["data_schema"].schema}

    assert defaults["window_minimum_closed_time"] == "00:00:00"


def test_existing_entries_have_no_window_close_delay():
    assert make_config().sensors.window_minimum_closed_time_seconds == 0


async def test_entities_flow_creates_a_modulating_entry(hass):
    flow = hass.config_entries.flow

    with patch("custom_components.sat.async_setup_entry", return_value=True):
        result = await flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        result = await flow.async_configure(result["flow_id"], {"next_step_id": "entities"})
        result = await flow.async_configure(result["flow_id"], MODULATING_ENTITIES)
        result = await flow.async_configure(result["flow_id"], SENSORS)
        assert result["step_id"] == "heating_system"

        result = await flow.async_configure(result["flow_id"], {CONF_HEATING_SYSTEM: HeatingSystem.RADIATORS})
        result = await flow.async_configure(result["flow_id"], {})
        result = await flow.async_configure(result["flow_id"], {CONF_AUTOMATIC_GAINS: True})
        result = await flow.async_configure(result["flow_id"], {CONF_MANUFACTURER: "Other"})
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_MODE] == SatMode.ENTITIES
    assert result["data"][CONF_DEVICE] == "number.boiler_setpoint"
    assert CONF_MINIMUM_SETPOINT not in result["data"]

    entities = SatConfig(entry_id="flow", data=result["data"], options=OPTIONS_DEFAULTS).entities

    assert entities.pressure_entity_id is None
    assert entities.heater_entity_id == "switch.boiler_heating"
    assert entities.setpoint_entity_id == "number.boiler_setpoint"
    assert entities.flame_entity_id == "binary_sensor.boiler_flame"
    assert entities.flow_temperature_entity_id == "sensor.boiler_flow"


async def test_entities_flow_with_a_heater_alone_can_be_a_heat_pump(hass):
    flow = hass.config_entries.flow

    with patch("custom_components.sat.async_setup_entry", return_value=True):
        result = await flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        result = await flow.async_configure(result["flow_id"], {"next_step_id": "entities"})
        result = await flow.async_configure(result["flow_id"], HEATER_ENTITIES)
        result = await flow.async_configure(result["flow_id"], SENSORS)
        assert result["step_id"] == "heating_system"

        result = await flow.async_configure(result["flow_id"], {CONF_HEAT_SOURCE: HeatSource.HEAT_PUMP, CONF_HEATING_SYSTEM: HeatingSystem.UNDERFLOOR})
        assert result["step_id"] == "areas"

        result = await flow.async_configure(result["flow_id"], {})
        result = await flow.async_configure(result["flow_id"], {CONF_AUTOMATIC_GAINS: True})
        result = await flow.async_configure(result["flow_id"], {CONF_MANUFACTURER: "Other"})
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_MINIMUM_SETPOINT] == 55
    assert result["data"][CONF_DEVICE] == "switch.boiler_heating"
    assert result["data"][CONF_HEAT_SOURCE] == HeatSource.HEAT_PUMP
    assert result["data"][CONF_HEATING_SYSTEM] == HeatingSystem.UNDERFLOOR


async def test_heating_system_step_defaults_to_a_boiler(hass):
    flow_handler = _sensors_flow(hass)

    result = await flow_handler.async_step_heating_system()
    defaults = {str(key): key.default() for key in result["data_schema"].schema}

    assert defaults == {CONF_HEAT_SOURCE: HeatSource.BOILER, CONF_HEATING_SYSTEM: HeatingSystem.RADIATORS}


async def test_switch_flow_asks_for_the_heating_system(hass):
    flow_handler = _sensors_flow(hass)
    flow_handler.data[CONF_MODE] = SatMode.SWITCH

    result = await flow_handler.async_step_sensors(SENSORS)

    assert result["step_id"] == "heating_system"


def test_heating_system_step_describes_every_field_in_every_language():
    for file in sorted((Path(__file__).parent.parent / "custom_components" / "sat" / "translations").glob("*.json")):
        step = json.loads(file.read_text())["config"]["step"]["heating_system"]

        assert set(step["data"]) == {CONF_HEAT_SOURCE, CONF_HEATING_SYSTEM}, file.stem
        assert set(step["data_description"]) == {CONF_HEAT_SOURCE, CONF_HEATING_SYSTEM}, file.stem


async def test_entities_step_requires_a_heater_or_a_setpoint(hass):
    flow_handler = SatFlowHandler()
    flow_handler.hass = hass

    result = await flow_handler.async_step_entities({CONF_NAME: "Test", CONF_MINIMUM_SETPOINT: 50, CONF_PRESSURE_ENTITY_ID: "sensor.boiler_pressure"})

    assert result["step_id"] == "entities"
    assert result["errors"] == {"base": "heater_or_setpoint_required"}


async def test_entities_step_requires_flame_and_flow_temperature_with_a_setpoint(hass):
    flow_handler = SatFlowHandler()
    flow_handler.hass = hass

    result = await flow_handler.async_step_entities({CONF_NAME: "Test", CONF_MINIMUM_SETPOINT: 50, CONF_SETPOINT_ENTITY_ID: "number.boiler_setpoint"})

    assert result["step_id"] == "entities"
    assert result["errors"] == {CONF_FLAME_ENTITY_ID: "required_with_setpoint", CONF_FLOW_TEMPERATURE_ENTITY_ID: "required_with_setpoint"}


async def test_reconfiguring_entities_drops_cleared_entities_and_keeps_the_device(hass):
    data = {**DEFAULT_USER_DATA, **MODULATING_ENTITIES, CONF_MODE: SatMode.ENTITIES, CONF_DEVICE: "number.old_setpoint", CONF_PRESSURE_ENTITY_ID: "sensor.boiler_pressure"}
    entry = MockConfigEntry(domain=DOMAIN, data=data, options={})
    entry.add_to_hass(hass)

    flow_handler = SatFlowHandler()
    flow_handler.hass = hass
    flow_handler.context = {"entry_id": entry.entry_id}

    result = await flow_handler.async_step_reconfigure()
    assert result["step_id"] == "entities"

    result = await flow_handler.async_step_entities(MODULATING_ENTITIES)
    assert result["step_id"] == "sensors"

    assert flow_handler.data[CONF_PRESSURE_ENTITY_ID] is None
    assert flow_handler.data[CONF_DEVICE] == "number.old_setpoint"
    assert flow_handler.data[CONF_SETPOINT_ENTITY_ID] == "number.boiler_setpoint"


async def test_reconfiguring_other_modes_starts_at_the_sensors(hass):
    entry = MockConfigEntry(domain=DOMAIN, data=DEFAULT_USER_DATA, options={})
    entry.add_to_hass(hass)

    flow_handler = SatFlowHandler()
    flow_handler.hass = hass
    flow_handler.context = {"entry_id": entry.entry_id}

    result = await flow_handler.async_step_reconfigure()

    assert result["step_id"] == "sensors"


async def _advanced_options(hass, data: dict) -> set[str]:
    entry = MockConfigEntry(domain=DOMAIN, data={**DEFAULT_USER_DATA, **data}, options={})
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "advanced"})

    return {str(key) for key in result["data_schema"].schema}


async def test_advanced_options_offer_residual_heat_compensation(hass):
    assert CONF_RESIDUAL_HEAT_COMPENSATION in await _advanced_options(hass, {})


async def test_esphome_offers_the_modulation_options(hass):
    options = await _advanced_options(hass, {CONF_MODE: SatMode.ESPHOME})

    assert CONF_FORCE_PULSE_WIDTH_MODULATION in options
    assert CONF_FLAME_OFF_SETPOINT_OFFSET_CELSIUS in options
    assert CONF_MODULATION_SUPPRESSION_DELAY_SECONDS in options
    assert CONF_MODULATION_SUPPRESSION_OFFSET_CELSIUS in options


async def test_entities_with_a_setpoint_offer_forced_pulse_width_modulation(hass):
    assert CONF_FORCE_PULSE_WIDTH_MODULATION in await _advanced_options(hass, {**MODULATING_ENTITIES, CONF_MODE: SatMode.ENTITIES})


async def test_entities_with_a_heater_alone_do_not_offer_forced_pulse_width_modulation(hass):
    assert CONF_FORCE_PULSE_WIDTH_MODULATION not in await _advanced_options(hass, {**HEATER_ENTITIES, CONF_MODE: SatMode.ENTITIES})


def test_entities_step_describes_every_field_in_every_language():
    fields = {str(key) for key in SatFlowHandler._create_entities_schema().schema}

    for file in sorted((Path(__file__).parent.parent / "custom_components" / "sat" / "translations").glob("*.json")):
        config = json.loads(file.read_text())["config"]
        step = config["step"]["entities"]

        assert step["title"], file.stem
        assert step["description"], file.stem
        assert set(step["data"]) == fields, file.stem
        assert set(step["data_description"]) == fields, file.stem
        assert config["step"]["user"]["menu_options"]["entities"], file.stem
        assert config["error"]["required_with_setpoint"], file.stem
        assert config["error"]["heater_or_setpoint_required"], file.stem


def test_window_close_delay_is_translated_in_every_language():
    for file in sorted((Path(__file__).parent.parent / "custom_components" / "sat" / "translations").glob("*.json")):
        step = json.loads(file.read_text())["options"]["step"]["system_configuration"]

        assert step["data"]["window_minimum_closed_time"], file.stem
        assert step["data_description"]["window_minimum_closed_time"], file.stem
