"""Unit tests for the heating curve advisor."""

import asyncio

import pytest

from custom_components.sat.heating_curve import (
    FLOW_ERROR_WINDOW_SECONDS,
    HeatingCurve,
    HeatingCurveAdviceSample,
    HeatingCurveAdvisor,
    NightClass,
    NightClassBias,
    RECOMMENDATION_COEFFICIENT_SETTLE_SECONDS,
    RECOMMENDATION_HIGH_CONFIDENCE_DAYS,
    RECOMMENDATION_MINIMUM_DAILY_SAMPLES,
    RECOMMENDATION_MINIMUM_DAYS,
    RECOMMENDATION_SAMPLE_INTERVAL_SECONDS,
    RECOMMENDATION_SAMPLE_WINDOW_SECONDS,
    RECOMMENDATION_WINDOW_DAYS,
    STORAGE_SAVE_INTERVAL_SECONDS,
)
from custom_components.sat.helpers import timestamp, weighted_median
from custom_components.sat.types import HeatingCurveConfidence, HeatingCurveRecommendation, HeatingSystem, NightWind
from custom_components.sat.wind import WindHistory, WindReading
from custom_components.sat.wind_sensitivity import WindDay

DAY_SECONDS = 24 * 60 * 60
SHAPE = HeatingCurve.calculate(21.0, 5.0)
START = timestamp() - RECOMMENDATION_SAMPLE_WINDOW_SECONDS + 2 * DAY_SECONDS
RECENT = START + FLOW_ERROR_WINDOW_SECONDS + DAY_SECONDS


def _fill(advisor: HeatingCurveAdvisor, correction: float, *, days: int = RECOMMENDATION_MINIMUM_DAYS, count: int = RECOMMENDATION_MINIMUM_DAILY_SAMPLES, shape: float = SHAPE, start_day: int = 0) -> None:
    for day in range(start_day, start_day + days):
        for index in range(count):
            advisor.record(HeatingCurveAdviceSample(
                shape=shape,
                timestamp=START + day * DAY_SECONDS + index * RECOMMENDATION_SAMPLE_INTERVAL_SECONDS,
                correction=correction,
            ))


def test_weighted_median_prefers_heavy_values():
    assert weighted_median([1.0, 2.0, 10.0], [1.0, 1.0, 5.0]) == 10.0
    assert weighted_median([1.0, 2.0, 3.0], [1.0, 1.0, 1.0]) == 2.0
    assert weighted_median([1.0, 2.0], [0.0, 0.0]) is None


def test_heating_curve_exposes_shape():
    curve = HeatingCurve(heating_system=HeatingSystem.RADIATORS, coefficient=1.8)
    curve.update(21.0, 5.0)

    assert curve.shape == SHAPE
    assert curve.value == round(27.2 + (1.8 / 4) * SHAPE, 1)

    curve.reset()

    assert curve.shape is None


def test_insufficient_samples_without_any_qualifying_day():
    advisor = HeatingCurveAdvisor(coefficient=1.8)
    _fill(advisor, 5.0, days=1, count=RECOMMENDATION_MINIMUM_DAILY_SAMPLES - 1)

    advice = advisor.advice

    assert advice.recommendation is HeatingCurveRecommendation.INSUFFICIENT_SAMPLES
    assert advice.confidence is None
    assert advice.sample_days == 0
    assert advice.estimated_coefficient is None
    assert advice.suggested_coefficient is None


def test_single_day_shows_estimate_but_no_recommendation():
    advisor = HeatingCurveAdvisor(coefficient=1.8)
    _fill(advisor, 5.0, days=1)

    advice = advisor.advice

    assert advice.recommendation is HeatingCurveRecommendation.INSUFFICIENT_SAMPLES
    assert advice.sample_days == 1
    assert advice.estimated_coefficient == round(1.8 + 4 * 5.0 / SHAPE, 1)
    assert advice.suggested_coefficient is None


def test_sustained_positive_correction_recommends_increase():
    advisor = HeatingCurveAdvisor(coefficient=1.8)
    _fill(advisor, 5.0)

    advice = advisor.advice

    assert advice.recommendation is HeatingCurveRecommendation.INCREASE
    assert advice.confidence is HeatingCurveConfidence.MEDIUM
    assert advice.median_correction is None
    assert advice.median_raw_correction == 5.0
    assert advice.estimated_coefficient == round(1.8 + 4 * 5.0 / SHAPE, 1)
    assert advice.suggested_coefficient == 2.7
    assert list(advice.daily_coefficients.values()) == [advice.estimated_coefficient] * RECOMMENDATION_MINIMUM_DAYS


