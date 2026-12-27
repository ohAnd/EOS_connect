"""
Learning a store's real loss coefficient and COP from how it actually behaves.

Nobody knows their pool's heat loss coefficient. They know its volume roughly, its
surface area roughly, and that it cools down overnight. The configured values are
therefore a starting point, not an answer, and a forecast built on them alone would be
wrong in a way the user cannot diagnose.

Every consecutive pair of samples is one equation of the same energy balance::

    V·c·dT/dt  =  COP(T_air)·P_el  -  k·A·(T_water - T_air)
      measured         unknown              unknown

and with ``COP(T_air) = a + b·T_air`` that is *linear* in the unknowns a, b and k. So
they are fitted together, by weighted least squares over the recorded history, rather
than one at a time.

The loss coefficient is two unknowns, not one: ``k_open`` while the store is uncovered
and ``k_closed`` while it is covered. Holding the ratio between them at a configured
constant looked harmless and was not. A pool covered five sixths of the time gives a fit
that is overwhelmingly about the covered state, so every error in that constant had
nowhere to go but into ``k_open``, which then drifted upward refit after refit - 15 to
33 W/(m²·K) over a few days on a real pool, inflating the predicted standing losses to
60% of total demand and making the target unreachable. Both states are observed, so both
are identifiable; the ratio is an output now, and a cold start still gets the configured
one through the ridge.

That matters more than it sounds. The obvious approach - measure the losses while the
appliance is off, then use them to measure the COP while it is on - has a circular
dependency, and a real installation walks straight into it: a pool that is held at
target barely changes temperature while heating, so the *assumed* loss term dominates
the COP measurement. An appliance that had never been observed cooling produced a
confident COP of 1.3 and an efficiency that improved as it got colder, which is
backwards. The joint fit has no bootstrap to get wrong, and off-periods contribute
naturally as the rows where ``P_el`` is zero.

Two guards keep it honest where the data is thin. A ridge term pulls the solution
towards the configured values with the weight of a few samples, so an underdetermined
fit degrades to "what you told us" instead of to noise. And the reported confidence
accounts for whether the history actually contains the variety the parameters need -
a week of identical afternoons cannot identify the slope, and says so.
"""

import logging
import math
from collections import deque
from datetime import timedelta

from . import house_fit
from .draw_habit import DrawHabit
from .thermal_physics import (
    COP_MAX,
    COP_MIN,
    COP_REFERENCE_AMBIENT_C,
    WH_PER_M3_PER_K,
    cop_at,
)

logger = logging.getLogger("__main__")

# Below this the appliance is standing by, not running. Matches the 50 Wh "did it
# actually run" heuristic already used for the additional-load feature.
IDLE_POWER_W = 50.0

# How long a window may run before it is closed regardless. A pool at target loses about
# 0.05 K/h, so it needs hours to move a tenth of a degree; a sauna moves that in a minute.
# One fixed interval cannot serve both, which is why the window is closed on the
# *temperature* having moved and this is only the backstop.
MIN_SAMPLE_HOURS = 5 / 60.0
MAX_WINDOW_HOURS = 8.0

# What counts as a measurable change, in sensor resolutions.
#
# The reason this exists: a store's temperature is read to some finite precision, and the
# fit's left-hand side is that reading divided by the elapsed time. On an 18 m3 pool
# sampled every five minutes, one 0.1 C tick is 25 kW - against a real loss of about
# 1 kW. Every row was then a rounding artefact twenty-five times the signal, and the fit
# could not tell a loss coefficient of 15 from one of 25. Waiting for three ticks before
# closing a window puts the signal comfortably above the rounding.
RESOLUTION_MULTIPLE = 3.0

# Assumed until the data says otherwise - the coarsest precision worth expecting.
DEFAULT_RESOLUTION_K = 0.1

# A jump larger than this between two samples is a sensor glitch, not a store.
MAX_TEMPERATURE_STEP_K = 20.0

# Plausibility bounds. A covered indoor tank sits near the bottom, an uncovered pool in
# a breeze near the top; anything outside is a bad fit, not a discovery.
LOSS_COEFFICIENT_MIN = 1.0
LOSS_COEFFICIENT_MAX = 200.0

# A linear COP slope beyond this is a fitting artefact, not a compressor characteristic.
AIR_COEFFICIENT_LIMIT = 0.06
# Nor does a heat pump get worse as the air it draws from warms. A falling slope is the
# windows mixing in something the air did not cause - a hotter tank in the afternoon,
# a defrost, a tap left running - and planned on, it moves work into the cold hours,
# exactly the wrong way: a hot-water tank fitted on such windows would be heated at
# night. The floor is flat: no slope at all.
AIR_COEFFICIENT_MIN = 0.0

# A cover cannot make a store lose heat faster than no cover, and no cover cuts losses
# by more than this. Both ends are physical, not statistical: outside them the fit has
# split the loss between the two states on noise rather than on evidence.
COVER_FACTOR_MIN = 0.05

# What it takes before the two coefficients mean anything separately. A pool that was
# covered every single window says nothing about its uncovered losses and should keep
# the configured guess rather than invent one.
#
# Both a share *and* a count. The share alone lets a coefficient be fitted for a state
# the store was barely ever in: five percent of a fortnight is a couple of hours, and
# two hours does not pin a heat loss coefficient. The count is the cheap half of the
# guard and it only bites on genuinely thin evidence - on any history worth the name,
# both states clear it easily.
COVER_SPAN_MIN = 0.05
COVER_MIN_ROWS = 5

# A pool in the sun gains heat the loss model has no term for: full sun on thirteen
# square metres of water is a few kilowatts, which is the size of the residual the fit
# could never explain. There is no irradiance sensor here, so the PV forecast stands in
# for one - the fitted coefficient absorbs the array size, the pool's absorptivity and
# whatever the cover transmits, none of which need to be known separately.
#
# The prior is zero and the ridge pulls towards it, so a site whose data cannot support
# the term reduces exactly to the model without it.
SOLAR_GAIN_MAX = 5.0
SOLAR_MIN_ROWS = 5
# A row counts as sunny above this share of the brightest row seen. Not an absolute
# figure: what matters is that the history contains both bright and dark windows.
SOLAR_BRIGHT_SHARE = 0.25

# Hot water drawn from a tank is heat the loss model has no term for: a shower takes
# three kelvin off a tank whose insulation loses a few tenths an hour. Such a window is
# kept out of the fit and learned as a habit instead - see `draw_habit`, which also
# holds what it takes to count as a draw.

# What it takes to read a tank's loss off its idle windows alone, see `_loss_at_rest` and
# `_quiet_loss`: a day of them, with the tank at least this much warmer than its room.
REST_MIN_HOURS = 24.0
REST_MIN_DRIVE_K = 5.0

# How many unknowns the fit carries: COP intercept, COP slope, open loss, covered loss,
# solar gain.
UNKNOWNS = 5

# Rows retained for the fit, and what a settled history looks like. Far fewer rows than
# there are samples now that a window spans a measurable change rather than one cycle,
# so the target is lower to match: a store cycling normally produces a handful a day.
SAMPLE_LIMIT = 2000
CONFIDENCE_TARGET_SAMPLES = 30

# A heat meter turns the COP into a measurement instead of a fit: heat out over electricity
# in, per running window. Rows that carry it are fitted on their own, and the result is
# held in the room-temperature fit rather than left for it to argue with. See `_cop_rows`.
HEAT_METER_MIN_ROWS = 3

# Ambient spread the slope needs before it means anything. Below this the ridge holds b
# at its configured value and the fit says the slope was not identified.
COP_FIT_MIN_SPAN_K = 3.0

# What the configured slope is worth in the heat-meter fit, as windows spread evenly
# over a reference range of air temperatures. The windows pin a slope only as well as
# their air temperatures spread, and a prior worth a fixed *count* of windows does not
# know that: a few kelvin of autumn and a couple of dozen windows can fit a slope
# twice the real one, and extrapolated to a frost that plans cold nights as markedly
# dearer than they are. Weighed by spread instead, the prior carries a narrow autumn
# and fades once a winter's range is in the history - at 15 K of spread and a few
# dozen windows the data has over 90 % of the say.
COP_SLOPE_PRIOR_WINDOWS = 4.0
COP_SLOPE_REFERENCE_SPAN_K = 15.0

