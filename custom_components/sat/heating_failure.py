"""Rooms that stay cold while they are heated, and rooms that keep warming while they need none."""

from __future__ import annotations

from typing import Optional

from .room_balance import BoilerObservation, MAIN_ROOM_ID, RoomObservation
from .types import HeatingFailure

NOT_WARMING_SECONDS = 2 * 60 * 60
NOT_WARMING_PROGRESS_CELSIUS = 0.2
NOT_WARMING_SHORTFALL_CELSIUS = 1.0

UNWANTED_HEAT_SECONDS = 60 * 60
UNWANTED_HEAT_RISE_CELSIUS = 0.3
UNWANTED_HEAT_EXCESS_CELSIUS = 1.0

MAXIMUM_OBSERVATION_GAP_SECONDS = 300.0


class HeatedSpan:
    """Time the boiler heated and the lowest room temperature since a condition started to hold."""

    def __init__(self) -> None:
        self._seconds: float = 0.0
        self._lowest: Optional[float] = None
        self._observed_at: Optional[float] = None

    @property
    def seconds(self) -> float:
        return self._seconds

    def rise(self, temperature: float) -> float:
        """Return how far the temperature is above the lowest one of the span."""
        return round(temperature - self._lowest, 3) if self._lowest is not None else 0.0

    def follow(self, temperature: float, heating: bool, now: float) -> None:
        """Add the time since the previous observation when the boiler heated, and keep the lowest temperature."""
        if heating and self._observed_at is not None:
            self._seconds += min(now - self._observed_at, MAXIMUM_OBSERVATION_GAP_SECONDS)

        self._observed_at = now
        self._lowest = temperature if self._lowest is None else min(self._lowest, temperature)

    def reset(self) -> None:
        """Start over, as the condition ended or the room made progress."""
        self._seconds = 0.0
        self._lowest = self._observed_at = None


class RoomHeatingFailureTracker:
    """Follow one room for heating that does not arrive and for heat that is not wanted."""

    def __init__(self, room_id: str) -> None:
        self._room_id = room_id
        self._cold = HeatedSpan()
        self._warm = HeatedSpan()

    def update(self, boiler: BoilerObservation, room: RoomObservation, now: float) -> Optional[HeatingFailure]:
        """Return the failure the room shows right now."""
        if not boiler.enabled or room.shortfall is None or room.temperature is None:
            self._cold.reset()
            self._warm.reset()
            return None

        if self._is_not_warming(boiler, room, now):
            return HeatingFailure.NOT_WARMING

        if self._has_unwanted_heat(boiler, room, now):
            return HeatingFailure.UNWANTED_HEAT

        return None

    def _is_not_warming(self, boiler: BoilerObservation, room: RoomObservation, now: float) -> bool:
        if room.shortfall < NOT_WARMING_SHORTFALL_CELSIUS or room.signals.window_open or room.signals.valve_alarm:
            self._cold.reset()
            return False

        if self._cold.rise(room.temperature) >= NOT_WARMING_PROGRESS_CELSIUS:
            self._cold.reset()

        self._cold.follow(room.temperature, boiler.heating, now)

        return self._cold.seconds >= NOT_WARMING_SECONDS

    def _has_unwanted_heat(self, boiler: BoilerObservation, room: RoomObservation, now: float) -> bool:
        if self._room_id == MAIN_ROOM_ID or room.shortfall > -UNWANTED_HEAT_EXCESS_CELSIUS or boiler.solar_gain or not boiler.sun_below_horizon:
            self._warm.reset()
            return False

        self._warm.follow(room.temperature, boiler.heating, now)

        return self._warm.seconds >= UNWANTED_HEAT_SECONDS and self._warm.rise(room.temperature) >= UNWANTED_HEAT_RISE_CELSIUS


class HeatingFailureMonitor:
    """Keep the heating failure of every room."""

    def __init__(self) -> None:
        self._failures: dict[str, Optional[HeatingFailure]] = {}
        self._trackers: dict[str, RoomHeatingFailureTracker] = {}

    def failure(self, room_id: str) -> Optional[HeatingFailure]:
        """Return the failure a room shows, if any."""
        return self._failures.get(room_id)

    def observe(self, boiler: BoilerObservation, rooms: list[RoomObservation], now: float) -> list[str]:
        """Process the current state of all rooms and return the rooms whose failure changed."""
        changed: list[str] = []

        for room in rooms:
            tracker = self._trackers.setdefault(room.room_id, RoomHeatingFailureTracker(room.room_id))

            if (failure := tracker.update(boiler, room, now)) is not self._failures.get(room.room_id):
                self._failures[room.room_id] = failure
                changed.append(room.room_id)

        return changed
