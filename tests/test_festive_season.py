from datetime import date, datetime

import pytest
from homeassistant.const import ATTR_ICON
from homeassistant.util import dt as dt_util

from custom_components.sat.festive_season import CHRISTMAS_ICON, NEW_YEAR_ICON, FestiveSeason


@pytest.mark.parametrize(
    ("day", "icon"),
    [
        (date(2026, 11, 30), None),
        (date(2026, 12, 1), CHRISTMAS_ICON),
        (date(2026, 12, 25), CHRISTMAS_ICON),
        (date(2026, 12, 30), CHRISTMAS_ICON),
        (date(2026, 12, 31), NEW_YEAR_ICON),
        (date(2027, 1, 1), NEW_YEAR_ICON),
        (date(2027, 1, 2), None),
        (date(2027, 1, 31), None),
    ],
)
def test_icon_follows_the_season(day, icon):
    assert FestiveSeason.icon(day) == icon


@pytest.mark.parametrize(("domains", "data", "options", "config"), [([], {}, {}, {})])
async def test_climate_icon_changes_at_local_midnight(hass, climate, monkeypatch, domains, data, options, config):
    await hass.config.async_set_time_zone("Europe/Amsterdam")

    for moment, icon in (
        (datetime(2026, 11, 30, 22, 59), None),
        (datetime(2026, 11, 30, 23, 1), CHRISTMAS_ICON),
        (datetime(2027, 1, 1, 22, 59), NEW_YEAR_ICON),
        (datetime(2027, 1, 1, 23, 1), None),
    ):
        local = dt_util.as_local(moment.replace(tzinfo=dt_util.UTC))
        monkeypatch.setattr(dt_util, "now", lambda time_zone=None, local=local: local)
        climate.async_write_ha_state()

        assert hass.states.get(climate.entity_id).attributes.get(ATTR_ICON) == icon
