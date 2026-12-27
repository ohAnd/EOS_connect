"""
Acting on a release: the Home Assistant service calls of a managed load.

A release used to end at a sensor. Everything after it - raising the thermostat of a heat
pump, switching a tank's mode, starting a dishwasher - was an automation each house wrote
for itself, with the same three problems solved again every time: a call that got lost
while the appliance's gateway was away, a mode that has to stay until the appliance has
finished on its own, and what to leave behind when EOS Connect stops deciding.

An entry can name up to three sequences of service calls instead, written like the ones
of a Home Assistant inverter:

* ``on_release`` when the load may run - and again when the values in it change,
* ``on_block`` when it may not,
* ``on_handback`` when nobody is deciding any more: the load was switched off in the
  settings, or its temperature cannot be read.

A call is only sent to an entity Home Assistant can reach. Home Assistant accepts a call
to an unavailable entity and does nothing with it, so that acceptance says nothing; the
sequence waits until the entity is back, and is then sent. The same while Home Assistant
itself does not answer.

This runs on a thread of its own: a slow Home Assistant must hold up neither the poll
cycle nor the optimizer's answer.
"""

import json
import logging
import re
import threading
import time
from dataclasses import dataclass

from .instance import REASON_PV_BOOST
from .models.thermal import REASON_NO_TEMPERATURE

logger = logging.getLogger("__main__")

PHASE_RELEASE = "release"
PHASE_BLOCK = "block"
PHASE_HANDBACK = "handback"

# Config field holding the sequence of each phase.
SEQUENCE_FIELDS = {
    PHASE_RELEASE: "on_release",
    PHASE_BLOCK: "on_block",
    PHASE_HANDBACK: "on_handback",
}

# How often the thread looks when nothing woke it. Also the pause before a sequence that
# failed is tried again.
TICK_SECONDS = 60
# A planned power this close to the one already sent is the same: the plan follows the
# outdoor temperature slot by slot, and every step of it would be a register write.
POWER_DEADBAND_W = 100
# With ``block_waits_for_run``: idle for this long counts as finished, not as the pause a
# compressor makes while it changes over.
RUN_OVER_SECONDS = 600
# ...and past this the block is sent regardless. A power sensor that died must not keep
# an appliance switched on for good.
RUN_WAIT_MAX_SECONDS = 3 * 3600

STATE_UNAVAILABLE = "unavailable"

# A ``{{ name }}`` in a sequence, as `interfaces.ha_services` fills it in.
_PLACEHOLDER_RE = re.compile(r"\{\{\s*(\w+)\s*\}\}")

STEPS_HELP = "comma-separated 'W:value' steps, e.g. '0:22, 900:22.5, 1500:23'"
_STEP_RE = re.compile(
    r"^\s*(?P<power>\d+(?:\.\d+)?)\s*w?\s*:\s*(?P<value>-?\d+(?:\.\d+)?)\s*$",
    re.IGNORECASE,
)


def parse_setpoint_steps(text):
    """
    Parse ``W:value`` steps into ``[(from_power_w, value), ...]``, sorted by power.

    Raises ValueError with a message naming the step that is wrong; '' is no steps.
    """
    steps = {}
    for part in str(text or "").split(","):
        if not part.strip():
            continue
        match = _STEP_RE.match(part)
        if not match:
            raise ValueError(f"'{part.strip()}' is not a step - expected {STEPS_HELP}")
        power = float(match.group("power"))
        if power in steps:
            raise ValueError(f"{power:g} W is given twice")
        steps[power] = float(match.group("value"))
    return sorted(steps.items())


def setpoint_steps_error(text):
    """What is wrong with *text* as setpoint steps, or ''."""
    try:
        parse_setpoint_steps(text)
    except ValueError as exc:
        return str(exc)
    return ""


def setpoint_at(steps, power_w):
    """The value of the highest step *power_w* reaches, the first one below them all."""
    if not steps:
        return None
    reached = [value for power, value in steps if power <= power_w]
    return reached[-1] if reached else steps[0][1]


def parse_sequence(value):
    """A sequence as configured - a list, or the JSON text of one - as a list."""
    if isinstance(value, str):
        try:
            value = json.loads(value) if value.strip() else []
        except json.JSONDecodeError:
            return []
    if not isinstance(value, list):
        return []
    return [step for step in value if isinstance(step, dict)]


def entities_of(steps):
    """Every entity the service calls name, in order and once each."""
    found = []
    for step in steps:
        named = step.get("entity_id") or []
        for entity in named if isinstance(named, list) else str(named).split(","):
            entity = str(entity).strip()
            if entity and entity not in found:
                found.append(entity)
    return found


def _placeholders(steps):
    """The names of every ``{{ name }}`` in the service calls."""
    return set(_PLACEHOLDER_RE.findall(json.dumps(steps)))


@dataclass
class _Sent:
    """What was last told to one appliance."""

    phase: str = None  # the last sequence Home Assistant accepted
    signature: str = None  # ...with these values in it
    sent_at: float = None
    power_w: float = None  # the planned power behind `{{ power }}`
    setpoint: float = None
    failed: bool = False  # the last try failed, or its entity was away
    away: bool = False  # an entity was unavailable since the last send
    ran_job: object = None  # the pushed job the appliance has been seen running for
    block_since: float = None  # waiting for the run to end since
    idle_since: float = None


