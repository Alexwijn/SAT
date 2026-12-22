"""Daily per-room history of how well each room is supplied with heat."""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import asdict, dataclass, field, replace
from datetime import date, timedelta
from math import log
from statistics import fmean, median
from typing import Deque, Optional

from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .helpers import float_value
from .types import RoomBalanceStatus

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
STORAGE_SAVE_INTERVAL_SECONDS = 300.0

MAIN_ROOM_ID = "main"
HISTORY_RETENTION_DAYS = 90
SAMPLE_INTERVAL_SECONDS = 300.0

WARM_UP_MINIMUM_SPAN_SECONDS = 1800.0
WARM_UP_MINIMUM_SHORTFALL_CELSIUS = 0.3

HEAT_RISE_MINIMUM_SPAN_SECONDS = 600.0

COOLING_MINIMUM_SPAN_SECONDS = 7200.0
COOLING_MINIMUM_DROP_CELSIUS = 0.3
COOLING_MINIMUM_DIFFERENCE_CELSIUS = 5.0
COOLING_MINIMUM_DAYS = 3

EVALUATION_WINDOW_DAYS = 14
MINIMUM_DAILY_SAMPLES = 12
MINIMUM_TARGET_SAMPLES = 12
MINIMUM_QUALIFYING_DAYS = 5
MINIMUM_COMPARABLE_ROOMS = 2
MINIMUM_WARM_UP_EPISODES = 3

FALLING_SHORT_CELSIUS = 0.5
HIGH_DEMAND_MINIMUM_DIFFERENCE = 0.5
UNDERSUPPLIED_MINIMUM_SIGNALS = 2
SENSOR_MISMATCH_MAXIMUM_CALLING = 0.3

SLOW_RESPONSE_RATIO = 0.67
FAST_RESPONSE_RATIO = 1.5

VALVE_SATURATED_PERCENT = 90.0
VALVE_THROTTLED_PERCENT = 30.0

UNIQUE_ID_WINDOW_OPEN = "window_open"
UNIQUE_ID_CALIBRATED = "calibrated"
UNIQUE_ID_VALVE_ALARM = "valve_alarm"
UNIQUE_ID_DEVICE_TEMPERATURE = "device_temperature"


@dataclass(frozen=True, slots=True)
class RoomSignalReading:
    """Optional extras reported by the device that controls a room."""

    window_open: bool = False
    valve_alarm: bool = False
    valve_uncalibrated: bool = False
    device_temperature: Optional[float] = None


class RoomSignals:
    """Find optional signals through the device registry, without relying on a device model."""

    @staticmethod
    def read(hass: HomeAssistant, entity_id: str) -> RoomSignalReading:
        registry = er.async_get(hass)

        if (entry := registry.async_get(entity_id)) is None or entry.device_id is None:
            return RoomSignalReading()

        entries = er.async_entries_for_device(registry, entry.device_id)

        return RoomSignalReading(
            window_open=any(RoomSignals._is_on(hass, item) for item in entries if RoomSignals._is_window(item)),
            valve_alarm=any(RoomSignals._is_on(hass, item) for item in entries if RoomSignals._is_valve_alarm(item)),
            valve_uncalibrated=any(RoomSignals._is_off(hass, item) for item in entries if RoomSignals._is_calibration(item)),
            device_temperature=RoomSignals._device_temperature(hass, entries),
        )

    @staticmethod
    def _is_on(hass: HomeAssistant, entry: er.RegistryEntry) -> bool:
        return (state := hass.states.get(entry.entity_id)) is not None and state.state == STATE_ON

    @staticmethod
    def _is_off(hass: HomeAssistant, entry: er.RegistryEntry) -> bool:
        return (state := hass.states.get(entry.entity_id)) is not None and state.state == STATE_OFF

    @staticmethod
    def _is_window(entry: er.RegistryEntry) -> bool:
        if entry.domain != "binary_sensor":
            return False

        return (entry.device_class or entry.original_device_class) == BinarySensorDeviceClass.WINDOW or UNIQUE_ID_WINDOW_OPEN in entry.unique_id

    @staticmethod
    def _is_valve_alarm(entry: er.RegistryEntry) -> bool:
        return entry.domain == "binary_sensor" and UNIQUE_ID_VALVE_ALARM in entry.unique_id

    @staticmethod
    def _is_calibration(entry: er.RegistryEntry) -> bool:
        return entry.domain == "binary_sensor" and UNIQUE_ID_CALIBRATED in entry.unique_id

    @staticmethod
    def _device_temperature(hass: HomeAssistant, entries: list[er.RegistryEntry]) -> Optional[float]:
        candidates = [
            item for item in entries
            if item.domain == "sensor" and (item.device_class or item.original_device_class) == SensorDeviceClass.TEMPERATURE
        ]

        named = [item for item in candidates if UNIQUE_ID_DEVICE_TEMPERATURE in item.unique_id]
        chosen = named if named else candidates

        if len(chosen) != 1 or (state := hass.states.get(chosen[0].entity_id)) is None:
            return None

        return float_value(state.state)