def test_sustained_negative_correction_recommends_decrease():
    advisor = HeatingCurveAdvisor(coefficient=1.8)
    _fill(advisor, -2.0)

    advice = advisor.advice

    assert advice.recommendation is HeatingCurveRecommendation.DECREASE
    assert advice.suggested_coefficient < 1.8


def test_small_correction_holds():
    advisor = HeatingCurveAdvisor(coefficient=1.8)
    _fill(advisor, 0.3)

    advice = advisor.advice

    assert advice.recommendation is HeatingCurveRecommendation.HOLD
    assert advice.suggested_coefficient == 1.8


def test_sample_implies_coefficient_delta():
    sample = HeatingCurveAdviceSample(shape=SHAPE, timestamp=0.0, correction=5.0)

    assert sample.coefficient_delta == 4 * 5.0 / SHAPE


def test_large_estimate_is_suggested_in_bounded_steps():
    advisor = HeatingCurveAdvisor(coefficient=1.4)
    _fill(advisor, 6.3, shape=4.35)

    advice = advisor.advice

    assert advice.recommendation is HeatingCurveRecommendation.INCREASE
    assert advice.estimated_coefficient == round(1.4 + 4 * 6.3 / 4.35, 1)
    assert advice.suggested_coefficient == 2.1


def test_small_coefficient_keeps_minimum_step():
    advisor = HeatingCurveAdvisor(coefficient=0.4)
    _fill(advisor, 6.3)

    assert advisor.advice.suggested_coefficient == 0.9


def test_one_stormy_day_does_not_dominate():
    advisor = HeatingCurveAdvisor(coefficient=1.8)
    _fill(advisor, 0.1, days=4)
    _fill(advisor, 8.0, days=1, start_day=4)

    advice = advisor.advice

    assert advice.recommendation is HeatingCurveRecommendation.HOLD
    assert advice.confidence is HeatingCurveConfidence.MEDIUM
    assert advice.sample_days == 5


def test_consistent_days_give_high_confidence():
    advisor = HeatingCurveAdvisor(coefficient=1.8)
    _fill(advisor, 5.0, days=RECOMMENDATION_HIGH_CONFIDENCE_DAYS)

    assert advisor.advice.confidence is HeatingCurveConfidence.HIGH


def test_change_needs_two_thirds_of_the_days_to_agree():
    advisor = HeatingCurveAdvisor(coefficient=1.8)
    _fill(advisor, 5.0, days=3)
    _fill(advisor, 0.1, days=2, start_day=3)

    advice = advisor.advice

    assert advice.recommendation is HeatingCurveRecommendation.HOLD
    assert advice.confidence is HeatingCurveConfidence.LOW
    assert advice.suggested_coefficient == 1.8
    assert advice.estimated_coefficient == round(1.8 + 4 * 5.0 / SHAPE, 1)

    _fill(advisor, 5.0, days=1, start_day=5)

    assert advisor.advice.recommendation is HeatingCurveRecommendation.INCREASE


def test_days_outlive_their_samples():
    advisor = HeatingCurveAdvisor(coefficient=1.8)
    _fill(advisor, 5.0, days=14)

    assert advisor.advice.sample_days == 14
    assert advisor.advice.sample_count == 14 * RECOMMENDATION_MINIMUM_DAILY_SAMPLES
    assert len(advisor._samples) < advisor.advice.sample_count


def test_days_past_the_window_are_dropped():
    advisor = HeatingCurveAdvisor(coefficient=1.8)
    _fill(advisor, 5.0, days=RECOMMENDATION_WINDOW_DAYS + 5)

    assert advisor.advice.sample_days == RECOMMENDATION_WINDOW_DAYS


