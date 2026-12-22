"""Residual heat of each room: how far it keeps warming once a recovery lets go."""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import asdict, dataclass
from datetime import timedelta
from statistics import median
from typing import Deque, Optional

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .preheat import RECOVERY_FINISHED_SHORTFALL_CELSIUS, RECOVERY_MINIMUM_SHORTFALL_CELSIUS
from .room_balance import BoilerObservation, RoomObservation

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
HISTORY_RETENTION_DAYS = 180

TARGET_CHANGE_CELSIUS = 0.05
RECOVERY_STALL_SECONDS = 45 * 60

PEAK_DROP_CELSIUS = 0.1
PEAK_STALL_SECONDS = 30 * 60
PEAK_MAXIMUM_SECONDS = 3 * 60 * 60

RECENT_EPISODES = 20
MINIMUM_EPISODES = 3
MAXIMUM_RISE_CELSIUS = 2.0
MINIMUM_OFFSET_CELSIUS = 0.1
MAXIMUM_OFFSET_CELSIUS = 0.5


@dataclass(frozen=True, slots=True)
class ResidualHeatEpisode:
    """How far and for how long a room kept warming after a recovery let go."""

    date: str
    room_id: str
    rise: float
    minutes: float


@dataclass(frozen=True, slots=True)
class ResidualHeat:
    """Residual heat learned for a room and the number of episodes behind it."""

    episodes: int = 0
    rise: Optional[float] = None
    minutes: Optional[float] = None

    @property
    def offset(self) -> float:
        """Return how far below its target a recovering room can let go."""
        if self.rise is None:
            return 0.0

        offset = min(self.rise - RECOVERY_FINISHED_SHORTFALL_CELSIUS, MAXIMUM_OFFSET_CELSIUS)

        return round(offset, 2) if offset >= MINIMUM_OFFSET_CELSIUS else 0.0


class RoomResidualHeatTracker:
    """Follow one room through a recovery and the warming that comes after it."""

    def __init__(self) -> None:
        self._stalled: bool = False
        self._target: Optional[float] = None
        self._peak_at: Optional[float] = None
        self._progress_at: Optional[float] = None
        self._released_at: Optional[float] = None
        self._lowest_shortfall: Optional[float] = None
        self._peak_temperature: Optional[float] = None
        self._release_temperature: Optional[float] = None

    @property
    def active(self) -> bool:
        """Return whether a recovery that still makes progress is being followed."""
        return self._target is not None and not self._stalled

    def update(self, room: RoomObservation, offset: float, now: float) -> Optional[ResidualHeatEpisode]:
        """Return an episode once the room has stopped warming after a recovery."""
        target = round(room.temperature + room.shortfall, 2)

        if self._target is None:
            if room.shortfall >= RECOVERY_MINIMUM_SHORTFALL_CELSIUS:
                self._target, self._progress_at, self._lowest_shortfall = target, now, room.shortfall

            return None

        if abs(target - self._target) > TARGET_CHANGE_CELSIUS:
            self.reset()
            return None

        if self._released_at is None:
            self._follow_recovery(room, offset, now)
            return None

        return self._follow_peak(room, now)

    def reset(self) -> None:
        """Forget the recovery that is being followed."""
        self._stalled = False
        self._target = self._peak_at = self._progress_at = self._released_at = None
        self._lowest_shortfall = self._peak_temperature = self._release_temperature = None

    def _follow_recovery(self, room: RoomObservation, offset: float, now: float) -> None:
        if room.shortfall < self._lowest_shortfall:
            self._lowest_shortfall, self._progress_at = room.shortfall, now

        if (now - self._progress_at) >= RECOVERY_STALL_SECONDS:
            self._stalled = True

        if round(room.shortfall - (0.0 if self._stalled else offset), 3) > RECOVERY_FINISHED_SHORTFALL_CELSIUS:
            return

        self._released_at = self._peak_at = now
        self._release_temperature = self._peak_temperature = room.temperature

    def _follow_peak(self, room: RoomObservation, now: float) -> Optional[ResidualHeatEpisode]:
        if room.temperature > self._peak_temperature:
            self._peak_temperature, self._peak_at = room.temperature, now

        cooling = round(self._peak_temperature - room.temperature, 3) >= PEAK_DROP_CELSIUS

        if not cooling and (now - self._peak_at) < PEAK_STALL_SECONDS and (now - self._released_at) < PEAK_MAXIMUM_SECONDS:
            return None

        episode = ResidualHeatEpisode(
            room_id=room.room_id,
            minutes=round((self._peak_at - self._released_at) / 60, 1),
            rise=round(self._peak_temperature - self._release_temperature, 2),
            date=dt_util.as_local(dt_util.utc_from_timestamp(now)).date().isoformat(),
        )

        self.reset()

        return episode if episode.rise <= MAXIMUM_RISE_CELSIUS else None