@dataclass(frozen=True, slots=True)
class BoilerObservation:
    """State of the heating system at the moment the rooms were observed."""

    eligible: bool
    heating: bool
    flame_active: bool
    flow_temperature: Optional[float]
    enabled: bool = False
    solar_gain: bool = False
    sun_below_horizon: bool = False
    outside_temperature: Optional[float] = None


@dataclass(frozen=True, slots=True)
class RoomObservation:
    """State of a single room at a moment in time."""

    room_id: str
    steady: bool = False
    calling: bool = False
    shape: Optional[float] = None
    shortfall: Optional[float] = None
    temperature: Optional[float] = None
    valve_position: Optional[float] = None
    implied_coefficient: Optional[float] = None
    signals: RoomSignalReading = RoomSignalReading()


@dataclass(frozen=True, slots=True)
class RoomBalanceDay:
    """Summary of one room over a single completed day."""

    date: str
    room_id: str
    sample_count: int = 0
    target_samples: int = 0
    on_target_samples: int = 0
    calling_fraction: float = 0.0
    shape: Optional[float] = None
    shortfall: Optional[float] = None
    heat_rise: Optional[float] = None
    valve_position: Optional[float] = None
    warm_up_response: Optional[float] = None
    warm_up_episodes: int = 0
    implied_coefficient: Optional[float] = None
    cooling_time_constant: Optional[float] = None

    @property
    def ordinal(self) -> int:
        return date.fromisoformat(self.date).toordinal()


@dataclass(slots=True)
class RoomBalanceAccumulator:
    """Raw values collected for a room during the current day."""

    target_samples: int = 0
    calling_samples: int = 0
    on_target_samples: int = 0
    shapes: list[float] = field(default_factory=list)
    shortfalls: list[float] = field(default_factory=list)
    heat_rises: list[float] = field(default_factory=list)
    valve_positions: list[float] = field(default_factory=list)
    warm_up_responses: list[float] = field(default_factory=list)
    implied_coefficients: list[float] = field(default_factory=list)
    cooling_time_constants: list[float] = field(default_factory=list)

    @property
    def has_data(self) -> bool:
        return bool(self.target_samples or self.shortfalls or self.warm_up_responses or self.heat_rises or self.cooling_time_constants)

    def to_day(self, day: str, room_id: str) -> RoomBalanceDay:
        sample_count = len(self.shortfalls)

        return RoomBalanceDay(
            date=day,
            room_id=room_id,
            sample_count=sample_count,
            target_samples=self.target_samples,
            on_target_samples=self.on_target_samples,
            warm_up_episodes=len(self.warm_up_responses),
            calling_fraction=self.calling_samples / sample_count if sample_count else 0.0,
            shape=median(self.shapes) if self.shapes else None,
            shortfall=median(self.shortfalls) if self.shortfalls else None,
            heat_rise=median(self.heat_rises) if self.heat_rises else None,
            valve_position=median(self.valve_positions) if self.valve_positions else None,
            warm_up_response=median(self.warm_up_responses) if self.warm_up_responses else None,
            implied_coefficient=median(self.implied_coefficients) if len(self.implied_coefficients) >= MINIMUM_DAILY_SAMPLES else None,
            cooling_time_constant=median(self.cooling_time_constants) if self.cooling_time_constants else None,
        )