async def test_advisor_persists_days_and_keeps_them_over_another_coefficient(hass):
    advisor = HeatingCurveAdvisor(coefficient=1.8)
    await advisor.async_added_to_hass(hass, "entry13")
    _fill(advisor, 5.0, days=5, start_day=-14)
    _fill(advisor, 5.0, days=1)
    await advisor._store.async_save(advisor._data_to_save())

    changed = HeatingCurveAdvisor(coefficient=2.4)
    await changed.async_added_to_hass(hass, "entry13")

    assert changed.advice.sample_days == 6
    assert changed.advice.daily_coefficients == advisor.advice.daily_coefficients
    assert changed.advice.estimated_coefficient == 3.0


def test_adopted_days_count_without_replacing_own_days():
    advisor = HeatingCurveAdvisor(coefficient=1.8)
    _fill(advisor, 5.0, days=1)
    [own_day] = advisor.advice.daily_coefficients
    recent = [HeatingCurveAdvisor._day(timestamp() - days * DAY_SECONDS) for days in range(10, 14)]
    old = HeatingCurveAdvisor._day(timestamp() - (RECOMMENDATION_WINDOW_DAYS + 1) * DAY_SECONDS)

    advisor.adopt_days([WindDay(date=day, wind_speed=10.0, coefficient=2.5, sample_count=60) for day in (*recent, own_day, old)])

    advice = advisor.advice

    assert old not in advice.daily_coefficients
    assert advice.daily_coefficients[own_day] == 3.0
    assert advice.sample_days == 5
    assert advice.estimated_coefficient == 2.5
    assert advice.recommendation is HeatingCurveRecommendation.INCREASE


def test_disagreeing_days_give_low_confidence():
    advisor = HeatingCurveAdvisor(coefficient=1.8)
    _fill(advisor, 5.0, days=1)
    _fill(advisor, -5.0, days=1, start_day=1)
    _fill(advisor, 5.0, days=1, start_day=2)
    _fill(advisor, -5.0, days=1, start_day=3)
    _fill(advisor, 0.0, days=1, start_day=4)

    advice = advisor.advice

    assert advice.recommendation is HeatingCurveRecommendation.HOLD
    assert advice.confidence is HeatingCurveConfidence.LOW


def test_cold_weather_samples_outweigh_mild_weather_samples():
    advisor = HeatingCurveAdvisor(coefficient=1.8)
    cold_shape = HeatingCurve.calculate(21.0, -5.0)

    for day in range(RECOMMENDATION_MINIMUM_DAYS):
        for index in range(RECOMMENDATION_MINIMUM_DAILY_SAMPLES):
            cold = index % 2 == 0
            advisor.record(HeatingCurveAdviceSample(
                shape=cold_shape if cold else SHAPE,
                timestamp=START + day * DAY_SECONDS + index * RECOMMENDATION_SAMPLE_INTERVAL_SECONDS,
                correction=5.0 if cold else -5.0,
            ))

    advice = advisor.advice

    assert advice.recommendation is HeatingCurveRecommendation.INCREASE
    assert advice.estimated_coefficient == round(1.8 + 4 * 5.0 / cold_shape, 1)


def test_mild_weather_samples_are_skipped():
    advisor = HeatingCurveAdvisor(coefficient=1.8)
    _fill(advisor, 5.0, shape=HeatingCurve.calculate(20.0, 19.5))

    advice = advisor.advice

    assert advice.sample_count == 0
    assert advice.recommendation is HeatingCurveRecommendation.INSUFFICIENT_SAMPLES


def test_samples_are_throttled_to_the_sample_interval():
    advisor = HeatingCurveAdvisor(coefficient=1.8)

    for index in range(10):
        advisor.record(HeatingCurveAdviceSample(shape=SHAPE, timestamp=START + index * 10.0, correction=5.0))

    assert advisor.advice.sample_count == 2


def test_window_prunes_old_samples():
    advisor = HeatingCurveAdvisor(coefficient=1.8)
    _fill(advisor, 5.0, days=1)

    advisor.record(HeatingCurveAdviceSample(shape=SHAPE, timestamp=START + RECOMMENDATION_WINDOW_DAYS * 2 * DAY_SECONDS, correction=5.0))

    assert advisor.advice.sample_count == 1


def test_advice_is_cached_until_the_next_sample():
    advisor = HeatingCurveAdvisor(coefficient=1.8)
    _fill(advisor, 5.0)

    first = advisor.advice

    assert advisor.advice is first

    advisor.record(HeatingCurveAdviceSample(shape=SHAPE, timestamp=START + RECOMMENDATION_SAMPLE_WINDOW_SECONDS, correction=5.0))

    assert advisor.advice is not first


