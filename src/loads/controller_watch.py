"""
Noticing that the heat pump's own controller stopped a run EOS had released.

A heat pump does not always run while it is allowed to. Its controller stops the
compressor when the water it sends out is hotter than its curve asks for: at the lowest
speed it can turn, a warm floor sends the return back too warm, the flow climbs three
or four kelvin over target and the controller switches off until the flow has fallen
back under it - then it starts again on its own, as long as the release stands.

On a live install that happened three times in one evening, each restart a start no plan
contained. The solver kept seeing a machine "running" (its release stood), so continuing
cost it nothing and it never weighed a real pause.

This watches the power meter of a released load: drawing nothing for longer than a
moment, while no group partner has the compressor and past the first minutes of a
release, is a stop by the controller. The load then counts as stopped for the solver -
going on costs a start, as it does for the machine - and its minimum runtime no longer
holds a release nobody is running in. The next plan decides between letting it restart
and a pause; a pause blocks the release, so the controller cannot start it again by
itself. Nothing is ever started by this. Defrosting draws power and is no stop.

The flow, its target and the return are recorded with each stop where sensors are
configured, so the journal says *why* the machine stopped.

A look only counts when the machine can be seen. A bus gateway that drops out takes the
power meter with it - often a template on the same bus, which then reads 0 W for a
compressor running on. So a look where any configured flow, target, return or compressor
sensor cannot be read says nothing - a stop needs two looks in a row with the machine
readable - and a compressor sensor reading "on" means running whatever the meter says.
"""

import logging
from datetime import timedelta

logger = logging.getLogger("__main__")

#: A release is given this long before an idle meter says anything: the controller
#: takes a few minutes to start the compressor after it is allowed to.
START_GRACE_SECONDS = 600
#: The meter has to read idle across two looks at least this far apart. A single zero -
#: a reading dropped by the bus, the second the compressor changes over - is no stop.
CONFIRM_SECONDS = 150
#: After a group partner had the compressor, some controllers rest on their own before
#: they go back - one was seen to take 27 minutes after hot water. That rest is the
#: hand-over the plan already priced as a start (stops_on_handover), not a stop.
PARTNER_GRACE_SECONDS = 2100
#: Flow this far over its target at the stop names the cause.
FLOW_OVERSHOOT_K = 1.0
#: How many stops are kept for the status, newest last.
KEEP_STOPS = 20

#: Compressor sensor states, lower case. Anything else (unavailable, unknown, no
#: reading) is no reading.
COMPRESSOR_ON_STATES = frozenset({"on", "true", "1", "yes", "running", "heating"})
COMPRESSOR_OFF_STATES = frozenset({"off", "false", "0", "no", "idle", "standby"})

CAUSE_FLOW = "flow above target"
CAUSE_UNKNOWN = "unknown"

EVENT_STOPPED = "stopped"
EVENT_RESUMED = "resumed"


def _rounded(value, digits=1):
    return round(float(value), digits) if value is not None else None


