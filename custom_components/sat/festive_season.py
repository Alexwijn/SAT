from datetime import date
from typing import Optional

CHRISTMAS_ICON = "mdi:pine-tree"
NEW_YEAR_ICON = "mdi:firework"


class FestiveSeason:
    @staticmethod
    def icon(day: date) -> Optional[str]:
        """Return the festive icon for the given day, or None outside the season."""
        if (day.month, day.day) in ((12, 31), (1, 1)):
            return NEW_YEAR_ICON

        if day.month == 12:
            return CHRISTMAS_ICON

        return None