async def test_advisor_persists_and_restores_samples(hass):
    advisor = HeatingCurveAdvisor(coefficient=1.8)
    await advisor.async_added_to_hass(hass, "entry1")
    _fill(advisor, 5.0)
    await advisor._store.async_save(advisor._data_to_save())

    restored = HeatingCurveAdvisor(coefficient=1.8)
    await restored.async_added_to_hass(hass, "entry1")

    assert restored.advice.sample_count == advisor.advice.sample_count
    assert restored.advice.recommendation is advisor.advice.recommendation


async def test_advisor_persists_and_restores_the_wind_of_each_sample(hass):
    advisor = HeatingCurveAdvisor(coefficient=1.8)
    await advisor.async_added_to_hass(hass, "entry4")
    advisor.record(HeatingCurveAdviceSample(shape=SHAPE, timestamp=START, correction=5.0, wind=WindReading(speed=32.5, entity_id="weather.home")))
    advisor.record(HeatingCurveAdviceSample(shape=SHAPE, timestamp=START + RECOMMENDATION_SAMPLE_INTERVAL_SECONDS, correction=5.0))
    await advisor._store.async_save(advisor._data_to_save())

    restored = HeatingCurveAdvisor(coefficient=1.8)
    await restored.async_added_to_hass(hass, "entry4")

    assert [sample.wind for sample in restored._samples] == [WindReading(speed=32.5, entity_id="weather.home"), None]


def test_daily_wind_speed_is_the_median_of_the_samples_with_wind():
    advisor = HeatingCurveAdvisor(coefficient=1.8)

    for day, speeds in enumerate(([10.0, 20.0, 60.0], [None, None, None])):
        for index in range(RECOMMENDATION_MINIMUM_DAILY_SAMPLES):
            speed = speeds[index % len(speeds)]
            advisor.record(HeatingCurveAdviceSample(
                shape=SHAPE,
                correction=5.0,
                timestamp=START + day * DAY_SECONDS + index * RECOMMENDATION_SAMPLE_INTERVAL_SECONDS,
                wind=WindReading(speed=speed, entity_id="weather.home") if speed is not None else None,
            ))

    assert list(advisor.advice.daily_wind_speeds.values()) == [20.0]
    assert len(advisor.advice.daily_coefficients) == 2


def test_backfill_gives_samples_without_wind_the_mean_of_their_hour():
    advisor = HeatingCurveAdvisor(coefficient=1.8)
    known = WindReading(speed=5.0, entity_id="sensor.wind")
    advisor.record(HeatingCurveAdviceSample(shape=SHAPE, timestamp=START, correction=5.0))
    advisor.record(HeatingCurveAdviceSample(shape=SHAPE, timestamp=START + 3600.0, correction=5.0, wind=known))
    advisor.record(HeatingCurveAdviceSample(shape=SHAPE, timestamp=START + 7200.0, correction=5.0))

    assert advisor.first_timestamp_without_wind == START

    hourly = {WindHistory.hour(START): WindReading(speed=30.0, entity_id="sensor.sat_wind_speed"), WindHistory.hour(START + 3600.0): WindReading(speed=99.0, entity_id="sensor.sat_wind_speed")}

    assert advisor.backfill_wind(hourly) == 1
    assert [sample.wind for sample in advisor._samples] == [WindReading(speed=30.0, entity_id="sensor.sat_wind_speed"), known, None]
    assert advisor.first_timestamp_without_wind == START + 7200.0


def test_backfill_refreshes_the_daily_wind_speeds():
    advisor = HeatingCurveAdvisor(coefficient=1.8)
    _fill(advisor, 5.0, days=1, count=RECOMMENDATION_MINIMUM_DAILY_SAMPLES)

    assert advisor.advice.daily_wind_speeds == {}

    advisor.backfill_wind({WindHistory.hour(sample.timestamp): WindReading(speed=12.0, entity_id="sensor.wind") for sample in advisor._samples})

    assert list(advisor.advice.daily_wind_speeds.values()) == [12.0]