def compressor_state(raw):
    """True (running), False (stopped) or None (no reading) from a sensor state."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in COMPRESSOR_ON_STATES:
        return True
    if text in COMPRESSOR_OFF_STATES:
        return False
    return None


class ControllerWatch:
    """Per load: whether its controller has stopped a released run, and why."""

    def __init__(self, load_id):
        self.id = load_id
        self.stopped = False
        self.stopped_since = None
        self._idle_since = None
        self.last_power_w = None
        self.last_temps = {}
        self.cause = None
        self.at_stop = {}
        self.stops = []
        self._partner_busy_at = None
        #: The sensors that could not be read on the last look (the machine unseen).
        self.unseen = []
        self.compressor_on = None

    def reset(self):
        """Forget a stop: the release ended or a partner took the compressor."""
        self.stopped = False
        self.stopped_since = None
        self._idle_since = None
        self.cause = None
        self.at_stop = {}

    # pylint: disable=too-many-arguments
    def observe(
        self,
        now,
        released,
        released_since,
        power_w,
        idle_w,
        partner_busy=False,
        temps=None,
        unseen=None,
        compressor_on=None,
    ):
        """
        One look at the meter. Returns EVENT_STOPPED, EVENT_RESUMED or None.

        *released_since* None (a run taken over at startup or from the journal) counts
        as a release that is old enough. *power_w* None is no reading and changes
        nothing. *temps* holds ``flow_c``, ``flow_target_c`` and ``return_c`` where known.
        *unseen* names the configured machine sensors that could not be read on this
        look: an idle meter then says nothing (a bus outage, not a stop) and the
        confirmation starts over. *compressor_on* True is a running machine whatever
        the meter reads; False or None leave it to the meter.
        """
        self.last_temps = dict(temps or {})
        self.compressor_on = compressor_on
        unseen = list(unseen or [])
        if unseen and not self.unseen:
            logger.info(
                "[LOADS] '%s': controller data unreadable (%s) - no stop is judged "
                "until it is back",
                self.id,
                ", ".join(unseen),
            )
        elif self.unseen and not unseen:
            logger.info("[LOADS] '%s': controller data readable again", self.id)
        self.unseen = unseen
        if power_w is not None:
            self.last_power_w = float(power_w)
        if partner_busy:
            self._partner_busy_at = now
        if not released or partner_busy:
            self.reset()
            return None
        running = compressor_on is True or (power_w is not None and power_w > idle_w)
        if not running and (unseen or power_w is None):
            # Nothing seen is nothing learned: neither a stop nor its end. Two looks
            # in a row with the machine readable are needed for a stop.
            self._idle_since = None
            return None
        if running:
            self._idle_since = None
            if self.stopped:
                minutes = (now - self.stopped_since).total_seconds() / 60.0
                logger.info(
                    "[LOADS] '%s': compressor running again after %.0f minutes "
                    "(%.0f W%s)",
                    self.id,
                    minutes,
                    power_w or 0.0,
                    ", compressor on" if compressor_on else "",
                )
                self.reset()
                return EVENT_RESUMED
            return None
        fresh_release = released_since is not None and (
            now - released_since
        ) < timedelta(seconds=START_GRACE_SECONDS)
        after_partner = self._partner_busy_at is not None and (
            now - self._partner_busy_at
        ) < timedelta(seconds=PARTNER_GRACE_SECONDS)
        if fresh_release or after_partner:
            self._idle_since = None
            return None
        if self.stopped:
            return None
        if self._idle_since is None:
            self._idle_since = now
            return None
        if (now - self._idle_since).total_seconds() < CONFIRM_SECONDS:
            return None
        self.stopped = True
        self.stopped_since = self._idle_since
        self.at_stop = dict(self.last_temps)
        flow = self.at_stop.get("flow_c")
        target = self.at_stop.get("flow_target_c")
        self.cause = (
            CAUSE_FLOW
            if flow is not None
            and target is not None
            and flow >= target + FLOW_OVERSHOOT_K
            else CAUSE_UNKNOWN
        )
        self.stops.append(
            {
                "at": self.stopped_since.isoformat(),
                "cause": self.cause,
                **{key: _rounded(value) for key, value in self.at_stop.items()},
            }
        )
        del self.stops[:-KEEP_STOPS]
        logger.info(
            "[LOADS] '%s': the controller stopped the compressor while released "
            "(%s; flow %s C, target %s C, return %s C) - planning from a stopped machine",
            self.id,
            self.cause,
            _rounded(flow),
            _rounded(target),
            _rounded(self.at_stop.get("return_c")),
        )
        return EVENT_STOPPED

    def stops_since(self, moment):
        """How many stops were noticed at or after *moment*."""
        iso = moment.isoformat()
        return sum(1 for stop in self.stops if stop["at"] >= iso)

    def status(self):
        """For the journal and the status page."""
        return {
            "stopped": self.stopped,
            "stopped_since": (
                self.stopped_since.isoformat() if self.stopped_since else None
            ),
            "cause": self.cause,
            "power_w": _rounded(self.last_power_w, 0),
            **{key: _rounded(value) for key, value in self.last_temps.items()},
            "compressor_on": self.compressor_on,
            "unseen": list(self.unseen),
            "at_stop": {key: _rounded(value) for key, value in self.at_stop.items()},
            "recent_stops": list(self.stops[-5:]),
        }