class LoadActions:
    """Runs the configured service calls of every load the manager has."""

    def __init__(self, manager, clock=time.monotonic):
        self._manager = manager
        self._clock = clock
        self._sent = {}
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread = None

    # -- the thread ------------------------------------------------------------------------

    def start(self):
        """Start the thread, unless nothing here can send a call."""
        if self._thread is not None or self._manager.sources.run_service_calls is None:
            return
        self._thread = threading.Thread(
            target=self._loop, name="managed-load-actions", daemon=True
        )
        self._thread.start()

    def wake(self):
        """A release changed: look now rather than at the next tick."""
        self._wake.set()

    def shutdown(self):
        """
        Stop the thread. Nothing is handed back here.

        A restart takes a minute, and handing a heat pump back for that minute can stop
        the compressor and cost the start the plan was avoiding. An EOS Connect that
        stays away - stopped, crashed, no network - cannot send anything either way;
        that belongs in one Home Assistant automation on the MQTT status topic.
        """
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def _loop(self):
        while not self._stop.is_set():
            self._wake.wait(TICK_SECONDS)
            self._wake.clear()
            if self._stop.is_set():
                return
            self.tick()

    def tick(self):
        """Bring every appliance to what its load's release says. Also the test entry."""
        for item in self._manager.instances:
            try:
                self._settle(item)
            except Exception:  # pylint: disable=broad-except
                logger.exception(
                    "[LOADS] '%s': running its service calls failed", item.id
                )

    # -- one load --------------------------------------------------------------------------

    def _settle(self, item):
        if not self.configured(item):
            self._sent.pop(item.id, None)
            return
        sent = self._sent.setdefault(item.id, _Sent())
        phase = self._phase(item, sent)
        if phase != PHASE_BLOCK:
            sent.block_since = sent.idle_since = None
        elif self._still_running(item, sent):
            return
        if phase is None:
            return
        steps = parse_sequence(item.config.get(SEQUENCE_FIELDS[phase]))
        if not steps:
            # Nothing to say in this phase - but it is one, so the next release is new.
            sent.phase, sent.signature, sent.failed = phase, None, False
            return

        power_w, setpoint = self._values(item, sent, phase)
        values = {
            "power": int(round(power_w or 0)),
            "setpoint": setpoint,
            "target_temp": self._target(item),
        }
        signature = self._signature(steps, values)
        # Handed back once: after that the appliance is its owner's again, and a mode set
        # by hand must not be undone every half hour.
        repeat = self._repeat_seconds(item) if phase != PHASE_HANDBACK else 0.0
        if self._already_started(item, sent, phase, repeat):
            sent.phase, sent.signature, sent.sent_at = phase, signature, self._clock()
            sent.power_w = power_w
        due = (
            sent.phase != phase
            or sent.signature != signature
            or sent.failed
            or (repeat and self._clock() - sent.sent_at >= repeat)
        )
        if not due and not repeat:
            return
        if self._value_missing(item, sent, phase, steps, values):
            return
        # Asked on every tick where the calls repeat: a gateway that was away may have
        # come back with its own settings.
        if self._any_unavailable(item, steps, sent):
            return
        if not due and not sent.away:
            return
        self._send(item, sent, phase, steps, signature, values)
        if not sent.failed:
            sent.power_w = power_w

    def _already_started(self, item, sent, phase, repeat):
        """
        Whether a call that must be sent only once - a dishwasher's start button - has
        been, for the run that is going on.

        EOS Connect was restarted in the middle of it. Or the plan moved the rest of the
        energy to later hours without anything having told the appliance, which kept
        running - and may have finished by then: a pushed budget stays what it was, so
        the plan goes on placing it, and a second press would be a second program.
        """
        if phase != PHASE_RELEASE or repeat:
            return False
        drawing = bool(self._manager.drawing_now(item))
        job = getattr(item.model, "job", None)
        if drawing and job is not None:
            sent.ran_job = job
        if sent.phase == PHASE_RELEASE:
            return False
        if sent.phase is None:
            return drawing
        if parse_sequence(item.config.get(SEQUENCE_FIELDS[PHASE_BLOCK])):
            return False
        return drawing or (job is not None and sent.ran_job is job)

    @staticmethod
    def _value_missing(item, sent, phase, steps, values):
        """Whether the calls use a value there is none for, said once in the log."""
        missing = sorted(
            name
            for name in _placeholders(steps)
            if name in values and values[name] is None
        )
        if missing and not sent.failed:
            logger.warning(
                "[LOADS] '%s': %s uses {{ %s }}, which has no value - nothing is sent. "
                "{{ setpoint }} needs the setpoint steps | Config: #managed-loads | "
                "ACTION REQUIRED",
                item.id,
                SEQUENCE_FIELDS[phase],
                " }}, {{ ".join(missing),
            )
        sent.failed = sent.failed or bool(missing)
        return bool(missing)

    def _send(self, item, sent, phase, steps, signature, values):
        """Run the sequence and remember what came of it."""
        setpoint = values["setpoint"]
        if not self._manager.sources.run_service_calls(steps, values):
            if not sent.failed:
                logger.warning(
                    "[LOADS] '%s': its %s calls were not accepted - trying again every "
                    "%d s",
                    item.id,
                    SEQUENCE_FIELDS[phase],
                    TICK_SECONDS,
                )
            sent.failed = True
            return
        if sent.phase != phase or sent.signature != signature:
            logger.info(
                "[LOADS] '%s': %s calls sent%s",
                item.id,
                SEQUENCE_FIELDS[phase],
                f" (setpoint {setpoint:g})" if setpoint is not None else "",
            )
        sent.phase, sent.signature, sent.sent_at = phase, signature, self._clock()
        sent.setpoint = setpoint
        sent.failed = sent.away = False
        sent.block_since = sent.idle_since = None

    @staticmethod
    def configured(item):
        """Whether any sequence is set for this load."""
        return any(item.config.get(name) for name in SEQUENCE_FIELDS.values())

    @staticmethod
    def _phase(item, sent):
        """What the appliance should be told, or None while there is nothing to say."""
        if not item.enabled:
            # Only what this process took over is given back: a load that was already
            # off at startup is somebody else's business.
            return PHASE_HANDBACK if sent.phase is not None else None
        release, demand = item.last_release, item.last_demand
        if release is None or demand is None:
            return None
        if demand.reason == REASON_NO_TEMPERATURE:
            return PHASE_HANDBACK
        return PHASE_RELEASE if release.get("released") else PHASE_BLOCK

    def _still_running(self, item, sent):
        """
        Whether the block has to wait for the appliance to finish by itself.

        A tank's release ends when the plan's energy is in, and its controller is then
        still topping up the last kelvin; taking its mode away stops the compressor
        minutes before it would have stopped anyway.
        """
        if (
            not item.config.get("block_waits_for_run")
            or not item.power_sensor
            or sent.phase == PHASE_BLOCK
        ):
            return False
        now = self._clock()
        if sent.block_since is None:
            sent.block_since = now
        if now - sent.block_since >= RUN_WAIT_MAX_SECONDS:
            return False
        if self._manager.drawing_now(item) is not False:
            sent.idle_since = None  # running, or not to be told
            return True
        if sent.idle_since is None:
            sent.idle_since = now
        return now - sent.idle_since < RUN_OVER_SECONDS

    def _values(self, item, sent, phase):
        """The planned power and the setpoint its step gives, held against small moves."""
        if phase != PHASE_RELEASE:
            return None, None
        planned = self._manager.planned_power_now_w(item)
        same_phase = sent.phase == PHASE_RELEASE and sent.power_w
        if same_phase and (
            not planned or abs(planned - sent.power_w) < POWER_DEADBAND_W
        ):
            # Also where nothing is planned any more: a run that is only finishing keeps
            # the setpoint it had.
            planned = sent.power_w
        planned = planned or 0.0
        return planned, setpoint_at(self._steps(item), planned)

    @staticmethod
    def _steps(item):
        try:
            return parse_setpoint_steps(item.config.get("setpoint_steps"))
        except ValueError:
            return []

    @staticmethod
    def _target(item):
        """The target temperature, or the ceiling of the PV boost while one is running."""
        detail = getattr(item.last_demand, "detail", None) or {}
        if (item.last_release or {}).get("reason") == REASON_PV_BOOST:
            return detail.get("pv_boost_temp_c")
        return detail.get("target_temperature_c")

    @staticmethod
    def _signature(steps, values):
        """The sequence and the values it uses - what makes two sends the same."""
        names = _placeholders(steps)
        used = {name: value for name, value in values.items() if name in names}
        return json.dumps([steps, used], sort_keys=True)

    @staticmethod
    def _repeat_seconds(item):
        try:
            return max(0.0, float(item.config.get("actions_repeat_minutes") or 0)) * 60
        except (TypeError, ValueError):
            return 0.0

    def _any_unavailable(self, item, steps, sent):
        for entity in entities_of(steps):
            state = self._manager.read_state(entity)
            if state is None or str(state).strip().lower() == STATE_UNAVAILABLE:
                if not sent.away:
                    logger.log(
                        logging.WARNING if state is None else logging.INFO,
                        "[LOADS] '%s': %s %s - its calls wait until it is back",
                        item.id,
                        entity,
                        "cannot be read" if state is None else "is unavailable",
                    )
                sent.away = True
                return True
        return False

    # -- reporting -------------------------------------------------------------------------

    def status(self, item):
        """What was last sent for *item*, or None where it has no service calls."""
        if not self.configured(item):
            return None
        sent = self._sent.get(item.id, _Sent())
        return {
            "phase": sent.phase,
            "setpoint": sent.setpoint if sent.phase == PHASE_RELEASE else None,
            "seconds_ago": (
                None if sent.sent_at is None else round(self._clock() - sent.sent_at)
            ),
            "waiting_for_run": sent.block_since is not None,
            "unavailable": sent.away,
            "failed": sent.failed,
        }
