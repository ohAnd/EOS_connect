"""
The demand model behind every stored-heat appliance.

A pool heat pump, a sauna, a hot water tank and a buffer tank pose the same question -
how much electrical energy does this store need over the next two days, and when is it
allowed to take it - and differ only in the numbers. So there is one model, and the
appliance types are presets over it.

Two answers come out, and keeping them apart is what makes the feature behave:

- ``total_wh`` is the **forecast**: the energy the store will need across the whole
  horizon, including the losses it will suffer while sitting at target. It stays honest
  even when the store is momentarily satisfied, because the optimizer is planning two
  days ahead and a pool that is at temperature right now will still need topping up
  tonight.
- ``detail["active"]`` is the **control** flag: whether the appliance should be running
  at all at this moment, with a deadband so it is not switched on for the last tenth of
  a degree.

Confusing the two produces either a forecast that collapses to zero whenever the pump
is off, or a pump that hunts around its setpoint.
"""

import logging
import math
from datetime import timedelta, timezone

from .. import efficiency as slot_efficiency
from .base import KIND_CONTINGENT, BaseDemandModel, EnergyDemand
from .calibration import IDLE_POWER_W, ThermalCalibrator
from .charge_heat import ChargeHeat
from .cover_habit import OBSERVED_HOURS, CoverHabit
from ..modulation import ModulationError, factor_at, parse_modulation
from ..power_curve import (
    PowerCurveError,
    PowerCurveLearner,
    curve_from_config,
    factor_table,
    guess_store_c,
    parse_power_curve,
)
from .thermal_physics import (
    cop_at,
    loss_power_w,
    thermal_to_electrical_wh,
)

logger = logging.getLogger("__main__")

# Reasons reported alongside the demand, shown on MQTT and the dashboard.
REASON_NO_TEMPERATURE = "temperature sensor unavailable"
REASON_AT_TARGET = "at target temperature"
REASON_IN_DEADBAND = "within deadband - not starting"
REASON_FROST = "frost protection"
REASON_SOFT_LIMIT = "below soft limit - charging in the next allowed window"
REASON_HEATING = "below target temperature"
REASON_HOLDING = "covering standing losses"
REASON_OUT_OF_SEASON = "out of season"
REASON_CIRCUIT_OFF = "heating circuit off"

# What a circuit sensor reads while the heat pump's own controller has switched the
# circuit off - the summer shutdown of a weather-compensated controller, for instance.
DEFAULT_CIRCUIT_OFF_STATES = ("off",)
# Readings that say nothing about the circuit. A bus gateway that drops out for a minute
# every twenty must not flip the plan, so the last definite reading stands this long.
CIRCUIT_UNKNOWN_STATES = ("", "unavailable", "unknown", "none")
CIRCUIT_HOLD_SECONDS = 30 * 60
# The same gateway drops the store's thermometer too, and the last reading stands in for
# as long as it can still be true: until the store could have moved by its deadband at
# full power, and never longer than this. A tank holds for the best part of half an hour,
# a sauna cabin for a few minutes - see `_temperature_hold_seconds`.
MAX_TEMPERATURE_HOLD_SECONDS = 30 * 60
# How long a heat counter that has been reading may fall silent before that says nothing
# about the power reading beside it any more - see `_known_power`.
METER_OUTAGE_SECONDS = 60 * 60
# A tank sitting on its soft limit reads 41.9 and 42.0 by turns. Once under a limit,
# the store counts as under it until it is this far above, so the plan does not come
# and go with the last digit of the sensor.
DEFAULT_LIMIT_HYSTERESIS_K = 0.3

# How many hours of the day have to be watched for draws before a tank is planned one
# charge at a time. Not all 24: an hour the recording keeps missing would hold it off.
DRAW_HOURS_KNOWN = 20


class HeldReading:
    """
    A sensor's last definite value, standing in for a while once it drops out.

    A bus gateway that drops out for a minute takes its sensors with it, and a cycle
    that reads "unavailable" is no news about the appliance. `update` records a
    definite reading; `held` gives it back with its age for up to *hold_seconds*,
    and nothing after that - the caller decides what nothing means.
    """

    def __init__(self, hold_seconds):
        self.hold_seconds = hold_seconds
        self.value = None
        self.seen_at = None

    def update(self, value, now):
        """Remember *value* as read at *now*."""
        self.value = value
        self.seen_at = now

    def held(self, now):
        """``(value, age_seconds)`` while the last reading is fresh, else ``(None, None)``."""
        if self.value is None or self.seen_at is None or now is None:
            return None, None
        age = (now - self.seen_at).total_seconds()
        if 0 <= age <= self.hold_seconds:
            return self.value, age
        return None, None


# How a store is planned. By energy, the original way: an amount over the horizon,
# placed by price. By temperature: the store itself, handed to a solver that can follow
# it slot by slot - see `store`.
PLAN_BY_ENERGY = "energy"
PLAN_BY_TEMPERATURE = "temperature"
PLANNING_MODES = (PLAN_BY_ENERGY, PLAN_BY_TEMPERATURE)

# How far above target a store planned by temperature may be heated to bank cheap or
# free energy, unless configured.
DEFAULT_STORAGE_HEADROOM_K = 1.0

# Per-slot exclusions, reported so a shortfall can name the setting behind it.
REASON_SLOT_WINDOW = "outside allowed hours"
REASON_SLOT_SEASON = "out of season"
REASON_SLOT_AMBIENT = "too cold to run"
REASON_SLOT_LIMIT = "past the charge a limit calls for"
REASON_SLOT_CHARGE = "outside the next charge"


def _as_float(value, default=None):
    """Sensor readings arrive as strings with units; take the number or give up."""
    if value is None:
        return default
    if isinstance(value, bool):
        return default
    try:
        return float(str(value).strip().split()[0])
    except (ValueError, IndexError, AttributeError):
        return default


def _as_bool(value, default=True):
    """A config flag that may arrive as a string."""
    if value is None or value == "":
        return default
    if isinstance(value, str):
        return value.strip().lower() not in ("false", "0", "no", "off")
    return bool(value)


def _round_or_none(value, digits=1):
    """Round a value that may not be there."""
    return None if value is None else round(value, digits)


def _parse_month_day(value):
    """``"04-15"`` to ``(4, 15)``, or None when unset or unparseable."""
    if not value:
        return None
    try:
        month, day = str(value).strip().split("-")[:2]
        return (int(month), int(day))
    except (ValueError, TypeError):
        logger.warning("[LOADS] cannot read %r as a MM-DD date - ignoring it", value)
        return None


def _in_season(day, start, end):
    """Whether a (month, day) falls in a season that may wrap the new year."""
    if start is None or end is None:
        return True
    if start <= end:
        return start <= day <= end
    return day >= start or day <= end


def _in_window(hour, start, end):
    """Whether an hour falls in an allowed window that may wrap midnight."""
    if start is None or end is None or start == end:
        return True
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


def _parse_states(value, default):
    """A comma-separated list (or a list) of states, lower-cased; *default* if empty."""
    if isinstance(value, (list, tuple)):
        items = value
    else:
        items = str(value or "").split(",")
    states = tuple(str(item).strip().lower() for item in items if str(item).strip())
    return states or tuple(default)


