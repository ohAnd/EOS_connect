"""
When hot water is drawn, learned from when the tank fell faster than it can cool.

A hot water tank loses heat two ways. Through its insulation, slowly and around the
clock - a few tenths of a kelvin an hour - and through the tap, all at once: a shower
takes about a kilowatt-hour in ten minutes, three kelvin off a 300 litre tank. The
model has a term for the first and none for the second, so the calibration used to
put the tap wherever it could. First into a solar gain, which cancelled the tank's
demand on a sunny day (#440); without that, into the loss coefficient, spread evenly
over a day in which it is not even.

Drawing follows the household's day - a shower in the morning, the dishes at night -
so it is learned the way a pool's cover is (see `cover_habit`): per hour of the day,
decayed towards recent days. What is kept per hour is how much was drawn and for how
long that hour was watched, so the answer is a mean draw in watts and an hour that was
never observed says so rather than claiming nobody uses water then.

The calibrator says what a window should have done under its current estimate - heat
in from the heater, losses out - and this module judges whether what is left over was
a draw. Kept out of the fit, a draw is learned here instead.
"""

import logging
from datetime import timedelta

logger = logging.getLogger("__main__")

# What it takes to count as a draw is set conservatively on purpose. A draw missed
# stays in the loss coefficient, which overstates the demand - the safe side. Ordinary
# cooling taken for a draw would take it out of the loss coefficient and understate it.
#
# The bar is in kelvin of the whole tank, not in a rate, and the calibrator's windows
# are what make that safe: an idle window closes as soon as the tank has moved by the
# window's closing step (three sensor ticks), so ordinary cooling can leave no more than
# that step unexplained however wrong the loss estimate is. A draw has to leave twice
# that, and never less than half a kelvin. A rate would not do: a five-minute shower at
# the end of a half-hour window averages down to a rate a cold night could match.
MIN_STEPS = 2.0
MIN_K = 0.5

# A tank stratifies while it heats, and a single sensor sees the layers settle after
# the heater stops: the reading can fall for a while with no tap open. Idle windows
# that start this soon after a run are not taken as draws.
SETTLE_HOURS = 1.0

# A draw often starts the heater - the tank's own thermostat sees the fall - so it has
# to be recognised while heating too. There what is missing must also be at least this
# share of the heat the heater should have delivered, so an efficiency guessed a little
# wrong is not taken for a tap.
RUNNING_SHARE = 0.5

# How quickly an old habit stops counting - the same week as the cover's. A household
# that changes its routine should see the plan follow within days.
HALF_LIFE_DAYS = 7.0

# Hours of observation an hour of the day needs before its mean is used: two days of it.
# One morning is an event, not a habit.
MIN_OBSERVED_HOURS = 2.0

# A gap between two samples longer than this is an outage, not an hour watched. Counting
# it would dilute the hour the recording resumed in with time nobody saw.
MAX_GAP_HOURS = 1.0


class DrawHabit:
    """Mean hot water draw per hour of the day, decayed towards recent days."""

    def __init__(self, half_life_days=HALF_LIFE_DAYS):
        self.half_life_days = float(half_life_days or HALF_LIFE_DAYS)
        self._drawn_wh = [0.0] * 24
        self._observed_h = [0.0] * 24
        self._last_seen = None
        self._last_running_at = None

    def observe(self, timestamp):
        """
        Note that the tank was watched up to *timestamp*.

        The time since the previous sample is booked to the hour it started in. Fed with
        every sample, idle or not: a draw while the heater runs goes unseen, but the hour
        was still watched, and leaving it out would overstate the hours that were.
        """
        if timestamp is None:
            return False
        previous = self._last_seen
        if previous is not None:
            elapsed_h = (timestamp - previous).total_seconds() / 3600.0
            if elapsed_h <= 0:
                return False
            self._decay(elapsed_h / 24.0)
            if elapsed_h <= MAX_GAP_HOURS:
                self._observed_h[previous.hour] += elapsed_h
        self._last_seen = timestamp
        return True

    def note_running(self, timestamp):
        """Note that the heater ran at this moment - the start of a settling time."""
        self._last_running_at = timestamp

    def judge(self, row, heat_w, expected_w, capacity_wh_per_k, closing_k):
        """
        Thermal Wh drawn over one calibration window, booked if it was a draw.

        *row* is the calibrator's window; *heat_w* what the heater should have put in
        and *expected_w* what the tank should have gained net, both under the current
        estimate. Returns 0 for a window that was not a draw, which then stays in the
        fit.
        """
        span = row["span_hours"]
        if span <= 0 or capacity_wh_per_k <= 0:
            return 0.0
        if heat_w <= 0 and self._settling(row["timestamp"] - timedelta(hours=span)):
            return 0.0
        missing_w = expected_w - row["stored_w"]
        drawn_wh = missing_w * span
        floor_wh = max(MIN_K, MIN_STEPS * closing_k) * capacity_wh_per_k
        if drawn_wh < floor_wh or missing_w < RUNNING_SHARE * heat_w:
            return 0.0
        self.record(row["timestamp"], drawn_wh)
        return drawn_wh

    def _settling(self, started):
        """Whether a window starting then is inside the settling time after a run."""
        if self._last_running_at is None:
            return False
        return (started - self._last_running_at).total_seconds() < SETTLE_HOURS * 3600.0

    def record(self, timestamp, drawn_wh):
        """Book a draw the calibrator recognised, to the hour it ended in."""
        if timestamp is None or not drawn_wh or drawn_wh <= 0:
            return False
        self._drawn_wh[timestamp.hour] += float(drawn_wh)
        return True

    def _decay(self, elapsed_days):
        """Age every bucket by *elapsed_days*, applied as time passes."""
        factor = 0.5 ** (elapsed_days / self.half_life_days)
        if factor >= 1.0:
            return
        self._drawn_wh = [value * factor for value in self._drawn_wh]
        self._observed_h = [value * factor for value in self._observed_h]

    def mean_w(self, hour):
        """
        Mean draw at this hour of the day, in thermal watts, or None when it cannot say.

        None is not zero: the caller plans nothing for it, but an overlay should not
        report an unwatched hour as one in which nobody draws water.
        """
        index = int(hour) % 24
        if self._observed_h[index] < MIN_OBSERVED_HOURS:
            return None
        return self._drawn_wh[index] / self._observed_h[index]

    def hours_known(self):
        """How many of the 24 hours have enough observation to speak for themselves."""
        return sum(1 for hour in range(24) if self.mean_w(hour) is not None)

    def kwh_per_day(self):
        """What a day draws, over the hours that are known."""
        return sum((self.mean_w(hour) or 0.0) for hour in range(24)) / 1000.0

    def state(self):
        """Serializable summary for the API and the overlay."""
        return {
            "hours_known": self.hours_known(),
            "kwh_per_day": round(self.kwh_per_day(), 2),
            "mean_w_by_hour": [
                None if self.mean_w(hour) is None else round(self.mean_w(hour))
                for hour in range(24)
            ],
        }
