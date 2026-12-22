import logging
import threading
from collections import deque
from dataclasses import asdict, dataclass, replace
from datetime import timedelta
from math import floor
from statistics import median
from typing import Deque, Mapping, Optional

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .entry_data import SatConfig
from .helpers import clamp, timestamp, to_float, weighted_median
from .types import HeatingCurveConfidence, HeatingCurveRecommendation, HeatingSystem, NightWind
from .wind import WindHistory, WindReading
from .wind_sensitivity import WindDay

_LOGGER = logging.getLogger(__name__)

RECOMMENDATION_WINDOW_DAYS = 28
RECOMMENDATION_SAMPLE_WINDOW_SECONDS = 7 * 24 * 60 * 60
RECOMMENDATION_SAMPLE_INTERVAL_SECONDS = 60.0
RECOMMENDATION_COEFFICIENT_SETTLE_SECONDS = 3 * 60 * 60
RECOMMENDATION_MINIMUM_DAYS = 5
RECOMMENDATION_HIGH_CONFIDENCE_DAYS = 10
RECOMMENDATION_MINIMUM_DAILY_SAMPLES = 60
RECOMMENDATION_MINIMUM_SAMPLES = RECOMMENDATION_MINIMUM_DAYS * RECOMMENDATION_MINIMUM_DAILY_SAMPLES
RECOMMENDATION_MINIMUM_SHAPE = 4.0
RECOMMENDATION_MAXIMUM_ERROR_CELSIUS = 0.2
RECOMMENDATION_STEADY_WINDOW_SECONDS = 1800
RECOMMENDATION_STEADY_RANGE_CELSIUS = 0.4
RECOMMENDATION_REQUEST_TOLERANCE_CELSIUS = 0.5
RECOMMENDATION_MAXIMUM_SUN_ELEVATION = 0.0
RECOMMENDATION_RELIABLE_SHAPE = 8.0
RECOMMENDATION_HOLD_TOLERANCE = 0.2
RECOMMENDATION_MINIMUM_STEP_LIMIT = 0.5
RECOMMENDATION_RELATIVE_STEP_LIMIT = 0.5
RECOMMENDATION_AGREEMENT_THRESHOLD = 2 / 3
RECOMMENDATION_HIGH_CONFIDENCE_AGREEMENT = 0.8

FLOW_ERROR_WINDOW_SECONDS = 3 * 24 * 60 * 60

NIGHT_BAND_COUNT = 8
NIGHT_BIAS_MEMORY_SAMPLES = 1440
NIGHT_BAND_WIDTH_CELSIUS = 4.0
NIGHT_LOWEST_BAND_EDGE_CELSIUS = -12.0
NIGHT_STORM_WIND_SPEED = 29.0
NIGHT_BREEZY_WIND_SPEED = 12.0

MINIMUM_COEFFICIENT = 0.1
MAXIMUM_COEFFICIENT = 12.0

STORAGE_VERSION = 1
STORAGE_SAVE_INTERVAL_SECONDS = 300.0


class HeatingCurve:
    """Compute and store heating curve targets based on outdoor temperature."""

    def __init__(self, heating_system: HeatingSystem, coefficient: float):
        self._value: Optional[float] = None
        self._shape: Optional[float] = None
        self._coefficient: float = coefficient
        self._heating_system: HeatingSystem = heating_system

    @property
    def value(self) -> Optional[float]:
        return self._value

    @property
    def shape(self) -> Optional[float]:
        """Return the unscaled curve value the current value was derived from."""
        return self._shape

    @staticmethod
    def from_config(config: SatConfig):
        """Build a heating curve using values from the integration config."""
        return HeatingCurve(heating_system=config.heating_system, coefficient=config.pid.heating_curve_coefficient)

    @staticmethod
    def calculate(target_temperature: float, outside_temperature: float) -> float:
        """Return the unscaled curve value for the given target and outdoor temperatures."""
        return 4 * (target_temperature - 20) + 0.03 * (outside_temperature - 20) ** 2 - 0.4 * (outside_temperature - 20)

    def reset(self):
        """Clear the cached curve value."""
        self._value = None
        self._shape = None

    def update(self, target_temperature: float, outside_temperature: float) -> None:
        """Recalculate and store the scaled curve value for the current conditions."""
        self._shape = self.calculate(target_temperature, outside_temperature)
        self._value = round(self._heating_system.base_offset + ((self._coefficient / 4) * self._shape), 1)


