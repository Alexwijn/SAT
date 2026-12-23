"""Unit tests for the serial coordinator."""

import asyncio
import inspect
from unittest.mock import Mock

import pytest
from homeassistant.exceptions import ConfigEntryNotReady
from pyotgw.pyotgw import process_statusfields_v4
from pyotgw.vars import BOILER, DATA_RETURN_WATER_TEMP, DEFAULT_STATUS
from serial import SerialException

from custom_components.sat.const import CONF_DEVICE, CONF_MODE, CONF_SIMULATION, OPTIONS_DEFAULTS
from custom_components.sat.entry_data import SatConfig, SatMode
from custom_components.sat.coordinator.serial import SatSerialCoordinator
from custom_components.sat.types import HeaterState
from tests.const import DEFAULT_USER_DATA

UNREADABLE_REPLY = "10.\nBC07FAA01"
TRUNCATED_STATUS = "00000000/00000000,0.00,00000000/00000000,0.00,0.00,0.00,0/0,0.00,0.00,0.00"


class DummyGateway:
    """Minimal OpenThermGateway stand-in used for testing."""

    def __init__(self, tracker):
        tracker["instance"] = self
        self.subscriptions = []
        self.reset_calls = []
        self.connected = False
        self.disconnected = False

    async def connect(self, port, timeout):
        self.connected = True
        self.port = port
        self.timeout = timeout

    def subscribe(self, callback):
        self.subscriptions.append(callback)

    def unsubscribe(self, callback):
        self.subscriptions.remove(callback)

    async def set_control_setpoint(self, value):
        self.reset_calls.append(("set_control_setpoint", value))

    async def set_max_relative_mod(self, value):
        self.reset_calls.append(("set_max_relative_mod", value))

    async def disconnect(self):
        self.disconnected = True

    async def set_dhw_setpoint(self, value):
        self.reset_calls.append(("set_dhw_setpoint", value))

    async def set_target_temp(self, value):
        self.reset_calls.append(("set_target_temp", value))

    async def set_ch_enable_bit(self, value):
        self.reset_calls.append(("set_ch_enable_bit", value))

    async def set_max_ch_setpoint(self, value):
        self.reset_calls.append(("set_max_ch_setpoint", value))


async def _unreadable_reply(value):
    return float(UNREADABLE_REPLY)


def _make_serial_config():
    data = {**DEFAULT_USER_DATA, CONF_MODE: SatMode.SERIAL, CONF_DEVICE: "/dev/ttyUSB0"}
    return SatConfig(entry_id="serial-test", data=data, options={**OPTIONS_DEFAULTS})


@pytest.fixture
def serial_gateway_monkeypatch(monkeypatch):
    tracker: dict[str, DummyGateway | None] = {}

    def _factory():
        return DummyGateway(tracker)

    monkeypatch.setattr("custom_components.sat.coordinator.serial.OpenThermGateway", _factory)
    return tracker


@pytest.mark.asyncio
async def test_serial_coordinator_manages_subscription(hass, serial_gateway_monkeypatch):
    coordinator = SatSerialCoordinator(hass, _make_serial_config())
    gateway = serial_gateway_monkeypatch["instance"]

    assert gateway.subscriptions == [coordinator._publish_callback]

    assert inspect.iscoroutinefunction(coordinator._publish_callback)

    await coordinator.async_setup()
    await hass.async_block_till_done()

    await coordinator.async_will_remove_from_hass()

    assert gateway.subscriptions == []
    assert gateway.disconnected
    assert gateway.reset_calls == []


async def test_release_hands_back_to_the_thermostat(hass, serial_gateway_monkeypatch):
    coordinator = SatSerialCoordinator(hass, _make_serial_config())

    await coordinator.async_release()

    assert serial_gateway_monkeypatch["instance"].reset_calls == [("set_control_setpoint", 0), ("set_max_relative_mod", "-")]
    assert coordinator.released is True