@dataclass(frozen=True, slots=True)
class TimeOnTarget:
    """Samples of a room with a target, and how many of them found it warm enough."""

    days: int = 0
    samples: int = 0
    on_target_samples: int = 0

    @property
    def hours(self) -> float:
        """Return the time the samples cover."""
        return self.samples * SAMPLE_INTERVAL_SECONDS / 3600

    @property
    def percentage(self) -> Optional[float]:
        """Return the share of the samples that were on target."""
        if self.samples < MINIMUM_TARGET_SAMPLES:
            return None

        return round(self.on_target_samples / self.samples * 100, 1)


@dataclass(frozen=True, slots=True)
class CoolingPoint:
    """Temperatures seen while a room cools down."""

    timestamp: float
    temperature: float
    outside_temperature: float


class RoomCoolingTracker:
    """Measure how slowly a room loses heat to the outside once the boiler stops."""

    def __init__(self) -> None:
        self._points: list[CoolingPoint] = []

    def update(self, active: bool, point: Optional[CoolingPoint]) -> Optional[float]:
        """Return the time constant in hours once enough cooling has been seen."""
        if not active or point is None or point.temperature - point.outside_temperature < COOLING_MINIMUM_DIFFERENCE_CELSIUS:
            self._points = []
            return None

        self._points.append(point)
        first = self._points[0]
        elapsed = point.timestamp - first.timestamp

        if elapsed < COOLING_MINIMUM_SPAN_SECONDS or (first.temperature - point.temperature) < COOLING_MINIMUM_DROP_CELSIUS:
            return None

        outside_temperature = fmean(item.outside_temperature for item in self._points)
        self._points = [point]

        if point.temperature <= outside_temperature:
            return None

        return -(elapsed / 3600) / log((point.temperature - outside_temperature) / (first.temperature - outside_temperature))


@dataclass(frozen=True, slots=True)
class WarmUpPoint:
    """Temperatures seen during a warm-up episode."""

    timestamp: float
    temperature: float
    flow_temperature: float


class RoomWarmUpTracker:
    """Measure how fast a room heats for the flow temperature it receives."""

    def __init__(self) -> None:
        self._points: list[WarmUpPoint] = []

    def update(self, active: bool, point: Optional[WarmUpPoint]) -> Optional[float]:
        """Return the response in °C per hour per °C of flow excess once an episode completes."""
        if not active or point is None:
            self._points = []
            return None

        self._points.append(point)
        first = self._points[0]
        elapsed = point.timestamp - first.timestamp

        if elapsed < WARM_UP_MINIMUM_SPAN_SECONDS:
            return None

        excess = fmean(item.flow_temperature - item.temperature for item in self._points)
        rate = (point.temperature - first.temperature) * 3600 / elapsed
        self._points = [point]

        if rate <= 0 or excess <= 0:
            return None

        return rate / excess


class RoomHeatRiseTracker:
    """Measure how much the device in a room warms up while the boiler fires."""

    def __init__(self) -> None:
        self._started_at: Optional[float] = None
        self._lowest: Optional[float] = None
        self._highest: Optional[float] = None

    def update(self, flame_active: bool, temperature: Optional[float], now: float) -> Optional[float]:
        """Return the rise in °C when a long enough flame period ends."""
        if flame_active:
            if self._started_at is None:
                self._started_at = now

            if temperature is not None:
                self._lowest = temperature if self._lowest is None else min(self._lowest, temperature)
                self._highest = temperature if self._highest is None else max(self._highest, temperature)

            return None

        started_at, lowest, highest = self._started_at, self._lowest, self._highest
        self._started_at = self._lowest = self._highest = None

        if started_at is None or lowest is None or (now - started_at) < HEAT_RISE_MINIMUM_SPAN_SECONDS:
            return None

        return highest - lowest