@dataclass(frozen=True, slots=True)
class HeatingCurveAdviceSample:
    """Single observation of the sustained correction the PID applies on top of the curve."""

    shape: float
    timestamp: float
    correction: float
    wind: Optional[WindReading] = None
    outside_temperature: Optional[float] = None

    @property
    def coefficient_delta(self) -> float:
        """Return the coefficient change that would absorb this correction into the curve."""
        return 4 * self.correction / self.shape

    def rebased(self, coefficient_change: float) -> "HeatingCurveAdviceSample":
        """Return the sample as it would have been measured on a curve with the changed coefficient."""
        return replace(self, correction=self.correction - (coefficient_change / 4) * self.shape)


@dataclass(frozen=True, slots=True)
class NightClass:
    """Wind band and outside temperature band of a night class."""

    band: int
    wind: NightWind

    @property
    def key(self) -> str:
        return f"night_{self.wind.value}_t{self.band}"

    @staticmethod
    def of(sample: HeatingCurveAdviceSample) -> Optional["NightClass"]:
        """Return the night class of the sample's wind speed and outside temperature."""
        if sample.wind is None or sample.outside_temperature is None:
            return None

        band = floor((sample.outside_temperature - NIGHT_LOWEST_BAND_EDGE_CELSIUS) / NIGHT_BAND_WIDTH_CELSIUS) + 1
        return NightClass(wind=NightClass._wind(sample.wind.speed), band=min(max(band, 0), NIGHT_BAND_COUNT - 1))

    @staticmethod
    def _wind(speed: float) -> NightWind:
        if speed >= NIGHT_STORM_WIND_SPEED:
            return NightWind.STORM

        if speed >= NIGHT_BREEZY_WIND_SPEED:
            return NightWind.BREEZY

        return NightWind.CALM


@dataclass(frozen=True, slots=True)
class NightClassBias:
    """Running average flow correction and curve shape of a night class, and its sample count."""

    value: float = 0.0
    sample_count: int = 0
    shape: Optional[float] = None

    @property
    def settled(self) -> bool:
        return self.sample_count >= RECOMMENDATION_MINIMUM_DAILY_SAMPLES

    def absorb(self, sample: HeatingCurveAdviceSample) -> "NightClassBias":
        """Return the bias with the sample added to its running averages."""
        sample_count = self.sample_count + 1
        weight = max(1 / sample_count, 1 / NIGHT_BIAS_MEMORY_SAMPLES)
        shape = sample.shape if self.shape is None else self.shape + weight * (sample.shape - self.shape)

        return NightClassBias(value=self.value + weight * (sample.correction - self.value), sample_count=sample_count, shape=shape)

    def rebased(self, coefficient_change: float) -> "NightClassBias":
        """Return the bias as it would have been measured on a curve with the changed coefficient."""
        return replace(self, value=self.value - (coefficient_change / 4) * self.shape)


@dataclass(frozen=True, slots=True)
class HeatingCurveDailyEstimate:
    """Coefficient implied by the samples recorded on a single day."""

    sample_count: int
    coefficient: float
    shape: Optional[float] = None
    wind_speed: Optional[float] = None


@dataclass(frozen=True, slots=True)
class HeatingCurveAdvice:
    """Heating curve evaluation output."""

    recommendation: HeatingCurveRecommendation
    confidence: Optional[HeatingCurveConfidence]
    sample_count: int
    sample_days: int
    median_correction: Optional[float]
    median_raw_correction: Optional[float]
    estimated_coefficient: Optional[float]
    suggested_coefficient: Optional[float]
    daily_coefficients: Mapping[str, float]
    daily_wind_speeds: Mapping[str, float]
    night_class_biases: Mapping[str, float]
    wind_days: list[WindDay]