# How quickly old rows stop counting. A cover left off, or a season turning, should show
# up within a couple of weeks rather than being averaged away forever.
WEIGHT_HALF_LIFE_HOURS = 7 * 24.0

# How much the configured values are worth, in samples. Deliberately weak: swept against
# a simulated store, 5 samples' worth of prior still cost 9% on the loss coefficient and
# a third of the COP slope, while 2 recovers both to within a few percent and a fortnight
# of real rows swamps it entirely. The protection against a wild fit comes from the
# physical bounds and from holding the slope when the ambient never varied, not from
# leaning on the configuration.
RIDGE_SAMPLES = 2.0
# Windows the loss needs before the fit may move it off the configured value. A store
# yields a usable window rarely - a house's room average moves by tenths of a kelvin
# while tens of kWh/K of mass sit behind it - and a handful of such windows can put the
# fitted loss anywhere within a factor of several from one restart to the next. Below
# this the loss is held at its prior exactly like an unidentified cover or sun term.
LOSS_FIT_MIN_ROWS = 12
# Share of the windows' heat flow a fitted loss has to explain to be kept, measured as
# 1 - RMS(residual) / RMS(signal) - the same figure as `fit_quality`. It is uncentred
# (the signal is not taken about its mean), so it reads higher than an R2 would: 0.3
# here is an R2 of about 1 - 0.7**2 = 0.51 on a signal centred on zero. Below it the
# windows are noise as far as the loss is concerned, and the loss with them.
LOSS_FIT_MIN_QUALITY = 0.3

# A house learns its capacity, loss and free heat from how well it forecast instead
# (loads.models.house_fit), from the raw samples rather than the windows: a fortnight
# at the five-minute cadence, with room to spare.
HOUSE_SAMPLE_LIMIT = 4500

#: A heat meter's counter that falls by more than this between two readings was reset.
#: A smaller fall while the compressor runs is a defrost drawing heat back out of the
#: circuit - about 1 kWh a time on a live install at -5 C - and is real heat lost.
HEAT_COUNTER_RESET_KWH = 5.0

#: The heat balance (``heat_balance``): over the last BALANCE_DAYS of steady running -
#: every pair of readings with the compressor on, from BALANCE_SETTLE_MINUTES into a
#: run, defrosts included - the heat the fitted COP line predicts for the electricity
#: drawn is held against what the meter counted, and the line is scaled by the ratio.
#: The windows the line is fitted from can miss what happens between them; the meter's
#: total cannot. The start-up is left out because the plan prices it separately
#: (start_loss_kwh). On a live install the line ran ~9 % above the meter at every
#: air temperature between -7 and +5 C.
BALANCE_DAYS = 7
BALANCE_SETTLE_MINUTES = 30.0
BALANCE_MAX_GAP_MINUTES = 15.0
BALANCE_MIN_HOURS = 12.0
BALANCE_MIN_HEAT_KWH = 10.0
BALANCE_FACTOR_MIN = 0.7
BALANCE_FACTOR_MAX = 1.1
# How often that fit is tried. A tenth of a second each time, in the poll thread, never
# in the optimizer's way; twice a day lets a cold snap show up by the next evening.
HOUSE_REFIT_INTERVAL_HOURS = 12.0
# What a learned house set holds.
HOUSE_KEYS = ("capacity_wh_per_k", "loss_w_per_k", "solar_gain", "internal_gain_w")


def _clamp(value, low, high):
    return max(low, min(high, value))


_WARNED_FALLING_AIR = set()


def _warn_falling_air_coefficient(value):
    """Say once per value that a configured falling COP slope is used as flat."""
    if value in _WARNED_FALLING_AIR:
        return
    _WARNED_FALLING_AIR.add(value)
    logger.warning(
        "[LOADS] cop_air_coeff %.4f is below 0 - a heat pump does not get worse as its "
        "air warms, so it is used as 0. Set it to 0 or above to silence this; the web "
        "form no longer accepts a negative value.", value,
    )


def _rms_error(theta, weights, design, targets):
    """Weighted RMS of what *theta* fails to explain, in watts; None without weight."""
    total_weight = sum(weights)
    if total_weight <= 0:
        return None
    error = 0.0
    for i, weight in enumerate(weights):
        predicted = sum(design[i][col] * theta[col] for col in range(len(theta)))
        error += weight * (targets[i] - predicted) ** 2
    return math.sqrt(error / total_weight)


def _rms(weights, targets):
    """Weighted RMS of what the model is trying to explain, in watts; None without weight."""
    total_weight = sum(weights)
    if total_weight <= 0:
        return None
    return math.sqrt(sum(w * targets[i] ** 2 for i, w in enumerate(weights)) / total_weight)


def _explained(theta, weights, design, targets):
    """
    Share of the targets *theta* accounts for, 0 to 1: 1 - RMS(residual) / RMS(signal).

    Uncentred, like `ThermalCalibrator.fit_quality`, which reports the same figure for
    the bounded estimate - see LOSS_FIT_MIN_QUALITY for how it compares to an R2.
    """
    signal = _rms(weights, targets)
    if not signal:
        return 0.0
    return max(0.0, 1.0 - _rms_error(theta, weights, design, targets) / signal)


def _settled_estimate(solve, pinned, prior_scaled, fit, prove_loss):
    """
    The refit's estimate after the rules that re-solve it, and whether the loss in it
    was fitted: ``(estimate, loss_identified)``, ``(None, False)`` when singular.

    *solve* takes a list of pinned columns; *pinned* and *prior_scaled* are the
    refit's own and may be changed here; *fit* is ``(weights, design, targets)``,
    one entry per window; *prove_loss* says whether the loss has to explain the
    windows to leave its prior.
    """
    if prove_loss and len(fit[0]) < LOSS_FIT_MIN_ROWS:
        pinned[2] = pinned[3] = True
    estimate = solve(pinned)
    if estimate is not None and estimate[1] < 0 and not pinned[1]:
        # A falling COP slope is not a heat pump (AIR_COEFFICIENT_MIN). Re-solve with
        # it held flat rather than clipping it afterwards, so the intercept takes back
        # the level the slope had been carrying instead of losing it.
        prior_scaled[1] = 0.0
        pinned[1] = True
        estimate = solve(pinned) or estimate
    if estimate is None:
        return None, False
    loss_free = not (pinned[2] and pinned[3])
    if prove_loss and loss_free and _explained(estimate, *fit) < LOSS_FIT_MIN_QUALITY:
        # A loss the windows cannot explain is not a measurement of the loss: keep the
        # configured one rather than whatever the noise happened to average to.
        held_loss = list(pinned)
        held_loss[2] = held_loss[3] = True
        refit = solve(held_loss)
        if refit is not None:
            return refit, False
    return estimate, loss_free


def _observed_ambient(sample):
    """
    The air temperature this window actually saw.

    The sensor reading where there is one, and only otherwise the value the forecast
    supplied. Both are recorded on every sample, and the fit was reading the wrong one:
    ``ambient_c`` carries the *bias-corrected forecast*, which is the right input for
    predicting a slot nobody has measured yet and the wrong one for learning from a slot
    that has already happened. The correction removes the average error for that hour of
    the day and leaves the rest, so the difference went straight into the temperature
    difference that fixes the loss coefficient - and the windows that fix it hardest are
    the ones overnight, where that correction is largest.
    """
    measured = sample.get("ambient_measured_c")
    if measured is not None:
        value = float(measured)
        if math.isfinite(value):
            return value
    return float(sample["ambient_c"])


def _observed_cop_air(sample):
    """
    The heat pump's own air for one sample, or None where it has none of its own.

    The measurement first, for the same reason as `_observed_ambient`.
    """
    for key in ("cop_air_measured_c", "cop_air_c"):
        value = sample.get(key)
        if value is None:
            continue
        try:
            value = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(value):
            return value
    return None


def _cop_temperature(row):
    """The air a row's COP belongs to: the heat pump's own, else the surroundings."""
    value = row.get("cop_air_c")
    return row["ambient_c"] if value is None else value


