"""Unit tests for solar gain detection logic."""

from custom_components.sat.const import (
    CONF_SOLAR_GAIN_COMPENSATION,
    CONF_SOLAR_GAIN_FREEZE_INTEGRAL,
    CONF_SOLAR_GAIN_MIN_ELEVATION,
    CONF_SOLAR_GAIN_MIN_RISE_PER_HOUR,
    CONF_SOLAR_GAIN_SETPOINT_OFFSET_CELSIUS,
    OPTIONS_DEFAULTS,
)
from custom_components.sat.entry_data import SolarGainConfig
from custom_components.sat.solar_gain import SolarGainController, SolarGainSample, SolarGainSignals


def _config(**overrides) -> SolarGainConfig:
    values = {
        "enabled": OPTIONS_DEFAULTS[CONF_SOLAR_GAIN_COMPENSATION],
        "freeze_integral": OPTIONS_DEFAULTS[CONF_SOLAR_GAIN_FREEZE_INTEGRAL],
        "minimum_elevation": OPTIONS_DEFAULTS[CONF_SOLAR_GAIN_MIN_ELEVATION],
        "minimum_rise_per_hour": OPTIONS_DEFAULTS[CONF_SOLAR_GAIN_MIN_RISE_PER_HOUR],
        "setpoint_offset_celsius": OPTIONS_DEFAULTS[CONF_SOLAR_GAIN_SETPOINT_OFFSET_CELSIUS],
    }
    values.update(overrides)
    return SolarGainConfig(**values)


def test_detects_solar_gain_when_signals_match():
    controller = SolarGainController(_config(enabled=True, minimum_elevation=10.0, minimum_rise_per_hour=0.5))

    controller.update(SolarGainSignals(
        sample=SolarGainSample(temperature=20.0, timestamp=0.0),
        valves_open=True,
        sun_elevation=20.0,
        flame_active=True,
        is_heating_mode=True,
        relative_modulation=10.0,
    ))

    snapshot = controller.update(SolarGainSignals(
        sample=SolarGainSample(temperature=20.2, timestamp=900.0),
        valves_open=True,
        sun_elevation=20.0,
        flame_active=True,
        is_heating_mode=True,
        relative_modulation=10.0,
    ))

    assert snapshot.active is True
    assert snapshot.rise_per_hour is not None
    assert snapshot.rise_per_hour > 0.5


def test_does_not_detect_when_sun_is_below_threshold():
    controller = SolarGainController(_config(enabled=True, minimum_elevation=15.0, minimum_rise_per_hour=0.5))

    controller.update(SolarGainSignals(
        sample=SolarGainSample(temperature=20.0, timestamp=0.0),
        valves_open=True,
        sun_elevation=5.0,
        flame_active=True,
        is_heating_mode=True,
        relative_modulation=5.0,
    ))

    snapshot = controller.update(SolarGainSignals(
        sample=SolarGainSample(temperature=20.2, timestamp=900.0),
        valves_open=True,
        sun_elevation=5.0,
        flame_active=True,
        is_heating_mode=True,
        relative_modulation=5.0,
    ))

    assert snapshot.active is False


def test_does_not_detect_when_modulation_unknown_and_flame_active():
    controller = SolarGainController(_config(enabled=True, minimum_elevation=10.0, minimum_rise_per_hour=0.5))

    controller.update(SolarGainSignals(
        sample=SolarGainSample(temperature=20.0, timestamp=0.0),
        valves_open=True,
        sun_elevation=20.0,
        flame_active=True,
        is_heating_mode=True,
        relative_modulation=None,
    ))

    snapshot = controller.update(SolarGainSignals(
        sample=SolarGainSample(temperature=20.2, timestamp=900.0),
        valves_open=True,
        sun_elevation=20.0,
        flame_active=True,
        is_heating_mode=True,
        relative_modulation=None,
    ))

    assert snapshot.active is False


def test_rise_requires_minimum_history_span():
    controller = SolarGainController(_config(enabled=True, minimum_elevation=10.0, minimum_rise_per_hour=0.5))

    controller.update(SolarGainSignals(
        sample=SolarGainSample(temperature=20.0, timestamp=0.0),
        valves_open=True,
        sun_elevation=20.0,
        flame_active=False,
        is_heating_mode=True,
        relative_modulation=None,
    ))

    snapshot = controller.update(SolarGainSignals(
        sample=SolarGainSample(temperature=20.5, timestamp=60.0),
        valves_open=True,
        sun_elevation=20.0,
        flame_active=False,
        is_heating_mode=True,
        relative_modulation=None,
    ))

    assert snapshot.active is False
    assert snapshot.rise_per_hour is None


def test_single_sensor_tick_does_not_trigger():
    controller = SolarGainController(_config(enabled=True, minimum_elevation=10.0, minimum_rise_per_hour=0.6))

    snapshot = None
    temperatures = [20.0] * 15 + [20.1]

    for index, temperature in enumerate(temperatures):
        snapshot = controller.update(SolarGainSignals(
            sample=SolarGainSample(temperature=temperature, timestamp=index * 60.0),
            valves_open=True,
            sun_elevation=20.0,
            flame_active=False,
            is_heating_mode=True,
            relative_modulation=None,
        ))

    assert snapshot.active is False
    assert snapshot.rise_per_hour is not None
    assert snapshot.rise_per_hour < 0.6


def _rise(controller: SolarGainController, readings: list[SolarGainSample]) -> list[bool]:
    return [
        controller.update(SolarGainSignals(
            sample=sample,
            valves_open=True,
            sun_elevation=20.0,
            flame_active=False,
            is_heating_mode=True,
            relative_modulation=None,
        )).active
        for sample in readings
    ]


def test_warm_up_to_the_target_is_not_solar_gain():
    controller = SolarGainController(_config(enabled=True))

    assert _rise(controller, [
        SolarGainSample(temperature=19.2, timestamp=0.0, shortfall=0.8),
        SolarGainSample(temperature=19.6, timestamp=900.0, shortfall=0.4),
    ]) == [False, False]


def test_rise_counts_once_it_no_longer_covers_the_warm_up():
    controller = SolarGainController(_config(enabled=True))

    assert _rise(controller, [
        SolarGainSample(temperature=19.5, timestamp=0.0, shortfall=0.5),
        SolarGainSample(temperature=19.8, timestamp=300.0, shortfall=0.2),
        SolarGainSample(temperature=20.0, timestamp=900.0, shortfall=0.0),
        SolarGainSample(temperature=20.1, timestamp=1200.0, shortfall=-0.1),
        SolarGainSample(temperature=20.3, timestamp=1500.0, shortfall=-0.3),
    ]) == [False, False, False, False, True]


def test_room_just_under_its_target_can_still_gain_from_the_sun():
    controller = SolarGainController(_config(enabled=True))

    assert _rise(controller, [
        SolarGainSample(temperature=19.8, timestamp=0.0, shortfall=0.2),
        SolarGainSample(temperature=20.1, timestamp=900.0, shortfall=-0.1),
    ]) == [False, True]


def test_default_elevation_counts_a_low_winter_sun():
    controller = SolarGainController(_config(enabled=True))
    snapshot = None

    for temperature, moment in ((20.5, 0.0), (21.3, 900.0)):
        snapshot = controller.update(SolarGainSignals(
            sample=SolarGainSample(temperature=temperature, timestamp=moment),
            valves_open=True,
            sun_elevation=8.0,
            flame_active=False,
            is_heating_mode=True,
            relative_modulation=None,
        ))

    assert snapshot.active is True