@pytest.mark.parametrize(
    ("command", "method", "value"),
    [
        ("set_target_temp", "async_set_control_thermostat_setpoint", 20.0),
        ("set_ch_enable_bit", "async_set_heater_state", HeaterState.ON),
        ("set_hot_water_ovrd", "async_set_hot_water_enabled", True),
        ("set_control_setpoint", "async_set_control_setpoint", 10.0),
        ("set_max_ch_setpoint", "async_set_control_max_setpoint", 60.0),
        ("set_dhw_setpoint", "async_set_control_hot_water_setpoint", 50.0),
        ("set_max_relative_mod", "async_set_control_max_relative_modulation", 100),
    ],
)
async def test_unreadable_reply_to_a_command_is_logged_instead_of_raised(hass, serial_gateway_monkeypatch, monkeypatch, caplog, command, method, value):
    coordinator = SatSerialCoordinator(hass, _make_serial_config())
    monkeypatch.setattr(serial_gateway_monkeypatch["instance"], command, _unreadable_reply, raising=False)

    await getattr(coordinator, method)(value)

    assert "Gateway at /dev/ttyUSB0 gave an unreadable reply" in caplog.text


async def test_release_continues_after_an_unreadable_reply(hass, serial_gateway_monkeypatch, monkeypatch):
    coordinator = SatSerialCoordinator(hass, _make_serial_config())
    monkeypatch.setattr(serial_gateway_monkeypatch["instance"], "set_control_setpoint", _unreadable_reply)

    await coordinator.async_release()

    assert serial_gateway_monkeypatch["instance"].reset_calls == [("set_max_relative_mod", "-")]
    assert coordinator.released is True


async def test_release_is_skipped_in_simulation(hass, serial_gateway_monkeypatch):
    data = {**DEFAULT_USER_DATA, CONF_MODE: SatMode.SERIAL, CONF_DEVICE: "/dev/ttyUSB0"}
    coordinator = SatSerialCoordinator(hass, SatConfig(entry_id="serial-test", data=data, options={**OPTIONS_DEFAULTS, CONF_SIMULATION: True}))

    await coordinator.async_release()

    assert serial_gateway_monkeypatch["instance"].reset_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("reported", "expected"), [(35.5, 35.5), (0.0, None), (-1.0, None), (float("nan"), None), (None, None)])
async def test_return_temperature_reads_a_non_positive_value_as_missing(hass, serial_gateway_monkeypatch, reported, expected):
    coordinator = SatSerialCoordinator(hass, _make_serial_config())
    coordinator.async_set_updated_data({**DEFAULT_STATUS, BOILER: {DATA_RETURN_WATER_TEMP: reported}})

    assert coordinator.return_temperature == expected


@pytest.mark.asyncio
async def test_serial_hot_water_setpoint_calls_correct_super(monkeypatch, hass, serial_gateway_monkeypatch):
    keeper: dict[str, list] = {"hot_water": [], "thermostat": []}

    async def hot_water_stub(self, value):
        keeper["hot_water"].append((self, value))

    async def thermostat_stub(self, value):
        keeper["thermostat"].append((self, value))

    monkeypatch.setattr(
        "custom_components.sat.coordinator.SatDataUpdateCoordinator.async_set_control_hot_water_setpoint",
        hot_water_stub,
    )
    monkeypatch.setattr(
        "custom_components.sat.coordinator.SatDataUpdateCoordinator.async_set_control_thermostat_setpoint",
        thermostat_stub,
    )

    coordinator = SatSerialCoordinator(hass, _make_serial_config())
    await coordinator.async_setup()

    await coordinator.async_set_control_hot_water_setpoint(47.5)

    assert keeper["hot_water"] == [(coordinator, 47.5)]
    assert keeper["thermostat"] == []


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(lambda: process_statusfields_v4(TRUNCATED_STATUS.split(",")), id="shifted status fields"),
        pytest.param(lambda: process_statusfields_v4(["00000000/00000000"]), id="missing status fields"),
        pytest.param(Mock(side_effect=asyncio.TimeoutError), id="timeout"),
        pytest.param(Mock(side_effect=ConnectionError), id="connection error"),
        pytest.param(Mock(side_effect=SerialException), id="serial error"),
    ],
)
async def test_failed_connect_frees_the_port_and_is_retried(hass, serial_gateway_monkeypatch, monkeypatch, failure):
    coordinator = SatSerialCoordinator(hass, _make_serial_config())
    gateway = serial_gateway_monkeypatch["instance"]

    async def _connect(port, timeout):
        failure()

    monkeypatch.setattr(gateway, "connect", _connect)

    with pytest.raises(ConfigEntryNotReady):
        await coordinator.async_setup()

    assert gateway.disconnected