def _window_solar_w(counters, solars, span_hours):
    """
    Mean irradiance proxy over the window, in watts.

    A cumulative PV meter differenced end to end gives the *exact* mean over exactly
    this window - a passing cloud is integrated rather than sampled - so it is used
    wherever both ends read. A counter that went backwards is a meter reset or a
    restart, not negative sunshine, and falls back to the sampled forecast.
    """
    ends = [value for value in (counters[0], counters[-1]) if value is not None]
    if len(ends) == 2 and span_hours > 0:
        try:
            delta_kwh = float(ends[1]) - float(ends[0])
        except (TypeError, ValueError):
            delta_kwh = -1.0
        if delta_kwh >= 0:
            return delta_kwh * 1000.0 / span_hours
    return sum(solars) / len(solars) if solars else 0.0


def _was_covered(sample):
    """Whether the store was covered, from the recorded state or the older multiplier."""
    covered = sample.get("covered")
    if covered is not None:
        return bool(covered)
    try:
        return float(sample.get("cover_factor", 1.0) or 1.0) < 1.0
    except (TypeError, ValueError):
        return False


def _solve(matrix, rhs):
    """
    Solve a square system by Gauss-Jordan with partial pivoting.

    Hand-rolled rather than pulled from numpy: this package is deliberately free of
    heavy dependencies, and four unknowns is not a reason to acquire one.

    Returns the solution, or None when the system is singular.
    """
    size = len(matrix)
    aug = [list(matrix[i]) + [rhs[i]] for i in range(size)]

    for col in range(size):
        pivot_row = max(range(col, size), key=lambda r, c=col: abs(aug[r][c]))
        if abs(aug[pivot_row][col]) < 1e-12:
            return None
        aug[col], aug[pivot_row] = aug[pivot_row], aug[col]

        pivot = aug[col][col]
        for j in range(col, size + 1):
            aug[col][j] /= pivot

        for row in range(size):
            if row == col:
                continue
            factor = aug[row][col]
            if factor == 0.0:
                continue
            for j in range(col, size + 1):
                aug[row][j] -= factor * aug[col][j]

    return [aug[i][size] for i in range(size)]


