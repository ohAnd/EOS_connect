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

The calibrator says what an idle window should have done under its current estimate -
losses out - and this module judges whether what is left over was a draw. Kept out of
the fit, a draw is learned here instead.

Only a tank at rest is judged. A real tank's sensor does not read its mean temperature:
mounted part-way up a store heated by a coil, it drops by kelvins the moment a charge
begins, as cold water is stirred past it, and rises during the charge by less than the
heat put in would warm the whole tank. Both look like hot water drawn, and both happen
at the hour the charge was planned for - which a learned draw would then plan the next
charge ahead of, and so on. A draw that the heater answers at once is not learned
here: it stays in the fit, as heat the heater seemed not to deliver.

Hours are kept in UTC. A sample is stamped in local time while it is recorded and in
UTC when the history is replayed at startup; bucketing by either one's own hour would
file the same morning under two different hours.
"""

import logging
from datetime import timedelta, timezone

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

# A long shower on a finely read sensor never leaves that much in one window: the tank
# falls by the closing step every few minutes, and each window on its own stays under the
# bar. So windows that follow one another and each fall at least this many times faster
# than the tank does on a quiet hour are judged as one fall. The quiet rate is measured
# from the tank itself, not taken from the loss estimate the missed draws have inflated -
# see `ThermalCalibrator._quiet_loss`.
FAST_MULTIPLE = 3.0

# A tank stratifies while it heats, and a single sensor sees the layers settle after
# the heater stops: the reading can fall for a while with no tap open. Idle windows
# that start this soon after a run are not taken as draws.
SETTLE_HOURS = 1.0

# A fall the tank regains this much of at rest was not water drawn - see
# `DrawHabit._settle_pending`.
REGAINED_SHARE = 0.5

# A fall that ends this shortly before a run is taken for the start of that run.
START_LAG_HOURS = 0.25

# How quickly an old habit stops counting - the same week as the cover's. A household
# that changes its routine should see the plan follow within days.
HALF_LIFE_DAYS = 7.0

# Hours of observation an hour of the day needs before its mean is used: two days of it.
# One morning is an event, not a habit.
MIN_OBSERVED_HOURS = 2.0

# A gap between two samples longer than this is an outage, not an hour watched. Counting
# it would dilute the hour the recording resumed in with time nobody saw.
MAX_GAP_HOURS = 1.0


def _hour(timestamp):
    """The UTC hour a moment falls in - see the module note on hours."""
    if timestamp.tzinfo is None:
        return timestamp.hour
    return timestamp.astimezone(timezone.utc).hour


class DrawHabit:
    """Mean hot water draw per hour of the day, decayed towards recent days."""

    def __init__(self, half_life_days=HALF_LIFE_DAYS):
        self.half_life_days = float(half_life_days or HALF_LIFE_DAYS)
        self._drawn_wh = [0.0] * 24
        self._observed_h = [0.0] * 24
        self._last_seen = None
        self._last_running_at = None
        # A fall judged a draw and not yet booked: see `judge`.
        self._pending = None
        # The fall going on: ``parts``, one (end, Wh) per window that makes it up so far,
        # ``until`` when, and how many of the windows are ``judged`` a draw already.
        self._fall = None

    def observe(self, timestamp):
        """
        Note that the tank was watched up to *timestamp*.

        The time since the previous sample is booked to the hour it started in. Fed with
        every sample, idle or not: a draw while the heater runs goes unseen, but the hour
        was still watched, and leaving it out would understate the hours that were.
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
                self._observed_h[_hour(previous)] += elapsed_h
        self._last_seen = timestamp
        return True

    def note_running(self, timestamp):
        """Note that the heater ran at this moment - the start of a settling time."""
        self._last_running_at = timestamp

    def judge(self, row, running, expected_w, capacity_wh_per_k, closing_k,
              quiet_w=None):
        """
        How many of the latest calibration windows were hot water drawn: 0 for none, 1
        for the one given, more when only the fall over several of them was enough.

        *row* is the calibrator's window, *running* whether the heater ran in it, and
        *expected_w* what the tank should have gained net under the current estimate -
        negative at rest. *quiet_w* is what the tank loses in a quiet hour, None while
        that is not known; without it every window is judged on its own. A window judged
        a draw is kept out of the fit either way, but it is booked only once the windows
        after it have not undone it: see `_settle_pending`.
        """
        span = row["span_hours"]
        if span <= 0 or capacity_wh_per_k <= 0:
            return 0
        started = row["timestamp"] - timedelta(hours=span)
        fast = (
            not running and quiet_w is not None
            and -row["stored_w"] >= FAST_MULTIPLE * quiet_w
        )
        goes_on = (
            fast and self._fall is not None
            and abs((started - self._fall["until"]).total_seconds()) < 1.0
        )
        if not goes_on:
            self._fall = None
            self._settle_pending(row, running, capacity_wh_per_k, closing_k)
            if running or self._settling(started):
                return 0
            self._fall = {"parts": [], "fall_k": 0.0, "regained_k": 0.0, "judged": 0}

        fall = self._fall
        fall["until"] = row["timestamp"]
        fall["parts"].append((row["timestamp"], (expected_w - row["stored_w"]) * span))
        fall["fall_k"] += max(0.0, -row["stored_w"] * span / capacity_wh_per_k)
        drawn_wh = sum(energy for _, energy in fall["parts"])
        if drawn_wh < max(MIN_K, MIN_STEPS * closing_k) * capacity_wh_per_k:
            if not fast:
                self._fall = None
            return 0
        self._pending = fall
        windows = len(fall["parts"]) - fall["judged"]
        fall["judged"] = len(fall["parts"])
        return windows

    def _settle_pending(self, row, running, capacity_wh_per_k, closing_k):
        """
        Decide on the fall held back from earlier windows, in the light of this one.

        Water drawn is gone; a tank at rest does not get it back. A reading that falls
        by kelvins and then climbs most of the way again with the heater off is
        something else - most often heat put in by a run the power reading did not see,
        such as a heat pump's own anti-legionella program, whose start drops the sensor
        just as a charge's does. A real draw may give a little back as the layers mix
        around the sensor, so only half of the fall regained dismisses it. Any rise at
        rest also starts a settling time, as a run does.

        The fall is booked once the tank falls again at rest or the heater runs - but
        not its last minutes before a run. The power reading can lag the start of a
        charge by one sample, and then the start's own drop is read at 0 W.
        """
        change_k = row["stored_w"] * row["span_hours"] / capacity_wh_per_k
        rose = not running and change_k > closing_k
        if rose:
            self._last_running_at = row["timestamp"]
        pending = self._pending
        if pending is None:
            return
        if not running and change_k > 0:
            pending["regained_k"] += change_k
            if pending["regained_k"] >= REGAINED_SHARE * pending["fall_k"]:
                self._pending = None
            return
        self._pending = None
        started = row["timestamp"] - timedelta(hours=row["span_hours"])
        for timestamp, drawn_wh in pending["parts"]:
            before_h = (started - timestamp).total_seconds() / 3600.0
            if not running or before_h >= START_LAG_HOURS:
                self.record(timestamp, drawn_wh)

    def _settling(self, started):
        """Whether a window starting then is inside the settling time after a run."""
        if self._last_running_at is None:
            return False
        return (started - self._last_running_at).total_seconds() < SETTLE_HOURS * 3600.0

    def record(self, timestamp, drawn_wh):
        """Book a draw the calibrator recognised, to the hour it ended in."""
        if timestamp is None or not drawn_wh or drawn_wh <= 0:
            return False
        self._drawn_wh[_hour(timestamp)] += float(drawn_wh)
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
        Mean draw at this UTC hour of the day, in thermal watts, or None when it cannot
        say.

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