class ThermalStorageModel(BaseDemandModel):
    """Stored-heat demand with an online-calibrated loss coefficient and COP."""

    kind = KIND_CONTINGENT
    sensor_keys = ("temp_sensor", "target_temp_sensor", "power_sensor",
                   "ambient_temp_sensor", "cover_sensor", "heat_sensor",
                   "cop_air_sensor", "circuit_sensor")

    def __init__(self, entry_id, config, calibration=None):
        super().__init__(entry_id, config)
        self._apply_config(self.config)
        # What the calibrator may learn for this kind of store - see the preset. Kept so
        # a reset starts again under the same rules rather than the pool's.
        self.calibration_options = dict(calibration or {})
        self.calibrator = self._new_calibrator()
        self.power_learner = self._new_power_learner()
        self.cover_habit = CoverHabit()
        # What a kelvin of a hot water tank takes, from its metered charges.
        self.charge_heat = ChargeHeat() if self.calibrator.learn_draws else None
        # The last definite readings of the circuit sensor, as ``(off, state)``, and of
        # the store's thermometer - see `circuit_off` and `current_temperature`.
        self._circuit = HeldReading(CIRCUIT_HOLD_SECONDS)
        self._temperature = HeldReading(MAX_TEMPERATURE_HOLD_SECONDS)
        # When the heat counter last read, to tell an outage from no meter at all.
        self._heat_counter = HeldReading(METER_OUTAGE_SECONDS)
        # Whether the store went under its soft or hard limit and has not yet come
        # back above it by the hysteresis - see `_limits`.
        self._soft_latched = False
        self._hard_latched = False
        # Whether the store last waited for surplus alone (the PV boost), so a run that
        # began that way is still one while it holds inside the deadband.
        self._boost_run = False

    def _new_calibrator(self):
        calibrator = ThermalCalibrator(
            volume_m3=self.volume_m3,
            surface_m2=self.surface_m2,
            loss_coefficient=self.config.get("heat_loss_w_per_m2_k", 25.0),
            cop_nominal=self.config.get("cop_nominal", 4.5),
            air_coefficient=self.config.get("cop_air_coeff", 0.0),
            cover_loss_factor=self.cover_loss_factor,
            idle_power_w=self.standby_threshold_w,
            **self.calibration_options,
        )
        calibrator.cop_factor = self._modulation_factor()
        calibrator.label = self.id
        return calibrator

    def _new_power_learner(self):
        return PowerCurveLearner(
            self.configured_power_curve,
            idle_power_w=self.standby_threshold_w or IDLE_POWER_W,
            learn=self.power_curve_learning,
        )

    def _modulation_factor(self):
        """
        The COP factor by electrical power, for the calibrator - or None.

        Only where the planner applies the curve too (the power follows a power curve):
        the level the calibrator learns is the COP at factor 1.0, and the planner
        scales it by the factor at each slot's power.
        """
        if not self.modulation or not self.power_curve_active:
            return None
        points = list(self.modulation)
        return lambda power_w: factor_at(points, power_w)

    def power_curve(self):
        """The power curve in force, or None for an appliance at its rated power."""
        if not self.power_curve_active:
            return None
        return self.power_learner.curve()

    def _apply_config(self, config):
        """
        Read the tunables out of a config dict.

        Shared by construction and hot reload. The physical dimensions are read here too
        because construction needs them, but they are restart-required in the schema:
        changing the volume of a store invalidates a calibration anchored to it, and
        quietly carrying the old coefficients forward would be worse than a restart.
        """
        self.volume_m3 = float(config.get("volume_m3", 0) or 0)
        self.surface_m2 = float(config.get("surface_m2", 0) or 0)
        self.rated_power_w = float(config.get("rated_power_w", 0) or 0)
        # A modulating heat pump: rated_power_w is then the most it draws, this the
        # least, and `modulation` how its COP changes in between (loads.modulation).
        self.min_power_w = max(0.0, float(config.get("min_power_w", 0) or 0))
        if self.min_power_w >= self.rated_power_w:
            self.min_power_w = 0.0
        try:
            self.modulation = parse_modulation(config.get("modulation_cop", ""))
        except ModulationError as exc:
            logger.warning(
                "[LOADS] '%s': modulation_cop ignored (%s) | Config: #managed-loads | "
                "ACTION REQUIRED", config.get("id", "?"), exc,
            )
            self.modulation = []
        # What such a pump draws is its controller's choice, not the plan's: the plan
        # switches it on and off, and while on it draws what the power curve says for
        # that slot's air and store temperature (loads.power_curve). Active for a
        # modulating appliance (a minimum power) or wherever a curve is configured.
        try:
            terms = parse_power_curve(config.get("power_curve", ""))
        except PowerCurveError as exc:
            logger.warning(
                "[LOADS] '%s': power_curve ignored (%s) | Config: #managed-loads | "
                "ACTION REQUIRED", config.get("id", "?"), exc,
            )
            terms = {}
        self.power_curve_active = bool(terms) or self.min_power_w > 0
        self.power_curve_learning = _as_bool(config.get("power_curve_learning", True))
        self.configured_power_curve = curve_from_config(
            terms, self.rated_power_w, self.min_power_w,
            default_ref_c=_as_float(config.get("target_temp"), 20.0),
        )
        self.deadband_k = max(0.0, float(config.get("deadband_k", 0.5) or 0.0))
        self.cover_loss_factor = float(config.get("cover_loss_factor", 1.0) or 1.0)
        # The permanent draw of the appliance's own systems - circulation pumps,
        # controls, an oil heating circuit - under which the meter never falls. It is
        # the on/off threshold, not a contribution: how the measured idling enters the
        # household forecast is decided where the plan is published.
        self.standby_threshold_w = max(
            0.0, float(config.get("standby_threshold_w", 0) or 0)
        )

        self.min_ambient_temp_c = config.get("min_ambient_temp_c")
        self.frost_protection_temp_c = config.get("frost_protection_temp_c")
        # The soft limit: below it the store is charged within its next allowed window
        # whatever the price limit says - see `_limit_window`. 0 or empty is off.
        soft = _as_float(config.get("soft_limit_temp_c"))
        self.soft_limit_temp_c = soft if soft is not None and soft > 0 else None
        self.soft_limit_hours = max(
            0.0, _as_float(config.get("soft_limit_hours"), 0.0) or 0.0
        )
        # The PV boost: up to this temperature the store takes energy that is nearly
        # free - surplus PV once the battery is full - and nothing else. Only for a
        # store planned by energy and only through a solver; 0 or empty is off.
        boost = _as_float(config.get("pv_boost_temp_c"))
        self.pv_boost_temp_c = boost if boost is not None and boost > 0 else None
        hysteresis = _as_float(config.get("limit_hysteresis_k"))
        self.limit_hysteresis_k = max(
            0.0, DEFAULT_LIMIT_HYSTERESIS_K if hysteresis is None else hysteresis
        )
        self.window_start = config.get("window_start")
        self.window_end = config.get("window_end")
        self.deadline_hours = config.get("deadline_hours")

        self.season_start = _parse_month_day(config.get("season_start"))
        self.season_end = _parse_month_day(config.get("season_end"))

        mode = str(config.get("planning_mode") or PLAN_BY_ENERGY).strip().lower()
        self.planning_mode = mode if mode in PLANNING_MODES else PLAN_BY_ENERGY
        try:
            headroom = float(config.get("storage_headroom_k", DEFAULT_STORAGE_HEADROOM_K))
        except (TypeError, ValueError):
            headroom = DEFAULT_STORAGE_HEADROOM_K
        self.storage_headroom_k = max(0.0, headroom)

        # A hot water tank planned one charge at a time, see `_next_charge`.
        self.plan_next_charge = _as_bool(config.get("plan_next_charge"), False)

        self.circuit_sensor = str(config.get("circuit_sensor") or "").strip()
        self.circuit_off_states = _parse_states(
            config.get("circuit_off_states"), DEFAULT_CIRCUIT_OFF_STATES
        )

    def reconfigure(self, config):
        """Apply changed settings, keeping the calibrator and everything it learned."""
        super().reconfigure(config)
        self._apply_config(self.config)
        # The threshold is a pure classification change: no window, row or coefficient
        # is invalidated by it, so the fit carries over.
        self.calibrator.set_idle_threshold(self.standby_threshold_w)
        self.calibrator.cop_factor = self._modulation_factor()
        # A new configured curve is a new prior; the samples behind the fit stay.
        self.power_learner.set_prior(
            self.configured_power_curve,
            idle_power_w=self.standby_threshold_w or IDLE_POWER_W,
            learn=self.power_curve_learning,
        )

    def reset_calibration(self):
        """Discard what has been learned and start again from the configured values."""
        self.calibrator = self._new_calibrator()
        self.power_learner = self._new_power_learner()
        self.cover_habit.reset()
        self.charge_heat = ChargeHeat() if self.calibrator.learn_draws else None

    # -- configuration helpers ----------------------------------------------------------

    def target_temperature(self, readings):
        """The setpoint, from its sensor when one is configured, else from config."""
        from_sensor = _as_float(readings.get("target_temp_sensor"))
        if from_sensor is not None:
            return from_sensor
        return _as_float(self.config.get("target_temp"), 0.0)

    def is_covered(self, readings):
        """Whether the cover reads closed; anything unreadable means "open"."""
        raw = readings.get("cover_sensor")
        if raw is None:
            return False
        text = str(raw).strip().lower()
        return text in ("on", "true", "closed", "1", "yes", "home")

    def effective_cover_factor(self):
        """
        How much a closed cover actually cuts the losses.

        The configured value is the cold start; what the calibrator has since measured
        replaces it. A cover is the one part of this model the user has no way to look
        up - the number on a supplier's data sheet is for still air over new material -
        so guessing it once and holding it forever put its whole error into the loss
        coefficient instead.
        """
        if self.cover_loss_factor >= 1.0:
            return 1.0
        return self.calibrator.cover_loss_factor

    def standby_power_now(self, readings):
        """
        The permanent draw this meter is reading while the appliance is off, in watts.

        The threshold decides where standby ends; what is under it is measured, not
        configured, because the real draw - the pump's own figure is 80-120 W - moves
        about and the household forecast should carry what the meter actually says.
        None when there is no threshold, no readable power, or the appliance is above
        the threshold: there the standby is inside the running draw and is the
        schedule's business, not a separate household term.
        """
        if self.standby_threshold_w <= 0:
            return None
        power = _as_float(readings.get("power_sensor"), 0.0)
        if power is None or power <= 0 or power >= self.standby_threshold_w:
            return None
        return power

    def cover_factor(self, readings):
        """A closed cover cuts the losses; anything unreadable means "open"."""
        return self.effective_cover_factor() if self.is_covered(readings) else 1.0

    def is_running(self, readings):
        """
        Whether the appliance itself is drawing, above its permanent systems.

        The configured threshold says where the standby draw on this meter ends and the
        appliance begins; the 50 W default is the old guess for a circuit that does
        drop to nearly nothing. A heat pump idling at 100 W of circulation pumps and
        controls read as "running" around the clock under the bare guess, which held
        the release gate open inside the deadband and fed the calibration compressor
        windows that were only standby.
        """
        power = _as_float(readings.get("power_sensor"), 0.0)
        if power is None:
            return False
        # A configured threshold is authoritative, however low - the user knows the
        # circuit. Only the unset zero stands down to the bare noise-floor guess.
        return power >= (self.standby_threshold_w or IDLE_POWER_W)

    def circuit_off(self, ctx):
        """
        Whether the heat pump's own controller has switched this circuit off.

        A weather-compensated controller shuts its heating circuit down in summer mode,
        whatever the room thermostat or a release signal asks for. Planning heat into
        those hours only moves the battery around a load that cannot appear, and the
        release turns into a promise the pump does not keep. So a configured
        ``circuit_sensor`` reading one of ``circuit_off_states`` takes the whole horizon
        out until it reads otherwise; the next cycle after it comes back plans again.

        An unreadable sensor is not an off circuit: the last definite reading stands
        for half an hour, then the circuit counts as on, the state it had before the
        sensor existed. Returns ``(off, state_text)``.
        """
        if not self.circuit_sensor:
            return False, None
        raw = ctx.readings.get("circuit_sensor")
        text = "" if raw is None else str(raw).strip().lower()
        now = getattr(ctx, "now", None)
        if text in CIRCUIT_UNKNOWN_STATES:
            held, _ = self._circuit.held(now)
            return held if held is not None else (False, None)
        off = text in self.circuit_off_states
        was_off = bool(self._circuit.value and self._circuit.value[0])
        if off != was_off:
            if off:
                logger.warning(
                    "[LOADS] '%s': heating circuit reads '%s' (%s) - the heat pump's "
                    "controller has switched it off, so nothing is planned or released "
                    "until it is back. A summer shutdown threshold set too low is the "
                    "usual cause | Config: #managed-loads",
                    self.id, text, self.circuit_sensor,
                )
            else:
                logger.info(
                    "[LOADS] '%s': heating circuit is back ('%s') - planning again",
                    self.id, text,
                )
        self._circuit.update((off, text), now)
        return off, text

    def current_temperature(self, ctx):
        """
        The store's temperature now, and how old it is.

        A bus gateway that drops out for a minute every twenty takes the thermometer
        with it, and a cycle that reads "unavailable" used to report no demand and
        throw away a soft-limit plan until the next one. So the last readable value
        stands in for `_temperature_hold_seconds`; after that the store counts as
        unreadable, as before. Returns ``(temperature_or_None, held_seconds_or_None)``
        - the age only when the value is a stand-in.
        """
        self._temperature.hold_seconds = self._temperature_hold_seconds()
        current = _as_float(ctx.readings.get("temp_sensor"))
        now = getattr(ctx, "now", None)
        if current is not None:
            self._temperature.update(current, now)
            return current, None
        held, age = self._temperature.held(now)
        if held is not None:
            logger.debug(
                "[LOADS] '%s': temperature unreadable - using the last reading "
                "%.1f C from %.0f s ago", self.id, held, age,
            )
        return held, age

    def _temperature_hold_seconds(self):
        """
        How long the last temperature may stand in for a sensor that went silent.

        Until the store could have moved by its deadband, heated at full power - the
        step the plan does not react to anyway. Without a volume or a deadband to work
        it out from, the ceiling applies.
        """
        heat_w = self.rated_power_w * self.calibrator.cop_nominal
        if self.volume_m3 <= 0 or self.deadband_k <= 0 or heat_w <= 0:
            return MAX_TEMPERATURE_HOLD_SECONDS
        hours = self.deadband_k * self.calibrator.capacity_wh_per_k() / heat_w
        return min(MAX_TEMPERATURE_HOLD_SECONDS, hours * 3600)

    def _limits(self, current):
        """
        Whether the store is under its hard and its soft limit, with hysteresis.

        Going under is immediate: at or below the hard limit, below the soft limit.
        Coming back is not: the store stays under a limit until it reads
        ``limit_hysteresis_k`` above it, so a tank hovering on 42.0 keeps its
        planned charge instead of losing it every other cycle. Returns
        ``(under_hard, under_soft)``.
        """
        band = self.limit_hysteresis_k
        hard = _as_float(self.frost_protection_temp_c)
        if hard is None:
            self._hard_latched = False
        elif current <= hard:
            self._hard_latched = True
        elif current > hard + band:
            self._hard_latched = False
        soft = self.soft_limit_temp_c
        if soft is None:
            self._soft_latched = False
        elif current < soft:
            self._soft_latched = True
        elif current >= soft + band:
            self._soft_latched = False
        return self._hard_latched, self._soft_latched

    # -- feasibility --------------------------------------------------------------------

    def feasibility(self, ctx):
        """
        Per-slot mask of when the appliance may run at all, and why not when it may not.

        Each slot's wall clock comes from the instant it starts, not from its index.
        Dividing the index gives the right answer on 364 days a year and is an hour
        out on the other two: a 25-hour day has 25 hourly slots, so from the
        transition onwards index // slots_per_hour names the hour before the real
        one — and a run window of 22:00–06:00 would open and close an hour late. One
        astimezone() per slot (192 at most) settles it exactly.
        """
        mask, reasons = [], []
        for index in range(ctx.slot_count):
            # astimezone() re-normalizes the pytz offset across a transition.
            slot_start = (
                ctx.anchor + timedelta(seconds=index * ctx.time_frame_base)
            ).astimezone(ctx.anchor.tzinfo)
            hour = slot_start.hour
            day = slot_start.date()

            reason = None
            if not _in_window(hour, self.window_start, self.window_end):
                reason = REASON_SLOT_WINDOW
            elif not _in_season((day.month, day.day), self.season_start, self.season_end):
                reason = REASON_SLOT_SEASON
            elif self.min_ambient_temp_c is not None:
                # The limit is about the air the appliance works in: for a heat pump
                # with its own outdoor air that is the air, not the tank's room.
                ambient = self._cop_air_at(ctx, index)
                if ambient is not None and ambient < float(self.min_ambient_temp_c):
                    reason = REASON_SLOT_AMBIENT

            mask.append(reason is None)
            reasons.append(reason)
        return mask, reasons

    @staticmethod
    def _ambient_at(ctx, index):
        if not ctx.ambient_temp_c:
            return None
        if index < len(ctx.ambient_temp_c):
            return ctx.ambient_temp_c[index]
        return ctx.ambient_temp_c[-1]

    @classmethod
    def _cop_air_at(cls, ctx, index):
        """
        The air the COP is worked out from: the heat pump's own, where one is
        configured (``cop_air_sensor``), otherwise the store's surroundings.
        """
        series = getattr(ctx, "cop_air_temp_c", None)
        if not series:
            return cls._ambient_at(ctx, index)
        if index < len(series):
            return series[index]
        return series[-1]

    # -- demand ---------------------------------------------------------------------------

    def demand(self, ctx):
        """Energy needed over the horizon, and whether to run right now."""
        current, held_s = self.current_temperature(ctx)
        if current is None:
            logger.debug(
                "[LOADS] '%s' has no readable temperature - reporting no demand", self.id
            )
            return EnergyDemand(
                kind=self.kind, total_wh=0.0, feasible=[False] * ctx.slot_count,
                max_power_w=self.rated_power_w, reason=REASON_NO_TEMPERATURE,
            )

        target = self.target_temperature(ctx.readings)
        cover_now = self.cover_factor(ctx.readings)
        cover = self.cover_series(ctx, cover_now)
        feasible, feasible_reason = self.feasibility(ctx)

        urgent, below_soft = self._limits(current)

        deadline_slot = None
        if self.deadline_hours:
            deadline_slot = min(
                ctx.slot_count - 1,
                ctx.current_slot
                + int(round(float(self.deadline_hours) * 3600 / ctx.time_frame_base)),
            )

        # The capacity a house has learned (calibration.capacity_wh_per_k), else the
        # configured volume's.
        heat_up_wh = (
            max(0.0, target - current) * self._charge_wh_per_k()
            if self.volume_m3 > 0 else 0.0
        )
        losses_wh, mean_cop = self._horizon_losses(
            ctx, target, cover, feasible, until=deadline_slot
        )
        draws = self.draw_series(ctx)
        last = ctx.slot_count if deadline_slot is None else deadline_slot + 1
        draws_wh = sum(draws[max(0, ctx.current_slot):last])

        thermal_wh = max(0.0, heat_up_wh + losses_wh + draws_wh)
        total_wh = thermal_to_electrical_wh(thermal_wh, mean_cop)

        # With a COP per slot the solver can prefer the warm hours, and the demand is
        # then the electricity the heat would take at the *best* of them: each slot's
        # Wh counts at its own COP over that one, so the total is a statement about
        # heat rather than about any particular placement.
        efficiency, reference_cop = [], None
        if slot_efficiency.source_of(self.config) == slot_efficiency.SOURCE_COP:
            cops = self.cop_series(ctx)
            usable = [
                cops[index] for index in range(max(0, ctx.current_slot), ctx.slot_count)
                if feasible[index]
            ]
            if usable:
                reference_cop = max(usable)
                efficiency = slot_efficiency.normalise(
                    cops, ctx.slot_count, start=ctx.current_slot, feasible=feasible
                )
                total_wh = thermal_to_electrical_wh(thermal_wh, reference_cop)

        circuit_off, circuit_state = self.circuit_off(ctx)
        if circuit_off:
            # The controller decides, not the plan: nothing to place, nothing to
            # release, and no frost run either - a switched-off circuit cannot deliver
            # one. The energy figures stay, so the card still says what is missing.
            feasible = [False] * ctx.slot_count
            feasible_reason = [REASON_CIRCUIT_OFF] * ctx.slot_count
            urgent = False

        active, reason = self._control_state(current, target, ctx.readings, urgent)
        if not any(feasible):
            reason = REASON_OUT_OF_SEASON
        if circuit_off:
            active, reason = False, REASON_CIRCUIT_OFF

        store = None
        if (self.planning_mode == PLAN_BY_TEMPERATURE and self.volume_m3 > 0
                and not circuit_off):
            store = self.thermal_store(ctx, current, target, cover)

        power_w, power_curve = self.power_plan(ctx, current, target)
        power_now = (
            power_w[ctx.current_slot]
            if power_w and 0 <= ctx.current_slot < len(power_w) else self.rated_power_w
        )

        # Under a limit the price limit stops counting: under the hard limit the store
        # is charged now, under the soft limit in its next allowed window. The mask
        # narrows to those slots and the demand to what gets the store to target by
        # their end, so the plan sees a plain load - and still picks the cheapest of
        # them. A store planned by temperature has its floor in the band instead.
        uncapped, charge_by = False, None
        # A hot water tank planned one charge at a time has its own span for it.
        by_charge = store is None and not circuit_off and self._plans_charges()
        next_charge = None
        # A run begun on surplus alone (the PV boost) that is still going.
        boosting = bool(
            self._boost_run and reason == REASON_HOLDING
            and not (urgent or below_soft)
        )
        if store is None and not circuit_off and (
            urgent or (below_soft and not by_charge)
        ):
            feasible, feasible_reason, last = self._limit_window(
                ctx, feasible, feasible_reason,
                thermal_to_electrical_wh(heat_up_wh, reference_cop or mean_cop),
                urgent, power_now,
            )
            if last is not None:
                uncapped = True
                charge_by = ctx.anchor + timedelta(
                    seconds=(last + 1) * ctx.time_frame_base
                )
                # Standing losses only until then: what comes after is the next plan's.
                losses_wh, mean_cop = self._horizon_losses(
                    ctx, target, cover, feasible,
                    until=last if deadline_slot is None else min(deadline_slot, last),
                )
                total_wh = thermal_to_electrical_wh(
                    max(0.0, heat_up_wh + losses_wh), reference_cop or mean_cop
                )
                if not urgent:
                    # The soft limit sits below the deadband as a rule, but where it
                    # does not, being under it is reason enough to start.
                    active, reason = True, REASON_SOFT_LIMIT
        elif by_charge:
            next_charge = None if boosting else self._next_charge(
                ctx, current, target, feasible, feasible_reason,
                heat_w=power_now * (reference_cop or mean_cop),
                running=self.is_running(ctx.readings),
            )
            if (next_charge is not None and not active
                    and self.pv_boost_temp_c is not None
                    and self._free_energy_ahead(
                        ctx, feasible, power_now, next_charge["first"])):
                # Surplus comes before the charge does. The tank waits for that first;
                # what it takes puts the charge off.
                next_charge = None
            if next_charge is None:
                # Above the start threshold for the whole horizon, or until the sun:
                # nothing to place, and nothing to hold a slot of a shared compressor
                # for.
                total_wh = 0.0
            else:
                feasible, feasible_reason = next_charge["mask"], next_charge["reasons"]
                # Due either way, so the price limit no longer decides whether - only
                # the slots inside its span decide when.
                uncapped = True
                charge_by = ctx.anchor + timedelta(
                    seconds=(next_charge["last"] + 1) * ctx.time_frame_base
                )
                total_wh = thermal_to_electrical_wh(
                    next_charge["heat_wh"], reference_cop or mean_cop
                )
                if below_soft:
                    active, reason = True, REASON_SOFT_LIMIT

        boost_wh, boost_only = 0.0, False
        if store is None and not circuit_off and (
            boosting or self._free_energy_ahead(ctx, feasible, power_now)
        ):
            boost_wh, boost_only = self._pv_boost(
                current, target, reference_cop or mean_cop,
                charging=not boosting and bool(
                    urgent or below_soft or active or next_charge is not None
                ),
            )
        self._boost_run = boost_only
        if boost_only:
            # Inside the deadband or past target the store waits for its next charge -
            # except for surplus: what it takes now is worth no more than the boost, so
            # the demand proper steps aside and the boost covers the heat to its limit.
            total_wh = 0.0

        return EnergyDemand(
            kind=self.kind,
            total_wh=total_wh,
            feasible=feasible,
            feasible_reason=feasible_reason,
            max_power_w=self.rated_power_w,
            power_w=power_w,
            power_curve=power_curve,
            efficiency=efficiency,
            store=store,
            deadline_slot=deadline_slot,
            urgent=urgent and active,
            uncapped=uncapped,
            boost_wh=boost_wh,
            reason=reason,
            detail={
                "active": active,
                # The PV boost: its ceiling, the electricity it may still take, and
                # whether the store waits for nothing but surplus right now.
                "pv_boost_temp_c": self.pv_boost_temp_c,
                "pv_boost_wh": round(boost_wh, 1),
                "pv_boost_only": bool(boost_only),
                # The limits, and under one of them: the price limit set aside, and
                # when the charge is due.
                "soft_limit_c": self.soft_limit_temp_c,
                "hard_limit_c": (
                    _as_float(self.frost_protection_temp_c)
                    if self.frost_protection_temp_c not in (None, "") else None
                ),
                "uncapped": uncapped,
                "charge_by": charge_by.isoformat() if charge_by is not None else None,
                # Whether the store counts as under its soft limit - it does until it
                # is the hysteresis above it again.
                "below_soft_limit": bool(below_soft),
                # The next charge of a tank planned one at a time: its span and where
                # the tank is expected to be then, or None when the horizon needs none.
                "plans_charges": by_charge,
                "next_charge": (
                    self._next_charge_detail(ctx, next_charge)
                    if next_charge is not None else None
                ),
                "limit_hysteresis_k": self.limit_hysteresis_k,
                # Whether a solver following the temperature may run it now: anywhere
                # below the storage ceiling, because inside the band the plan - not a
                # deadband - decides when heat is worth putting in.
                "storage_active": bool(
                    not circuit_off
                    and (urgent or current < target + self.storage_headroom_k)
                ),
                # The heat pump controller's own on/off for this circuit, where a
                # circuit_sensor is configured; None without one.
                "circuit_off": circuit_off,
                "circuit_state": circuit_state,
                "planning_mode": self.planning_mode,
                "efficiency_source": slot_efficiency.source_of(self.config),
                "reference_cop": _round_or_none(reference_cop, 2),
                "temperature_c": round(current, 2),
                # Seconds since the reading above was taken, when the sensor is
                # momentarily unreadable and the last value stands in; None when live.
                "temperature_held_s": None if held_s is None else round(held_s),
                "target_temperature_c": round(target, 2),
                "heat_up_wh_thermal": round(heat_up_wh, 1),
                "standing_losses_wh_thermal": round(losses_wh, 1),
                # Hot water the household is expected to draw over the same span, from
                # the learned habit. Apart from the losses because it is not one: it
                # follows the day, and the overlay names it.
                "draws_wh_thermal": round(draws_wh, 1),
                "mean_cop": round(mean_cop, 2),
                "cover_factor": cover_now,
                "cover_habit_hours": self.cover_habit.hours_known(),
                "running": self.is_running(ctx.readings),
                # The inputs, so a wrong answer can be diagnosed from the page. The
                # placeholder-ambient bug produced entirely plausible outputs and was
                # invisible precisely because none of this was reported.
                "ambient_now_c": (
                    round(self._ambient_at(ctx, ctx.current_slot), 1)
                    if self._ambient_at(ctx, ctx.current_slot) is not None else None
                ),
                "ambient_source": ctx.ambient_source,
                # What the site's own thermometer says, alongside what the model used.
                # "Outside now" promised a measurement and showed a forecast.
                "ambient_measured_c": _round_or_none(ctx.ambient_measured_c),
                "ambient_forecast_c": _round_or_none(ctx.ambient_forecast_c),
                "ambient_offset_k": _round_or_none(
                    None if (ctx.ambient_measured_c is None
                             or ctx.ambient_forecast_c is None)
                    else self._ambient_at(ctx, ctx.current_slot) - ctx.ambient_forecast_c
                ),
                # The heat pump's own air, where it differs from the surroundings.
                "cop_air_now_c": (
                    _round_or_none(self._cop_air_at(ctx, ctx.current_slot))
                    if getattr(ctx, "cop_air_temp_c", None) else None
                ),
                "cop_air_measured_c": _round_or_none(
                    getattr(ctx, "cop_air_measured_c", None)
                ),
                "horizon_hours": round(
                    max(0, ctx.slot_count - ctx.current_slot) * ctx.hours_per_slot(), 1
                ),
                # What it draws while running now: the power curve's figure for this
                # slot where it has one, its rating otherwise.
                "electrical_power_w": round(power_now, 1),
                "thermal_power_w": round(
                    power_now * mean_cop
                    * (factor_at(self.modulation, power_now)
                       if self.modulation and power_curve else 1.0)
                ),
                "power_curve": (
                    {**self.power_learner.state(), "power_now_w": round(power_now, 1)}
                    if power_curve else None
                ),
            },
        )

    @staticmethod
    def _free_energy_ahead(ctx, feasible, power_w, before=None):
        """
        Whether an allowed slot from now on - up to *before* - can carry a PV boost:
        enough PV left over the household for the *power_w* the appliance draws, or a
        tariff at or below zero. Less surplus than that would leave the rest to be
        bought, and a compressor cannot run on half of its power.
        """
        surplus, prices = ctx.pv_surplus_wh or [], ctx.price_eur_per_wh or []
        needed_wh = max(1.0, float(power_w or 0.0) * ctx.hours_per_slot())
        last = ctx.slot_count if before is None else before
        return any(
            (index >= len(feasible) or feasible[index])
            and ((index < len(surplus) and surplus[index] >= needed_wh)
                 or (index < len(prices) and prices[index] <= 0))
            for index in range(max(0, ctx.current_slot), last)
        )

    def _pv_boost(self, current, target, cop, charging):
        """
        The PV boost's electricity and whether it is all the store may take now.

        Returns ``(boost_wh, boost_only)``. While the store charges anyway (*charging*:
        below its deadband, a limit, frost, a charge that is planned) the boost is the
        heat from target up to ``pv_boost_temp_c``, on top of the demand. Inside the
        deadband or past target it is the heat from where the store is to that ceiling,
        and *boost_only* says the demand proper has to step aside for it: a start there
        is only worth surplus.

        Asked only where there is free energy ahead (`_free_energy_ahead`) - without,
        the store is planned as if it had no boost - or for a run begun for the boost
        that is still going. That one stays a boost while it holds inside the deadband:
        counted as an ordinary charge again, the rest of the heat to target would be
        worth the price limit, and a passing sunny spell would buy from the grid exactly
        the charge the deadband was holding back.
        """
        ceiling = self.pv_boost_temp_c
        if (ceiling is None or self.volume_m3 <= 0 or ceiling <= target
                or current >= ceiling):
            return 0.0, False
        start_c = max(current, target) if charging else current
        boost_wh = thermal_to_electrical_wh(
            max(0.0, ceiling - start_c) * self.calibrator.capacity_wh_per_k(), cop
        )
        return boost_wh, boost_wh > 0 and not charging

    def power_plan(self, ctx, current, target):
        """
        Per slot, what the appliance draws while running, and the formula behind it.

        ``([], None)`` for an appliance at its rated power. With a power curve every
        slot gets the curve's figure at that slot's air and at a first guess of the
        store's temperature - where it is now, settling back to target over the next
        hours. A solver following the store replaces the guess with the temperature it
        plans, which is why the formula goes along too: the base per slot (everything
        but the store term, the air already in it), the store term, the bounds, and
        the modulation COP factor across the range. Lists are in EOS slot space.
        """
        curve = self.power_curve()
        if curve is None:
            return [], None
        hours = ctx.hours_per_slot()
        airs, powers = [], []
        for index in range(ctx.slot_count):
            air = self._cop_air_at(ctx, index)
            air = float(air) if air is not None else 0.0
            ahead = max(0, index - ctx.current_slot) * hours
            airs.append(air)
            powers.append(round(curve.at(air, guess_store_c(current, target, ahead)), 1))
        solver = {
            "base_w": [round(curve.base_w + curve.air_w_per_k * air, 1) for air in airs],
            "store_w_per_k": round(curve.store_w_per_k, 3),
            "ref_c": round(curve.ref_c, 3),
            "min_w": round(curve.min_w, 1),
            "max_w": round(curve.max_w, 1),
            "cop_factor": factor_table(self.modulation, curve.min_w, curve.max_w),
        }
        return powers, solver

    def thermal_store(self, ctx, current, target, cover):
        """
        The store as a solver needs it to follow the temperature slot by slot.

        The same physics as the demand and the projection - losses against the air
        through the calibrated coefficient and the cover, heat in through the COP at
        each slot's air temperature, the sun through the fitted gain, hot water out
        through the learned draws - laid out per slot instead of summed, so the three
        cannot disagree. The band is the deadband
        below target and the storage headroom above it: comfort at the bottom, what may
        be banked at the top. Lists are in EOS slot space, from local midnight.
        """
        solar = ctx.solar_wh or []
        gain = self.calibrator.effective_solar_gain()
        coefficient = self.calibrator.effective_loss_coefficient()
        # The heat a learned house makes for itself, per slot.
        own_wh = self.calibrator.internal_gain_w() * ctx.hours_per_slot()
        draws = self.draw_series(ctx)
        loss, ambient, gains = [], [], []
        for index in range(ctx.slot_count):
            air = self._ambient_at(ctx, index)
            ambient.append(air if air is not None else 0.0)
            factor = cover[index] if isinstance(cover, list) else cover
            loss.append(coefficient * self.surface_m2 * factor)
            # Hot water drawn is heat leaving without the air: a negative gain.
            gains.append(
                (gain * max(0.0, float(solar[index]))
                 if gain > 0 and index < len(solar) else 0.0)
                + own_wh - draws[index]
            )
        return {
            "capacity_wh_per_k": self.calibrator.capacity_wh_per_k(),
            "loss_w_per_k": loss,
            "ambient_c": ambient,
            "cop": self.cop_series(ctx),
            "gain_wh": gains,
            "t_initial": float(current),
            "t_min": float(target) - self.deadband_k,
            "t_target": float(target),
            "t_max": float(target) + self.storage_headroom_k,
        }

    def cop_series(self, ctx):
        """The COP the appliance would run at in every slot, from its air temperature."""
        series = []
        for index in range(ctx.slot_count):
            air = self._cop_air_at(ctx, index)
            series.append(
                cop_at(air, self.calibrator.cop_nominal, self.calibrator.air_coefficient)
                if air is not None else self.calibrator.cop_nominal
            )
        return series

    # -- a hot water tank's next charge ------------------------------------------------

    def _plans_charges(self):
        """
        Whether this tank is planned one charge at a time.

        Once its entry asks for it and most hours of the day have been watched for
        draws - before that the tank would be followed to the wrong hour.
        """
        return (
            self.plan_next_charge and self.charge_heat is not None
            and self.planning_mode == PLAN_BY_ENERGY and self.volume_m3 > 0
            and self.calibrator.draws.hours_known() >= DRAW_HOURS_KNOWN
        )

    def _charge_wh_per_k(self):
        """Heat that lifts the store by a kelvin: from metered charges, else its volume."""
        measured = self.charge_heat.wh_per_k() if self._plans_charges() else None
        return measured or self.calibrator.capacity_wh_per_k()

    def _coast(self, ctx, current):
        """
        Where the tank goes from now without a charge: its temperature at the start of
        each slot, the running one at *current*. Slots before now are None.
        """
        ends = self.project_medium(ctx, [], current, target=current)
        return [
            float(current) if index == ctx.current_slot
            else ends[index - 1] if index > ctx.current_slot else None
            for index in range(ctx.slot_count)
        ]

    def _next_charge(self, ctx, current, target, feasible, feasible_reason, heat_w,
                     running=False):
        """
        The one charge the horizon needs and the slots it belongs in, or None.

        The tank is followed from now without heat (`_coast`). It needs a charge from
        the first slot it would be below the start threshold - target less the
        deadband, which is where the heat pump's own controller starts one; a release
        above that only holds the compressor for a charge that never comes. It needs it
        by the last slot the limits allow: the soft limit's window from the slot the tank
        would cross it (pulled in by ``soft_limit_hours``), and before the slot it would
        reach the hard limit. Only the allowed slots of that span open, and only the heat
        to target from where the tank would be in them is asked for - one charge, placed
        by price inside its span, ideally on the end of a heating run.

        A tank that stays above the threshold for the whole horizon asks for nothing;
        the charge after the next one is a later plan's business, which keeps a tank
        to one charge a day where one a day is what it uses.

        *heat_w* is the heat a charge delivers. The span never holds fewer slots than the
        charge takes: a limit that closes in earlier moves its end, or a load with a
        minimum run could not be placed in it at all.

        A charge under way (*running*) is the next charge, and what is left of it belongs right behind what has run: the slots from now
        that the rest takes, and no others. Left open to the whole span, a cheaper hour
        later in the day pulls the rest over there, and the compressor starts twice for
        one tank.
        """
        count = ctx.slot_count
        first_slot = max(0, ctx.current_slot)
        if first_slot >= count:
            return None
        coast = self._coast(ctx, current)
        start_c = target - self.deadband_k
        running = running and heat_w > 0 and current < target
        if running:
            begin = first_slot
        else:
            begin = next(
                (i for i in range(first_slot, count) if coast[i] < start_c), None
            )
        if begin is None:
            return None
        mask = list(feasible) + [True] * max(0, count - len(feasible))
        reasons = (
            list(feasible_reason or [])
            + [None] * max(0, count - len(feasible_reason or []))
        )

        last = count - 1
        hard = _as_float(self.frost_protection_temp_c)
        if hard is not None:
            reach = next((i for i in range(begin, count) if coast[i] <= hard), None)
            if reach is not None:
                last = min(last, max(begin, reach - 1))
        soft = self.soft_limit_temp_c
        if soft is not None:
            cross = next((i for i in range(first_slot, count) if coast[i] < soft), None)
            if cross is not None:
                window_first = next((i for i in range(cross, count) if mask[i]), None)
                if window_first is not None:
                    window_last = window_first
                    while window_last + 1 < count and mask[window_last + 1]:
                        window_last += 1
                    if self.soft_limit_hours > 0:
                        pulled = cross + int(
                            math.ceil(self.soft_limit_hours * ctx.slots_per_hour())
                        ) - 1
                        window_last = min(window_last, max(pulled, window_first))
                    last = min(last, max(begin, window_last))

        chosen = [index for index in range(begin, last + 1) if mask[index]]
        if running and mask[first_slot]:
            # The running slot is partly gone already, hence one more than the rest fills.
            chosen = chosen[:self._charge_slots(ctx, target - current, heat_w) + 1]
        elif chosen:
            chosen = self._long_enough(
                chosen, mask, self._charge_slots(ctx, target - coast[begin], heat_w)
            )
        if not chosen:
            # The limits close in before the hours allow a charge: the first allowed
            # run after the threshold, then. Should the tank really reach its hard
            # limit first, the frost charge starts it there and then anyway.
            first = next((i for i in range(begin, count) if mask[i]), None)
            if first is None:
                return None
            end = first
            while end + 1 < count and mask[end + 1]:
                end += 1
            chosen = list(range(first, end + 1))

        if running:
            expected_c = float(current)
        else:
            temperatures = [coast[index] for index in chosen]
            expected_c = sum(temperatures) / len(temperatures)
        heat_wh = max(0.0, target - expected_c) * self._charge_wh_per_k()
        if heat_wh <= 0:
            return None
        allowed = set(chosen)
        for index in range(count):
            if index in allowed:
                mask[index], reasons[index] = True, None
            elif mask[index]:
                mask[index], reasons[index] = False, REASON_SLOT_CHARGE
        return {
            "mask": mask,
            "reasons": reasons,
            "begin": begin,
            "first": chosen[0],
            "last": chosen[-1],
            "begin_c": coast[begin],
            "expected_c": expected_c,
            "heat_wh": heat_wh,
        }

    def _charge_slots(self, ctx, rise_k, heat_w):
        """How many slots a charge of *rise_k* takes, never fewer than the minimum run."""
        slot_wh = heat_w * ctx.hours_per_slot()
        slots = rise_k * self._charge_wh_per_k() / slot_wh if slot_wh > 0 else 1
        minimum = (
            0 if self.is_running(ctx.readings)
            else (_as_float(self.config.get("min_runtime_minutes"), 0) or 0)
            * 60.0 / ctx.time_frame_base
        )
        return max(1, int(math.ceil(max(slots, minimum) - 1e-6)))

    @staticmethod
    def _long_enough(chosen, mask, needed):
        """*chosen* and the next allowed slots after it, until *needed* are in a row."""
        chosen = list(chosen)
        run = longest = 1
        for before, index in zip(chosen, chosen[1:]):
            run = run + 1 if index == before + 1 else 1
            longest = max(longest, run)
        for index in range(chosen[-1] + 1, len(mask)):
            if longest >= needed:
                break
            if mask[index]:
                run = run + 1 if index == chosen[-1] + 1 else 1
                longest = max(longest, run)
                chosen.append(index)
        return chosen

    @staticmethod
    def _next_charge_detail(ctx, charge):
        """The next charge as the card and the API show it."""
        def at(index):
            return (
                ctx.anchor + timedelta(seconds=index * ctx.time_frame_base)
            ).isoformat()
        return {
            "below_threshold_from": at(charge["begin"]),
            "from": at(charge["first"]),
            "by": at(charge["last"] + 1),
            "threshold_reached_c": round(charge["begin_c"], 1),
            "expected_c": round(charge["expected_c"], 1),
            "heat_wh": round(charge["heat_wh"]),
        }

    def cover_series(self, ctx, measured):
        """
        Effective cover factor for every slot of the horizon.

        The next couple of hours take the switch as it reads now; beyond that the
        learned habit, blended rather than switched - an hour that is covered four
        nights in five is worth four fifths of a cover, and saying so is more honest
        than rounding it either way. An hour with too little history defers to the
        switch.
        """
        if self.cover_loss_factor >= 1.0:
            return [1.0] * ctx.slot_count

        observed_until = ctx.current_slot + round(
            OBSERVED_HOURS * 3600 / ctx.time_frame_base
        )

        series = []
        for index in range(ctx.slot_count):
            if index <= observed_until:
                series.append(measured)
                continue
            # The hour this slot actually starts at - see _slot_mask: index
            # arithmetic is an hour out after a DST transition, which would
            # read the cover habit for the wrong hour of the evening.
            hour = (
                ctx.anchor + timedelta(seconds=index * ctx.time_frame_base)
            ).astimezone(ctx.anchor.tzinfo).hour
            probability = self.cover_habit.probability(hour)
            if probability is None:
                series.append(measured)
            else:
                series.append(1.0 - probability * (1.0 - self.effective_cover_factor()))
        return series

    def draw_series(self, ctx):
        """
        Thermal Wh the household is expected to draw in every slot of the horizon.

        From the learned habit, by the UTC hour each slot actually starts at - the
        habit keeps UTC hours (see `draw_habit`), and `cover_series` says why not by
        index. An hour the habit cannot speak for yet plans nothing: until then its
        draws are still where they always were, in the loss coefficient. All zeros for
        a store without a tap.
        """
        if not self.calibrator.learn_draws:
            return [0.0] * ctx.slot_count
        hours = ctx.hours_per_slot()
        series = []
        for index in range(ctx.slot_count):
            hour = (
                ctx.anchor + timedelta(seconds=index * ctx.time_frame_base)
            ).astimezone(timezone.utc).hour
            series.append((self.calibrator.draws.mean_w(hour) or 0.0) * hours)
        return series

    def _horizon_losses(self, ctx, target, cover, feasible, until=None):
        """
        Thermal energy lost between now and the end of the horizon, and the COP to use.

        Losses are evaluated at the *target* temperature: that is the state the plan is
        working to hold, and using the current temperature would understate the demand of
        a store that is still cold. The mean COP is taken over the slots the appliance may
        actually run in, because those are the ambient temperatures it will see.

        Sunshine is netted off. A store that gains heat from the sun needs less from the
        appliance, and a model that measured that gain without ever spending it would
        book the saving and then ask for the energy anyway. The gain is zero until the
        calibration has both bright and dark windows to separate it from everything else.
        """
        hours = ctx.hours_per_slot()
        solar = ctx.solar_wh or []
        gain = self.calibrator.effective_solar_gain()
        coefficient = self.calibrator.effective_loss_coefficient()
        own_wh = self.calibrator.internal_gain_w() * hours
        # A store with a deadline is asked to be at target *by* then, not held there
        # for two days. Integrating to the end of the horizon regardless asked a sauna
        # for 177 kWh of standing loss - 29 hours of running in a 42 hour horizon -
        # when what it wanted was to be hot in six.
        last = ctx.slot_count if until is None else min(ctx.slot_count, until + 1)

        losses = 0.0
        cops = []
        for index in range(max(0, ctx.current_slot), last):
            ambient = self._ambient_at(ctx, index)
            if ambient is None:
                continue
            losses += loss_power_w(
                coefficient, self.surface_m2, target, ambient,
                cover[index] if isinstance(cover, list) else cover,
            ) * hours
            # The heat a learned house makes for itself is netted off like the sun.
            losses -= own_wh
            if gain > 0 and index < len(solar):
                # solar_wh is energy per slot; the gain was fitted against power.
                losses -= gain * max(0.0, float(solar[index]))
            if feasible[index]:
                cops.append(
                    cop_at(self._cop_air_at(ctx, index), self.calibrator.cop_nominal,
                           self.calibrator.air_coefficient)
                )

        mean_cop = sum(cops) / len(cops) if cops else self.calibrator.cop_nominal
        return losses, mean_cop

    def project_medium(self, ctx, plan, start_c, target=None):
        """
        Where the store's own temperature goes, slot by slot, under a given plan.

        The card needs this to answer "why does it want so much energy?". The demand
        figure is a single number and says nothing about the shape behind it: a store
        that has to climb four kelvin *and* hold there against a cold night is asking
        for two different things at once, and only a curve separates them.

        It is the same physics the demand is built from, integrated rather than
        summed - heat in from whatever the plan runs, heat out to the air it is
        standing in, sun netted off, hot water drawn at the hours it usually is - so
        the line and the number cannot disagree.
        Slots before now are the past and stay empty.
        """
        if self.volume_m3 <= 0:
            return []
        if target is None:
            target = self.target_temperature(ctx.readings)
            # A store planned by temperature is meant to go above target when heat is
            # cheap; stopping the line there would draw a plan that is not the one made.
            if self.planning_mode == PLAN_BY_TEMPERATURE:
                target += self.storage_headroom_k
        hours = ctx.hours_per_slot()
        cover = self.cover_series(ctx, self.cover_factor(ctx.readings))
        solar = ctx.solar_wh or []
        gain = self.calibrator.effective_solar_gain()
        coefficient = self.calibrator.effective_loss_coefficient()
        own_wh = self.calibrator.internal_gain_w() * hours
        draws = self.draw_series(ctx)
        capacity_wh_per_k = self.calibrator.capacity_wh_per_k()
        charge_wh_per_k = self._charge_wh_per_k()

        temperature = float(start_c)
        projected = []
        for index in range(ctx.slot_count):
            if index < ctx.current_slot:
                projected.append(None)
                continue
            ambient = self._ambient_at(ctx, index)
            if ambient is None:
                projected.append(round(temperature, 2))
                continue

            electrical_wh = float(plan[index]) if index < len(plan) else 0.0
            gained = electrical_wh * cop_at(
                self._cop_air_at(ctx, index), self.calibrator.cop_nominal,
                self.calibrator.air_coefficient,
            )
            if electrical_wh > 0 and hours > 0 and self._modulation_factor() is not None:
                # The COP the planner gave this slot: scaled by the factor at its power.
                gained *= factor_at(self.modulation, electrical_wh / hours)
            # A tank's sensor sees less of a charge than its volume says.
            gained *= capacity_wh_per_k / charge_wh_per_k
            gained -= loss_power_w(
                coefficient, self.surface_m2, temperature, ambient,
                cover[index] if isinstance(cover, list) else cover,
            ) * hours
            gained += own_wh
            if gain > 0 and index < len(solar):
                gained += gain * max(0.0, float(solar[index]))
            gained -= draws[index]

            temperature += gained / capacity_wh_per_k
            # The appliance stops at target; a projection that does not says a sauna
            # will reach 120 C against a 90 C setting. Invisible on a pool at four
            # hundredths of a kelvin per slot, plain on a 6 kW heater in 80 litres.
            if target is not None and temperature > target:
                temperature = float(target)
            projected.append(round(temperature, 2))
        return projected

    def _control_state(self, current, target, readings, urgent):
        """The hysteresis: when may the appliance start, and when must it stop."""
        if urgent:
            return True, REASON_FROST
        if current >= target:
            return False, REASON_AT_TARGET
        if current < target - self.deadband_k:
            return True, REASON_HEATING
        # Inside the deadband: keep going if already running, do not start otherwise.
        if self.is_running(readings):
            return True, REASON_HOLDING
        return False, REASON_IN_DEADBAND

    def _limit_window(self, ctx, feasible, feasible_reason, charge_wh, urgent, power_w):
        """
        The slots a charge under a limit belongs in.

        Returns ``(feasible, feasible_reason, last)``: the mask narrowed to those slots
        with its reasons, and the last of them - or the mask as it was and None, when
        there are none.

        Under the hard limit the store is charged now: the next run's worth of slots
        from the current one, with the window, season and air limit set aside for
        them - a tank at 30 C is not left until tomorrow's window. Under the soft limit
        the charge belongs in the next allowed window, the one running now or the first
        one ahead, and ``soft_limit_hours`` can pull its end in. Every other slot
        closes, so the charge lands there and nowhere else.
        """
        start = max(0, ctx.current_slot)
        count = ctx.slot_count
        if start >= count or charge_wh <= 0:
            return feasible, feasible_reason, None
        mask = list(feasible) + [True] * max(0, count - len(feasible))
        reasons = (
            list(feasible_reason or []) + [None] * max(0, count - len(feasible_reason or []))
        )
        slot_wh = max(0.0, float(power_w or 0.0)) * ctx.hours_per_slot()
        run_slots = (
            max(1, int(math.ceil(charge_wh / slot_wh))) if slot_wh > 0 else 1
        )

        if urgent:
            first = start
            last = min(count - 1, start + max(run_slots, ctx.slots_per_hour()))
        else:
            first = next((index for index in range(start, count) if mask[index]), None)
            if first is None:
                return feasible, feasible_reason, None
            last = first
            while last + 1 < count and mask[last + 1]:
                last += 1
            if self.soft_limit_hours > 0:
                limit = start + int(
                    math.ceil(self.soft_limit_hours * ctx.slots_per_hour())
                ) - 1
                last = min(last, max(limit, first + run_slots - 1))

        for index in range(count):
            if first <= index <= last and (urgent or mask[index]):
                mask[index], reasons[index] = True, None
            elif mask[index]:
                mask[index], reasons[index] = False, REASON_SLOT_LIMIT
        return mask, reasons, last

    # -- calibration ----------------------------------------------------------------------

    def observe(self, sample):
        """Hand one recorded sample to the calibrator, and to the cover habit."""
        if not isinstance(sample, dict) or "timestamp" not in sample:
            return False
        sample = self._known_power(sample)
        self._observe_cover(sample)
        self._observe_charge(sample)
        learned = self.power_learner.observe(sample) if self.power_curve_active else False
        return bool(self.calibrator.observe(sample) or learned)

    def _observe_charge(self, sample):
        """Follow a hot water tank's charges, for what a kelvin takes."""
        if self.charge_heat is not None and sample.get("power_w") is not None:
            running = self.is_running({"power_sensor": sample["power_w"]})
            self.charge_heat.observe(sample, running)

    def _known_power(self, sample):
        """
        *sample*, its power taken out where the meter beside it has just gone silent.

        A heat pump's readings share one bus. While its gateway is out the heat counter
        reads "unavailable" - and an electrical power worked out from the same bus
        reads 0 W, for a compressor running flat out. Learned as it stands that is a
        pump switching off and on again at every outage: windows cut short, idle ones
        that were not idle, and heat that came from nowhere. So for as long as a counter
        that was reading an hour ago is silent, the power is unknown rather than zero.
        """
        counter = _as_float(sample.get("heat_counter_kwh"))
        now = sample.get("timestamp")
        if counter is not None:
            self._heat_counter.update(counter, now)
            return sample
        if self._heat_counter.held(now)[0] is None or sample.get("power_w") is None:
            return sample
        return {**sample, "power_w": None}

    def _observe_cover(self, sample):
        """Note whether the store was covered, for the per-hour pattern."""
        if self.cover_loss_factor >= 1.0:
            return
        covered = sample.get("covered")
        if covered is None:
            factor = sample.get("cover_factor")
            if factor is None:
                return
            try:
                covered = float(factor) < 1.0
            except (TypeError, ValueError):
                return
        self.cover_habit.observe(sample["timestamp"], bool(covered))

    def observe_history(self, samples):
        """Replay a recorded history at startup so day one is not a cold start."""
        rows = [
            self._known_power(sample) if isinstance(sample, dict) else sample
            for sample in samples
        ]
        for sample in rows:
            if isinstance(sample, dict):
                self._observe_cover(sample)
                self._observe_charge(sample)
        if self.power_curve_active:
            self.power_learner.observe_series(rows)
        return self.calibrator.observe_series(rows)

    def status(self):
        state = self.calibrator.state()
        state.update({
            "cover_habit": self.cover_habit.state(),
            "volume_m3": self.volume_m3,
            "surface_m2": self.surface_m2,
            "rated_power_w": self.rated_power_w,
            "power_curve": (
                self.power_learner.state() if self.power_curve_active else None
            ),
            "deadband_k": self.deadband_k,
            "standby_threshold_w": self.standby_threshold_w,
            "charge_wh_per_k": (
                _round_or_none(self.charge_heat.wh_per_k(), 0)
                if self.charge_heat is not None else None
            ),
        })
        return state
