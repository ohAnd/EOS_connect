"""
Percent markup on the household load forecast.

A permanent setting plus a temporary boost that holds until the end of the next
day. The larger of the two applies.
"""

from datetime import datetime, timedelta

try:  # running from src/ — src/ is on sys.path
    from timeseries_grid import local_midnight
except ImportError:  # imported as src.interfaces (tests)
    from ..timeseries_grid import local_midnight


class LoadMargin:
    """Holds the load margin setting and the load boost, and applies them."""

    MAX_PERCENT = 50

    def __init__(self, time_zone, percent=0):
        self.time_zone = time_zone
        self.percent = 0
        self._boost_percent = 0
        self._boost_until = None
        self.set_percent(percent)

    def _clamp(self, value):
        return max(0, min(self.MAX_PERCENT, int(float(value))))

    def set_percent(self, value):
        """Set the permanent margin in percent."""
        self.percent = self._clamp(value)

    def set_boost(self, value, now=None):
        """Set the boost in percent until the end of tomorrow; 0 clears it."""
        self._boost_percent = self._clamp(value)
        now = now or datetime.now(self.time_zone)
        today = local_midnight(self.time_zone, now)
        self._boost_until = local_midnight(self.time_zone, today + timedelta(hours=60))

    def state(self, now=None):
        """Setting, active boost, its end and the percent that applies."""
        now = now or datetime.now(self.time_zone)
        active = self._boost_percent and now < self._boost_until
        boost = self._boost_percent if active else 0
        return {
            "percent": self.percent,
            "boost_percent": boost,
            "boost_end_time": self._boost_until.isoformat() if active else None,
            "effective": max(self.percent, boost),
        }

    def raise_profile(self, profile, now=None):
        """Return the raised profile and the Wh that were added per slot."""
        factor = self.state(now)["effective"] / 100
        added = [value * factor for value in profile]
        return [value + extra for value, extra in zip(profile, added)], added
