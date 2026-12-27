"""
Bundled MILP optimizer engine — adapted from evcc-io/optimizer.

Original source: https://github.com/evcc-io/optimizer
License: MIT License
Copyright (c) 2025 andig

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

---
Modifications made for EOS_connect integration (adapted from main branch, ~2025-06):
- Removed Flask/flask-restx/pydantic dependencies; OptimizerSettings is now a plain dataclass
- Added 'maximize_self_consumption' charging strategy
- Added 'emergency_reserve' discharging strategy (end-of-horizon SOC floor)
- Added 'emergency_reserve' fields (s_reserve) to BatteryConfig and corresponding
  penalty variable/constraint in the MILP model
- Added gapRel to OptimizerSettings and the CBC invocation (1% optimality gap; the
  terminal battery and store terms are measured from their start values so the gap
  is not inflated by a constant)
- Solver resolution probes CBC candidates with a real execve() and prefers the
  first that runs (system PATH, then pulp's bundled binary), because pulp's
  bundled x86_64 CBC is glibc-linked and cannot exec on Alpine/musl
- Per-slot tight Big-M bounds in energy-balance and battery constraints replace the
  upstream global M=1e6, tightening the LP relaxation and reducing B&B tree size
- or 0.0 guard on pulp.value() calls in solve() to handle None results
- get_clean_objective_value() measures the battery term from bat.s_initial
  rather than s[0]; upstream's s[0] is the SOC *after* the first slot has
  charged or discharged, so the first slot fell out of the reported delta
- An infeasible answer is checked with a second run without CBC's preprocessing
- Module is invoked in-process; no HTTP server needed
- Added ManagedLoadConfig and the variables, constraints and objective term that let
  the solver *place* a contingent load (pool heat pump, sauna, hot-water tank) rather
  than being handed it as fixed demand, so the battery and the load are decided together
"""

import logging
import shutil
import subprocess
import time
from dataclasses import dataclass, field, replace
from tempfile import TemporaryDirectory
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pulp

from . import plan_stability
from .checked_cbc import CheckedCbc

# eos_connect.py attaches its handlers to the "__main__" logger, not to root, so
# a logging.getLogger(__name__) here propagates to a handler-less root and the
# solver diagnostics are silently discarded.
logger = logging.getLogger("__main__")

# Seconds allowed for a CBC candidate to answer `cbc -quit`.
CBC_PROBE_TIMEOUT_S = 15.0

# Cached probe result: the CBC path to use, or None until probed. The probe
# forks a subprocess and solves run on a timer, so it must happen only once.
_resolved_cbc: Optional[str] = None


class CbcSolverUnavailableError(RuntimeError):
    """No runnable CBC binary could be found for the built-in optimizer."""


