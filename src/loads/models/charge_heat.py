"""
What it takes to lift a hot water tank's sensor by a kelvin, from its metered charges.

The volume says 1.16 Wh per litre and kelvin. A sensor part-way up a tank does not see
the whole of it: the layers below it are colder and are heated too, and so are the coil
and the pipes on the way. On a real 360 litre tank ten charges came to 505 Wh/K where
the volume gives 419, so a charge planned by volume ended a fifth short of its energy.

Read from whole charges - heat counted from the last cold reading to the peak, over the
kelvins between them - and only for a load with a heat meter. Rebuilt from the recorded
samples at every start.
"""

import math
from collections import deque
from datetime import timedelta

# A pause this short inside a charge does not end it, and the sensor goes on rising for
# as long after the compressor stops.
SETTLE_MINUTES = 15.0
# Readings further apart than this may have missed the end of a charge.
MAX_GAP_MINUTES = 20.0
# A charge counts when it lifted the sensor at least this far.
MIN_RISE_K = 5.0
# How many of the latest charges the median is taken over, and how many it needs.
CHARGES = 10
MIN_CHARGES = 2


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


class ChargeHeat:
    """Heat per kelvin of the sensor, the median of a tank's latest metered charges."""

    def __init__(self):
        self._per_k = deque(maxlen=CHARGES)
        self._previous = None
        self._charge = None

    def observe(self, sample, running):
        """Take one recorded sample; *running* is whether the heater ran in it."""
        moment = sample.get("timestamp")
        medium = _number(sample.get("medium_c"))
        if moment is None or medium is None:
            return
        counter = _number(sample.get("heat_counter_kwh"))
        previous, self._previous = self._previous, (moment, medium, counter)
        if previous is None or moment - previous[0] > timedelta(
            minutes=MAX_GAP_MINUTES
        ):
            self._charge = None
            return
        if running:
            if self._charge is None:
                self._charge = {
                    "start_c": previous[1],
                    "start_kwh": previous[2],
                    "peak_c": medium,
                    "end_kwh": None,
                }
            self._charge["ended"] = None
        elif self._charge is None:
            return
        elif self._charge["ended"] is None:
            self._charge["ended"] = moment
        charge = self._charge
        charge["peak_c"] = max(charge["peak_c"], medium)
        if counter is not None and charge["ended"] in (None, moment):
            charge["end_kwh"] = counter
        if not running and moment - charge["ended"] >= timedelta(
            minutes=SETTLE_MINUTES
        ):
            self._charge = None
            self._book(charge)

    def _book(self, charge):
        """Keep a finished charge that lifted the sensor and was metered throughout."""
        rise = charge["peak_c"] - charge["start_c"]
        if (
            rise < MIN_RISE_K
            or charge["start_kwh"] is None
            or charge["end_kwh"] is None
        ):
            return
        heat_wh = (charge["end_kwh"] - charge["start_kwh"]) * 1000.0
        if heat_wh > 0:
            self._per_k.append(heat_wh / rise)

    def wh_per_k(self):
        """Thermal Wh per kelvin of the sensor, or None before enough charges."""
        if len(self._per_k) < MIN_CHARGES:
            return None
        return sorted(self._per_k)[len(self._per_k) // 2]