@dataclass(frozen=True, slots=True)
class RoomBalance:
    """Evaluation of one room against the rest of the house."""

    status: RoomBalanceStatus = RoomBalanceStatus.INSUFFICIENT_DATA
    days: int = 0
    cooling_days: int = 0
    warm_up_episodes: int = 0
    shape: Optional[float] = None
    shortfall: Optional[float] = None
    heat_rise: Optional[float] = None
    flow_premium: Optional[float] = None
    valve_position: Optional[float] = None
    calling_fraction: Optional[float] = None
    warm_up_response: Optional[float] = None
    implied_coefficient: Optional[float] = None
    reference_coefficient: Optional[float] = None
    cooling_time_constant: Optional[float] = None
    reference_warm_up_response: Optional[float] = None

    def heat_loss(self, difference: Optional[float]) -> Optional[float]:
        """Return the °C per hour the room loses at a temperature difference with outside."""
        if difference is None or self.cooling_time_constant is None or self.cooling_days < COOLING_MINIMUM_DAYS:
            return None

        return max(difference, 0.0) / self.cooling_time_constant


class RoomBalanceEvaluator:
    """Compare rooms with each other over the recent days."""

    @staticmethod
    def evaluate(days: list[RoomBalanceDay], today: int) -> dict[str, RoomBalance]:
        summaries = RoomBalanceEvaluator._summaries(days, today)
        comparable = {room_id: summary for room_id, summary in summaries.items() if summary.days >= MINIMUM_QUALIFYING_DAYS}

        if len(comparable) < MINIMUM_COMPARABLE_ROOMS:
            return summaries

        responses = [summary.warm_up_response for summary in comparable.values() if RoomBalanceEvaluator._has_response(summary)]
        coefficients = [summary.implied_coefficient for summary in comparable.values() if summary.implied_coefficient is not None]

        reference_response = median(responses) if len(responses) >= MINIMUM_COMPARABLE_ROOMS else None
        reference_coefficient = median(coefficients) if len(coefficients) >= MINIMUM_COMPARABLE_ROOMS else None

        rooms = {
            room_id: replace(summary, reference_coefficient=reference_coefficient, reference_warm_up_response=reference_response)
            for room_id, summary in comparable.items()
        }

        rooms = {
            room_id: replace(room, status=RoomBalanceEvaluator._supply_status(room), flow_premium=RoomBalanceEvaluator._flow_premium(room))
            for room_id, room in rooms.items()
        }

        any_undersupplied = any(room.status == RoomBalanceStatus.UNDERSUPPLIED for room in rooms.values())

        return summaries | {
            room_id: replace(room, status=RoomBalanceStatus.OVERSUPPLIED) if any_undersupplied and RoomBalanceEvaluator._is_oversupplied(room) else room
            for room_id, room in rooms.items()
        }

    @staticmethod
    def _summaries(days: list[RoomBalanceDay], today: int) -> dict[str, RoomBalance]:
        grouped: dict[str, list[RoomBalanceDay]] = {}

        for day in days:
            if today - EVALUATION_WINDOW_DAYS <= day.ordinal < today:
                grouped.setdefault(day.room_id, []).append(day)

        return {room_id: RoomBalanceEvaluator._summary(room_days) for room_id, room_days in grouped.items()}

    @staticmethod
    def _summary(days: list[RoomBalanceDay]) -> RoomBalance:
        qualifying = [day for day in days if day.sample_count >= MINIMUM_DAILY_SAMPLES]
        coefficients = [day.implied_coefficient for day in qualifying if day.implied_coefficient is not None]

        def middle(values: list[Optional[float]]) -> Optional[float]:
            present = [value for value in values if value is not None]
            return median(present) if present else None

        return RoomBalance(
            days=len(qualifying),
            warm_up_episodes=sum(day.warm_up_episodes for day in days),
            cooling_days=sum(day.cooling_time_constant is not None for day in days),
            shape=middle([day.shape for day in qualifying]),
            shortfall=middle([day.shortfall for day in qualifying]),
            heat_rise=middle([day.heat_rise for day in days]),
            valve_position=middle([day.valve_position for day in qualifying]),
            calling_fraction=middle([day.calling_fraction for day in qualifying]),
            warm_up_response=middle([day.warm_up_response for day in days]),
            cooling_time_constant=middle([day.cooling_time_constant for day in days]),
            implied_coefficient=median(coefficients) if len(coefficients) >= MINIMUM_QUALIFYING_DAYS else None,
        )

    @staticmethod
    def _has_response(room: RoomBalance) -> bool:
        return room.warm_up_response is not None and room.warm_up_episodes >= MINIMUM_WARM_UP_EPISODES

    @staticmethod
    def _excess_demand(room: RoomBalance) -> Optional[float]:
        """Return how far the coefficient of a room is above the reference, when both are known."""
        if room.implied_coefficient is None or room.reference_coefficient is None:
            return None

        return room.implied_coefficient - room.reference_coefficient

    @staticmethod
    def _flow_premium(room: RoomBalance) -> Optional[float]:
        if room.shape is None or (excess_demand := RoomBalanceEvaluator._excess_demand(room)) is None:
            return None

        return round(max(0.0, excess_demand) / 4 * room.shape, 1)

    @staticmethod
    def _supply_status(room: RoomBalance) -> RoomBalanceStatus:
        falling_short = room.shortfall is not None and room.shortfall >= FALLING_SHORT_CELSIUS

        if falling_short and room.calling_fraction is not None and room.calling_fraction < SENSOR_MISMATCH_MAXIMUM_CALLING:
            return RoomBalanceStatus.SENSOR_MISMATCH

        signals = sum([RoomBalanceEvaluator._is_high_demand(room), falling_short, RoomBalanceEvaluator._is_slow(room)])
        valve_saturated = room.valve_position is not None and room.valve_position >= VALVE_SATURATED_PERCENT

        if signals >= UNDERSUPPLIED_MINIMUM_SIGNALS or (signals >= 1 and valve_saturated):
            return RoomBalanceStatus.UNDERSUPPLIED

        return RoomBalanceStatus.BALANCED

    @staticmethod
    def _is_high_demand(room: RoomBalance) -> bool:
        return (excess_demand := RoomBalanceEvaluator._excess_demand(room)) is not None and excess_demand >= HIGH_DEMAND_MINIMUM_DIFFERENCE

    @staticmethod
    def _is_slow(room: RoomBalance) -> bool:
        if room.reference_warm_up_response is None or not RoomBalanceEvaluator._has_response(room):
            return False

        return room.warm_up_response <= room.reference_warm_up_response * SLOW_RESPONSE_RATIO

    @staticmethod
    def _is_oversupplied(room: RoomBalance) -> bool:
        if room.status != RoomBalanceStatus.BALANCED:
            return False

        if (excess_demand := RoomBalanceEvaluator._excess_demand(room)) is not None and excess_demand > 0:
            return False

        if room.valve_position is not None and room.valve_position <= VALVE_THROTTLED_PERCENT:
            return True

        if room.reference_warm_up_response is None or not RoomBalanceEvaluator._has_response(room):
            return False

        return room.warm_up_response >= room.reference_warm_up_response * FAST_RESPONSE_RATIO