def _cbc_runs(path: str) -> Optional[str]:
    """
    Return None if `path` can actually be executed, else a rejection reason.

    Executing the candidate is required, not optional: pulp's
    COIN_CMD.available() only does os.path.exists() + os.access(X_OK), so on
    Alpine/musl the glibc-linked CBC bundled in the pulp wheel passes that
    check and then fails at solve time with a bare
    "FileNotFoundError: .../solverdir/cbc/linux/i64/cbc" -- the file exists,
    but its ELF interpreter /lib64/ld-linux-x86-64.so.2 does not.
    """
    try:
        proc = subprocess.run(
            [path, "-quit"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=CBC_PROBE_TIMEOUT_S,
            check=False,
        )
    except FileNotFoundError:
        return (
            f"{path}: exists but cannot be started - missing ELF interpreter "
            "(a glibc-linked binary on a musl system, e.g. Alpine Linux / "
            "Home Assistant OS add-on)"
        )
    except OSError as exc:
        return f"{path}: could not be started ({exc})"
    except subprocess.TimeoutExpired:
        return f"{path}: no response within {CBC_PROBE_TIMEOUT_S:.0f}s"
    if proc.returncode < 0:
        return (
            f"{path}: killed by signal {-proc.returncode} "
            "(signal 4 = illegal instruction: the binary needs CPU features "
            "this machine does not provide, e.g. Proxmox kvm64/qemu64)"
        )
    if proc.returncode != 0:
        return f"{path}: exited with status {proc.returncode}"
    return None


def _bundled_cbc_path() -> Optional[str]:
    """Path of the CBC binary shipped inside the installed pulp wheel, if any."""
    cls = getattr(pulp, "PULP_CBC_CMD", None)  # removed in PuLP 4.0
    if cls is None:
        return None
    # Read the class attribute rather than instantiating, to avoid PuLP 3.x's
    # "PULP_CBC_CMD will be removed in PuLP 4.0" deprecation warning.
    return getattr(cls, "pulp_cbc_path", None)


def probe_cbc_solver() -> str:
    """
    Determine once which CBC binary to use, logging the decision and any
    rejections, and return its path.

    Preference order:
      1. a system `cbc` on PATH  -- lets an image ship a working build
      2. the CBC bundled with pulp -- the historical default; fine on glibc

    Both candidates must survive a real execve() probe, so a broken system
    `cbc` no longer shadows a working bundled binary.
    """
    global _resolved_cbc  # pylint: disable=global-statement
    if _resolved_cbc is not None:
        return _resolved_cbc

    rejections = []
    candidates = (
        ("system", shutil.which("cbc")),
        ("bundled", _bundled_cbc_path()),
    )
    for label, path in candidates:
        if not path:
            logger.debug("[OPT-LocalEVopt] No %s CBC binary found", label)
            continue
        reason = _cbc_runs(path)
        if reason is None:
            logger.info("[OPT-LocalEVopt] Using %s CBC solver: %s", label, path)
            _resolved_cbc = path
            return path
        rejections.append(f"{label} CBC -> {reason}")
        logger.warning("[OPT-LocalEVopt] Rejected %s CBC -- %s", label, reason)

    raise CbcSolverUnavailableError(
        "No runnable CBC solver found for the built-in optimizer (local_evopt).\n"
        + ("\n".join(f"  - {r}" for r in rejections) or "  - no CBC binary found at all")
        + "\nOn Home Assistant OS x86_64 add-ons the CBC binary bundled with pulp "
        "is glibc-linked and cannot run on Alpine/musl; update to an add-on "
        "version that ships a static CBC solver, or switch the optimization "
        "backend away from the built-in optimizer in Settings."
    )


def _resolve_cbc_solver(
    msg: int = 0,
    num_threads: Optional[int] = None,
    time_limit: Optional[float] = None,
    gapRel: Optional[float] = None,
) -> pulp.LpSolver:
    """
    Return a configured PuLP CBC solver bound to a verified-runnable binary.

    CheckedCbc is used for both candidates: a COIN_CMD, PULP_CBC_CMD's own base class
    with an identical solve path, it accepts an explicit path, and it survives
    PuLP 4.0 dropping PULP_CBC_CMD.
    """
    return CheckedCbc(
        path=probe_cbc_solver(),
        msg=msg,
        threads=num_threads,
        timeLimit=time_limit,
        gapRel=gapRel,
    )


@dataclass
class OptimizerSettings:
    """Solver settings (replaces pydantic-based settings from upstream)."""
    num_threads: Optional[int] = None
    time_limit: Optional[float] = None
    # 1% optimality gap for the main solve - relative to the whole objective, which
    # is why the terminal battery and store terms are measured from their start
    # values (a constant there is pure slack).
    gapRel: Optional[float] = 0.01


@dataclass
class OptimizationStrategy:
    """Optimization strategy settings for charging and discharging behavior."""
    charging_strategy: str = "none"
    discharging_strategy: str = "none"


@dataclass
class GridConfig:
    """Grid connection configuration including import/export limits and pricing."""
    p_max_imp: Optional[float] = None
    p_max_exp: Optional[float] = None
    prc_p_exc_imp: Optional[float] = None
    # Power in W the batteries can draw from the grid - the inverter's grid charge
    # rate (EOS_connect extension). None = only the battery limits apply.
    p_max_grid_charge: Optional[float] = None


@dataclass
class BatteryConfig:
    """Battery configuration including capacity, power limits, and optimization constraints."""
    s_min: float = 0.0
    s_max: float = 0.0
    s_initial: float = 0.0
    c_min: float = 0.0
    c_max: float = 0.0
    d_max: float = 0.0
    p_a: float = 0.0
    charge_from_grid: bool = False
    discharge_to_grid: bool = False
    s_capacity: Optional[float] = None
    p_demand: Optional[List[float]] = None
    s_goal: Optional[List[float]] = None
    c_priority: int = 0
    # Emergency reserve: minimum end-of-horizon SOC in Wh (EOS_connect extension)
    s_reserve: float = 0.0
    # Charge power limit per slot in W (EOS_connect extension). Carries the charging
    # curve into the plan; None = c_max in every slot. Values above c_max are clipped.
    c_max_series: Optional[List[float]] = None

    def __post_init__(self):
        if self.s_capacity is None:
            self.s_capacity = self.s_max

    def c_max_at(self, t: int) -> float:
        """Charge power limit in W for slot t: the per-slot value if one is set."""
        if self.c_max_series is not None and t < len(self.c_max_series):
            return min(self.c_max, max(0.0, self.c_max_series[t]))
        return self.c_max


@dataclass
class ThermalStoreConfig:
    """
    A managed load planned by the temperature of what it heats (EOS_connect extension).

    The ordinary managed load asks for an amount of energy. A heated store does not
    really want an amount: it wants to stay inside a temperature band, and how much
    energy that takes depends on when it is delivered - heat put in early leaks out
    for longer, heat put in on a warm afternoon costs less electricity, and heat put
    in while the sun shines may be what the band can hold rather than what it needs.
    So instead of a demand the solver is given the store itself, with a temperature
    per slot that evolves the way the battery's state of charge does::

        C * (T[t] - T[t-1]) = COP[t] * E[t] + gain[t] - H[t] * dt * (T[t-1] - T_air[t])

    linear in T and E. The lower bound is comfort, the upper bound is how much may be
    stored, both soft so a cold start or a sunny afternoon cannot make the model
    infeasible. Pre-heating on cheap power, shifting into warm hours and storing PV
    then fall out of the optimization instead of being rules.

    Every per-slot list is in solver slot space and as long as the horizon.

    Attributes:
        capacity_wh_per_k: Heat stored per kelvin.
        loss_w_per_k: Per slot, heat lost per kelvin of difference to the air.
        ambient_c: Per slot, the air temperature the store loses heat to.
        cop: Per slot, heat delivered per Wh drawn.
        gain_wh: Per slot, heat gained without the appliance - the sun.
        t_initial: The store's temperature now.
        t_min: Comfort floor. Falling below it costs `penalty_eur_per_k_h` per kelvin
            and hour.
        t_max: Storage ceiling, penalised the same way above it.
        t_target: Where the store should be left at the end of the horizon. Heat up to
            here is worth `terminal_eur_per_k` per kelvin; heat beyond it is worth
            nothing, because it would only leak away while waiting for a horizon that
            has not been planned yet. Without that cap every plan ended by filling the
            store to its ceiling in its last hours. None is ``t_min``.
        terminal_eur_per_k: What a kelvin left in the store at the end of the horizon is
            worth. None works it out from the cheapest positive import price ahead
            (what the battery's default terminal value uses too, see
            ``Optimizer._terminal_price_eur_per_wh``) and the mean COP.
        penalty_eur_per_k_h: None works it out from the dearest price, high enough
            that the band is near-hard.
    """

    capacity_wh_per_k: float = 0.0
    loss_w_per_k: Optional[List[float]] = None
    ambient_c: Optional[List[float]] = None
    cop: Optional[List[float]] = None
    gain_wh: Optional[List[float]] = None
    t_initial: float = 0.0
    t_min: float = 0.0
    t_max: float = 0.0
    t_target: Optional[float] = None
    terminal_eur_per_k: Optional[float] = None
    penalty_eur_per_k_h: Optional[float] = None

    def at(self, series, t, default=0.0):
        """Slot *t* of a per-slot list, holding the last value past its end."""
        values = getattr(self, series) or []
        if not values:
            return default
        value = values[t] if t < len(values) else values[-1]
        return default if value is None else float(value)


@dataclass
class PowerCurveConfig:
    """
    What a load draws while running, from the temperature of what it heats
    (EOS_connect extension).

    A modulating heat pump's power is its controller's choice: the plan can switch it,
    not set it. Measured, the draw follows the air and the store - more power when it
    is cold outside, less when the house is already warm - and the load's model hands
    that over as a formula, so a plan that follows the store can work the power out
    from the temperature it plans rather than from a guess::

        P[t] = clamp(base_w[t] + store_w_per_k * (T_start[t] - ref_c), min_w, max_w)

    ``base_w`` already holds the air's share for each slot. ``T_start`` is the store's
    temperature at the start of the slot. ``cop_factor`` is the modulation curve -
    the COP at that power as a factor on the store's per-slot COP - tabulated as
    ``[(power_w, factor), ...]`` and interpolated linearly; empty is 1.0 throughout.
    Lists are in solver slot space. See Optimizer._refine_power_curves.
    """

    base_w: List[float]
    store_w_per_k: float = 0.0
    ref_c: float = 20.0
    min_w: float = 0.0
    max_w: float = 0.0
    cop_factor: List[Tuple[float, float]] = field(default_factory=list)

    def power(self, t, store_c):
        """The draw in slot *t* with the store at *store_c* when the slot starts."""
        if not self.base_w:
            return self.max_w
        base = self.base_w[t] if t < len(self.base_w) else self.base_w[-1]
        value = float(base) + self.store_w_per_k * (float(store_c) - self.ref_c)
        high = self.max_w if self.max_w > 0 else value
        return min(high, max(self.min_w, value))

    def factor(self, power_w):
        """The modulation COP factor at *power_w*: 1.0 without a table."""
        if not self.cop_factor:
            return 1.0
        powers = [float(p) for p, _ in self.cop_factor]
        factors = [float(f) for _, f in self.cop_factor]
        return float(np.interp(float(power_w), powers, factors))


@dataclass
class ManagedLoadConfig:
    """
    A load whose *timing* is the optimizer's to choose (EOS_connect extension).

    The household profile `gt` is fixed: it says what the house will draw and the
    optimizer works around it. A pool heat pump, a sauna or a hot-water tank is not
    like that - it needs a quantity of energy by a deadline and does not care when,
    which makes it something the solver should be placing rather than being told.

    Placing it here rather than in `gt` is what lets the battery and the load be
    decided together: charging at 14 ct to run a pump through a 30 ct evening is a
    trade only something that sees both can make. Every attempt to make that call
    from outside had to guess what energy would cost, and the guess is what the
    solver is computing.

    Nothing here is specific to any appliance. What the energy is *for* lives in the
    demand model that produced these numbers.

    Attributes:
        id: Instance id, echoed back on the result so schedules can be matched up.
        demand_wh: Energy wanted over the horizon. An upper bound, not a target - a
            window too narrow to hold it must yield a short plan, not an infeasible
            model.
        value_eur_per_wh: What a Wh delivered here is worth. The solver runs the load
            in a slot exactly when the marginal cost of supplying it is below this, so
            it doubles as the price limit: the energy actually bought comes in under
            this figure by construction. Set it above any plausible tariff to mean
            "no limit".
        feasible: Per-slot mask - window, ambient temperature, season.
        max_power_w: Draw while running, which sets the per-slot ceiling.
        min_runtime_slots: Shortest run the appliance may be started for. Above 1 this
            costs a binary per slot.
        urgent_wh: Energy that must be placed whatever it costs - frost protection.
        committed_on_slots: Leading slots the appliance is already running through and
            may not be stopped in - the remainder of a minimum run begun under an
            earlier plan. Every plan is built from scratch, so without this the seam
            between two of them is where the appliance cycles.
        committed_off_slots: The mirror: leading slots it may not be restarted in.
        start_cost_eur: What one start is worth avoiding. Without it the objective is
            indifferent between a contiguous run and the same energy scattered over the
            day - every schedule of the same slots costs the same - so the solver
            returns whichever the search reaches first, and the appliance cycles.
            A tie-breaker, not a cost of the plan: it is not reported.
        start_wear_eur: What one start costs in wear - a compressor has a budget of
            starts, not of hours. Priced like ``start_cost_eur`` but a real cost, so it
            is reported with the plan.
        start_loss_wh: Electricity a start draws on top of the run without delivering
            heat - the compressor and the circuit coming up to temperature. It sits on
            the demand side of the energy balance in the slot the run begins, so it is
            bought exactly like the run itself: from the grid at that slot's tariff,
            from the battery, or from PV that would otherwise be exported.
        efficiency: Per slot, what a Wh drawn there delivers relative to the best slot -
            a heat pump's COP at that hour's air temperature over its best, say. The
            demand and the value are both counted in delivered energy, so a slot at 0.9
            needs a ninth more electricity for the same result and is chosen only when
            it is that much cheaper. None is 1.0 everywhere, which is what every load
            had before this existed.
    """

    id: str = ""
    demand_wh: float = 0.0
    value_eur_per_wh: float = 0.0
    feasible: Optional[List[bool]] = None
    max_power_w: float = 0.0
    min_runtime_slots: int = 1
    # The same minimum run as a duration, in seconds. Set where the horizon mixes slot
    # lengths (see horizon_grid): a run of six quarter hours is 90 minutes, not six
    # hourly steps. 0 counts min_runtime_slots in steps, as before.
    min_runtime_s: float = 0.0
    urgent_wh: float = 0.0
    start_cost_eur: float = 0.0
    start_wear_eur: float = 0.0
    start_loss_wh: float = 0.0
    # Cap on slots this load may run in one calendar day, 0 for none, with a label per
    # slot saying which day it belongs to. A label rather than a boundary because it
    # makes the same rotation into solver space as everything else indexed by slot;
    # -1 marks a slot that belongs to no day and is never capped.
    max_slots_per_day: int = 0
    day_index: list = None
    committed_on_slots: int = 0
    # Whether a run is under way. Separate from committed_on_slots on purpose: this
    # only tells the solver that continuing costs no start, where committing *forces*
    # the head slot on. Binding the two latches the load - the pin keeps the gate
    # released, which pins again next cycle - and it ran a live pool through an
    # evening peak it should have skipped.
    already_running: bool = False
    committed_off_slots: int = 0
    efficiency: Optional[List[float]] = None
    # Loads sharing one compressor - a heat pump making both hot water and space heat -
    # name the same group, and the solver never runs two of them in the same slot.
    exclusive_group: str = ""
    # In a group: the machine's own controller stops the compressor when this load
    # hands it over (a Bosch heat pump going from hot water back to the house), so the
    # partner's run that follows is a start like any other - wear, start loss, rest.
    # The other way round stays a hand-over.
    stops_on_handover: bool = False
    # Set for a load planned by temperature rather than by an amount of energy. The
    # demand, its value and the efficiency are then unused: the store's band and what
    # heat is worth at the end of the horizon take their place.
    store: Optional[ThermalStoreConfig] = None
    # An appliance whose power its own controller decides (EOS_connect extension): the
    # plan only switches it, and in each slot it runs it draws power_w[t] - never more
    # than max_power_w. None is max_power_w everywhere. power_curve, for a store, is the
    # formula behind power_w, so the power can follow the temperature the plan makes;
    # see PowerCurveConfig and Optimizer._refine_power_curves.
    power_w: Optional[List[float]] = None
    power_curve: Optional[PowerCurveConfig] = None
    # A second tier of demand (EOS_connect extension): energy the load takes only from
    # PV surplus - a hot water tank heated past its target while the battery is full.
    # Per slot it is capped at the forecast surplus (PV over the household load), so it
    # can never be bought or battery energy - except where importing is free or paid
    # for, which it takes as well. It is worth something between the feed-in
    # tariff and what the battery makes of the same Wh, so the battery fills first (see
    # Optimizer._boost_value). Ignored for a store planned by temperature.
    boost_wh: float = 0.0

    @property
    def prices_starts(self):
        """Whether a start costs anything - and so needs a binary of its own."""
        return (
            self.start_cost_eur > 0 or self.start_wear_eur > 0 or self.start_loss_wh > 0
        )

    def power_at(self, t):
        """The draw while running in slot *t*: its own power, else the rating."""
        if self.power_w and t < len(self.power_w) and self.power_w[t] is not None:
            value = max(0.0, float(self.power_w[t]))
            return min(value, self.max_power_w) if self.max_power_w > 0 else value
        return self.max_power_w

    def efficiency_at(self, t):
        """The efficiency of slot *t*, 1.0 where none was given."""
        if not self.efficiency or t >= len(self.efficiency):
            return 1.0
        value = self.efficiency[t]
        return float(value) if value is not None and value > 0 else 0.0


@dataclass
class TimeSeriesData:
    """Time series input data for optimization including load, production, and prices."""
    dt: List[int]          # Time step length [s]
    gt: List[float]        # Required total energy [Wh]
    ft: List[float]        # Forecasted production [Wh]
    p_N: List[float]       # Import prices [currency unit/Wh]
    p_E: List[float]       # Export prices [currency unit/Wh]


class Optimizer:
    """
    MILP optimizer: builds the optimization model from input data and provides
    a solve() function to run optimization and return results.

    Supported charging_strategy values:
        'none'                     — no secondary preference
        'charge_before_export'     — prefer charging batteries before exporting (upstream)
        'attenuate_grid_peaks'     — charge at high solar yield times (upstream)
        'maximize_self_consumption'— penalize grid import when PV is available (EOS_connect)

    Supported discharging_strategy values:
        'none'                     — no secondary preference
        'discharge_before_import'  — prefer discharging batteries before grid import (upstream)
        'emergency_reserve'        — keep end-of-horizon SOC above s_reserve (EOS_connect)
    """

    def __init__(
        self,
        strategy: OptimizationStrategy,
        grid: GridConfig,
        batteries: List[BatteryConfig],
        time_series: TimeSeriesData,
        eta_c: float = 0.95,
        eta_d: float = 0.95,
        M: float = 1e6,
        optimizer_settings: Optional[OptimizerSettings] = None,
        managed_loads: Optional[List[ManagedLoadConfig]] = None,
        managed_load_budget_w: float = 0.0,
        previous_plan: Optional[Dict[str, List[Optional[float]]]] = None,
        plan_stability_weight: float = 0.0,
        plan_stability_scope: str = plan_stability.SCOPE_OFF,
    ):
        self.settings = optimizer_settings or OptimizerSettings()
        # What the previous run decided, keyed as in `plan_stability`, and how much a
        # departure from it costs as a fraction of the mean import price per Wh.
        self.previous_plan = dict(previous_plan or {})
        self.plan_stability_weight = max(0.0, float(plan_stability_weight or 0.0))
        self.plan_stability_scope = plan_stability_scope
        self.strategy = strategy
        self.grid = grid
        self.batteries = batteries
        # Copies: the power-curve rounds give a load new per-slot powers, and the
        # caller's configs are reused for other solves (the charging-curve iteration)
        # that must start from what the model handed over.
        self.managed_loads = [replace(load) for load in managed_loads or []]
        self.managed_load_budget_w = max(0.0, float(managed_load_budget_w or 0.0))
        self.time_series = time_series
        self.eta_c = eta_c
        self.eta_d = eta_d
        self.M = M
        # number of time steps
        self.T = len(time_series.gt)
        # time step range
        self.time_steps = range(self.T)
        # the optimization problem
        self.problem = None
        # dictionary of optimizer variables
        self.variables: Dict[str, Any] = {}
        # When this solve's time limit runs out, re-solves included (see solve()).
        self._solve_deadline = None
        # Re-solves that moved a heat pump's power to the planned temperature.
        self.power_curve_rounds = 0

        # Compute scaling for strategy control parameters
        self.min_import_price = np.min(self.time_series.p_N) if self.time_series.p_N else 0.0
        self.max_import_price = np.max(self.time_series.p_N) if self.time_series.p_N else 0.0

        # scaling for penalty parameters. Make sure goal_penalty is always positive
        # Use np.max() to floor penalty_base at 0.1e-3 — ensures penalties are
        # non-zero even when prices are zero (matches upstream evcc-io/optimizer).
        penalty_base = np.max([self.max_import_price, 0.1e-3])
        self.prc_e_goal_pen = penalty_base * 10e1
        self.prc_p_goal_pen = penalty_base * np.max(self.time_series.dt) / 3600 * 10e1
        self.prc_soc_exc_pen = penalty_base * 10e2

        # penalty for exceeding grid import limit
        self.prc_e_grid_imp_pen = penalty_base * 10e1
        # penalty for exceeding the grid export limit
        self.prc_e_grid_exp_pen = penalty_base * 10e1

        # demand rate flag
        self.is_grid_demand_rate_active = False
        if self.grid.p_max_imp is not None and self.grid.prc_p_exc_imp is not None:
            self.is_grid_demand_rate_active = True

    def create_model(self):
        """Create and initialize the MILP model."""
        self.problem = pulp.LpProblem("EV_Charging_Optimization", pulp.LpMaximize)
        self._setup_variables()
        self._setup_target_function()
        self._add_energy_balance_constraints()
        self._add_battery_constraints()
        self._add_grid_charge_constraints()
        self._add_managed_load_constraints()
        self._add_shared_budget_constraints()
        self._add_exclusive_group_constraints()

    def plan_series(self):
        """The decision series a plan-stability memory keeps, by key, as plain numbers."""
        series = {}
        for i, load in enumerate(self.managed_loads):
            series[plan_stability.key_managed_load(load.id)] = [
                pulp.value(var) or 0.0 for var in self.variables['ml'][i]
            ]
        for i, _ in enumerate(self.batteries):
            series[plan_stability.key_battery_charge(i)] = [
                pulp.value(var) or 0.0 for var in self.variables['c'][i]
            ]
            series[plan_stability.key_battery_discharge(i)] = [
                pulp.value(var) or 0.0 for var in self.variables['d'][i]
            ]
        return series

    def _add_plan_stability(self, objective):
        """
        Charge for departing from the previous plan - see `plan_stability`.

        The price is the configured fraction of the mean import price over this
        horizon, per Wh, so it scales with the tariff instead of being a fixed number
        that is huge in one market and nothing in another - in full for the next two
        hours, a fifth of it beyond.
        """
        if self.plan_stability_weight <= 0 or not self.previous_plan:
            return objective
        prices = self.time_series.p_N or []
        mean_price = float(np.mean(prices)) if prices else 0.0
        weight = self.plan_stability_weight * max(mean_price, 0.0)
        if weight <= 0:
            return objective
        weight = plan_stability.slot_weights(weight, self.time_series.dt)
        candidates = {}
        for i, load in enumerate(self.managed_loads):
            candidates[plan_stability.key_managed_load(load.id)] = self.variables['ml'][i]
        for i, _ in enumerate(self.batteries):
            candidates[plan_stability.key_battery_charge(i)] = self.variables['c'][i]
            candidates[plan_stability.key_battery_discharge(i)] = self.variables['d'][i]
        for key, variables in candidates.items():
            if not plan_stability.scope_includes(self.plan_stability_scope, key):
                continue
            objective = plan_stability.add_change_penalty(
                self.problem, self._new_var, objective, key, variables,
                self.previous_plan.get(key), weight,
            )
        return objective

    def _new_var(self, name, lowBound=None, upBound=None, cat=pulp.LpContinuous):
        # pylint: disable=invalid-name
        """A decision variable owned by this model.

        PuLP deprecated bare ``LpVariable(...)`` construction in favour of
        ``LpProblem.add_variable`` and warns once per variable - which, at a few
        thousand variables per run, drowns everything else in the test log. The new
        method only exists in recent PuLP and ``requirements.txt`` still allows 2.7,
        so fall back to the classic constructor when it is missing. Argument names
        follow PuLP's own spelling so the call sites read unchanged.
        """
        adder = getattr(self.problem, "add_variable", None)
        if adder is not None:
            return adder(name, lowBound, upBound, cat)
        return pulp.LpVariable(name, lowBound=lowBound, upBound=upBound, cat=cat)

    def _setup_variables(self):
        """Set up the variables of the MILP optimizer."""
        # Charging power variables [Wh]
        self.variables['c'] = {}
        for i, bat in enumerate(self.batteries):
            self.variables['c'][i] = [
                self._new_var(
                    f"c_{i}_{t}",
                    lowBound=0,
                    upBound=bat.c_max_at(t) * self.time_series.dt[t] / 3600.
                )
                for t in self.time_steps
            ]

        # Discharging power variables [Wh]
        self.variables['d'] = {}
        for i, bat in enumerate(self.batteries):
            self.variables['d'][i] = [
                self._new_var(
                    f"d_{i}_{t}",
                    lowBound=0,
                    upBound=bat.d_max * self.time_series.dt[t] / 3600.
                )
                for t in self.time_steps
            ]

        # State of charge variables [Wh]
        self.variables['s'] = {}
        for i, bat in enumerate(self.batteries):
            self.variables['s'][i] = [
                self._new_var(f"s_{i}_{t}", lowBound=0, upBound=bat.s_capacity)
                for t in self.time_steps
            ]

        # penalty variable for not reaching given charge goals
        # variables are kept in a matrix Batteries X time steps
        self.variables['s_goal_pen'] = [
            [None for t in self.time_steps] for i in range(len(self.batteries))
        ]
        for i, bat in enumerate(self.batteries):
            if self.batteries[i].s_goal is not None:
                for t in self.time_steps:
                    if self.batteries[i].s_goal[t] > 0:
                        self.variables['s_goal_pen'][i][t] = self._new_var(
                            f"s_goal_pen_{i}_{t}", lowBound=0
                        )

        # penalty variable for not being able to charge with the required power
        self.variables['p_demand_pen'] = [
            [None for t in self.time_steps] for i in range(len(self.batteries))
        ]
        # binary variable to allow one out of two alternative constraints
        self.variables['z_p_demand'] = [
            [None for t in self.time_steps] for i in range(len(self.batteries))
        ]
        for i, bat in enumerate(self.batteries):
            if bat.p_demand is not None:
                for t in self.time_steps:
                    self.variables['p_demand_pen'][i][t] = self._new_var(
                        f"p_demand_pen_{i}_{t}", lowBound=0
                    )
                    self.variables['z_p_demand'][i][t] = self._new_var(
                        f"z_p_demand_{i}_{t}", cat='Binary'
                    )

        # penalty variable for staying above max SOC and below min SOC
        self.variables['s_max_pen'] = [
            [self._new_var(f"s_max_pen_{i}_{t}", lowBound=0) for t in self.time_steps]
            for i in range(len(self.batteries))
        ]
        self.variables['s_min_pen'] = [
            [self._new_var(f"s_min_pen_{i}_{t}", lowBound=0) for t in self.time_steps]
            for i in range(len(self.batteries))
        ]

        # Emergency reserve penalty variable (EOS_connect extension)
        # Penalizes end-of-horizon SOC below s_reserve
        self.variables['s_reserve_pen'] = [
            None for i in range(len(self.batteries))
        ]
        for i, bat in enumerate(self.batteries):
            if bat.s_reserve > 0:
                self.variables['s_reserve_pen'][i] = self._new_var(
                    f"s_reserve_pen_{i}", lowBound=0
                )

        # Grid import/export variables [Wh]
        self.variables['n'] = [self._new_var(f"n_{t}", lowBound=0) for t in self.time_steps]
        self.variables['e'] = [self._new_var(f"e_{t}", lowBound=0) for t in self.time_steps]

        # penalty variables for exceeding grid power limits (W)
        # for grid import
        if self.grid.p_max_imp is not None:
            self.variables['e_imp_lim_exc'] = [
                self._new_var(f"p_imp_pen_{t}", lowBound=0) for t in self.time_steps
            ]
            self.variables['z_imp_lim'] = [
                self._new_var(f"z_imp_lim_{t}", cat='Binary') for t in self.time_steps
            ]

        # for grid export
        if self.grid.p_max_exp is not None:
            self.variables['e_exp_lim_exc'] = [
                self._new_var(f"e_exp_lim_exc_{t}", lowBound=0) for t in self.time_steps
            ]
            self.variables['z_exp_lim'] = [
                self._new_var(f"z_exp_lim_{t}", cat='Binary') for t in self.time_steps
            ]

        # for demand rate calculation
        if self.is_grid_demand_rate_active:
            self.variables['p_max_imp_exc'] = self._new_var("p_max_imp_exc", lowBound=0)

        # Binary variable: power flow direction to / from grid
        self.variables['y'] = [
            self._new_var(f"y_{t}", cat='Binary') for t in self.time_steps
        ]

        # Binary variable for charging activation (only when c_min > 0)
        self.variables['z_c'] = {}
        for i, bat in enumerate(self.batteries):
            if bat.c_min > 0:
                self.variables['z_c'][i] = [
                    self._new_var(f"z_c_{i}_{t}", cat='Binary')
                    for t in self.time_steps
                ]
            else:
                self.variables['z_c'][i] = None

        # One per load: whether this slot begins a run. Only created when starts are
        # priced, since otherwise it is a binary the objective never reads.
        self.variables['ml_start'] = {}
        for i, load in enumerate(self.managed_loads):
            self.variables['ml_start'][i] = (
                [self._new_var(f"ml_start_{i}_{t}", cat='Binary')
                 for t in self.time_steps]
                if load.prices_starts else None
            )

        # Managed loads: energy placed in each slot, and whether the appliance is
        # running there. The mask is applied as an upper bound of zero rather than by
        # leaving the variable out, so every list stays T long and the result can be
        # read back positionally.
        self.variables['ml'] = {}
        self.variables['ml_on'] = {}
        for i, load in enumerate(self.managed_loads):
            per_slot = [
                load.power_at(t) * self.time_series.dt[t] / 3600.0
                for t in self.time_steps
            ]
            feasible = load.feasible or [True] * self.T
            self.variables['ml'][i] = [
                self._new_var(
                    f"ml_{i}_{t}",
                    lowBound=0,
                    upBound=per_slot[t] if (
                        t < len(feasible) and feasible[t] and load.efficiency_at(t) > 0
                    ) else 0.0,
                )
                for t in self.time_steps
            ]
            # Worth a binary when something actually reads the on/off state: a minimum
            # run to enforce, or starts being priced. Without either, the appliance may
            # be placed in any slot and the switch carries nothing the continuous
            # variable does not already have.
            if load.min_runtime_slots > 1 or load.prices_starts:
                self.variables['ml_on'][i] = [
                    self._new_var(f"ml_on_{i}_{t}", cat='Binary')
                    for t in self.time_steps
                ]
            else:
                self.variables['ml_on'][i] = None

        # An on/off load's credit: the part of its run that counts towards its demand,
        # never more than the demand (see `_add_managed_load_constraints`). None where
        # the run can meet the demand exactly and is its own credit.
        self.variables['ml_credit'] = {}
        for i, load in enumerate(self.managed_loads):
            self.variables['ml_credit'][i] = (
                self._new_var(f"ml_credit_{i}", lowBound=0)
                if self.variables['ml_on'][i] is not None
                and load.store is None and self._boost_bounds(load) is None
                else None
            )

        # Loads sharing a machine: per step, whether this load took over or started -
        # a hand-over is not a start, but it is not free either (see SWITCH_COST_EUR).
        self.variables['ml_switch'] = {}
        for i in self._switch_groups():
            self.variables['ml_switch'][i] = [
                self._new_var(f"ml_switch_{i}_{t}", lowBound=0, upBound=1)
                for t in self.time_steps
            ]

        # A load with a boost tier: per slot, the part of its run that is boost (see
        # `_boost_bounds`).
        self.variables['ml_boost'] = {}
        for i, load in enumerate(self.managed_loads):
            bounds = self._boost_bounds(load)
            if bounds is not None:
                self.variables['ml_boost'][i] = [
                    self._new_var(f"ml_boost_{i}_{t}", lowBound=0, upBound=bounds[t])
                    for t in self.time_steps
                ]

        # Heated stores planned by temperature: the temperature after each slot, and
        # how far it strays below the comfort floor or above the storage ceiling.
        self.variables['tm'] = {}
        self.variables['tm_lo'] = {}
        self.variables['tm_hi'] = {}
        for i, load in enumerate(self.managed_loads):
            if load.store is None:
                continue
            self.variables['tm'][i] = [
                self._new_var(f"tm_{i}_{t}", lowBound=-50, upBound=150)
                for t in self.time_steps
            ]
            self.variables['tm_lo'][i] = [
                self._new_var(f"tm_lo_{i}_{t}", lowBound=0) for t in self.time_steps
            ]
            self.variables['tm_hi'][i] = [
                self._new_var(f"tm_hi_{i}_{t}", lowBound=0) for t in self.time_steps
            ]
            target = load.store.t_target
            self.variables.setdefault('tm_end', {})[i] = self._new_var(
                f"tm_end_{i}", lowBound=-50,
                upBound=float(load.store.t_min if target is None else target),
            )

        # Binary variable to lock charging against discharging
        self.variables['z_cd'] = {}
        for i, bat in enumerate(self.batteries):
            self.variables['z_cd'][i] = [
                self._new_var(f"z_cd_{i}_{t}", cat='Binary')
                for t in self.time_steps
            ]

    def _setup_target_function(self):
        """Gather all target function contributions and instantiate the objective."""
        objective = 0

        # -----------------------------------------------------------------------
        # Primary cost & benefit elements
        # -----------------------------------------------------------------------

        # Grid import cost (negative → we want to minimize cost) [currency unit]
        for t in self.time_steps:
            if self.grid.p_max_imp is not None:
                objective -= (
                    self.variables['n'][t]
                    + self.variables['e_imp_lim_exc'][t]
                ) * self.time_series.p_N[t]
            else:
                objective -= self.variables['n'][t] * self.time_series.p_N[t]

        # Grid export revenue [currency unit]
        for t in self.time_steps:
            objective += self.variables['e'][t] * self.time_series.p_E[t]

        # Managed load value [currency unit]
        #
        # This single term is the whole price rule. The solver adds a Wh here only when
        # supplying it costs less than the Wh is worth - and "costs" is whatever the
        # cheapest source in that slot really is, grid import, forgone export, or a
        # battery it may charge earlier for exactly this purpose. So the energy bought
        # for the load comes in under `value_eur_per_wh` by construction; there is no
        # separate cap to enforce, and no averaging window to argue about.
        #
        # Counted in *delivered* energy: a slot whose efficiency is 0.9 earns nine
        # tenths of the value per Wh drawn, so it wins only where it is that much
        # cheaper - which is the whole of the warm-hours preference.
        for i, load in enumerate(self.managed_loads):
            if load.store is not None:
                objective += self._store_objective(i, load)
            elif self._boost_tiers(i) is not None:
                main, boost = self._boost_tiers(i)
                objective += load.value_eur_per_wh * (main - max(0.0, load.demand_wh))
                objective += self._boost_value(load) * boost
            else:
                # What is missing of the demand rather than what is met of it: the same
                # optimum, but a met demand is worth many times its price where no price
                # limit holds, and as a constant that is slack in CBC's stopping gap -
                # enough to buy the energy in a dear hour (see `_store_objective`).
                objective += load.value_eur_per_wh * (
                    self._credited(i, load) - max(0.0, load.demand_wh)
                )
            starts = self.variables['ml_start'][i]
            if starts is not None:
                # The loss is not here: it is energy, bought in the balance.
                objective -= (
                    (load.start_cost_eur + load.start_wear_eur) * pulp.lpSum(starts)
                )
            switches = (self.variables.get('ml_switch') or {}).get(i)
            if switches is not None:
                # A tie-breaker, not a cost of the plan: it is not reported.
                objective -= self.SWITCH_COST_EUR * pulp.lpSum(switches)

        # Final state of charge value [currency unit], as the change from the start for
        # the same reason as the store's (see `_store_objective`): a constant in the
        # objective is slack in CBC's relative stopping gap.
        for i, bat in enumerate(self.batteries):
            objective += (self.variables['s'][i][-1] - bat.s_initial) * bat.p_a

        # Demand rate charge
        if self.is_grid_demand_rate_active:
            objective += -self.grid.prc_p_exc_imp * self.variables['p_max_imp_exc']

        # -----------------------------------------------------------------------
        # Penalties for exceeding battery SOC limits at start
        # -----------------------------------------------------------------------
        for i, bat in enumerate(self.batteries):
            for t in self.time_steps:
                objective += -self.prc_soc_exc_pen * (
                    self.variables['s_max_pen'][i][t] + self.variables['s_min_pen'][i][t]
                )

        # -----------------------------------------------------------------------
        # Penalties for goals that cannot be met
        # -----------------------------------------------------------------------
        for i, bat in enumerate(self.batteries):
            # unmet battery charging goals
            if self.batteries[i].s_goal is not None:
                for t in self.time_steps:
                    if self.batteries[i].s_goal[t] > 0:
                        objective += -self.prc_e_goal_pen * self.variables['s_goal_pen'][i][t]
            # unmet charging demand
            if bat.p_demand is not None:
                for t in self.time_steps:
                    objective += (
                        -self.prc_p_goal_pen
                        * self.variables['p_demand_pen'][i][t]
                        * (1 + (self.T - t) / self.T)
                    )

        # -----------------------------------------------------------------------
        # Penalties for grid power limits that cannot be met
        # -----------------------------------------------------------------------
        for t in self.time_steps:
            if self.grid.p_max_imp is not None and not self.is_grid_demand_rate_active:
                objective += -self.prc_e_grid_imp_pen * self.variables['e_imp_lim_exc'][t]
            if self.grid.p_max_exp is not None:
                objective += (
                    -self.prc_e_grid_exp_pen
                    * (1.0 - t * 1e-5)
                    * self.variables['e_exp_lim_exc'][t]
                )

        # -----------------------------------------------------------------------
        # Emergency reserve penalty (EOS_connect extension)
        # Strongly penalize ending below s_reserve — applied to all batteries
        # that have s_reserve > 0.  Uses a large penalty to make the reserve a
        # near-hard constraint while keeping the problem always feasible.
        # -----------------------------------------------------------------------
        for i, bat in enumerate(self.batteries):
            if bat.s_reserve > 0 and self.variables['s_reserve_pen'][i] is not None:
                # penalty weight: 1000x the goal penalty to make it near-hard
                prc_reserve = self.prc_e_goal_pen * 1000
                objective += -prc_reserve * self.variables['s_reserve_pen'][i]

        # -----------------------------------------------------------------------
        # Secondary strategies (cost-neutral preferences, small weights)
        # -----------------------------------------------------------------------

        # charge_before_export: prefer charging first, then export
        if self.strategy.charging_strategy == 'charge_before_export':
            for i, bat in enumerate(self.batteries):
                for t in self.time_steps:
                    objective += (
                        -self.variables['e'][t]
                        * self.min_import_price
                        * 2e-5
                        * (self.T - t)
                    )

        # attenuate_grid_peaks: charge at high solar production times
        if self.strategy.charging_strategy == 'attenuate_grid_peaks':
            for i, bat in enumerate(self.batteries):
                for t in self.time_steps:
                    objective += (
                        self.variables['c'][i][t]
                        * self.time_series.ft[t]
                        * self.min_import_price
                        * 1e-6
                    )

        # maximize_self_consumption (EOS_connect):
        # Prefer using PV locally over feeding it to the grid, even at a small
        # economic cost.  Unlike charge_before_export (which is a near-invisible
        # tie-breaker), this strategy uses a weight proportional to the feed-in
        # tariff (~15 %) so the optimizer will charge from PV even when the round-
        # trip economics are only marginally in favour of exporting.
        #
        # Effect on break-even: lowers the future-import-price threshold for
        # charging from ~p_E/η_rt  (pure economics) to a lower value, meaning the
        # battery is filled from PV more aggressively.
        if self.strategy.charging_strategy == 'maximize_self_consumption':
            # sc_weight ≈ 15 % of average feed-in tariff — visible preference but
            # still allows clear arbitrage to dominate when spreads are large.
            avg_feedin = float(np.mean(self.time_series.p_E)) if self.time_series.p_E else 0.0
            sc_weight = avg_feedin * 0.15
            for t in self.time_steps:
                if self.time_series.ft[t] > 0:
                    # Penalise exporting during PV production hours
                    objective += -self.variables['e'][t] * sc_weight
                    # Reward charging during PV production hours
                    for i, bat in enumerate(self.batteries):
                        objective += self.variables['c'][i][t] * sc_weight * 0.5

        # discharge_before_import: prefer discharging batteries before importing
        if self.strategy.discharging_strategy == 'discharge_before_import':
            for i, bat in enumerate(self.batteries):
                for t in self.time_steps:
                    objective += (
                        -self.variables['n'][t]
                        * self.min_import_price
                        * 5e-6
                        * (self.T - t)
                    )

        # charging and discharging priorities
        for i, bat in enumerate(self.batteries):
            for t in self.time_steps:
                objective += (
                    self.variables['c'][i][t]
                    * self.min_import_price
                    * 5e-5
                    * (self.T - t)
                    * bat.c_priority
                )
                objective += (
                    self.variables['d'][i][t]
                    * self.min_import_price
                    * 5e-5
                    * (self.T - t)
                    * bat.c_priority
                )

        objective = self._add_plan_stability(objective)
        self.problem += objective

    def _add_energy_balance_constraints(self):
        """Add constraints related to the energy balance to the model."""
        for t in self.time_steps:
            battery_net_discharge = 0
            for i, bat in enumerate(self.batteries):
                battery_net_discharge += -self.variables['c'][i][t] + self.variables['d'][i][t]

            # grid import
            e_grid_imp = self.variables['n'][t]
            if self.grid.p_max_imp is not None:
                if self.is_grid_demand_rate_active:
                    e_grid_imp = self.variables['n'][t] + self.variables['e_imp_lim_exc'][t]
                else:
                    e_grid_imp = self.variables['n'][t] + self.variables['e_imp_lim_exc'][t]

            # grid export
            e_grid_exp = self.variables['e'][t]
            if self.grid.p_max_exp is not None:
                e_grid_exp = self.variables['e'][t] + self.variables['e_exp_lim_exc'][t]

            # Managed loads sit on the demand side beside gt. They are not in gt:
            # the point is that the solver chooses when they draw.
            managed_draw = pulp.lpSum(
                self.variables['ml'][i][t] for i in range(len(self.managed_loads))
            ) + self._start_loss_draw(t)

            self.problem += (
                battery_net_discharge + self.time_series.ft[t] + e_grid_imp
                == e_grid_exp + self.time_series.gt[t] + managed_draw
            )

        # Grid flow direction constraints — per-slot tight M
        # M_e_t = max possible export in slot t = PV production + max battery discharge
        # M_n_t = max possible import in slot t = load demand + max battery charge
        # These are provably valid upper bounds and significantly tighter than the
        # global M, which closes the LP relaxation gap and reduces B&B tree size.
        _total_d_max = sum(b.d_max for b in self.batteries)
        _total_c_max = sum(b.c_max for b in self.batteries)
        for t in self.time_steps:
            _dt_h = self.time_series.dt[t] / 3600.0
            _m_exp_t = self.time_series.ft[t] + _total_d_max * _dt_h
            _m_imp_t = (
                self.time_series.gt[t] + _total_c_max * _dt_h
                + sum(load.max_power_w for load in self.managed_loads) * _dt_h
                + sum(max(0.0, load.start_loss_wh) for load in self.managed_loads)
            )
            self.problem += self.variables['e'][t] <= _m_exp_t * self.variables['y'][t]
            self.problem += self.variables['n'][t] <= _m_imp_t * (1 - self.variables['y'][t])

        # Limit regular grid import power
        if self.grid.p_max_imp is not None:
            if self.is_grid_demand_rate_active:
                for t in self.time_steps:
                    self.problem += (
                        self.variables['n'][t]
                        <= self.grid.p_max_imp * self.time_series.dt[t] / 3600
                    )
                    self.problem += (
                        self.grid.p_max_imp * self.time_series.dt[t] / 3600
                        - self.variables['n'][t]
                        <= self.M * self.variables['z_imp_lim'][t]
                    )
                    self.problem += (
                        self.variables['e_imp_lim_exc'][t]
                        <= self.M * (1 - self.variables['z_imp_lim'][t])
                    )
            else:
                for t in self.time_steps:
                    self.problem += (
                        self.variables['n'][t]
                        <= self.grid.p_max_imp * self.time_series.dt[t] / 3600
                    )
                    self.problem += (
                        self.grid.p_max_imp * self.time_series.dt[t] / 3600
                        - self.variables['n'][t]
                        <= self.M * self.variables['z_imp_lim'][t]
                    )
                    self.problem += (
                        self.variables['e_imp_lim_exc'][t]
                        <= self.M * (1 - self.variables['z_imp_lim'][t])
                    )

        # Limit regular grid export power
        if self.grid.p_max_exp is not None:
            for t in self.time_steps:
                self.problem += (
                    self.variables['e'][t]
                    <= self.grid.p_max_exp * self.time_series.dt[t] / 3600
                )
                self.problem += (
                    self.grid.p_max_exp * self.time_series.dt[t] / 3600
                    - self.variables['e'][t]
                    <= self.M * self.variables['z_exp_lim'][t]
                )
                self.problem += (
                    self.variables['e_exp_lim_exc'][t]
                    <= self.M * (1 - self.variables['z_exp_lim'][t])
                )

        # Demand rate: track maximum import power
        if self.is_grid_demand_rate_active:
            for t in self.time_steps:
                self.problem += (
                    self.variables['e_imp_lim_exc'][t]
                    <= self.variables['p_max_imp_exc'] * self.time_series.dt[t] / 3600
                )

    def _start_loss_draw(self, t):
        """Electricity the starts in slot *t* draw beyond the runs themselves."""
        draw = 0
        for i, load in enumerate(self.managed_loads):
            starts = self.variables['ml_start'].get(i)
            if starts is not None and load.start_loss_wh > 0:
                draw += load.start_loss_wh * starts[t]
        return draw

    def _add_battery_constraints(self):
        """Add constraints related to battery behavior to the model."""
        for i, bat in enumerate(self.batteries):
            # SOC limit penalties (handle out-of-range initial SOC)
            for t in range(0, self.T):
                self.problem += (
                    self.variables['s_max_pen'][i][t]
                    >= self.variables['s'][i][t] - bat.s_max
                )
                self.problem += (
                    self.variables['s_min_pen'][i][t]
                    >= bat.s_min - self.variables['s'][i][t]
                )

            # Battery dynamics
            if len(self.time_steps) > 0:
                self.problem += (
                    self.variables['s'][i][0]
                    == bat.s_initial
                    + self.eta_c * self.variables['c'][i][0]
                    - (1 / self.eta_d) * self.variables['d'][i][0]
                )
            for t in range(1, self.T):
                self.problem += (
                    self.variables['s'][i][t]
                    == self.variables['s'][i][t - 1]
                    + self.eta_c * self.variables['c'][i][t]
                    - (1 / self.eta_d) * self.variables['d'][i][t]
                )

            # SOC goal constraints (for t > 0)
            if bat.s_goal is not None:
                for t in range(1, self.T):
                    if bat.s_goal[t] > 0:
                        self.problem += (
                            self.variables['s'][i][t] + self.variables['s_goal_pen'][i][t]
                            >= bat.s_goal[t]
                        )

            # Minimum battery charge demand
            if bat.p_demand is not None:
                for t in self.time_steps:
                    if bat.p_demand[t] > 0:
                        p_demand = min(bat.c_max_at(t) * self.time_series.dt[t] / 3600., bat.p_demand[t])
                        # two alternative constraints, only one is active:
                        self.problem += (
                            self.variables['c'][i][t] + self.variables['p_demand_pen'][i][t]
                            + self.M * self.variables['z_p_demand'][i][t]
                            >= p_demand
                        )
                        self.problem += (
                            self.variables['c'][i][t] + self.variables['p_demand_pen'][i][t]
                            + self.M * (1 - self.variables['z_p_demand'][i][t])
                            - (self.batteries[i].s_max - self.variables['s'][i][t])
                            >= 0.
                        )
                    elif bat.c_min > 0:
                        self.problem += (
                            self.variables['c'][i][t]
                            >= bat.c_min
                            * self.time_series.dt[t]
                            / 3600.
                            * self.variables['z_c'][i][t]
                        )
                        self.problem += (
                            self.variables['c'][i][t]
                            <= self.M * self.variables['z_c'][i][t]
                        )

            elif bat.c_min > 0:
                for t in self.time_steps:
                    self.problem += (
                        self.variables['c'][i][t]
                        >= bat.c_min
                        * self.time_series.dt[t]
                        / 3600.
                        * self.variables['z_c'][i][t]
                    )
                    self.problem += (
                        self.variables['c'][i][t]
                        <= self.M * self.variables['z_c'][i][t]
                    )

            # Control battery charging from grid — per-slot tight M
            if not bat.charge_from_grid:
                for t in self.time_steps:
                    _c_max_t = bat.c_max_at(t) * self.time_series.dt[t] / 3600.0
                    self.problem += self.variables['c'][i][t] <= _c_max_t * self.variables['y'][t]

            # Control battery discharging to grid — per-slot tight M
            if not bat.discharge_to_grid:
                for t in self.time_steps:
                    _d_max_t = bat.d_max * self.time_series.dt[t] / 3600.0
                    self.problem += (
                        self.variables['d'][i][t]
                        <= _d_max_t * (1 - self.variables['y'][t])
                    )

            # Lock charging against discharging — per-slot tight M
            # Using c_max/d_max * dt per slot tightens the LP relaxation when z_cd
            # is fractional (matches the variable upper bounds exactly).
            for t in self.time_steps:
                _c_max_t = bat.c_max_at(t) * self.time_series.dt[t] / 3600.0
                _d_max_t = bat.d_max * self.time_series.dt[t] / 3600.0
                self.problem += (
                    self.variables['d'][i][t]
                    <= _d_max_t * self.variables['z_cd'][i][t]
                )
                self.problem += (
                    self.variables['c'][i][t]
                    <= _c_max_t * (1 - self.variables['z_cd'][i][t])
                )

            # Emergency reserve constraint (EOS_connect extension)
            # Enforce s[i][T-1] >= s_reserve as a soft (penalized) constraint.
            # This means: s[i][T-1] + s_reserve_pen[i] >= s_reserve
            if bat.s_reserve > 0 and self.variables['s_reserve_pen'][i] is not None:
                self.problem += (
                    self.variables['s'][i][self.T - 1] + self.variables['s_reserve_pen'][i]
                    >= bat.s_reserve
                )

    def _add_grid_charge_constraints(self):
        """
        Charge beyond the slot's PV has to come from the grid, through the inverter.

        Battery and inverter set two different limits: the battery takes c_max, the
        inverter converts at most p_max_grid_charge from AC to DC. A DC-coupled or
        hybrid system charges from PV past the inverter, so only the grid part of the
        charge is capped - that is ``charge - PV <= rate``, exactly. With AC-coupled PV
        every watt passes the inverter and the bound is generous, never too tight.

        A slot whose batteries cannot exceed the bound anyway gets no constraint, so
        the model of a system with rate >= c_max stays exactly what it was.
        """
        rate = self.grid.p_max_grid_charge
        if rate is None or rate <= 0:
            return
        chargeable = [i for i, bat in enumerate(self.batteries) if bat.charge_from_grid]
        if not chargeable:
            return
        for t in self.time_steps:
            dt_h = self.time_series.dt[t] / 3600.0
            ceiling = max(0.0, self.time_series.ft[t]) + rate * dt_h
            reachable = sum(self.batteries[i].c_max_at(t) for i in chargeable) * dt_h
            if reachable <= ceiling:
                continue
            self.problem += (
                pulp.lpSum(self.variables['c'][i][t] for i in chargeable) <= ceiling,
                f"grid_charge_{t}",
            )

    def _add_managed_load_constraints(self):
        """
        Bound each managed load: how much, when, for how long at a time, how often.

        The demand is a ceiling rather than an equality on purpose. A window too narrow
        to hold it, or a price that never comes down, has to yield a short plan - the
        caller can see the shortfall and say so. An equality would make the whole model
        infeasible and take the household's schedule down with it.
        """
        groups = self._switch_groups()
        for i, load in enumerate(self.managed_loads):
            run = self.variables['ml'][i]
            if load.store is not None:
                # No amount to cap: the band does that, and urgency is the floor's
                # penalty rather than a separate quantity.
                self._add_store_constraints(i, load)
            else:
                delivered = self._delivered(i, load)
                tiers = self._boost_tiers(i)
                credit = (self.variables.get('ml_credit') or {}).get(i)
                if tiers is None and credit is None:
                    self.problem += delivered <= max(0.0, load.demand_wh)
                elif tiers is None:
                    # An on/off load runs in whole steps, so its demand is hit exactly
                    # only by chance. With the demand as a hard ceiling the solver
                    # maximised the energy it could fit under it before it looked at
                    # price - the value per Wh is far above any tariff - and the one
                    # step of a different size, the rest of the slot under way, was
                    # what let it fit more. On a live install a dishwasher wanted
                    # 950 Wh at 300 W: 12 slots gave 900, the 8 minutes left of the
                    # running one 41 Wh more, worth 41 ct against 6 ct of price - so
                    # it started then and there, though its deadline was next morning.
                    #
                    # So the value counts up to the demand and the run may pass it by
                    # less than one step: every placement that reaches the demand earns
                    # the same, and the price alone chooses between them. Running past
                    # the demand earns nothing, so it is only done where a step costs
                    # nothing or pays.
                    demand = max(0.0, load.demand_wh)
                    step = self._largest_step_wh(i, load) if demand > 0 else 0.0
                    self.problem += credit <= delivered
                    self.problem += credit <= demand
                    self.problem += delivered <= demand + step
                else:
                    # The run splits per slot into the demand proper and the boost; the
                    # boost part is held under the slot's surplus by its bound.
                    main, boost = tiers
                    for t, part in enumerate(self.variables['ml_boost'][i]):
                        self.problem += part <= run[t]
                    self.problem += main <= max(0.0, load.demand_wh)
                    self.problem += boost <= max(0.0, load.boost_wh)

                # Frost protection and the like: energy that must be placed whatever
                # it costs, so it is a floor the value term cannot argue with.
                if load.urgent_wh > 0:
                    self.problem += delivered >= min(load.urgent_wh, load.demand_wh)

            feasible = load.feasible or [True] * self.T
            self._add_daily_cap_constraints(load, run, feasible)

            on = self.variables['ml_on'][i]
            if on is None:
                continue

            for t in self.time_steps:
                cap = load.power_at(t) * self.time_series.dt[t] / 3600.0
                allowed = t < len(feasible) and feasible[t]
                if not allowed or cap <= 0:
                    self.problem += on[t] == 0
                    continue
                # The switch *is* the draw, not merely a permission to draw. Binding it
                # one way only - run <= cap * on - leaves the binary free: the solver
                # sets it everywhere at no cost, every minimum-run constraint is then
                # satisfied by a switch that is on while nothing runs, and the appliance
                # gets scheduled in isolated slots anyway.
                #
                # So a load with a minimum run, or with starts priced, is modelled as
                # on/off at its power, which is what a compressor does - its rating, or
                # for a modulating pump the power its controller will pick in that slot
                # (power_at). The demand ceiling may then be met a slot short rather
                # than exactly; that is the honest answer for something that cannot
                # half-run.
                self.problem += run[t] == cap * on[t]

            self._add_commitment_constraints(load, on, feasible)
            self._add_switching_constraints(
                on, self.variables['ml_start'][i], int(load.min_runtime_slots),
                already_running=load.already_running or load.committed_on_slots > 0,
                exact=load.start_loss_wh > 0,
                span_s=float(load.min_runtime_s or 0.0) or None,
                peers=groups.get(i),
                committed=int(load.committed_on_slots or 0),
            )
            switches = (self.variables.get('ml_switch') or {}).get(i)
            if switches is not None:
                running = load.already_running or load.committed_on_slots > 0
                for t in self.time_steps:
                    previous = (1 if running else 0) if t == 0 else on[t - 1]
                    self.problem += switches[t] >= on[t] - previous

    def _boost_bounds(self, load):
        """
        The most of each slot that can be boost (see ManagedLoadConfig.boost_wh): the
        forecast PV left over the household, or the whole slot where importing costs
        nothing or pays. None for a load without a boost, or without such a slot among
        those it may use - it is then planned like any other.
        """
        if load.store is not None or not (load.boost_wh or 0) > 0:
            return None
        feasible = load.feasible or [True] * self.T
        bounds = []
        for t in self.time_steps:
            cap = load.power_at(t) * self.time_series.dt[t] / 3600.0
            if not (t < len(feasible) and feasible[t]):
                bounds.append(0.0)
            elif float(self.time_series.p_N[t]) <= 0:
                bounds.append(cap)
            else:
                surplus = float(self.time_series.ft[t]) - float(self.time_series.gt[t])
                bounds.append(min(cap, max(0.0, surplus)))
        return bounds if max(bounds, default=0.0) > 0 else None

    def _boost_tiers(self, i):
        """
        A boost load's delivered energy as ``(demand proper, boost)``, in the units of
        its best slot; None for a load without a boost.
        """
        parts = (self.variables.get('ml_boost') or {}).get(i)
        if parts is None:
            return None
        load = self.managed_loads[i]
        boost = pulp.lpSum(load.efficiency_at(t) * parts[t] for t in self.time_steps)
        return self._delivered(i, load) - boost, boost

    # What switching one compressor between the loads of a group costs the plan: a
    # tie-breaker that keeps a hot water charge in one piece instead of splitting it
    # round a heating run because hand-overs are free, far below a real start.
    SWITCH_COST_EUR = 0.02

    # Share of the way from the feed-in tariff to what the battery makes of a Wh that a
    # Wh of PV boost is worth (see `_boost_value`).
    BOOST_VALUE_SHARE = 0.5

    def _boost_value(self, load):
        """
        What a Wh of PV boost is worth: half way from the best feed-in tariff ahead to
        what the battery makes of the same Wh - its terminal value after the charging
        loss. Above exporting, so surplus goes into the tank rather than the grid; below
        the battery, so the battery fills first. Never above the load's own value.
        """
        feed_in = max([float(p) for p in (self.time_series.p_E or [])] + [0.0])
        if self.batteries:
            battery = max(
                float(bat.p_a or 0.0) * self.eta_c for bat in self.batteries
            )
        else:
            battery = 0.0
        if battery <= feed_in:
            # A battery valued at no more than exporting (a stored-price policy, a low
            # midday tariff) gives no scale; the cheapest import ahead does - what the
            # heat banked now saves buying later.
            battery = self._terminal_price_eur_per_wh() * self.eta_c
        value = feed_in + self.BOOST_VALUE_SHARE * max(0.0, battery - feed_in)
        if load.value_eur_per_wh > 0:
            value = min(value, float(load.value_eur_per_wh))
        return max(value, feed_in)

    def _switch_groups(self):
        """
        Per load, the other members of its exclusive group that have an on/off switch,
        as ``[(on_vars, running_now, committed_on_slots, hands_over), ...]`` - what
        `_add_switching_constraints` needs to tell a hand-over on one compressor from a
        stop and a start. *hands_over* is False for a peer after which the machine's
        controller stops the compressor (`stops_on_handover`): taking over from it is
        a start.
        """
        members = {}
        for i, load in enumerate(self.managed_loads):
            name = str(load.exclusive_group or "").strip()
            if name and self.variables['ml_on'].get(i) is not None:
                members.setdefault(name, []).append(i)
        peers = {}
        for indices in members.values():
            if len(indices) < 2:
                continue
            for i in indices:
                peers[i] = [
                    (
                        self.variables['ml_on'][j],
                        bool(self.managed_loads[j].already_running
                             or self.managed_loads[j].committed_on_slots > 0),
                        int(self.managed_loads[j].committed_on_slots or 0),
                        not bool(self.managed_loads[j].stops_on_handover),
                    )
                    for j in indices if j != i
                ]
        return peers

    def _store_values(self, load):
        """The terminal value per kelvin and the band penalty, worked out if unset."""
        store = load.store
        capacity = max(0.0, float(store.capacity_wh_per_k))
        cops = [max(0.8, store.at("cop", t, 1.0)) for t in self.time_steps] or [1.0]
        terminal = store.terminal_eur_per_k
        if terminal is None:
            # What the heat would cost to make again, on the same footing as the
            # battery's final charge. Two stores valued apart are an arbitrage the
            # solver will take: with heat at the horizon's average and charge at the
            # cheapest price ahead, plans moved charge into the house in the dear
            # hours and ended with a warm house and an empty battery.
            terminal = capacity * self._terminal_price_eur_per_wh() / float(np.mean(cops))
        penalty = store.penalty_eur_per_k_h
        if penalty is None:
            # Ten times what a kelvin-hour would cost with a resistive heater at the
            # dearest price: never worth trading for money, still a number.
            dearest = max(float(self.max_import_price), 0.1e-3)
            penalty = capacity * dearest * 10.0
        return max(0.0, terminal), max(0.0, penalty)

    def _terminal_price_eur_per_wh(self):
        """
        What an electrical Wh's worth of heat left in a store at the end of the
        horizon is worth.

        The cheapest positive import price ahead: the horizon ends at midnight, and
        heat missing then is made again in the night's trough. It is the figure the
        battery's default terminal value (``cheapest_ahead``) uses, so heat and charge
        sit on one footing and cannot be traded against each other at a profit that
        exists only in the model.

        It deliberately does not follow the battery under the ``stored_price``
        policy: a PV-charged battery reports a stored price near zero, and heat
        valued at that would be worthless at the horizon's end - every store, house,
        pool and hot water alike, would be planned down to its floor for the next day
        to make up at the grid's price. Only without any positive price ahead does
        the battery's figure stand in.
        """
        prices = [float(p) for p in (self.time_series.p_N or []) if float(p) > 0]
        if prices:
            return min(prices)
        values = [float(bat.p_a or 0.0) for bat in self.batteries]
        return max(values) if values else 0.0

    def _store_objective(self, i, load):
        """What a store planned by temperature contributes to the objective."""
        terminal, penalty = self._store_values(load)
        lows = self.variables['tm_lo'][i]
        highs = self.variables['tm_hi'][i]
        # Credited from where the store starts, not from 0 C. The same optimum - the
        # two differ by a constant - but CBC's stopping gap is relative to the whole
        # objective. A building credited for every kelvin above freezing adds a large
        # constant to it (tens of euros for a house at room temperature), and 1 % of
        # that is more than the price of an evening's household load: enough slack for
        # the solver to stop at a plan that leaves a full battery unused and buys the
        # evening from the grid instead.
        term = terminal * (self.variables['tm_end'][i] - float(load.store.t_initial))
        term -= pulp.lpSum(
            penalty * self.time_series.dt[t] / 3600.0 * (lows[t] + highs[t])
            for t in self.time_steps
        )
        return term

    def _add_store_constraints(self, i, load):
        """
        The store's temperature, slot by slot, and the band it should stay in.

        Explicit in the loss - each slot loses heat at the temperature it started at -
        which keeps it linear and, for a building whose time constant is days, differs
        from the exact solution by far less than the sensor resolution.

        A slot may lose at most the whole store: beyond that the explicit step turns
        ``capacity - loss`` negative and the temperature swings further the colder it
        was, which is not a store cooling down, it is the integration falling apart.
        Out of reach for a house or a pool; a small, barely insulated store on hourly
        slots can get there.
        """
        store = load.store
        capacity = float(store.capacity_wh_per_k)
        temps = self.variables['tm'][i]
        lows = self.variables['tm_lo'][i]
        highs = self.variables['tm_hi'][i]
        run = self.variables['ml'][i]
        curve = load.power_curve
        for t in self.time_steps:
            hours = self.time_series.dt[t] / 3600.0
            previous = store.t_initial if t == 0 else temps[t - 1]
            loss = min(store.at("loss_w_per_k", t) * hours, capacity)
            # At the slot's own power the COP is the model's times the modulation
            # factor: a pump pushed to its maximum buys less heat per Wh.
            cop = store.at("cop", t, 1.0) * (
                curve.factor(load.power_at(t)) if curve is not None else 1.0
            )
            self.problem += (
                capacity * temps[t]
                == (capacity - loss) * previous
                + cop * run[t]
                + store.at("gain_wh", t)
                + loss * store.at("ambient_c", t)
            )
            self.problem += temps[t] + lows[t] >= store.t_min
            self.problem += temps[t] - highs[t] <= store.t_max
        # What is credited at the end: the final temperature, but no more than target.
        self.problem += self.variables['tm_end'][i] <= temps[-1]

    def _delivered(self, i, load):
        """A load's placed energy in units of its best slot."""
        run = self.variables['ml'][i]
        if not load.efficiency:
            return pulp.lpSum(run)
        return pulp.lpSum(load.efficiency_at(t) * run[t] for t in self.time_steps)

    def _credited(self, i, load):
        """What a load's run is worth paying for: its credit, else what it delivers."""
        credit = (self.variables.get('ml_credit') or {}).get(i)
        return credit if credit is not None else self._delivered(i, load)

    def _largest_step_wh(self, i, load):
        """
        The most one step of an on/off load can deliver - how far its run may pass its
        demand. The largest rather than a quarter hour: past the first day a step is an
        hour, and a smaller allowance would let the demand be reached only in the
        quarter hours, a bias of its own.
        """
        largest = 0.0
        for t, var in enumerate(self.variables['ml'][i]):
            bound = var.upBound or 0.0
            largest = max(largest, load.efficiency_at(t) * bound)
        return largest

    def _add_shared_budget_constraints(self):
        """
        Hold every managed load together under one site limit.

        A budget belongs to the installation, not to a load: it is what the wiring or
        the contactor can carry, and it is separate from the grid import limit because
        sun can cover a draw the grid never sees. Without it two loads both take the
        single cheapest hour and stack a sauna on top of a pool pump - a peak the house
        cannot draw, which the optimizer then sizes the battery for.

        Never below the largest single load. A budget smaller than one appliance is a
        misconfiguration, and reading it literally would silently stop that appliance
        ever running rather than sharing anything out.
        """
        budget_w = self.managed_load_budget_w
        if budget_w <= 0 or len(self.managed_loads) < 2:
            return
        floor_w = max(load.max_power_w for load in self.managed_loads)
        effective_w = max(budget_w, floor_w)

        for t in self.time_steps:
            allowance = effective_w * self.time_series.dt[t] / 3600.0
            self.problem += pulp.lpSum(
                self.variables['ml'][i][t] for i in range(len(self.managed_loads))
            ) <= allowance

    def _add_exclusive_group_constraints(self):
        """
        Never run two loads of one group in the same slot.

        A heat pump that makes hot water and heats the house is one compressor: it
        does one or the other. Planned as two independent loads, both land in the same
        warm afternoon and the plan counts heat the machine cannot deliver.

        Written on the share of each slot a load fills rather than on its on/off
        binary, so it holds for loads modelled continuously too: two halves fit in one
        slot, which is what a compressor switching over halfway through does. A load
        with a binary fills either nothing or all of it, and the constraint becomes
        "one at a time".

        A slot that more than one load is already committed to is left alone. Two loads
        both running is what the sensors say; refusing to believe it would make the
        model infeasible and take the household's schedule down with it.
        """
        groups = {}
        for i, load in enumerate(self.managed_loads):
            name = str(load.exclusive_group or "").strip()
            if name:
                groups.setdefault(name, []).append(i)

        for members in groups.values():
            if len(members) < 2:
                continue
            for t in self.time_steps:
                committed = sum(
                    1 for i in members
                    if t < int(self.managed_loads[i].committed_on_slots or 0)
                )
                if committed > 1:
                    continue
                shares = []
                for i in members:
                    load = self.managed_loads[i]
                    cap = load.power_at(t) * self.time_series.dt[t] / 3600.0
                    if cap > 0:
                        shares.append(self.variables['ml'][i][t] * (1.0 / cap))
                if len(shares) > 1:
                    self.problem += pulp.lpSum(shares) <= 1

    def _add_daily_cap_constraints(self, load, run, feasible):
        """
        Hold a load to its allowed hours per calendar day.

        The cap reached the fallback planner and not the solver, so under this backend
        it was silently inert - and the pool preset ships it set to twelve, so a user
        on defaults believed in a limit that was not there.

        Written against the energy rather than the on/off binary because that binary
        only exists for a load with a minimum run or a priced start; a load without
        either is modelled continuously and would slip the cap entirely. N slots at
        rated power is the same limit either way, and it is what the fallback planner
        means by it.

        Never below what the head of the horizon is already committed to: a load part
        way through a run it may not abandon, on a day whose allowance is spent, would
        otherwise make the model infeasible and take the household's schedule with it.
        This is a comfort limit, not one worth failing the whole solve over.
        """
        cap = int(load.max_slots_per_day or 0)
        days = load.day_index or []
        if cap <= 0 or not days:
            return

        held = min(int(load.committed_on_slots or 0), self.T)
        grouped = {}
        for t in self.time_steps:
            if t >= len(days):
                continue
            day = days[t]
            if day is None or day < 0:
                continue
            grouped.setdefault(day, []).append(t)

        for day, slots in grouped.items():
            usable = [t for t in slots if t < len(feasible) and feasible[t]]
            if not usable:
                continue
            allowed = max(cap, sum(1 for t in slots if t < held))
            # Slots are not all the same length once the horizon changes resolution
            # (see horizon_grid): the cap counts base slots, so it is a duration, and
            # the allowance is that much time at the dearest powers of the day.
            base_s = self._base_slot_seconds()
            if all(self._nominal_seconds(t) == base_s for t in usable):
                # One slot length throughout: the dearest `allowed` slots.
                if len(usable) <= allowed:
                    continue
                budget = sum(sorted(
                    (load.power_at(t) * self.time_series.dt[t] / 3600.0 for t in usable),
                    reverse=True,
                )[:allowed])
                self.problem += pulp.lpSum(run[t] for t in usable) <= budget
                continue
            allowed_s = allowed * base_s
            if sum(self._nominal_seconds(t) for t in usable) <= allowed_s + 1e-6:
                continue
            budget, left_s = 0.0, allowed_s
            for power, seconds in sorted(
                ((load.power_at(t), self._nominal_seconds(t)) for t in usable),
                reverse=True,
            ):
                if left_s <= 0:
                    break
                used = min(seconds, left_s)
                budget += power * used / 3600.0
                left_s -= used
            self.problem += pulp.lpSum(run[t] for t in usable) <= budget

    def _add_commitment_constraints(self, load, on, feasible):
        """
        Hold the head of the horizon to what the appliance is already doing.

        Bounded rather than absolute, on both sides. A run is only held through slots
        the load is actually allowed to use - if the window closes or the weather turns
        while it is running, the rule that stopped it wins - and only as far as the
        demand reaches, so committing can never ask for energy the load does not want.
        Either would otherwise make the model infeasible and take the household's
        schedule down with it.
        """
        held_on = min(int(load.committed_on_slots), self.T)
        if held_on:
            # A store has no amount to run out of; its band is what ends a run.
            budget = max(0.0, load.demand_wh) if load.store is None else float("inf")
            for t in range(held_on):
                cap = load.power_at(t) * self.time_series.dt[t] / 3600.0
                allowed = t < len(feasible) and feasible[t]
                delivered = cap * load.efficiency_at(t)
                if not allowed or cap <= 0 or delivered <= 0 or budget < delivered:
                    break
                self.problem += on[t] == 1
                budget -= delivered

        for t in range(min(int(load.committed_off_slots), self.T)):
            self.problem += on[t] == 0

    def _held_after(self, t, span, span_s):
        """
        The steps after *t* that a run (or a rest) beginning in *t* still has to cover.

        In steps when *span_s* is None: the next ``span - 1``. As a duration otherwise:
        every later step that begins before *span_s* seconds have passed since *t*
        began, so a 90-minute minimum is six quarter hours, or two hourly steps where
        the horizon has turned coarse (see horizon_grid) - never six hours.
        """
        if span_s is None:
            return [t + step for step in range(1, span) if t + step < self.T]
        held = []
        elapsed = self._nominal_seconds(t)
        k = t + 1
        while k < self.T and elapsed < span_s - 1e-6:
            held.append(k)
            elapsed += self._nominal_seconds(k)
            k += 1
        return held

    def _base_slot_seconds(self):
        """The length of an ordinary slot: the second one, the first may be cut short."""
        dt = self.time_series.dt or []
        if len(dt) > 1:
            return float(dt[1])
        return float(dt[0]) if dt else 900.0

    def _nominal_seconds(self, t):
        """
        Step *t*'s length in whole base slots. The current slot reaches the solver cut
        to what is left of it; counted at that length, a run starting now would be held
        a slot longer than the same run starting a slot later.
        """
        base = self._base_slot_seconds()
        if base <= 0:
            return float(self.time_series.dt[t])
        return base * max(1, round(float(self.time_series.dt[t]) / base))

    def _add_switching_constraints(self, on, starts, span, already_running=False,
                                   exact=False, span_s=None, peers=None, committed=0):
        """
        How long a run lasts, how long a rest lasts, and what a start is worth avoiding.

        The rising edge is `on[t] - on[t-1]`. Slot 0 has nothing before it, so a run
        beginning there normally counts as a start - unless the appliance was *already*
        running, in which case slot 0 continues a run somebody else began and charging
        it as a start would demand a fresh minimum run the demand may not cover. A
        *stop* in slot 0 is never counted: what came before the window is only known
        when the caller says so.

        *exact* pins the start from above as well. Needed once a start draws energy:
        at a negative tariff a start that runs nothing would be paid for drawing its
        loss, and the solver would claim one in every slot.

        *span* is the minimum run in steps; *span_s*, when given, the same as a
        duration, which is what counts once steps differ in length (`_held_after`).

        *peers* are the other loads on the same machine (an exclusive group), as
        `_switch_groups` gives them. One compressor that goes straight from the
        house to the hot water and back is not stopped and started: a run that begins
        in the step after a peer's ran is a hand-over and no start, and only the machine
        as a whole stopping obliges a rest. Each load keeps its own minimum run.

        *committed* is this load's committed_on_slots. Where more than one member of
        the group is committed to a step - both running, as the sensors may say and the
        exclusive constraint accepts - the group is not one compressor there, and the
        step after it falls back to this load's own stop: read as the group's, the drop
        from two to one would order a committed load to rest.

        A peer marked as not handing over (`stops_on_handover`) is one after which the
        controller stops the compressor anyway: a run of this load in the step after it
        is a start and is paid as one. The machine is not idle for a step, so no rest
        is asked for - the controller restarts it within minutes.
        """
        peers = list(peers or [])
        handing = [peer for peer in peers if peer[3]]

        def committed_at(step):
            """How many members of the group are committed to *step*."""
            return int(step < committed) + sum(1 for _, _, held, _ in peers if step < held)

        def edge(t):
            if t == 0:
                return 0 if already_running else on[0]
            return on[t] - on[t - 1]

        def peers_before(t):
            """How many peers that hand over ran in the step before *t*."""
            if t == 0:
                return sum(1 for _, running, _, _ in handing if running)
            return pulp.lpSum(peer[t - 1] for peer, *_ in handing)

        for t in self.time_steps:
            started = edge(t)
            for k in self._held_after(t, span, span_s):
                self.problem += on[k] >= started

        # A stop obliges the same rest as a run, so the solver cannot drop a single slot
        # wherever the tariff ticks up and leave the compressor cycling for nothing.
        # With peers the stop is the machine's: nothing of the group runs any more.
        for t in range(1, self.T):
            if peers and committed_at(t - 1) <= 1:
                stopped = (
                    on[t - 1] + pulp.lpSum(peer[t - 1] for peer, *_ in peers)
                    - on[t] - pulp.lpSum(peer[t] for peer, *_ in peers)
                )
            else:
                stopped = on[t - 1] - on[t]
            for k in self._held_after(t, span, span_s):
                self.problem += on[k] <= 1 - stopped

        if starts is None:
            return
        # One inequality is enough: the objective pays for starts, so the solver drives
        # them to zero wherever it can and never needs the other direction pinned.
        for t in self.time_steps:
            self.problem += starts[t] >= (edge(t) - peers_before(t) if handing else edge(t))
        if not exact:
            return
        for t in self.time_steps:
            self.problem += starts[t] <= on[t]
            if t == 0:
                if already_running or peers_before(0) > 0:
                    self.problem += starts[0] == 0
            else:
                self.problem += starts[t] <= 1 - on[t - 1]
                for peer, *_ in handing:
                    self.problem += starts[t] <= 1 - peer[t - 1]

    def _refine_power_curves(self, solver, first_solve_s):
        """
        Re-solve until each heat pump's power matches the temperature the plan makes.

        A load on a power curve (see PowerCurveConfig) is handed over with a power per
        slot worked out from a *guess* of its store's temperature. Its real draw
        follows the real temperature: flat out while the house is cold, throttled once
        it is warm. After a solve the plan's own temperatures are known, so each slot's
        power is worked out again from the temperature it starts at; where a running
        slot's power moved by more than `POWER_CURVE_TOLERANCE_W`, every slot gets its
        new power and the problem is solved again - the whole of it, because a heat
        pump that turns out dearer to run at 21.0 C than at 21.6 C may belong in other
        hours.

        This is a fixed-point search, and on a flat day it can hop between placements
        that cost the same: of the plans solved, the one whose running slots agree best
        with its own temperatures stands. Measured against the curve, one round from
        the model's guess brings a running slot within about 100-250 W - inside the
        pump's own minute-to-minute wander.

        The rounds come out of the solve's own time limit (see `_time_left_s`). A
        round that does not finish is discarded.
        """
        if not any(
            load.power_curve is not None and load.store is not None
            and abs(load.power_curve.store_w_per_k) > 0
            for load in self.managed_loads
        ):
            return
        budget = max(self.POWER_CURVE_BUDGET_MIN_S,
                     self.POWER_CURVE_BUDGET_FACTOR * first_solve_s)
        left = self._time_left_s()
        if left is not None:
            budget = min(budget, left)
        deadline = time.monotonic() + budget
        own_limit = solver.timeLimit
        curved = [
            i for i, load in enumerate(self.managed_loads) if load.power_curve is not None
        ]

        def snapshot(mismatch):
            return (
                mismatch,
                self.problem,
                {key: dict(val) if isinstance(val, dict) else val
                 for key, val in self.variables.items()},
                {i: self.managed_loads[i].power_w for i in curved},
                self.power_curve_rounds,
            )

        def restore(state):
            _, self.problem, self.variables, powers, self.power_curve_rounds = state
            for i, kept in powers.items():
                self.managed_loads[i].power_w = kept

        best = None
        try:
            for round_no in range(self.POWER_CURVE_ROUNDS + 1):
                if (
                    pulp.LpStatus[self.problem.status] != 'Optimal'
                    or self.problem.sol_status != pulp.LpSolutionOptimal
                ):
                    break
                updates, mismatch = self._power_curve_updates()
                if best is None or mismatch < best[0]:
                    best = snapshot(mismatch)
                if not updates or round_no == self.POWER_CURVE_ROUNDS:
                    break
                remaining = deadline - time.monotonic()
                if remaining < 0.5:
                    logger.debug(
                        "[OPT-LocalEVopt] Power curve: no time left for another round"
                    )
                    break
                for i, powers in updates.items():
                    self.managed_loads[i].power_w = powers
                self.create_model()
                solver.timeLimit = remaining if own_limit is None else min(own_limit, remaining)
                self.problem.solve(solver)
                if (
                    pulp.LpStatus[self.problem.status] != 'Optimal'
                    or self.problem.sol_status != pulp.LpSolutionOptimal
                ):
                    logger.info(
                        "[OPT-LocalEVopt] Power curve: a round did not finish within "
                        "%.0f s - keeping the plan solved before it",
                        budget,
                    )
                    break
                self.power_curve_rounds += 1
        finally:
            solver.timeLimit = own_limit
            if best is not None and best[1] is not self.problem:
                restore(best)

    def _power_curve_updates(self):
        """
        Per load, the powers its curve gives at the temperatures just planned, where a
        running slot moved by more than the tolerance; and the largest move of any
        running slot - how far the plan disagrees with its own temperatures.
        """
        updates, mismatch = {}, 0.0
        for i, load in enumerate(self.managed_loads):
            curve = load.power_curve
            temps = self.variables.get('tm', {}).get(i)
            if curve is None or load.store is None or not temps:
                continue
            planned = [pulp.value(var) for var in temps]
            run = self.variables['ml'][i]
            new, moved = [], 0.0
            for t in self.time_steps:
                start = load.store.t_initial if t == 0 else planned[t - 1]
                if start is None:
                    start = load.store.t_initial
                power = round(curve.power(t, start), 1)
                new.append(power)
                hours = self.time_series.dt[t] / 3600.0
                if (pulp.value(run[t]) or 0.0) > 0.01 * max(1.0, load.power_at(t) * hours):
                    moved = max(moved, abs(power - load.power_at(t)))
            mismatch = max(mismatch, moved)
            if moved > self.POWER_CURVE_TOLERANCE_W:
                updates[i] = new
        return updates, mismatch

    # Re-solves for loads whose power follows their store's temperature (see solve()).
    POWER_CURVE_ROUNDS = 2
    # A running slot whose power moves by less than this is close enough: the pump's
    # own control wanders by more than that from one minute to the next.
    POWER_CURVE_TOLERANCE_W = 100.0
    POWER_CURVE_BUDGET_FACTOR = 2.0
    POWER_CURVE_BUDGET_MIN_S = 5.0

    def _time_left_s(self):
        """
        Seconds left of this solve's time limit, re-solves included; None without one.

        The limit is the optimization's whole budget, already shared out by the
        backend (`LocalEVOptBackend._solve_budget`), so the first solve and every
        round of re-solves after it come out of the same seconds.
        """
        if self._solve_deadline is None:
            return None
        return max(0.0, self._solve_deadline - time.monotonic())

    def solve(self) -> Dict:  # pylint: disable=too-many-locals
        """
        Creates the MILP model if none exists and solves the optimization problem.
        Returns a dictionary with the optimization results.
        """
        if self.problem is None:
            self.create_model()

        solver = _resolve_cbc_solver(
            msg=0,
            num_threads=self.settings.num_threads,
            time_limit=self.settings.time_limit,
            gapRel=self.settings.gapRel,
        )

        with TemporaryDirectory() as tmpdir:
            solver.tmpDir = tmpdir
            started = time.monotonic()
            self._solve_deadline = (
                started + float(self.settings.time_limit)
                if self.settings.time_limit else None
            )
            self.problem.solve(solver)
            first_solve_s = time.monotonic() - started
            self._refine_power_curves(solver, first_solve_s)

        status = pulp.LpStatus[self.problem.status]

        e_grid_import = [pulp.value(var) or 0.0 for var in self.variables['n']]
        e_grid_export = [pulp.value(var) or 0.0 for var in self.variables['e']]

        # if demand rate is active, add the excess import back
        if self.is_grid_demand_rate_active:
            for t in self.time_steps:
                e_grid_import[t] += pulp.value(self.variables['e_imp_lim_exc'][t]) or 0.0

        # Limit violations
        grid_imp_limit_violated = False
        e_grid_imp_overshoot = []
        if self.grid.p_max_imp is not None:
            exc_vals = [pulp.value(var) or 0.0 for var in self.variables['e_imp_lim_exc']]
            grid_imp_limit_violated = max(exc_vals) > 0
            e_grid_imp_overshoot = exc_vals

        grid_exp_limit_hit = False
        e_grid_exp_overshoot = []
        if self.grid.p_max_exp is not None:
            exc_vals = [pulp.value(var) or 0.0 for var in self.variables['e_exp_lim_exc']]
            grid_exp_limit_hit = max(exc_vals) > 0
            e_grid_exp_overshoot = exc_vals

        if status == 'Optimal':
            result = {
                'status': status,
                # PuLP reports a CBC stop on the time limit as 'Optimal' as long as a
                # plan was found; only the solution status tells the two apart. Without
                # it, a solver hitting its limit on every run looks healthy in the log.
                'time_limit_reached': (
                    getattr(self.problem, 'sol_status', None)
                    == pulp.LpSolutionIntegerFeasible
                ),
                'objective_value': self.get_clean_objective_value(),
                'limit_violations': {
                    'grid_import_limit_exceeded': grid_imp_limit_violated,
                    'grid_export_limit_hit': grid_exp_limit_hit,
                },
                'batteries': [],
                'grid_import': e_grid_import,
                'grid_export': e_grid_export,
                'flow_direction': [],
                'grid_import_overshoot': e_grid_imp_overshoot,
                'grid_export_overshoot': e_grid_exp_overshoot,
                'managed_loads': [
                    {
                        'id': load.id,
                        'energy': [
                            pulp.value(var) or 0.0 for var in self.variables['ml'][i]
                        ],
                        # What it draws per slot while running - the power curve's
                        # figure at the planned temperature, else the rating.
                        'power': [load.power_at(t) for t in self.time_steps],
                        # Where a run begins, where starts are modelled at all.
                        **({
                            'starts': [
                                int(round(pulp.value(var) or 0.0))
                                for var in self.variables['ml_start'][i]
                            ],
                        } if self.variables['ml_start'].get(i) is not None else {}),
                        **({
                            'temperature': [
                                pulp.value(var) for var in self.variables['tm'][i]
                            ],
                        } if load.store is not None else {}),
                    }
                    for i, load in enumerate(self.managed_loads)
                ],
            }
            for i, bat in enumerate(self.batteries):
                result['batteries'].append({
                    'charging_power': [pulp.value(var) or 0.0 for var in self.variables['c'][i]],
                    'discharging_power': [pulp.value(var) or 0.0 for var in self.variables['d'][i]],
                    'state_of_charge': [pulp.value(var) or 0.0 for var in self.variables['s'][i]],
                })
            for y_var in self.variables['y']:
                if y_var is not None:
                    result['flow_direction'].append(int(pulp.value(y_var) or 0))
                else:
                    result['flow_direction'].append(0)
            return result
        else:
            return {
                'status': status,
                'objective_value': None,
                'limit_violations': {
                    'grid_import_limit_exceeded': False,
                    'grid_export_limit_hit': False,
                },
                'batteries': [],
                'grid_import': [],
                'grid_export': [],
                'flow_direction': [],
                'grid_import_overshoot': [],
                'grid_export_overshoot': [],
            }

    def get_clean_objective_value(self):
        """Recalculate the objective value without penalties and strategy incentives.

        The battery term is measured from ``bat.s_initial``, not from ``s[i][0]``.
        Per the dynamics in _add_battery_constraints, ``s[i][0]`` is the SOC
        *after* the first slot has charged or discharged::

            s[i][0] == bat.s_initial + eta_c*c[i][0] - (1/eta_d)*d[i][0]

        so differencing against it drops the first slot from the reported
        delta, understating or overstating the battery contribution by
        ``(s[i][0] - bat.s_initial) * p_a``.  With a 15-minute slot and a
        10 kW charge limit that is up to ~2.3 kWh of SOC.

        Harmless while this value is only reported, but it is also what the
        managed-load counterfactual differences: two solves of the same horizon,
        one with the loads and one without.  The error cancels only if both
        solves happen to make the same first-slot decision, and placing a load
        is exactly what changes it -- so the residual lands straight on the
        measured ct/kWh.

        The solved objective measures the battery the same way, as
        ``(s[T-1] - s_initial) * p_a``: for the optimum it makes no difference
        against the level ``s[T-1] * p_a``, since the two differ only by a
        constant, but CBC's relative stopping gap is a fraction of the whole
        objective, and a constant there is pure slack.
        """
        clean_objective = 0
        for t in self.time_steps:
            if self.grid.p_max_imp is not None:
                clean_objective -= (
                    (pulp.value(self.variables['n'][t]) or 0.0)
                    + (pulp.value(self.variables['e_imp_lim_exc'][t]) or 0.0)
                ) * self.time_series.p_N[t]
            else:
                clean_objective -= (
                    (pulp.value(self.variables['n'][t]) or 0.0)
                    * self.time_series.p_N[t]
                )
        for t in self.time_steps:
            clean_objective += (pulp.value(self.variables['e'][t]) or 0.0) * self.time_series.p_E[t]
        for i, bat in enumerate(self.batteries):
            clean_objective += (
                (pulp.value(self.variables['s'][i][self.T - 1]) or 0.0)
                - bat.s_initial
            ) * bat.p_a
        # A start's wear is a real cost of the plan, not a strategy nudge, so it is
        # reported; its loss is already in the grid and battery terms above. The
        # tie-breaking start cost is neither and stays out.
        for i, load in enumerate(self.managed_loads):
            starts = self.variables['ml_start'].get(i)
            if starts is not None and load.start_wear_eur > 0:
                clean_objective -= load.start_wear_eur * sum(
                    pulp.value(var) or 0.0 for var in starts
                )
        if self.is_grid_demand_rate_active:
            clean_objective += -self.grid.prc_p_exc_imp * (
                pulp.value(self.variables['p_max_imp_exc']) or 0.0
            )
        return clean_objective