class HeatingCurveAdvisor:
    """Recommend heating curve adjustments based on the sustained PID correction.

    A well-tuned curve makes the PID output match the curve value, so the
    correction the controller keeps applying on top of the curve is the
    direct measure of how far the coefficient is off. Since the curve value
    is base + (coefficient / 4) * shape, each sample implies a coefficient
    delta of 4 * correction / shape.

    Samples are grouped per day so that a single unusual day, such as a storm
    or a party, cannot dominate the outcome: every qualifying day yields one
    estimate and the recommendation follows the median of those estimates.
    Within a day the samples are weighted by shape, because the same
    correction says a lot more about the coefficient in cold weather than
    in mild weather.
    """

    def __init__(self, coefficient: float) -> None:
        self._coefficient = coefficient
        self._store: Optional[Store] = None
        self._hass: Optional[HomeAssistant] = None
        self._saved_at: Optional[float] = None
        self._biased_until: Optional[float] = None
        self._coefficient_changed_at: Optional[float] = None
        self._lock = threading.Lock()
        self._advice: Optional[HeatingCurveAdvice] = None
        self._biases: dict[str, NightClassBias] = {}
        self._days: dict[str, HeatingCurveDailyEstimate] = {}
        self._samples: Deque[HeatingCurveAdviceSample] = deque()

    async def async_added_to_hass(self, hass: HomeAssistant, entry_id: str) -> None:
        """Restore the recorded samples from storage when the integration loads."""
        self._hass = hass
        self._store = Store(hass, STORAGE_VERSION, f"sat.curve_advisor.{entry_id}")

        if not (data := await self._store.async_load()):
            return

        self._biased_until = data.get("biased_until")
        self._coefficient_changed_at = data.get("coefficient_changed_at")
        self._samples = deque(self._sample_from_data(sample) for sample in data.get("samples", []))
        self._days = {day: HeatingCurveDailyEstimate(**estimate) for day, estimate in data.get("days", {}).items()}
        self._biases = {key: NightClassBias(value=bias["value"], sample_count=bias["sample_count"], shape=bias.get("shape")) for key, bias in data.get("biases", {}).items()}

        if (coefficient_change := self._coefficient - to_float(data.get("coefficient"), self._coefficient)) != 0:
            self._rebase(coefficient_change)
            self._coefficient_changed_at = timestamp()
            self._store.async_delay_save(self._data_to_save)

        self._prune(timestamp())
        self._advice = None

        _LOGGER.debug("Restored %d heating curve advisor samples.", len(self._samples))

    def adopt_days(self, days: list[WindDay]) -> None:
        """Add the days within the window that the advisor has no estimate of itself."""
        cutoff = self._first_day(timestamp())
        adopted = {
            day.date: HeatingCurveDailyEstimate(sample_count=day.sample_count, coefficient=day.coefficient, wind_speed=day.wind_speed)
            for day in days
            if day.date >= cutoff
        }

        self._days = {**adopted, **self._days}
        self._advice = None

    def _rebase(self, coefficient_change: float) -> None:
        """Carry the samples and biases over to the changed coefficient, dropping the biases without a known shape."""
        self._samples = deque(sample.rebased(coefficient_change) for sample in self._samples)
        self._biases = {key: bias.rebased(coefficient_change) for key, bias in self._biases.items() if bias.shape is not None}

    def record(self, sample: HeatingCurveAdviceSample) -> None:
        """Record the correction the PID currently applies on top of the curve."""
        if sample.shape < RECOMMENDATION_MINIMUM_SHAPE or self._settling(sample.timestamp):
            return

        with self._lock:
            if self._samples and (sample.timestamp - self._samples[-1].timestamp) < RECOMMENDATION_SAMPLE_INTERVAL_SECONDS:
                return

            self._samples.append(sample)
            self._learn_biases(sample.timestamp)
            self._prune(sample.timestamp)
            self._advice = None

        self._schedule_save(sample.timestamp)

    def _settling(self, now: float) -> bool:
        return self._coefficient_changed_at is not None and (now - self._coefficient_changed_at) < RECOMMENDATION_COEFFICIENT_SETTLE_SECONDS

    @property
    def first_timestamp_without_wind(self) -> Optional[float]:
        """Return when the oldest sample without a wind speed was recorded."""
        return next((sample.timestamp for sample in list(self._samples) if sample.wind is None), None)

    def backfill_wind(self, hourly: Mapping[float, WindReading]) -> int:
        """Give the samples recorded without a wind speed the mean wind speed of their hour."""
        filled = 0

        with self._lock:
            for index, sample in enumerate(self._samples):
                if sample.wind is None and (wind := hourly.get(WindHistory.hour(sample.timestamp))) is not None:
                    self._samples[index] = replace(sample, wind=wind)
                    filled += 1

            if filled:
                self._advice = None

        if filled and self._store is not None:
            self._store.async_delay_save(self._data_to_save)

        return filled

    def implied_coefficient(self, sample: Optional[HeatingCurveAdviceSample]) -> Optional[float]:
        """Return the coefficient that would have absorbed the correction of this sample."""
        if sample is None or sample.shape < RECOMMENDATION_MINIMUM_SHAPE or self._settling(sample.timestamp):
            return None

        return round(clamp(self._coefficient + sample.coefficient_delta, MINIMUM_COEFFICIENT, MAXIMUM_COEFFICIENT), 2)

    def _learn_biases(self, now: float) -> None:
        """Add the corrections older than the flow error window to the biases of their night classes."""
        cutoff = now - FLOW_ERROR_WINDOW_SECONDS

        for sample in self._samples:
            if sample.timestamp > cutoff:
                break

            if self._biased_until is not None and sample.timestamp <= self._biased_until:
                continue

            if (night_class := NightClass.of(sample)) is not None:
                self._biases[night_class.key] = self._biases.get(night_class.key, NightClassBias()).absorb(sample)

            self._biased_until = sample.timestamp

    @staticmethod
    def _day(moment: float) -> str:
        """Return the local date of a timestamp."""
        return dt_util.as_local(dt_util.utc_from_timestamp(moment)).date().isoformat()

    @staticmethod
    def _first_day(now: float) -> str:
        """Return the oldest local date the recommendation looks at."""
        return (dt_util.as_local(dt_util.utc_from_timestamp(now)).date() - timedelta(days=RECOMMENDATION_WINDOW_DAYS - 1)).isoformat()

    def _prune(self, now: float) -> None:
        cutoff = self._first_day(now)
        self._days = {day: estimate for day, estimate in self._estimates(list(self._samples)).items() if day >= cutoff}

        while self._samples and self._samples[0].timestamp < (now - RECOMMENDATION_SAMPLE_WINDOW_SECONDS):
            self._samples.popleft()

    def _schedule_save(self, now: float) -> None:
        if self._hass is None or self._store is None:
            return

        if self._saved_at is not None and (now - self._saved_at) < STORAGE_SAVE_INTERVAL_SECONDS:
            return

        self._saved_at = now
        data = self._data_to_save()
        self._hass.loop.call_soon_threadsafe(self._store.async_delay_save, lambda: data)

    def _data_to_save(self) -> dict:
        return {
            "coefficient": self._coefficient,
            "biased_until": self._biased_until,
            "coefficient_changed_at": self._coefficient_changed_at,
            "samples": [self._sample_to_data(sample) for sample in list(self._samples)],
            "days": {day: asdict(estimate) for day, estimate in dict(self._days).items()},
            "biases": {key: {"value": bias.value, "shape": bias.shape, "sample_count": bias.sample_count} for key, bias in dict(self._biases).items()},
        }

    @staticmethod
    def _sample_to_data(sample: HeatingCurveAdviceSample) -> dict:
        data = {"shape": sample.shape, "timestamp": sample.timestamp, "correction": sample.correction}

        if sample.wind is not None:
            data.update({"wind_speed": sample.wind.speed, "wind_entity_id": sample.wind.entity_id})

        if sample.outside_temperature is not None:
            data["outside_temperature"] = sample.outside_temperature

        return data

    @staticmethod
    def _sample_from_data(data: dict) -> HeatingCurveAdviceSample:
        wind = WindReading(speed=data["wind_speed"], entity_id=data["wind_entity_id"]) if data.get("wind_speed") is not None else None

        return HeatingCurveAdviceSample(
            wind=wind,
            shape=data["shape"],
            timestamp=data["timestamp"],
            correction=data["correction"],
            outside_temperature=data.get("outside_temperature"),
        )

    @property
    def advice(self) -> HeatingCurveAdvice:
        """Evaluate the recorded corrections into a recommendation."""
        if self._advice is None:
            self._advice = self._evaluate(list(self._samples))

        return self._advice

    def _evaluate(self, samples: list[HeatingCurveAdviceSample]) -> HeatingCurveAdvice:
        days = self._estimates(samples)
        sample_count = sum(estimate.sample_count for estimate in days.values())
        estimates = {day: estimate for day, estimate in days.items() if estimate.sample_count >= RECOMMENDATION_MINIMUM_DAILY_SAMPLES}

        if not estimates:
            return self._insufficient(samples, estimates, sample_count)

        coefficient_delta = float(median(estimate.coefficient for estimate in estimates.values())) - self._coefficient
        estimated_coefficient = self._coefficient_for(coefficient_delta)

        if len(estimates) < RECOMMENDATION_MINIMUM_DAYS:
            return replace(self._insufficient(samples, estimates, sample_count), estimated_coefficient=estimated_coefficient)

        recommendation = self._recommendation_for(coefficient_delta)
        agreeing_days = sum(1 for estimate in estimates.values() if self._recommendation_for(estimate.coefficient - self._coefficient) is recommendation)
        agreement = agreeing_days / len(estimates)

        if agreement < RECOMMENDATION_AGREEMENT_THRESHOLD:
            recommendation = HeatingCurveRecommendation.HOLD

        return HeatingCurveAdvice(
            recommendation=recommendation,
            confidence=self._confidence_for(len(estimates), agreement, self._is_reliable(estimates)),
            sample_count=sample_count,
            sample_days=len(estimates),
            night_class_biases=self._night_class_biases(),
            median_correction=self._median_flow_error(samples),
            estimated_coefficient=estimated_coefficient,
            median_raw_correction=self._median_raw_correction(samples),
            suggested_coefficient=self._suggested_for(recommendation, estimated_coefficient),
            daily_coefficients=self._daily_coefficients(estimates),
            daily_wind_speeds=self._daily_wind_speeds(estimates),
            wind_days=self._wind_days(estimates),
        )

    def _insufficient(self, samples: list[HeatingCurveAdviceSample], estimates: Mapping[str, HeatingCurveDailyEstimate], sample_count: int) -> HeatingCurveAdvice:
        return HeatingCurveAdvice(
            recommendation=HeatingCurveRecommendation.INSUFFICIENT_SAMPLES,
            confidence=None,
            sample_count=sample_count,
            suggested_coefficient=None,
            sample_days=len(estimates),
            night_class_biases=self._night_class_biases(),
            estimated_coefficient=None,
            median_correction=self._median_flow_error(samples),
            median_raw_correction=self._median_raw_correction(samples),
            daily_coefficients=self._daily_coefficients(estimates),
            daily_wind_speeds=self._daily_wind_speeds(estimates),
            wind_days=self._wind_days(estimates),
        )

    @staticmethod
    def _median_raw_correction(samples: list[HeatingCurveAdviceSample]) -> Optional[float]:
        if not samples:
            return None

        return round(float(median(sample.correction for sample in samples)), 1)

    def _median_flow_error(self, samples: list[HeatingCurveAdviceSample]) -> Optional[float]:
        """Return the median difference between the recent corrections and the biases of their night classes."""
        errors = [
            sample.correction - bias.value
            for sample in samples
            if (self._biased_until is None or sample.timestamp > self._biased_until) and (bias := self._settled_bias(sample)) is not None
        ]

        if not errors:
            return None

        return round(float(median(errors)), 1)

    def _settled_bias(self, sample: HeatingCurveAdviceSample) -> Optional[NightClassBias]:
        if (night_class := NightClass.of(sample)) is None or (bias := self._biases.get(night_class.key)) is None or not bias.settled:
            return None

        return bias

    def _night_class_biases(self) -> dict[str, float]:
        return {key: round(bias.value, 1) for key, bias in sorted(dict(self._biases).items()) if bias.settled}

    def _daily_coefficients(self, estimates: Mapping[str, HeatingCurveDailyEstimate]) -> dict[str, float]:
        return {day: round(estimate.coefficient, 1) for day, estimate in estimates.items()}

    def _wind_days(self, estimates: Mapping[str, HeatingCurveDailyEstimate]) -> list[WindDay]:
        return [
            WindDay(
                date=day,
                wind_speed=estimate.wind_speed,
                sample_count=estimate.sample_count,
                coefficient=round(estimate.coefficient, 3),
            )
            for day, estimate in estimates.items()
            if estimate.wind_speed is not None
        ]

    @staticmethod
    def _daily_wind_speeds(estimates: Mapping[str, HeatingCurveDailyEstimate]) -> dict[str, float]:
        return {day: estimate.wind_speed for day, estimate in estimates.items() if estimate.wind_speed is not None}

    @staticmethod
    def _is_reliable(estimates: Mapping[str, HeatingCurveDailyEstimate]) -> bool:
        """Return whether the days with a known curve shape were typically cold enough to measure against."""
        shapes = [estimate.shape for estimate in estimates.values() if estimate.shape is not None]
        return bool(shapes) and float(median(shapes)) >= RECOMMENDATION_RELIABLE_SHAPE

    def _estimates(self, samples: list[HeatingCurveAdviceSample]) -> dict[str, HeatingCurveDailyEstimate]:
        """Return the most complete estimate of every day, oldest first."""
        estimates = dict(self._days)

        for day, estimate in self._daily_estimates(samples).items():
            if (kept := estimates.get(day)) is None or estimate.sample_count >= kept.sample_count:
                estimates[day] = estimate

        return dict(sorted(estimates.items()))

    def _daily_estimates(self, samples: list[HeatingCurveAdviceSample]) -> dict[str, HeatingCurveDailyEstimate]:
        grouped: dict[str, list[HeatingCurveAdviceSample]] = {}

        for sample in samples:
            grouped.setdefault(self._day(sample.timestamp), []).append(sample)

        return {
            day: HeatingCurveDailyEstimate(
                sample_count=len(day_samples),
                wind_speed=self._median_wind_speed(day_samples),
                shape=float(median(sample.shape for sample in day_samples)),
                coefficient=clamp(self._coefficient + weighted_median(
                    [sample.coefficient_delta for sample in day_samples],
                    [sample.shape for sample in day_samples],
                ), MINIMUM_COEFFICIENT, MAXIMUM_COEFFICIENT),
            )
            for day, day_samples in grouped.items()
        }

    @staticmethod
    def _median_wind_speed(samples: list[HeatingCurveAdviceSample]) -> Optional[float]:
        if not (speeds := [sample.wind.speed for sample in samples if sample.wind is not None]):
            return None

        return round(float(median(speeds)), 1)

    def _coefficient_for(self, coefficient_delta: float) -> float:
        return round(clamp(self._coefficient + coefficient_delta, MINIMUM_COEFFICIENT, MAXIMUM_COEFFICIENT), 1)

    @staticmethod
    def _recommendation_for(coefficient_delta: float) -> HeatingCurveRecommendation:
        if coefficient_delta >= RECOMMENDATION_HOLD_TOLERANCE:
            return HeatingCurveRecommendation.INCREASE

        if coefficient_delta <= -RECOMMENDATION_HOLD_TOLERANCE:
            return HeatingCurveRecommendation.DECREASE

        return HeatingCurveRecommendation.HOLD

    @staticmethod
    def _confidence_for(days: int, agreement: float, reliable: bool) -> HeatingCurveConfidence:
        """Mild weather leaves little curve to measure against, so it never earns more than low confidence."""
        if not reliable or agreement < RECOMMENDATION_AGREEMENT_THRESHOLD:
            return HeatingCurveConfidence.LOW

        if days >= RECOMMENDATION_HIGH_CONFIDENCE_DAYS and agreement >= RECOMMENDATION_HIGH_CONFIDENCE_AGREEMENT:
            return HeatingCurveConfidence.HIGH

        return HeatingCurveConfidence.MEDIUM

    def _suggested_for(self, recommendation: HeatingCurveRecommendation, estimated_coefficient: float) -> float:
        if recommendation is HeatingCurveRecommendation.HOLD:
            return self._coefficient

        step_limit = max(RECOMMENDATION_MINIMUM_STEP_LIMIT, RECOMMENDATION_RELATIVE_STEP_LIMIT * self._coefficient)
        step = clamp(estimated_coefficient - self._coefficient, -step_limit, step_limit)

        return self._coefficient_for(step)