def test_backfill_without_history_changes_nothing():
    advisor = HeatingCurveAdvisor(coefficient=1.8)
    _fill(advisor, 5.0, days=1, count=3)

    assert advisor.backfill_wind({}) == 0
    assert advisor.first_timestamp_without_wind == START


async def test_advisor_saves_periodically_while_recording(hass):
    advisor = HeatingCurveAdvisor(coefficient=1.8)
    await advisor.async_added_to_hass(hass, "entry3")

    for index in range(int(STORAGE_SAVE_INTERVAL_SECONDS // RECOMMENDATION_SAMPLE_INTERVAL_SECONDS) + 2):
        advisor.record(HeatingCurveAdviceSample(shape=SHAPE, timestamp=START + index * RECOMMENDATION_SAMPLE_INTERVAL_SECONDS, correction=5.0))

    await asyncio.sleep(0.1)
    await hass.async_block_till_done()

    restored = HeatingCurveAdvisor(coefficient=1.8)
    await restored.async_added_to_hass(hass, "entry3")

    assert restored.advice.sample_count >= 1


async def test_advisor_carries_its_samples_over_to_another_coefficient(hass):
    advisor = HeatingCurveAdvisor(coefficient=1.8)
    await advisor.async_added_to_hass(hass, "entry2")
    _fill(advisor, 5.0)
    await advisor._store.async_save(advisor._data_to_save())

    changed = HeatingCurveAdvisor(coefficient=2.4)
    await changed.async_added_to_hass(hass, "entry2")

    assert changed.advice.sample_count == advisor.advice.sample_count
    assert changed.advice.daily_coefficients == advisor.advice.daily_coefficients
    assert changed.advice.estimated_coefficient == advisor.advice.estimated_coefficient == 3.0
    assert changed.advice.median_raw_correction == round(5.0 - (0.6 / 4) * SHAPE, 1)


async def test_samples_are_carried_over_once(hass):
    advisor = HeatingCurveAdvisor(coefficient=1.8)
    await advisor.async_added_to_hass(hass, "entry10")
    _fill(advisor, 5.0)
    await advisor._store.async_save(advisor._data_to_save())

    changed = HeatingCurveAdvisor(coefficient=2.4)
    await changed.async_added_to_hass(hass, "entry10")
    await changed._store.async_save(changed._data_to_save())

    restarted = HeatingCurveAdvisor(coefficient=2.4)
    await restarted.async_added_to_hass(hass, "entry10")

    assert restarted.advice.estimated_coefficient == 3.0
    assert restarted.advice.median_raw_correction == changed.advice.median_raw_correction


def test_rebased_sample_implies_the_same_coefficient():
    sample = HeatingCurveAdviceSample(shape=SHAPE, timestamp=START, correction=5.0)

    assert 2.4 + sample.rebased(0.6).coefficient_delta == pytest.approx(1.8 + sample.coefficient_delta)


async def test_samples_wait_for_the_house_to_settle_after_a_coefficient_change(hass):
    advisor = HeatingCurveAdvisor(coefficient=3.0)
    await advisor.async_added_to_hass(hass, "entry5")
    _fill(advisor, 5.0, days=1, count=3)
    await advisor._store.async_save(advisor._data_to_save())

    changed = HeatingCurveAdvisor(coefficient=2.2)
    await changed.async_added_to_hass(hass, "entry5")
    now = timestamp()

    changed.record(HeatingCurveAdviceSample(shape=SHAPE, timestamp=now + RECOMMENDATION_COEFFICIENT_SETTLE_SECONDS - 60.0, correction=-5.0))
    assert changed.advice.sample_count == 3

    changed.record(HeatingCurveAdviceSample(shape=SHAPE, timestamp=now + RECOMMENDATION_COEFFICIENT_SETTLE_SECONDS + 60.0, correction=-5.0))
    assert changed.advice.sample_count == 4


async def test_implied_coefficient_is_unknown_while_the_house_settles(hass):
    advisor = HeatingCurveAdvisor(coefficient=3.0)
    await advisor.async_added_to_hass(hass, "entry8")
    await advisor._store.async_save(advisor._data_to_save())

    changed = HeatingCurveAdvisor(coefficient=2.2)
    await changed.async_added_to_hass(hass, "entry8")
    now = timestamp()

    assert changed.implied_coefficient(HeatingCurveAdviceSample(shape=SHAPE, timestamp=now + 60.0, correction=0.0)) is None
    assert changed.implied_coefficient(HeatingCurveAdviceSample(shape=SHAPE, timestamp=now + RECOMMENDATION_COEFFICIENT_SETTLE_SECONDS + 60.0, correction=0.0)) == 2.2


async def test_settling_survives_a_restart(hass):
    advisor = HeatingCurveAdvisor(coefficient=3.0)
    await advisor.async_added_to_hass(hass, "entry6")
    await advisor._store.async_save(advisor._data_to_save())

    changed = HeatingCurveAdvisor(coefficient=2.2)
    await changed.async_added_to_hass(hass, "entry6")
    await changed._store.async_save(changed._data_to_save())

    restarted = HeatingCurveAdvisor(coefficient=2.2)
    await restarted.async_added_to_hass(hass, "entry6")
    restarted.record(HeatingCurveAdviceSample(shape=SHAPE, timestamp=timestamp() + 60.0, correction=-5.0))

    assert restarted.advice.sample_count == 0


async def test_first_install_samples_without_settling(hass):
    advisor = HeatingCurveAdvisor(coefficient=2.2)
    await advisor.async_added_to_hass(hass, "entry7")
    advisor.record(HeatingCurveAdviceSample(shape=SHAPE, timestamp=timestamp(), correction=1.0))

    assert advisor.advice.sample_count == 1


def test_mild_weather_never_earns_more_than_low_confidence():
    advisor = HeatingCurveAdvisor(coefficient=1.8)
    _fill(advisor, 5.0, days=RECOMMENDATION_HIGH_CONFIDENCE_DAYS, shape=4.35)

    advice = advisor.advice

    assert advice.recommendation is HeatingCurveRecommendation.INCREASE
    assert advice.confidence is HeatingCurveConfidence.LOW


def _night(advisor: HeatingCurveAdvisor, correction: float, *, start: float, count: int = RECOMMENDATION_MINIMUM_DAILY_SAMPLES, wind_speed: float = 5.0) -> None:
    for index in range(count):
        advisor.record(HeatingCurveAdviceSample(
            shape=SHAPE,
            correction=correction,
            outside_temperature=-2.0,
            wind=WindReading(speed=wind_speed, entity_id="sensor.wind"),
            timestamp=start + index * RECOMMENDATION_SAMPLE_INTERVAL_SECONDS,
        ))


def _night_class(outside_temperature, wind_speed):
    wind = WindReading(speed=wind_speed, entity_id="sensor.wind") if wind_speed is not None else None
    night_class = NightClass.of(HeatingCurveAdviceSample(shape=SHAPE, timestamp=0.0, correction=0.0, wind=wind, outside_temperature=outside_temperature))

    return night_class.key if night_class is not None else None


def test_night_class_bands():
    assert _night_class(-12.1, 5.0) == "night_calm_t0"
    assert _night_class(-12.0, 5.0) == "night_calm_t1"
    assert _night_class(-2.0, 5.0) == "night_calm_t3"
    assert _night_class(11.9, 5.0) == "night_calm_t6"
    assert _night_class(12.0, 5.0) == "night_calm_t7"
    assert _night_class(0.0, 11.9) == "night_calm_t4"
    assert _night_class(0.0, 12.0) == "night_breezy_t4"
    assert _night_class(0.0, 29.0) == "night_storm_t4"
    assert _night_class(None, 5.0) is None
    assert _night_class(0.0, None) is None
    assert NightClass(wind=NightWind.STORM, band=0).key == "night_storm_t0"


def test_flow_correction_is_measured_against_the_night_class_bias():
    advisor = HeatingCurveAdvisor(coefficient=1.8)
    _night(advisor, 2.3, start=START)
    _night(advisor, 2.0, start=RECENT, count=2 * RECOMMENDATION_MINIMUM_DAILY_SAMPLES)

    advice = advisor.advice

    assert advice.median_correction == -0.3
    assert advice.median_raw_correction == 2.0
    assert advice.night_class_biases == {"night_calm_t3": 2.3}


def test_unsettled_bias_is_not_used():
    advisor = HeatingCurveAdvisor(coefficient=1.8)
    _night(advisor, 2.3, start=START, count=RECOMMENDATION_MINIMUM_DAILY_SAMPLES - 1)
    _night(advisor, 2.0, start=RECENT)

    assert advisor.advice.median_correction is None
    assert advisor.advice.night_class_biases == {}


def test_samples_without_a_learned_class_are_left_out():
    advisor = HeatingCurveAdvisor(coefficient=1.8)
    _night(advisor, 2.3, start=START)
    _night(advisor, 2.0, start=RECENT, wind_speed=20.0)

    assert advisor.advice.median_correction is None
    assert advisor.advice.night_class_biases == {"night_calm_t3": 2.3}


def test_each_sample_feeds_the_bias_once():
    advisor = HeatingCurveAdvisor(coefficient=1.8)
    _night(advisor, 2.3, start=START)
    _night(advisor, 2.0, start=RECENT)
    _night(advisor, 2.0, start=RECENT + DAY_SECONDS)

    assert advisor._biases["night_calm_t3"].sample_count == RECOMMENDATION_MINIMUM_DAILY_SAMPLES


def test_bias_fades_out_old_corrections():
    advisor = HeatingCurveAdvisor(coefficient=1.8)
    span = 2000 * RECOMMENDATION_SAMPLE_INTERVAL_SECONDS
    _night(advisor, 2.0, start=START, count=2000)
    _night(advisor, 0.0, start=START + span, count=2000)
    _night(advisor, 0.0, start=START + 2 * span + FLOW_ERROR_WINDOW_SECONDS, count=1)

    assert 0.0 < advisor._biases["night_calm_t3"].value < 1.0


async def test_advisor_persists_and_restores_the_night_class_biases(hass):
    advisor = HeatingCurveAdvisor(coefficient=1.8)
    await advisor.async_added_to_hass(hass, "entry9")
    _night(advisor, 2.3, start=START)
    _night(advisor, 2.0, start=RECENT)
    await advisor._store.async_save(advisor._data_to_save())

    restored = HeatingCurveAdvisor(coefficient=1.8)
    await restored.async_added_to_hass(hass, "entry9")

    assert restored._biases == advisor._biases
    assert restored._biased_until == advisor._biased_until
    assert restored.advice.median_correction == -0.3
    assert {sample.outside_temperature for sample in restored._samples} == {-2.0}


async def test_night_class_biases_are_carried_over_to_another_coefficient(hass):
    advisor = HeatingCurveAdvisor(coefficient=1.8)
    await advisor.async_added_to_hass(hass, "entry11")
    _night(advisor, 2.3, start=START)
    _night(advisor, 2.0, start=RECENT)
    await advisor._store.async_save(advisor._data_to_save())

    changed = HeatingCurveAdvisor(coefficient=2.4)
    await changed.async_added_to_hass(hass, "entry11")

    assert changed._biases["night_calm_t3"].shape == pytest.approx(SHAPE)
    assert changed.advice.night_class_biases == {"night_calm_t3": round(2.3 - (0.6 / 4) * SHAPE, 1)}
    assert changed.advice.median_correction == -0.3


async def test_night_class_biases_without_a_shape_are_dropped_on_another_coefficient(hass):
    advisor = HeatingCurveAdvisor(coefficient=1.8)
    await advisor.async_added_to_hass(hass, "entry12")
    _night(advisor, 2.3, start=START)
    _night(advisor, 2.0, start=RECENT)

    data = advisor._data_to_save()
    data["biases"] = {key: {"value": bias["value"], "sample_count": bias["sample_count"]} for key, bias in data["biases"].items()}
    await advisor._store.async_save(data)

    restored = HeatingCurveAdvisor(coefficient=1.8)
    await restored.async_added_to_hass(hass, "entry12")
    assert restored.advice.night_class_biases == {"night_calm_t3": 2.3}

    changed = HeatingCurveAdvisor(coefficient=2.4)
    await changed.async_added_to_hass(hass, "entry12")
    assert changed._biases == {}
    assert changed.advice.sample_count == advisor.advice.sample_count


def test_bias_without_a_shape_takes_the_shape_of_its_next_sample():
    bias = NightClassBias(value=2.0, sample_count=100).absorb(HeatingCurveAdviceSample(shape=SHAPE, timestamp=START, correction=2.0))

    assert bias.shape == SHAPE
    assert bias.sample_count == 101