class ResidualHeatMonitor:
    """Keep the residual heat episodes of every room across restarts."""

    def __init__(self, entry_id: str, compensate: bool) -> None:
        self._entry_id = entry_id
        self._compensate = compensate
        self._store: Optional[Store] = None
        self._hass: Optional[HomeAssistant] = None
        self._episodes: Deque[ResidualHeatEpisode] = deque()
        self._trackers: dict[str, RoomResidualHeatTracker] = {}

    async def async_added_to_hass(self, hass: HomeAssistant) -> None:
        """Restore the episodes from storage when the integration loads."""
        self._hass = hass
        self._store = Store(hass, STORAGE_VERSION, f"sat.residual_heat.{self._entry_id}")

        if not (data := await self._store.async_load()):
            return

        self._episodes = deque(ResidualHeatEpisode(**episode) for episode in data.get("episodes", []))

        _LOGGER.debug("Restored %d residual heat episodes.", len(self._episodes))

    async def async_save_data(self) -> None:
        """Persist the episodes immediately."""
        if self._store is not None:
            await self._store.async_save(self._data_to_save())

    def episodes(self, room_id: str) -> list[ResidualHeatEpisode]:
        """Return the episodes of a room, oldest first."""
        return [episode for episode in list(self._episodes) if episode.room_id == room_id]

    def learned(self, room_id: str) -> ResidualHeat:
        """Return the residual heat of a room over its most recent episodes."""
        episodes = self.episodes(room_id)[-RECENT_EPISODES:]

        if len(episodes) < MINIMUM_EPISODES:
            return ResidualHeat(episodes=len(episodes))

        return ResidualHeat(
            episodes=len(episodes),
            rise=round(median(episode.rise for episode in episodes), 2),
            minutes=round(median(episode.minutes for episode in episodes), 1),
        )

    def offset(self, room_id: str) -> float:
        """Return how far below its target a room may let go right now."""
        if (tracker := self._trackers.get(room_id)) is None or not tracker.active:
            return 0.0

        return self._learned_offset(room_id)

    def observe(self, boiler: BoilerObservation, rooms: list[RoomObservation], now: float) -> None:
        """Process the current state of all rooms."""
        for room in rooms:
            tracker = self._trackers.setdefault(room.room_id, RoomResidualHeatTracker())

            if not self._is_usable(boiler, room):
                tracker.reset()
                continue

            if (episode := tracker.update(room, self._learned_offset(room.room_id), now)) is not None:
                self._record(episode, now)

    def _learned_offset(self, room_id: str) -> float:
        return self.learned(room_id).offset if self._compensate else 0.0

    @staticmethod
    def _is_usable(boiler: BoilerObservation, room: RoomObservation) -> bool:
        if not boiler.enabled or boiler.solar_gain or room.signals.window_open or room.signals.valve_alarm:
            return False

        return room.shortfall is not None and room.temperature is not None

    def _record(self, episode: ResidualHeatEpisode, now: float) -> None:
        self._episodes.append(episode)

        today = dt_util.as_local(dt_util.utc_from_timestamp(now)).date()
        cutoff = (today - timedelta(days=HISTORY_RETENTION_DAYS)).isoformat()

        while self._episodes and self._episodes[0].date < cutoff:
            self._episodes.popleft()

        if self._hass is not None and self._store is not None:
            data = self._data_to_save()
            self._hass.loop.call_soon_threadsafe(self._store.async_delay_save, lambda: data)

    def _data_to_save(self) -> dict:
        return {"episodes": [asdict(episode) for episode in list(self._episodes)]}