class ThermalCalibrator:
    """
    Joint estimator for one store's loss coefficient and COP curve.

    Starts from the configured values and moves away from them only as evidence
    accumulates, so a fresh installation behaves sensibly on day one and better by
    week two.
    """

    def __init__(self, volume_m3, surface_m2, loss_coefficient, cop_nominal,
                 air_coefficient=0.0, cover_loss_factor=1.0, idle_power_w=None,
                 loss_coefficient_min=LOSS_COEFFICIENT_MIN,
                 loss_coefficient_max=LOSS_COEFFICIENT_MAX,
                 learn_cop=True, min_window_change_k=0.0,
                 learn_solar=True, learn_draws=False, prove_loss=False,
                 learn_capacity=False, heat_balance=False):
        self.volume_m3 = float(volume_m3 or 0.0)
        self.surface_m2 = float(surface_m2 or 0.0)
        # The plausibility band for the loss coefficient belongs to the kind of store,
        # not to this module: a pool in a breeze loses fifty times what a renovated
        # house does per square metre, and one band cannot hold both. The defaults are
        # the ones every store had before the band became a parameter.
        self.loss_min = float(loss_coefficient_min)
        self.loss_max = max(self.loss_min, float(loss_coefficient_max))
        # Whether the room-temperature fit may move the COP. A store that heats while
        # the sun shines - a house planned around PV - cannot separate the two from its
        # temperature alone, and must hold the COP rather than let it absorb the sun.
        # A heat meter, where there is one, measures it regardless of this flag.
        self.learn_cop = bool(learn_cop)
        # Whether the fit may credit the sun. No sunshine reaches a store indoors, so
        # a gain fitted to the PV forecast there is heat from somewhere else - and
        # spending it as free heat cancelled the demand of a hot water tank.
        self.learn_solar = bool(learn_solar)
        # Whether the loss leaves its configured value only once enough windows explain
        # it. For a store whose starting value was worked out from what its owner knows
        # and whose windows are mostly noise, a house. A pool's is a guess the first
        # windows improve on.
        self.prove_loss = bool(prove_loss)
        # Whether a fast fall is hot water being drawn - see `draw_habit`. Only a hot
        # water tank has a tap; on a pool the same fall is a cold night with the cover
        # off, and belongs in the losses.
        self.learn_draws = bool(learn_draws)
        self.draws = DrawHabit()
        # The smallest temperature change a window must span, on top of the sensor's
        # resolution. A pool's noise is its thermometer's rounding, so three ticks is
        # enough. A house's noise is the house: a floor still giving off the heat of the
        # last run, a door left open, a room the sun just reached. Closing windows on
        # three hundredths of a kelvin fitted those instead of the losses - a day ahead
        # the prediction was 0.37 K out on a real house, against 0.18 K with windows
        # that had to span 0.2 K.
        self.min_window_change_k = max(0.0, float(min_window_change_k or 0.0))
        # Whether this store learns its capacity, loss and free heat from its own
        # forecasts (loads.models.house_fit) - a house, whose windows cannot. The set in
        # use, the last attempt with its scores, and when it was made.
        self.learn_capacity = bool(learn_capacity)
        self._house_samples = deque(maxlen=HOUSE_SAMPLE_LIMIT)
        self.house = None
        self.house_fit = None
        self._house_fitted_at = None
        # Who this is, for the log line a learned set earns.
        self.label = "store"
        # Where the current COP came from: "configured", "fit" or "heat_meter".
        self.cop_source = "configured"
        # For a modulating heat pump: the COP factor at a given electrical power (see
        # loads.modulation), or None. The planner multiplies the COP by it per slot, so
        # a heat-meter reading taken at part load is divided by it first - otherwise a
        # cold week of full-power runs would lower the level and the factor again.
        self.cop_factor = None

        # Below this the appliance is standing by, not running. The module default is the
        # coarse 50 W guess every install made do with; a load whose metered circuit never
        # drops to zero - a heat pump's circulation pumps and controls - says otherwise,
        # and its configured threshold replaces the guess. Zero means "not configured",
        # which is the old behaviour, not "nothing runs".
        self.idle_power_w = (
            float(idle_power_w) if idle_power_w and float(idle_power_w) > 0
            else IDLE_POWER_W
        )

        self.configured_loss_coefficient = _clamp(
            float(loss_coefficient or 25.0), self.loss_min, self.loss_max
        )
        self.configured_cop_nominal = _clamp(float(cop_nominal or 4.0), COP_MIN, COP_MAX)
        configured_air = float(air_coefficient or 0.0)
        if configured_air < AIR_COEFFICIENT_MIN:
            _warn_falling_air_coefficient(configured_air)
        self.configured_air_coefficient = _clamp(
            configured_air, AIR_COEFFICIENT_MIN, AIR_COEFFICIENT_LIMIT
        )
        self.configured_cover_loss_factor = _clamp(
            float(cover_loss_factor or 1.0), COVER_FACTOR_MIN, 1.0
        )

        self.loss_coefficient = self.configured_loss_coefficient
        self.cop_nominal = self.configured_cop_nominal
        self.air_coefficient = self.configured_air_coefficient
        self.cover_loss_factor = self.configured_cover_loss_factor
        # Thermal watts gained per watt of the irradiance proxy. Zero until the data
        # says otherwise, which is what keeps this change inert on a site that cannot
        # identify it.
        self.solar_gain = 0.0

        # Counts of what is *in the fit*, exposed as properties below. They used to be
        # independent counters, which drifted: ``restore`` seeded them from the previous
        # run and the replayed history then added to them, so a card reporting 260
        # periods was describing a fit built from 16.
        self._restored_loss_samples = 0
        self._restored_cop_samples = 0
        self.slope_identified = False
        self.cover_identified = False
        self.solar_identified = False
        # Whether the last fit moved the loss off the configured value - see refit.
        self.loss_identified = False
        self._thin_state = None
        self.residual_w = None
        self.signal_w = None

        # Whether a heat meter's line is held to the meter's own total over the last
        # days (see BALANCE_DAYS), the steady-running pairs that total is built from,
        # and what the last balance found.
        self.heat_balance = bool(heat_balance)
        self._balance_pairs = deque()
        self._balance_previous = None
        self._balance_run_since = None
        self.cop_balance = None

        self._rows = deque(maxlen=SAMPLE_LIMIT)
        self._latest_timestamp = None
        # Samples since the last closed window, and the finest step the medium sensor
        # has been seen to take. See RESOLUTION_MULTIPLE.
        self._window = []
        self._resolution_k = DEFAULT_RESOLUTION_K
        # What a previous run knew, until this one has rows of its own. Persisted state
        # restores the coefficients but not the history they came from - the samples are
        # replayed separately - and reporting no confidence in the meantime would
        # understate an estimate that is about to be rebuilt.
        self._restored_confidence = None

    # -- ingest -----------------------------------------------------------------------

    def observe(self, sample, refit=True):
        """
        Take one recorded sample. Returns True when it completed a window.

        Samples accumulate until the medium has moved far enough to be measured, the
        appliance switches on or off, or the backstop elapses - then the whole span
        becomes one equation. Pairing consecutive samples instead would divide a
        rounding step by five minutes and call the result a heat flow.

        A completed window re-solves immediately unless *refit* says otherwise, which
        only the bulk replay does. Leaving that out froze the estimate between restarts:
        windows kept accumulating and nothing ever looked at them again, so an install
        running for a week reported the fit it had made in its first minute.
        """
        if not self._usable(sample):
            return False
        if self.learn_draws:
            self.draws.observe(sample["timestamp"])
        if self.learn_capacity:
            self._house_samples.append(sample)
        if sample.get("power_w", 0.0) is None:
            # Nobody knows whether the appliance ran: neither state, so neither a window
            # nor a pair of the heat balance. The window goes on with the next reading.
            return False
        if self.heat_balance:
            self._observe_balance(sample)

        closed = False
        if self._window and self._window_state_changed(self._window[-1], sample):
            # The transition itself describes neither state, so close what came before
            # it and begin again from the new one.
            self._learn_resolution(self._window[-1], sample)
            closed = self._close_window()
            self._window = [sample]
        else:
            if self._window:
                self._learn_resolution(self._window[-1], sample)
            self._window.append(sample)
            if self._window_is_ready():
                closed = self._close_window(keep_last=True)

        if self.learn_draws and self._is_running_reading(sample.get("power_w", 0.0)):
            # After the windows are judged, so a run that starts with this sample is
            # not its own settling time.
            self.draws.note_running(sample["timestamp"])
        if closed and refit:
            self.refit()
        if refit and self._house_due(sample["timestamp"]):
            closed = self.refit_house(sample["timestamp"]) or closed
        return closed

    def _observe_balance(self, sample):
        """
        Add the pair this sample closes to the heat balance, when it belongs there:
        both readings running, BALANCE_SETTLE_MINUTES into the run, no long gap, and a
        counter that was not reset in between. A fall while running is a defrost and
        counts, negative.
        """
        previous = self._balance_previous
        self._balance_previous = sample
        if not self._is_running_reading(sample.get("power_w", 0.0)):
            self._balance_run_since = None
            return
        if previous is None or not self._is_running_reading(previous.get("power_w", 0.0)):
            self._balance_run_since = sample["timestamp"]
            return
        gap_h = (sample["timestamp"] - previous["timestamp"]).total_seconds() / 3600.0
        if gap_h <= 0 or gap_h * 60.0 > BALANCE_MAX_GAP_MINUTES:
            # Nothing is known about the gap; the run counts as begun again.
            self._balance_run_since = sample["timestamp"]
            return
        if self._balance_run_since is None:
            self._balance_run_since = previous["timestamp"]
        settled = (previous["timestamp"] - self._balance_run_since).total_seconds()
        if settled < BALANCE_SETTLE_MINUTES * 60.0:
            return
        try:
            delta_kwh = (
                float(sample["heat_counter_kwh"]) - float(previous["heat_counter_kwh"])
            )
            power_w = 0.5 * (float(previous["power_w"]) + float(sample["power_w"]))
            air = previous.get("cop_air_c")
            air = float(previous["ambient_c"] if air is None else air)
        except (KeyError, TypeError, ValueError):
            return
        if not all(math.isfinite(v) for v in (delta_kwh, power_w, air)):
            return
        if delta_kwh < -HEAT_COUNTER_RESET_KWH:
            return
        self._balance_pairs.append(
            (sample["timestamp"], gap_h, delta_kwh, power_w * gap_h / 1000.0, air, power_w)
        )
        cutoff = sample["timestamp"] - timedelta(days=BALANCE_DAYS)
        while self._balance_pairs and self._balance_pairs[0][0] < cutoff:
            self._balance_pairs.popleft()

    def _balance_factor(self, intercept, slope):
        """
        The factor that makes the COP line ``intercept + slope * air`` (at modulation
        factor 1.0) reproduce the heat the meter counted over the balance pairs, and
        the record of it in ``cop_balance``. 1.0 while too little is known.
        """
        self.cop_balance = None
        if not self.heat_balance or not self._balance_pairs:
            return 1.0
        hours = heat = electricity = predicted = 0.0
        for _, gap_h, heat_kwh, el_kwh, air, power_w in self._balance_pairs:
            cop = max(0.5, intercept + slope * air) * self._factor_at(power_w)
            hours += gap_h
            heat += heat_kwh
            electricity += el_kwh
            predicted += el_kwh * cop
        measured = heat / predicted if predicted > 0 else None
        factor, reason = 1.0, None
        if hours < BALANCE_MIN_HOURS or heat < BALANCE_MIN_HEAT_KWH:
            reason = "too little steady running yet"
        elif measured is None or not math.isfinite(measured) or measured <= 0:
            reason = "no usable balance"
        else:
            factor = _clamp(measured, BALANCE_FACTOR_MIN, BALANCE_FACTOR_MAX)
            reason = "applied" if factor == measured else "applied, limited"
        self.cop_balance = {
            "factor": round(factor, 3),
            "measured_factor": round(measured, 3) if measured is not None else None,
            "reason": reason,
            "days": BALANCE_DAYS,
            "hours": round(hours, 1),
            "heat_kwh": round(heat, 1),
            "electricity_kwh": round(electricity, 2),
            "measured_cop": round(heat / electricity, 2) if electricity > 0 else None,
            "line_cop": round(predicted / electricity, 2) if electricity > 0 else None,
        }
        return factor

    def _window_state_changed(self, previous, current):
        """Whether the appliance switched on or off between two samples.

        Per-instance rather than static since the standby threshold arrived: the same
        two readings classify differently under different thresholds, and the module
        constant only describes an install without one.
        """
        was_on = self._is_running_reading(previous.get("power_w", 0.0))
        is_on = self._is_running_reading(current.get("power_w", 0.0))
        return was_on != is_on

    def observe_series(self, samples):
        """
        Feed a whole recorded history, oldest first. Returns the windows it produced.

        Fits once at the end rather than after every window: replaying a fortnight is a
        few thousand samples, and the answer only matters after the last one.
        """
        rows_before = len(self._rows)
        self._window = []
        for sample in samples:
            self.observe(sample, refit=False)
        # Whatever is left is still a usable span if it is long enough.
        self._close_window()

        produced = len(self._rows) - rows_before
        if produced:
            self.refit()
        if self.learn_capacity and self._house_samples:
            self.refit_house(self._house_samples[-1]["timestamp"])
        return produced

    # -- the house --------------------------------------------------------------------

    def _house_prior(self):
        """The configured house - the centre the fit is pulled towards."""
        return {
            "capacity_wh_per_k": WH_PER_M3_PER_K * self.volume_m3,
            "loss_w_per_k": self.configured_loss_coefficient * self.surface_m2,
            "solar_gain": self.solar_gain,
            "internal_gain_w": 0.0,
        }

    def _house_due(self, now):
        if not self.learn_capacity:
            return False
        if self._house_fitted_at is None:
            return True
        try:
            hours = (now - self._house_fitted_at).total_seconds() / 3600.0
        except (TypeError, AttributeError):
            return True
        return hours >= HOUSE_REFIT_INTERVAL_HOURS or hours < 0

    def _cop_now(self, air_c):
        """The COP at an air temperature, for slots the heat meter left unread."""
        return cop_at(float(air_c), self.cop_nominal, self.air_coefficient)

    def refit_house(self, now=None):
        """
        Try a new capacity, loss and free heat on the recorded samples.

        Adopted only when it forecast the held-back days better than the set in use
        (`house_fit.fit_house`); either way the attempt and its scores are kept for the
        API. Returns True when a new set was adopted.
        """
        if not self.learn_capacity or self.volume_m3 <= 0 or self.surface_m2 <= 0:
            return False
        if now is None and self._house_samples:
            now = self._house_samples[-1]["timestamp"]
        self._house_fitted_at = now
        prior = self._house_prior()
        try:
            result = house_fit.fit_house(
                list(self._house_samples), prior,
                current=self.house or prior, cop=self._cop_now,
            )
        except Exception:  # pylint: disable=broad-except
            logger.warning("[LOADS] '%s': house fit failed - keeping the values in use",
                           self.label, exc_info=True)
            return False
        if result is None:
            return False
        result["fitted_at"] = now.isoformat() if hasattr(now, "isoformat") else None
        self.house_fit = result
        if not result.get("accepted"):
            log = logger.info if "holdout_rms_k" in result else logger.debug
            log(
                "[LOADS] '%s': house values kept (%s) - 12 h forecast error %s K "
                "learned vs %s K in use",
                self.label, result.get("reason"), result.get("holdout_rms_k"),
                result.get("holdout_rms_in_use_k"),
            )
            return False
        self.house = {key: float(result[key]) for key in HOUSE_KEYS}
        logger.info(
            "[LOADS] '%s': house learned - capacity %.1f kWh/K, loss %.0f W/K, "
            "sun %.2f, own heat %.0f W; forecast error over the last two days "
            "%.3f K (was %.3f K)",
            self.label, self.house["capacity_wh_per_k"] / 1000.0,
            self.house["loss_w_per_k"], self.house["solar_gain"],
            self.house["internal_gain_w"], result.get("holdout_rms_k") or 0.0,
            result.get("holdout_rms_in_use_k") or 0.0,
        )
        return True

    def capacity_wh_per_k(self):
        """Heat stored per kelvin: learned for a house that has, else configured."""
        if self.house:
            return self.house["capacity_wh_per_k"]
        return WH_PER_M3_PER_K * self.volume_m3

    def effective_loss_coefficient(self):
        """The loss per square metre and kelvin the plan uses."""
        if self.house and self.surface_m2 > 0:
            return self.house["loss_w_per_k"] / self.surface_m2
        return self.loss_coefficient

    def effective_solar_gain(self):
        """Thermal watts per watt of the irradiance proxy the plan uses."""
        if self.house:
            return self.house["solar_gain"]
        return self.solar_gain

    def internal_gain_w(self):
        """Heat the store makes for itself, in watts. Only a learned house has any."""
        if self.house:
            return self.house["internal_gain_w"]
        return 0.0

    # -- windowing ----------------------------------------------------------------------

    @staticmethod
    def _usable(sample):
        """Whether a sample carries the fields a window needs."""
        if not isinstance(sample, dict):
            return False
        try:
            float(sample["medium_c"])
            float(sample["ambient_c"])
            return sample["timestamp"] is not None
        except (KeyError, TypeError, ValueError):
            return False

    @staticmethod
    def _state_changed(previous, current):
        """Whether the appliance switched on or off between two samples."""
        was_on = float(previous.get("power_w", 0.0) or 0.0) >= IDLE_POWER_W
        is_on = float(current.get("power_w", 0.0) or 0.0) >= IDLE_POWER_W
        return was_on != is_on

    def _is_running_reading(self, power_w):
        """Whether one power reading is the appliance running, above its standby."""
        return float(power_w or 0.0) >= self.idle_power_w

    def set_idle_threshold(self, idle_power_w):
        """
        Re-threshold the on/off classification without touching the fit.

        The only part of the calibrator a hot-reloadable setting reaches. Windows are
        classified when they are *closed*, so no stored row goes stale; until the next
        transition closes one, the previous classification simply keeps standing.
        """
        value = float(idle_power_w or 0)
        self.idle_power_w = value if value > 0 else IDLE_POWER_W

    def _learn_resolution(self, previous, current):
        """
        The finest non-zero step the medium sensor takes is its resolution.

        Measured rather than configured: a sensor reporting 29.0 and one reporting
        29.0134 need windows orders of magnitude apart, and only the data knows which
        this is.
        """
        try:
            step = abs(float(current["medium_c"]) - float(previous["medium_c"]))
        except (KeyError, TypeError, ValueError):
            return
        if 0.0 < step < self._resolution_k:
            self._resolution_k = step

    def _window_is_ready(self):
        """Whether the open window has something worth fitting."""
        if len(self._window) < 2:
            return False
        first, last = self._window[0], self._window[-1]
        span = (last["timestamp"] - first["timestamp"]).total_seconds() / 3600.0
        if span < MIN_SAMPLE_HOURS:
            return False
        if span >= MAX_WINDOW_HOURS:
            return True
        moved = abs(float(last["medium_c"]) - float(first["medium_c"]))
        return moved >= max(
            RESOLUTION_MULTIPLE * self._resolution_k, self.min_window_change_k
        )

    def _close_window(self, keep_last=False):
        """Turn the open window into a row. Returns True when one was produced."""
        if len(self._window) < 2:
            return False

        row = self._row_from(self._window[0], self._window[-1], self._window)
        self._window = [self._window[-1]] if keep_last else []
        if row is None:
            return False

        drawn = self._judge_draw(row)
        if drawn:
            # Not an equation of the losses: what made it fall is not in the model. Nor
            # were the windows before it that only now add up to a draw with it.
            for _ in range(min(drawn - 1, len(self._rows))):
                self._rows.pop()
            return False

        self._rows.append(row)
        if self._latest_timestamp is None or row["timestamp"] > self._latest_timestamp:
            self._latest_timestamp = row["timestamp"]
        return True

    def _judge_draw(self, row):
        """
        How many of the latest windows, this one last, the draw habit judged a draw.

        What this module contributes is what the window should have done at rest: the
        losses out, and the sun in where a store may learn it. The losses are those of
        the tank's own quiet hours once they are known. Until then they come from the
        current estimate; one still inflated by draws hides part of a draw rather than
        inventing one, so the estimate converges from the safe side.
        """
        if not self.learn_draws:
            return 0
        share = row["covered_share"]
        cover = (1.0 - share) + share * self.cover_loss_factor
        quiet = self._quiet_loss()
        loss = self.loss_coefficient if quiet is None else quiet
        loss_w = max(0.0, loss * self.surface_m2 * row["drive_k"] * cover)
        expected_w = self.solar_gain * row.get("solar_w", 0.0) - loss_w
        return self.draws.judge(
            row, self._is_running_reading(row["power_w"]), expected_w,
            capacity_wh_per_k=WH_PER_M3_PER_K * self.volume_m3,
            closing_k=max(
                RESOLUTION_MULTIPLE * self._resolution_k, self.min_window_change_k
            ),
            quiet_w=None if quiet is None else loss_w,
        )

    def _cooled_at_rest(self, row):
        """Whether a window shows nothing but the tank cooling, well above its room."""
        return (
            row["drive_k"] >= REST_MIN_DRIVE_K and row["stored_w"] <= 0
            and not self._is_running_reading(row["power_w"])
        )

    def _quiet_loss(self):
        """
        The loss coefficient of a tank's quiet hours, or None before a day at rest.

        The median over the time at rest. Nobody draws water half of the day, so the
        middle hour is one of insulation alone, whatever the draws did to the fit.
        """
        rates = sorted(
            (-row["stored_w"] / (row["drive_k"] * self.surface_m2), row["span_hours"])
            for row in self._rows if self._cooled_at_rest(row)
        )
        hours = sum(span for _, span in rates)
        if hours < REST_MIN_HOURS:
            return None
        half = hours / 2.0
        for rate, span in rates:
            half -= span
            if half <= 0:
                return rate if rate > 0 else None
        return None

    def _loss_at_rest(self, weights):
        """
        What a tank loses at rest, its draws left out: W/(m2 K), or None before the idle
        windows it cooled in add up to a day.

        All heat lost over all kelvin hours, from the idle windows alone. In the joint fit
        the heating windows had the larger say: a charge puts in kilowatts, its COP falls
        as the tank warms, and the one term that grows with the tank's temperature is the
        loss. A real 360 l tank came out at four times what it lost overnight.

        A rise at rest is left out: that was heat nobody metered, not a loss below zero.
        Draws too small to be told from cooling stay in, on the safe side.
        """
        hours = lost = kelvin_hours = 0.0
        for row, weight in zip(self._rows, weights):
            if not self._cooled_at_rest(row):
                continue
            hours += row["span_hours"]
            lost -= weight * row["stored_w"] * row["span_hours"]
            kelvin_hours += weight * row["drive_k"] * row["span_hours"]
        if hours < REST_MIN_HOURS or kelvin_hours <= 0:
            return None
        return lost / (kelvin_hours * self.surface_m2)

    def _row_from(self, first, last, window):
        """
        One equation, from the whole span rather than from two adjacent readings.

        Power is averaged across the window because that is what actually went in over
        it; the temperatures are the endpoints, because the accumulated heat is the
        difference between them and nothing in between matters.
        """
        try:
            span = (last["timestamp"] - first["timestamp"]).total_seconds() / 3600.0
        except (KeyError, TypeError, AttributeError):
            return None
        if not MIN_SAMPLE_HOURS <= span <= MAX_WINDOW_HOURS * 1.5:
            return None

        try:
            medium_last = float(last["medium_c"])
            medium_first = float(first["medium_c"])
        except (KeyError, TypeError, ValueError):
            return None

        ambients, powers, covers, solars, counters = [], [], [], [], []
        cop_airs = []
        heat_ends = (first.get("heat_counter_kwh"), last.get("heat_counter_kwh"))
        for sample in window:
            try:
                ambients.append(_observed_ambient(sample))
                cop_airs.append(_observed_cop_air(sample))
                powers.append(float(sample.get("power_w", 0.0) or 0.0))
                covers.append(1.0 if _was_covered(sample) else 0.0)
                solars.append(max(0.0, float(sample.get("solar_w", 0.0) or 0.0)))
                counters.append(sample.get("pv_counter_kwh"))
            except (KeyError, TypeError, ValueError):
                return None
        if not ambients:
            return None

        delta_k = medium_last - medium_first
        if not math.isfinite(delta_k) or abs(delta_k) > MAX_TEMPERATURE_STEP_K:
            return None
        if self.volume_m3 <= 0 or self.surface_m2 <= 0:
            return None

        running = all(self._is_running_reading(power) for power in powers)
        idle = all(not self._is_running_reading(power) for power in powers)
        if not running and not idle:
            # A window that spans a switch describes neither state.
            return None

        ambient = sum(ambients) / len(ambients)
        heat_w = None
        if running and None not in heat_ends:
            try:
                delta_kwh = float(heat_ends[1]) - float(heat_ends[0])
            except (TypeError, ValueError):
                delta_kwh = None
            # A counter that fell by more than a defrost can take was reset; one that
            # did not move while the compressor ran updates too coarsely for this
            # window. Neither is a COP of zero. A smaller fall is a defrost taking heat
            # back, and is kept: dropping it left exactly the defrosts out of the COP.
            # Only where the heat balance is on (a house, whose windows run for hours):
            # the line is weighted by power, not duration, and a short negative window
            # on a tank would count as much as an hour's charge.
            floor = -HEAT_COUNTER_RESET_KWH if self.heat_balance else 0.0
            if (delta_kwh is not None and math.isfinite(delta_kwh) and delta_kwh != 0
                    and delta_kwh > floor):
                heat_w = delta_kwh * 1000.0 / span
        return {
            "timestamp": last["timestamp"],
            # Left-hand side: the rate heat actually accumulated in the store, in watts.
            "stored_w": delta_k / span * WH_PER_M3_PER_K * self.volume_m3,
            # Idle windows keep the zero: the standby draw is household load, not heat
            # into the store, and letting it into the power column would fit it to the
            # COP term. The threshold classification is what keeps a pump that idles
            # above the old 50 W guess from reading as permanently running.
            "power_w": sum(powers) / len(powers) if running else 0.0,
            "ambient_c": ambient,
            # Only where every sample had it: a window half on the tank's room and half
            # on the outdoor air describes neither.
            "cop_air_c": (
                sum(cop_airs) / len(cop_airs)
                if cop_airs and None not in cop_airs else None
            ),
            "drive_k": (medium_last + medium_first) / 2.0 - ambient,
            # The share of the window the store spent covered, which is what splits the
            # loss between the two coefficients. Not the multiplier: feeding back a
            # factor this estimator itself produced would close a loop around the fit.
            "covered_share": sum(covers) / len(covers),
            "solar_w": _window_solar_w(counters, solars, span),
            "span_hours": span,
            # Thermal output over the window, where a heat meter says so.
            "heat_w": heat_w,
        }

    # -- the fit ------------------------------------------------------------------------

    def _identifiability(self, rows):
        """
        Which unknowns this history can actually speak for, and the covered share.

        The COP slope only means anything if the history spans a range of air
        temperatures. Below that it must be *held* during the solve, not solved for
        and overwritten afterwards: with a constant ambient the power columns are
        collinear, so the fit splits the identifiable sum between the intercept and
        the slope, and discarding the slope afterwards throws that part away. It cost
        a recovered COP of 3.74 where the answer was 4.5.

        The two loss coefficients separate on the same principle. A store that was
        covered through every single window can say what a cover costs and nothing at
        all about going without one, so the coefficient it never observed keeps the
        configured guess rather than absorbing the other one's error.
        """
        on_rows = [row for row in rows if self._is_running_reading(row["power_w"])]
        span = 0.0
        if on_rows:
            temps = [_cop_temperature(row) for row in on_rows]
            span = max(temps) - min(temps)
        self.slope_identified = span >= COP_FIT_MIN_SPAN_K

        shares = [row["covered_share"] for row in rows]
        covered_share = sum(shares) / len(shares) if shares else 0.0
        covered_rows = sum(1 for share in shares if share > 0.5)
        open_rows = len(shares) - covered_rows
        self.cover_identified = (
            COVER_SPAN_MIN <= covered_share <= 1.0 - COVER_SPAN_MIN
            and covered_rows >= COVER_MIN_ROWS
            and open_rows >= COVER_MIN_ROWS
        )
        # Which one the evidence is thin for decides which one is held. Holding the
        # wrong one would anchor what is known and free what is not.
        self._thin_state = None
        if not self.cover_identified:
            self._thin_state = "open" if open_rows < covered_rows else "covered"

        # The sun separates from everything else only if the history holds both bright
        # and dark windows. A run of overcast days says nothing about what full sun
        # does, and fitting a gain from it would be reading noise.
        solars = [row.get("solar_w", 0.0) for row in rows]
        brightest = max(solars) if solars else 0.0
        threshold = brightest * SOLAR_BRIGHT_SHARE
        bright = sum(1 for value in solars if brightest > 0 and value >= threshold)
        dark = len(solars) - bright
        self.solar_identified = (
            self.learn_solar
            and brightest > 0 and bright >= SOLAR_MIN_ROWS and dark >= SOLAR_MIN_ROWS
        )
        return covered_share

    def _design(self, rows):
        """
        The regressors, one row per window.

        x1 = P_el, x2 = T_air·P_el,
        x3 = -A·(1-covered)·dT  (k while open), x4 = -A·covered·dT  (k while covered),
        x5 = the irradiance proxy      (thermal watts gained per watt of it)
        """
        design = []
        for row in rows:
            drive = self.surface_m2 * row["drive_k"]
            share = row["covered_share"]
            design.append((
                row["power_w"],
                _cop_temperature(row) * row["power_w"],
                -drive * (1.0 - share),
                -drive * share,
                row.get("solar_w", 0.0),
            ))
        return design

    def refit(self):
        """
        Re-solve for (a, b, k_open, k_covered) over the retained rows.

        Columns are scaled to comparable magnitudes before solving - power is in
        thousands of watts and the loss term in hundreds, and an unscaled normal-equation
        solve of those is numerically poor.
        """
        rows = list(self._rows)
        if not rows:
            return False

        prior = self._prior()
        weights = self._weights(rows)
        covered_share = self._identifiability(rows)
        metered = self._cop_from_heat_meter(rows, weights, prior)
        design = self._design(rows)
        targets = [row["stored_w"] for row in rows]

        total_weight = sum(weights)
        if total_weight <= 0:
            return False

        # Column scales: root-mean-square, so every column enters the solve at O(1).
        scales = []
        for col in range(UNKNOWNS):
            mean_square = sum(
                w * design[i][col] ** 2 for i, w in enumerate(weights)
            ) / total_weight
            scales.append(math.sqrt(mean_square) if mean_square > 0 else 0.0)

        # A column that is identically zero carries no information about its parameter -
        # no heating at all, or no surface. Hold it at the prior rather than solving for
        # a number the data cannot support. The slope is held on the same footing when
        # the ambient temperature never varied.
        held = [scale <= 0 for scale in scales]
        held[1] = held[1] or not self.slope_identified
        if metered is not None:
            # Measured, so the temperature fit takes it as given.
            prior[0], prior[1] = metered
            held[0] = held[1] = True
        elif not self.learn_cop:
            held[0] = held[1] = True
        at_rest = self._loss_at_rest(weights) if self.learn_draws else None
        if at_rest is not None:
            # Measured where nothing else happened, so the fit takes it as given too.
            prior[2], prior[3] = at_rest, at_rest * self.configured_cover_loss_factor
            held[2] = held[3] = True
        for col in range(UNKNOWNS):
            if scales[col] <= 0:
                scales[col] = 1.0

        ridge = RIDGE_SAMPLES * (total_weight / len(rows))

        normal = [[0.0] * UNKNOWNS for _ in range(UNKNOWNS)]
        rhs = [0.0] * UNKNOWNS
        for i, weight in enumerate(weights):
            scaled = [design[i][col] / scales[col] for col in range(UNKNOWNS)]
            for r in range(UNKNOWNS):
                for c in range(UNKNOWNS):
                    normal[r][c] += weight * scaled[r] * scaled[c]
                rhs[r] += weight * scaled[r] * targets[i]

        # Ridge towards the configured values, in the scaled space. An unidentified
        # coefficient is pinned to its prior the same way the COP slope is.
        prior_scaled = [prior[col] * scales[col] for col in range(UNKNOWNS)]
        pinned = list(held)
        if not self.cover_identified:
            pinned[2 if self._thin_state == "open" else 3] = True
        if not self.solar_identified:
            pinned[4] = True

        def solve(pins):
            system = [list(row) for row in normal]
            right = list(rhs)
            for col in range(UNKNOWNS):
                strength = ridge * 1e9 if pins[col] else ridge
                system[col][col] += strength
                right[col] += strength * prior_scaled[col]
            found = _solve(system, right)
            return None if found is None else [
                found[col] / scales[col] for col in range(UNKNOWNS)
            ]

        estimate, self.loss_identified = _settled_estimate(
            solve, pinned, prior_scaled, (weights, design, targets), self.prove_loss
        )
        self.loss_identified = self.loss_identified or at_rest is not None
        if estimate is None:
            logger.debug("[LOADS] calibration fit is singular - keeping the last estimate")
            return False
        self._apply(estimate, rows, weights, design, targets)
        if metered is not None:
            self.cop_source = "heat_meter"
        else:
            self.cop_source = "fit" if self.learn_cop else "configured"
        return True

    def _cop_from_heat_meter(self, rows, weights, prior):
        """
        The COP curve straight from a heat meter, as (intercept, slope), or None.

        Heat out over electricity in, per running window, regressed on the air
        temperature. The level is a direct measurement and needs no prior; the slope is
        held at the configured one outright until the history spans a range of air
        temperatures - the same rule the main fit applies - and pulled towards it after
        that by a weight that falls as the spread grows (`COP_SLOPE_PRIOR_WINDOWS`).
        Fitted around the mean temperature of the windows, so the two do not trade off
        against each other. On a real house the
        level settled within two days (4.1 at 7 C against 4.0 after a fortnight) while
        the slope needed the first cold spell.
        """
        pairs = [
            (_cop_temperature(row),
             row["heat_w"] / row["power_w"] / self._factor_at(row["power_w"]),
             row["power_w"] * weight)
            for row, weight in zip(rows, weights)
            if row.get("heat_w") and row["power_w"] >= IDLE_POWER_W
        ]
        if len(pairs) < HEAT_METER_MIN_ROWS:
            return None
        # Weighted by electrical energy, so a long steady run outweighs a short start.
        total = sum(weight for _, _, weight in pairs)
        if total <= 0:
            return None
        mean_t = sum(t * weight for t, _, weight in pairs) / total
        mean_cop = sum(cop * weight for _, cop, weight in pairs) / total
        temps = [t for t, _, _ in pairs]

        slope = prior[1]
        if max(temps) - min(temps) >= COP_FIT_MIN_SPAN_K:
            s_tt = sum(weight * (t - mean_t) ** 2 for t, _, weight in pairs)
            s_tc = sum(weight * (t - mean_t) * (cop - mean_cop) for t, cop, weight in pairs)
            # The prior as COP_SLOPE_PRIOR_WINDOWS average windows spread evenly over
            # the reference range (variance span^2 / 12), so its say shrinks as the
            # history's own spread grows rather than only as the windows pile up.
            ridge = (
                COP_SLOPE_PRIOR_WINDOWS
                * (total / len(pairs))
                * COP_SLOPE_REFERENCE_SPAN_K ** 2 / 12.0
            )
            slope = (s_tc + ridge * prior[1]) / (s_tt + ridge) if s_tt > 0 else prior[1]
        # Never falling (AIR_COEFFICIENT_MIN). Floored here, before the line is anchored,
        # so it still passes through the windows' mean: the measured level stays where
        # the meter put it and only the extrapolation goes flat.
        slope = max(0.0, slope)
        intercept = mean_cop - slope * mean_t
        # Held to the meter's own total over the last days, defrosts and all.
        factor = self._balance_factor(intercept, slope)
        return intercept * factor, slope * factor

    def _factor_at(self, power_w):
        """The modulation factor at *power_w*, 1.0 without a curve or on a bad value."""
        if self.cop_factor is None:
            return 1.0
        try:
            factor = float(self.cop_factor(power_w))
        except (TypeError, ValueError, ZeroDivisionError):
            return 1.0
        return factor if math.isfinite(factor) and factor > 0 else 1.0

    def _prior(self):
        """The configured values, as (a, b, k_open, k_covered)."""
        nominal = self.configured_cop_nominal
        slope = nominal * self.configured_air_coefficient
        open_loss = self.configured_loss_coefficient
        return [nominal - slope * COP_REFERENCE_AMBIENT_C, slope,
                open_loss, open_loss * self.configured_cover_loss_factor, 0.0]

    def _weights(self, rows):
        """Exponential decay by age, so recent behaviour counts for more."""
        if self._latest_timestamp is None:
            return [1.0] * len(rows)
        weights = []
        for row in rows:
            age_hours = (
                self._latest_timestamp - row["timestamp"]
            ).total_seconds() / 3600.0
            weights.append(0.5 ** (max(0.0, age_hours) / WEIGHT_HALF_LIFE_HOURS))
        return weights

    def _apply(self, estimate, rows, weights, design, targets):
        """Bound the solution, convert it to the reported form, and score the fit."""
        intercept, slope, loss, covered_loss, solar = estimate

        loss = _clamp(loss, self.loss_min, self.loss_max)
        # A cover that made a pool lose heat faster would be a fitting artefact, so the
        # covered coefficient is bounded by the open one rather than trusted past it.
        covered_loss = _clamp(covered_loss, self.loss_min, loss)

        nominal = _clamp(
            intercept + slope * COP_REFERENCE_AMBIENT_C, COP_MIN, COP_MAX
        )
        air_coefficient = _clamp(
            slope / nominal if nominal > 0 else 0.0,
            AIR_COEFFICIENT_MIN, AIR_COEFFICIENT_LIMIT,
        )

        self.loss_coefficient = loss
        self.cover_loss_factor = _clamp(covered_loss / loss, COVER_FACTOR_MIN, 1.0)
        # Never negative: sunshine does not cool a pool, and a negative fit here would
        # be the regression absorbing something else entirely.
        self.solar_gain = _clamp(solar, 0.0, SOLAR_GAIN_MAX)
        self.cop_nominal = nominal
        self.air_coefficient = air_coefficient
        self.residual_w = self._residual(rows, weights, design, targets)
        self.signal_w = self._signal(weights, targets)

    def _residual(self, rows, weights, design, targets):
        """
        Weighted RMS of what the fitted model fails to explain, in watts.

        Every column, not the first three. This summed `range(3)` from back when the
        fit had three unknowns, and was left behind when the loss split into covered
        and open: the covered term is most of the loss on a covered store, so scoring
        the fit without it charged the model for work it had actually done. On a live
        pool that pinned the reported confidence near 0.4 whatever the data did, which
        read as a calibration that had stopped learning.
        """
        error = _rms_error(self._theta(), weights, design, targets)
        return None if error is None else round(error, 1)

    @staticmethod
    def _signal(weights, targets):
        """Weighted RMS of what the model is trying to explain, in watts."""
        signal = _rms(weights, targets)
        return None if signal is None else round(signal, 1)

    def _theta(self):
        """The current estimate as (a, b, k_open, k_covered)."""
        slope = self.cop_nominal * self.air_coefficient
        return [self.cop_nominal - slope * COP_REFERENCE_AMBIENT_C, slope,
                self.loss_coefficient,
                self.loss_coefficient * self.cover_loss_factor,
                self.solar_gain]

    # -- what the fit is built from -----------------------------------------------------

    @property
    def loss_samples(self):
        """Windows in the current fit during which the appliance was idle."""
        if not self._rows:
            return self._restored_loss_samples
        return sum(1 for row in self._rows if not self._is_running_reading(row["power_w"]))

    @property
    def cop_samples(self):
        """Windows in the current fit during which it was running."""
        if not self._rows:
            return self._restored_cop_samples
        return sum(1 for row in self._rows if self._is_running_reading(row["power_w"]))

    # -- estimates --------------------------------------------------------------------

    def cop_at_reference(self):
        """The fitted nominal COP, at the datasheet reference ambient."""
        return self.cop_nominal

    def confidence(self):
        """
        How much the fit should be trusted, 0 to 1.

        Three things have to be earned:

        - enough rows;
        - enough *variety* among them, because an estimator that has only watched the
          appliance run is solving for the losses and the efficiency from the same
          observations and cannot separate them;
        - and a fit that actually explains the data.

        The third was missing, and it mattered. One installation reported full
        confidence while the residual stood at twelve times the signal it was supposed
        to describe - the number said "trust this" at exactly the moment it should have
        said the opposite.
        """
        rows = len(self._rows)
        if not rows:
            return self._restored_confidence or 0.0
        coverage = min(1.0, rows / CONFIDENCE_TARGET_SAMPLES)
        variety = 1.0 if (self.loss_samples and self.cop_samples) else 0.5
        return round(coverage * variety * self.fit_quality(), 3)

    def fit_quality(self):
        """
        How much of the signal the fit explains, 0 to 1.

        One minus the residual over the signal, floored at zero: a residual as large as
        what it is explaining means the estimate carries no information, however many
        rows produced it.
        """
        if self.residual_w is None or not self.signal_w:
            return 1.0
        return round(max(0.0, 1.0 - self.residual_w / self.signal_w), 3)

    def state(self):
        """Serializable estimator state - persisted, and shown on the API."""
        return {
            "loss_coefficient": round(self.loss_coefficient, 3),
            "cover_loss_factor": round(self.cover_loss_factor, 3),
            "solar_gain": round(self.solar_gain, 4),
            "cop_nominal": round(self.cop_nominal, 3),
            "air_coefficient": round(self.air_coefficient, 5),
            "loss_samples": self.loss_samples,
            "cop_samples": self.cop_samples,
            "confidence": self.confidence(),
            "slope_identified": self.slope_identified,
            "cover_identified": self.cover_identified,
            "solar_identified": self.solar_identified,
            "loss_identified": self.loss_identified,
            # Whether this store may learn the sun at all, so the overlay can say
            # nothing about it for one that never will, rather than "not yet".
            "learn_solar": self.learn_solar,
            # When hot water is drawn, for a store with a tap; None for one without.
            "draws": self.draws.state() if self.learn_draws else None,
            "residual_w": self.residual_w,
            "signal_w": self.signal_w,
            "fit_quality": self.fit_quality(),
            "cop_source": self.cop_source,
            **({"cop_balance": self.cop_balance} if self.heat_balance else {}),
            **(self._house_state() if self.learn_capacity else {}),
        }

    def _house_state(self):
        """What the house fit adds: the values in use, where they came from, the try."""
        return {
            "capacity_wh_per_k": round(self.capacity_wh_per_k(), 1),
            "capacity_source": "house_fit" if self.house else "configured",
            "effective_loss_coefficient": round(self.effective_loss_coefficient(), 4),
            "effective_solar_gain": round(self.effective_solar_gain(), 4),
            "internal_gain_w": round(self.internal_gain_w(), 1),
            "house": dict(self.house) if self.house else None,
            "house_fit": dict(self.house_fit) if self.house_fit else None,
        }

    def restore(self, state):
        """Reload a persisted estimate, ignoring anything implausible."""
        if not isinstance(state, dict):
            return
        loss = state.get("loss_coefficient")
        if isinstance(loss, (int, float)) and self.loss_min <= loss <= self.loss_max:
            self.loss_coefficient = float(loss)
        # A COP this store is not allowed to learn is not restored either - unless a
        # heat meter measured it. Otherwise a value fitted before the rule existed
        # would outlive the rule.
        cop_restorable = self.learn_cop or state.get("cop_source") == "heat_meter"
        cop = state.get("cop_nominal")
        if cop_restorable and isinstance(cop, (int, float)) and COP_MIN <= cop <= COP_MAX:
            self.cop_nominal = float(cop)
        cover = state.get("cover_loss_factor")
        if isinstance(cover, (int, float)) and COVER_FACTOR_MIN <= cover <= 1.0:
            self.cover_loss_factor = float(cover)
        solar = state.get("solar_gain")
        if (self.learn_solar and isinstance(solar, (int, float))
                and 0.0 <= solar <= SOLAR_GAIN_MAX):
            self.solar_gain = float(solar)
        air = state.get("air_coefficient")
        if cop_restorable and isinstance(air, (int, float)):
            # A falling slope persisted by an older build is floored on the way in; the
            # history replayed straight after restore refits it properly.
            self.air_coefficient = _clamp(
                float(air), AIR_COEFFICIENT_MIN, AIR_COEFFICIENT_LIMIT
            )
        self._restored_loss_samples = max(0, int(state.get("loss_samples", 0) or 0))
        self._restored_cop_samples = max(0, int(state.get("cop_samples", 0) or 0))
        self.slope_identified = bool(state.get("slope_identified", False))
        # A state saved before the flag existed held a fitted loss whenever it held a
        # loss other than the configured one.
        self.loss_identified = bool(state.get(
            "loss_identified",
            not math.isclose(self.loss_coefficient, self.configured_loss_coefficient),
        ))
        restored = state.get("confidence")
        if isinstance(restored, (int, float)):
            self._restored_confidence = _clamp(float(restored), 0.0, 1.0)
        house = state.get("house")
        if (self.learn_capacity and isinstance(house, dict)
                and self.volume_m3 > 0 and self.surface_m2 > 0
                and house_fit.plausible(house, self._house_prior())):
            self.house = {key: float(house.get(key, 0.0) or 0.0) for key in HOUSE_KEYS}
        last = state.get("house_fit")
        if self.learn_capacity and isinstance(last, dict):
            self.house_fit = dict(last)
