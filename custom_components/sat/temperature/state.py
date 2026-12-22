from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime


@dataclass(frozen=True, slots=True)
class TemperatureState:
    """Represents a temperature state and error value for an entity or area."""
    entity_id: str
    current: float
    setpoint: float
    last_updated: datetime
    last_changed: datetime
    last_reported: datetime

    @property
    def error(self) -> float:
        """Return the temperature error."""
        return round(self.setpoint - self.current, 3)

    def lowered_by(self, offset: float) -> TemperatureState:
        """Return the state with its setpoint lowered by at most the offset, and never below the current temperature."""
        return replace(self, setpoint=self.setpoint - min(offset, max(self.error, 0.0)))
