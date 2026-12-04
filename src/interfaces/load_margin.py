"""
Percent markup on the household load forecast.

A permanent setting plus boosts that each apply to one calendar day. A boost is
always set for the day after it is set, so the rest of the current day keeps its
forecast. Per slot, the larger of setting and boost applies.
"""

from datetime import datetime, timedelta

try:  # running from src/ — src/ is on sys.path
    from timeseries_grid import local_midnight
except ImportError:  # imported as src.interfaces (tests)
    from ..timeseries_grid import local_midnight


class LoadMargin:
    """Holds the load margin setting and the load boosts, and applies them."""

    MAX_PERCENT = 50

    def __init__(self, time_zone, percent=0):
        self.time_zone = time_zone
        self.percent = 0
        self._boosts = {}
        self.set_percent(percent)

    def _clamp(self, value):
        return max(0, min(self.MAX_PERCENT, int(float(value))))

    def _days(self, now):
        """Today and tomorrow as local dates; drops boosts of past days."""
        midnight = local_midnight(self.time_zone, now or datetime.now(self.time_zone))
        today = midnight.date()
        tomorrow = (midnight + timedelta(hours=36)).astimezone(self.time_zone).date()
        self._boosts = {day: pct for day, pct in self._boosts.items() if day >= today}
        return midnight, today, tomorrow

    def set_percent(self, value):
        """Set the permanent margin in percent."""
        self.percent = self._clamp(value)

    def set_boost(self, value, now=None):
        """Set the boost for tomorrow in percent; 0 clears every boost."""
        percent = self._clamp(value)
        tomorrow = self._days(now)[2]
        if percent:
            self._boosts[tomorrow] = percent
        else:
            self._boosts.clear()

    def state(self, now=None):
        """The setting and the boosts for today and tomorrow."""
        _, today, tomorrow = self._days(now)
        return {
            "percent": self.percent,
            "boost_today_percent": self._boosts.get(today, 0),
            "boost_tomorrow_percent": self._boosts.get(tomorrow, 0),
        }

    def raise_profile(self, profile, slot_seconds, now=None):
        """
        Return the raised profile and the Wh that were added per slot.

        The profile starts at local midnight of *now*'s day.
        """
        midnight = self._days(now)[0]
        added = []
        for index, value in enumerate(profile):
            start = midnight + timedelta(seconds=index * slot_seconds)
            day = start.astimezone(self.time_zone).date()
            percent = max(self.percent, self._boosts.get(day, 0))
            added.append(value * percent / 100)
        return [value + extra for value, extra in zip(profile, added)], added
