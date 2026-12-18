"""Open windows recognised from a sudden drop in room temperature."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Deque, Optional

from .temperature.state import TemperatureState

DROP_CELSIUS = 0.5
RECOVERY_CELSIUS = 0.2
DROP_WINDOW_SECONDS = 10 * 60
MAXIMUM_OPEN_SECONDS = 30 * 60


@dataclass(frozen=True, slots=True)
class RoomTemperatureChange:
    """Room temperature and the moment its sensor changed to it."""

    timestamp: float
    temperature: float


class RoomWindowDropTracker:
    """Follow the temperature of one room and hold its window as open after a sudden drop."""

    def __init__(self) -> None:
        self._lowest: Optional[float] = None
        self._opened_at: Optional[float] = None
        self._changes: Deque[RoomTemperatureChange] = deque()

    @property
    def is_open(self) -> bool:
        return self._opened_at is not None

    def update(self, state: TemperatureState, now: float) -> None:
        """Open after a drop below the target, and close once the room recovers or the longest pause has passed."""
        if self._opened_at is not None:
            self._follow_open(state.current, now)
            return

        self._record(RoomTemperatureChange(timestamp=state.last_changed.timestamp(), temperature=state.current))
        highest = max(change.temperature for change in self._changes)

        if state.error > 0 and round(highest - state.current, 3) >= DROP_CELSIUS:
            self._opened_at, self._lowest = now, state.current
            self._changes.clear()

    def reset(self) -> None:
        """Forget the changes and count the window as closed."""
        self._lowest = self._opened_at = None
        self._changes.clear()

    def _follow_open(self, temperature: float, now: float) -> None:
        self._lowest = min(self._lowest, temperature)

        if round(temperature - self._lowest, 3) >= RECOVERY_CELSIUS or (now - self._opened_at) >= MAXIMUM_OPEN_SECONDS:
            self.reset()

    def _record(self, change: RoomTemperatureChange) -> None:
        if not self._changes or change.timestamp > self._changes[-1].timestamp:
            self._changes.append(change)

        while change.timestamp - self._changes[0].timestamp > DROP_WINDOW_SECONDS:
            self._changes.popleft()


class WindowDropMonitor:
    """Recognise the open windows of every room from its temperature, while enabled."""

    def __init__(self, enabled: bool) -> None:
        self._enabled = enabled
        self._trackers: dict[str, RoomWindowDropTracker] = {}

    def is_open(self, room_id: str) -> bool:
        """Return whether a drop in the room currently counts as an open window."""
        return (tracker := self._trackers.get(room_id)) is not None and tracker.is_open

    def observe(self, room_id: str, state: Optional[TemperatureState], now: float) -> bool:
        """Process the temperature of a room and return whether its window opened or closed."""
        if not self._enabled:
            return False

        tracker = self._trackers.setdefault(room_id, RoomWindowDropTracker())
        was_open = tracker.is_open

        if state is None:
            tracker.reset()
        else:
            tracker.update(state, now)

        return tracker.is_open != was_open