class RoomBalanceMonitor:
    """Keep a daily history per room that survives restarts."""

    def __init__(self, entry_id: str, room_ids: list[str]) -> None:
        self._entry_id = entry_id
        self._room_ids: set[str] = {*room_ids, MAIN_ROOM_ID}

        self._store: Optional[Store] = None
        self._hass: Optional[HomeAssistant] = None
        self._saved_at: Optional[float] = None
        self._sampled_at: Optional[float] = None
        self._target_sampled_at: Optional[float] = None

        self._current_date: Optional[str] = None
        self._days: Deque[RoomBalanceDay] = deque()
        self._current: dict[str, RoomBalanceAccumulator] = {}

        self._warm_up: dict[str, RoomWarmUpTracker] = {}
        self._heat_rise: dict[str, RoomHeatRiseTracker] = {}
        self._cooling: dict[str, RoomCoolingTracker] = {}

        self._faults: set[str] = set()
        self._balances: Optional[dict[str, RoomBalance]] = None

    async def async_added_to_hass(self, hass: HomeAssistant) -> None:
        """Restore the history from storage when the integration loads."""
        self._hass = hass
        self._store = Store(hass, STORAGE_VERSION, f"sat.room_balance.{self._entry_id}")

        if not (data := await self._store.async_load()):
            return

        self._balances = None
        self._days = deque(day for day in (RoomBalanceDay(**item) for item in data.get("days", [])) if day.room_id in self._room_ids)
        self._current_date = data.get("current_date")
        self._current = {
            room_id: RoomBalanceAccumulator(**values)
            for room_id, values in data.get("current", {}).items()
            if room_id in self._room_ids
        }

        _LOGGER.debug("Restored %d room balance days.", len(self._days))

    async def async_save_data(self) -> None:
        """Persist the history immediately."""
        if self._store is not None:
            await self._store.async_save(self._data_to_save())

    @property
    def days(self) -> list[RoomBalanceDay]:
        """Completed days of every room, oldest first."""
        return list(self._days)

    def balance(self, room_id: str) -> RoomBalance:
        """Return the evaluation of a room, where a fault reported right now takes precedence."""
        if self._balances is None:
            self._balances = RoomBalanceEvaluator.evaluate(self.days, date.fromisoformat(self._current_date).toordinal()) if self._current_date else {}

        balance = self._balances.get(room_id, RoomBalance())

        return replace(balance, status=RoomBalanceStatus.ROOM_FAULT) if room_id in self._faults else balance

    def time_on_target(self, room_id: str) -> TimeOnTarget:
        """Return how often a room was on target over the recent days, today included."""
        today = self.time_on_target_today(room_id)

        if self._current_date is None:
            return today

        first = date.fromisoformat(self._current_date).toordinal() - EVALUATION_WINDOW_DAYS
        days = [day for day in self._days if day.room_id == room_id and day.target_samples and day.ordinal >= first]

        return TimeOnTarget(
            days=today.days + len(days),
            samples=today.samples + sum(day.target_samples for day in days),
            on_target_samples=today.on_target_samples + sum(day.on_target_samples for day in days),
        )

    def time_on_target_today(self, room_id: str) -> TimeOnTarget:
        """Return how often a room was on target so far today."""
        if (accumulator := self._current.get(room_id)) is None or not accumulator.target_samples:
            return TimeOnTarget()

        return TimeOnTarget(days=1, samples=accumulator.target_samples, on_target_samples=accumulator.on_target_samples)

    def observe(self, boiler: BoilerObservation, rooms: list[RoomObservation], now: float) -> None:
        """Process the current state of all rooms."""
        self._roll_over(now)
        self._faults = {room.room_id for room in rooms if room.signals.valve_alarm}

        for room in rooms:
            self._track_warm_up(boiler, room, now)
            self._track_heat_rise(boiler, room, now)
            self._track_cooling(boiler, room, now)

        self._record_target_samples(boiler, rooms, now)

        if not boiler.eligible or not boiler.heating:
            return

        if self._sampled_at is not None and (now - self._sampled_at) < SAMPLE_INTERVAL_SECONDS:
            return

        self._sampled_at = now

        for room in rooms:
            self._record_steady_sample(room)

        self._schedule_save(now)

    def _record_target_samples(self, boiler: BoilerObservation, rooms: list[RoomObservation], now: float) -> None:
        if not boiler.enabled:
            return

        if self._target_sampled_at is not None and (now - self._target_sampled_at) < SAMPLE_INTERVAL_SECONDS:
            return

        self._target_sampled_at = now

        for room in rooms:
            if room.shortfall is None or self._is_excluded(room):
                continue

            accumulator = self._current.setdefault(room.room_id, RoomBalanceAccumulator())
            accumulator.target_samples += 1
            accumulator.on_target_samples += 1 if room.shortfall < FALLING_SHORT_CELSIUS else 0

        self._schedule_save(now)

    def _record_steady_sample(self, room: RoomObservation) -> None:
        if not room.steady or room.shortfall is None or self._is_excluded(room):
            return

        accumulator = self._current.setdefault(room.room_id, RoomBalanceAccumulator())
        accumulator.shortfalls.append(room.shortfall)
        accumulator.calling_samples += 1 if room.calling else 0

        if room.shape is not None:
            accumulator.shapes.append(room.shape)

        if room.valve_position is not None:
            accumulator.valve_positions.append(room.valve_position)

        if room.implied_coefficient is not None:
            accumulator.implied_coefficients.append(room.implied_coefficient)

    def _track_warm_up(self, boiler: BoilerObservation, room: RoomObservation, now: float) -> None:
        tracker = self._warm_up.setdefault(room.room_id, RoomWarmUpTracker())

        active = (
            boiler.eligible
            and boiler.flame_active
            and not self._is_excluded(room)
            and room.shortfall is not None
            and room.shortfall >= WARM_UP_MINIMUM_SHORTFALL_CELSIUS
        )

        point = None
        if room.temperature is not None and boiler.flow_temperature is not None:
            point = WarmUpPoint(timestamp=now, temperature=room.temperature, flow_temperature=boiler.flow_temperature)

        if (response := tracker.update(active, point)) is not None:
            self._current.setdefault(room.room_id, RoomBalanceAccumulator()).warm_up_responses.append(response)

    def _track_heat_rise(self, boiler: BoilerObservation, room: RoomObservation, now: float) -> None:
        tracker = self._heat_rise.setdefault(room.room_id, RoomHeatRiseTracker())

        if (rise := tracker.update(boiler.flame_active and boiler.eligible, room.signals.device_temperature, now)) is not None:
            self._current.setdefault(room.room_id, RoomBalanceAccumulator()).heat_rises.append(rise)

    def _track_cooling(self, boiler: BoilerObservation, room: RoomObservation, now: float) -> None:
        tracker = self._cooling.setdefault(room.room_id, RoomCoolingTracker())
        active = not boiler.flame_active and boiler.sun_below_horizon and not self._is_excluded(room)

        point = None
        if room.temperature is not None and boiler.outside_temperature is not None:
            point = CoolingPoint(timestamp=now, temperature=room.temperature, outside_temperature=boiler.outside_temperature)

        if (time_constant := tracker.update(active, point)) is not None:
            self._current.setdefault(room.room_id, RoomBalanceAccumulator()).cooling_time_constants.append(time_constant)

    @staticmethod
    def _is_excluded(room: RoomObservation) -> bool:
        return room.signals.window_open or room.signals.valve_alarm

    def _roll_over(self, now: float) -> None:
        today = dt_util.as_local(dt_util.utc_from_timestamp(now)).date()

        if self._current_date == today.isoformat():
            return

        self._balances = None

        if self._current_date is None:
            self._current_date = today.isoformat()
            return

        for room_id, accumulator in self._current.items():
            if accumulator.has_data:
                self._days.append(accumulator.to_day(self._current_date, room_id))

        self._current = {}
        self._current_date = today.isoformat()

        cutoff = (today - timedelta(days=HISTORY_RETENTION_DAYS)).isoformat()
        while self._days and self._days[0].date < cutoff:
            self._days.popleft()

        self._saved_at = None
        self._schedule_save(now)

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
            "current_date": self._current_date,
            "days": [asdict(day) for day in list(self._days)],
            "current": {room_id: asdict(accumulator) for room_id, accumulator in list(self._current.items())},
        }
