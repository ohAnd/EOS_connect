"""
Module: optimization_backend_local_evopt
Provides LocalEVOptBackend — a locally-running MILP optimizer that runs the evopt
optimization engine in-process (no external HTTP server required).

Inherits all EOS↔EVopt data transformation logic from EVOptBackend and overrides
the optimize() method to call the bundled PuLP/CBC solver directly.

License note: The bundled optimizer engine (local_evopt/optimizer.py) is derived from
evcc-io/optimizer (MIT License, Copyright (c) 2025 andig).
"""

import json
import logging
import os
import time
from datetime import timedelta

try:
    from timeseries_grid import parse_anchor, reanchor, slots_between
except ImportError:  # imported as src.interfaces (tests)
    from ...timeseries_grid import parse_anchor, reanchor, slots_between
from .optimization_backend_evopt import (
    DEFAULT_TERMINAL_SOC_VALUE,
    EVOptBackend,
)
from .local_evopt.optimizer import (
    BatteryConfig,
    CbcSolverUnavailableError,
    GridConfig,
    ManagedLoadConfig,
    PowerCurveConfig,
    ThermalStoreConfig,
    OptimizationStrategy,
    Optimizer,
    OptimizerSettings,
    TimeSeriesData,
    probe_cbc_solver,
)
from .local_evopt import plan_stability
from .local_evopt.horizon_grid import HorizonGrid

logger = logging.getLogger("__main__")

# Valid strategy constants
CHARGING_STRATEGIES = {
    "none",
    "charge_before_export",
    "attenuate_grid_peaks",
    "maximize_self_consumption",
}
DISCHARGING_STRATEGIES = {
    "none",
    "discharge_before_import",
    "emergency_reserve",
}

#: Upper bound on solver runs per optimization when the charging curve is planned.
#: The first run plans with the curve's limit at the current SOC for the first slot
#: and the full limit after; each further run lowers a slot's limit to the curve at
#: the SOC the previous run planned. Measured on 192-slot requests: settled after
#: 3 to 7 runs, each a fraction of the first run's time.
CHARGE_CURVE_MAX_RUNS = 8

#: Share of the optimization interval one optimization may spend in the solver, every
#: run together. CBC finds its plan early and then spends the rest proving it is
#: optimal: on a 192-slot request with a managed load (#366) the plan after 1-2 s
#: matched the one after 120 s. A plan arriving after the next slot change is worth
#: less than a slightly less proven one on time - and above two thirds of the interval
#: the quarter-aligned scheduler starts skipping runs, which doubles the gap between
#: schedules.
SOLVE_BUDGET_SHARE_OF_INTERVAL = 0.25

#: Share of the budget the first run may take when the charging curve is planned, so
#: a first run that runs into its limit still leaves time to apply the curve.
FIRST_RUN_BUDGET_SHARE = 0.5

#: A further charging-curve run is not started with less time than this left.
MIN_RUN_SECONDS = 2.0

#: Floor for the cost baseline, which runs after the plan is settled. It has no managed
#: loads and solves in well under a second; the floor only keeps a spent budget from
#: turning it into a zero time limit.
BASELINE_MIN_SECONDS = 5.0

#: Beyond this many hours ahead the solver plans in steps of `COARSE_STEP_SECONDS`
#: instead of single slots (see local_evopt.horizon_grid). Only the next hours are
#: acted on and every plan is replaced minutes later; the far end only has to be good
#: enough to place them against. Measured on a live install, the solve time grows
#: far faster than the slot count: 2-4 s with ~100 quarter-hour slots, 6-38 s with
#: ~200 after midnight. 0 plans the whole horizon in slots.
FINE_HORIZON_HOURS = 24
COARSE_STEP_SECONDS = 3600


class LocalEVOptBackend(EVOptBackend):
    """
    In-process MILP optimizer backend.

    Inherits all EOS↔EVopt request/response transformation logic from EVOptBackend
    and replaces the HTTP call with a direct call to the bundled PuLP/CBC solver.

    This is the one backend that can *schedule* a managed load rather than being handed
    it as fixed demand, because the model is right here and a contingent load is only a
    few more variables in it. See `schedules_managed_loads`.

    Args:
        time_frame_base:          Slot duration in seconds (900 or 3600).
        time_zone:                pytz timezone for time calculations.
        num_threads:              CBC solver thread count (None = auto).
        time_limit:               CBC solver time limit in seconds (None = unlimited).
                                  The CBC binary is resolved at construction time; see
                                  local_evopt.optimizer.probe_cbc_solver().
        charging_strategy:        Strategy string for charging preferences.
        discharging_strategy:     Strategy string for discharging preferences.
        emergency_reserve_pct:    Minimum battery SOC at end-of-horizon (0-80 %).
        terminal_soc_value:       How charge left at the end of the horizon is priced;
                                  one of TERMINAL_SOC_VALUES.
        max_grid_import_w:        Hard grid import power ceiling in Watts (None = unlimited).
        max_grid_export_w:        Hard grid export power ceiling in Watts (None = unlimited).
        max_grid_charge_w:        Power in Watts the batteries can draw from the grid -
                                  inverter.max_grid_charge_rate (None or 0 = no limit
                                  beyond the battery's own).
    """

    def __init__(
        self,
        time_frame_base,
        time_zone,
        num_threads=None,
        time_limit=None,
        charging_strategy="charge_before_export",
        discharging_strategy="discharge_before_import",
        emergency_reserve_pct=0,
        terminal_soc_value=DEFAULT_TERMINAL_SOC_VALUE,
        max_grid_import_w=None,
        max_grid_export_w=None,
        max_grid_charge_w=None,
        plan_stability_weight=plan_stability.DEFAULT_WEIGHT,
        plan_stability_scope=plan_stability.SCOPE_MANAGED_LOADS,
        fine_horizon_hours=FINE_HORIZON_HOURS,
    ):
        # base_url is not used in-process; pass a placeholder so parent __init__ is happy
        super().__init__(
            base_url="local://",
            time_frame_base=time_frame_base,
            time_zone=time_zone,
            terminal_soc_value=terminal_soc_value,
        )
        self.num_threads = num_threads
        self.time_limit = time_limit
        if charging_strategy in CHARGING_STRATEGIES:
            self.charging_strategy = charging_strategy
        else:
            self.charging_strategy = "charge_before_export"
        if discharging_strategy in DISCHARGING_STRATEGIES:
            self.discharging_strategy = discharging_strategy
        else:
            self.discharging_strategy = "discharge_before_import"
        self.emergency_reserve_pct = max(0, min(80, int(emergency_reserve_pct or 0)))
        self.max_grid_import_w = max_grid_import_w
        self.max_grid_export_w = max_grid_export_w
        self.max_grid_charge_w = (
            max_grid_charge_w if (max_grid_charge_w or 0) > 0 else None
        )
        # Plan stability: hot-reloadable like the strategies above. The memory lives
        # here because this object outlives every run, the optimizer does not.
        self.plan_stability_weight = plan_stability_weight
        self.plan_stability_scope = plan_stability_scope
        self.plan_memory = plan_stability.PlanMemory(time_frame_base)
        # Hours planned slot by slot before the horizon turns hourly; see HorizonGrid.
        self.fine_horizon_hours = fine_horizon_hours
        # The grid of the optimization in progress, for lining up the previous plan.
        self._grid = None
        # Initialize rolling average runtime tracking (5-element circular buffer)
        self.last_optimization_runtimes = [0.0] * 5
        self.last_optimization_runtime_number = 0
        # Resolve the CBC binary now rather than on first solve: the probe forks a
        # subprocess, and doing it inside the first solve would both hide the
        # result from the startup log and inflate the rolling-average seed below.
        try:
            self.cbc_path = probe_cbc_solver()
        except CbcSolverUnavailableError as exc:
            self.cbc_path = None
            logger.error("[OPT-LocalEVopt] %s", exc)

    # Told apart from the other backends by the caller, which then keeps contingent
    # loads out of `gesamtlast` and passes them here instead. An attribute rather than
    # a subclass check so a future backend can opt in without anyone editing the caller.
    schedules_managed_loads = True

    # Plans the battery's charging curve slot by slot; see optimize().
    plans_charging_curve = True

    # The app's optimization interval in seconds, set by the caller once the scheduler
    # exists; None or 0 is "unknown". Caps the solve budget - see _solve_budget.
    scheduler_interval = None

    def _solve_budget(self, timeout):
        """
        Seconds one optimization may spend in the solver, all runs together; None is
        no limit.

        The configured limit - ``local_evopt_time_limit``, else 80 % of the request
        timeout - capped at a share of the optimization interval. The cap matters
        because the limit used to apply to every run of the charging-curve loop on its
        own: with a 500 s timeout three runs took 20 minutes, longer than the interval
        they were meant to fit into, and managed loads then read as unscheduled.
        """
        limit = getattr(self, "time_limit", None)
        if limit is None and timeout is not None:
            limit = timeout * 0.8
        interval = int(getattr(self, "scheduler_interval", None) or 0)
        if interval > 0:
            cap = interval * SOLVE_BUDGET_SHARE_OF_INTERVAL
            limit = cap if limit is None else min(limit, cap)
        return limit

    # pylint: disable-next=too-many-arguments
    def optimize(self, eos_request, timeout=180, managed_loads=None,
                 managed_load_budget_w=0.0, charge_power_limit=None, *, now=None):
        """
        Run the MILP optimizer in-process, on one clock for the whole run.

        A solve takes seconds to minutes, and the scheduler times it to finish on a
        slot boundary. *now* - the instant the run was asked for - is held until the
        answer is back on the midnight grid, so the request and the response count
        from the same slot; see ``EVOptBackend._now``.
        """
        self._run_now = None
        self._run_now = now or self._now()
        try:
            return self._optimize_local(
                eos_request, timeout, managed_loads, managed_load_budget_w,
                charge_power_limit,
            )
        finally:
            self._run_now = None

    def _optimize_local(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self, eos_request, timeout, managed_loads, managed_load_budget_w,
        charge_power_limit,
    ):
        """
        Run the MILP optimizer in-process.

        1. Transform EOS request → EVopt format (inherited transformation)
        2. Build Optimizer from EVopt request data
        3. Solve in-process using PuLP/CBC
        4. Transform EVopt response → EOS format (inherited transformation)
        5. Return (eos_response, avg_runtime)

        *managed_loads* are contingent loads for the solver to place. They are passed
        beside the request rather than inside it: that dict goes over the wire verbatim
        to an EOS server, which validates what it is sent, and nothing outside this
        solver can use them anyway.

        *charge_power_limit* is the battery's charging curve, ``soc_percent -> W``, or
        None. The MILP cannot evaluate it - the SOC is one of its unknowns - so it is
        applied around the solver: each run gets a charge limit per slot, lowered to
        the curve at the SOC the previous run planned for the start of that slot,
        until the limits stop changing or ``CHARGE_CURVE_MAX_RUNS`` is reached.
        """
        evopt_request, errors = self._transform_request_from_eos_to_evopt(eos_request)
        if errors:
            logger.error("[OPT-LocalEVopt] Request transformation errors: %s", errors)

        # Truncate time series to valid future slots only.
        # The EVopt request builds 192 slots via a circular wrap of the 48-hour EOS
        # array starting at current_slot.  Slots beyond n_result correspond to stale
        # *past* data (today 00:00 → now) wrapped around to the tail.  If those
        # slots happen to carry a price of 0 ct/kWh (e.g. today's noon surplus),
        # the MILP exploits them as "free electricity" and ignores real PV tomorrow.
        # Truncating to n_result removes the stale region entirely.
        time_params = self._calculate_time_parameters()
        n_valid = time_params["n_result"]
        ts = evopt_request.get("time_series", {})
        for key in ("dt", "gt", "ft", "p_N", "p_E"):
            if key in ts and isinstance(ts[key], list) and len(ts[key]) > n_valid:
                ts[key] = ts[key][:n_valid]
        for bat in evopt_request.get("batteries", []):
            for key in ("p_demand", "s_goal"):
                if key in bat and isinstance(bat[key], list) and len(bat[key]) > n_valid:
                    bat[key] = bat[key][:n_valid]

        # Extend forecast with synthetic morning PV when forecast ends at night
        # This teaches the optimizer that "after night comes day with PV"
        evopt_request = self._extend_forecast_with_morning_pv(evopt_request)

        # Optionally write debug file
        self._write_debug_file(evopt_request, "optimize_request_local_evopt.json")

        try:
            start_time = time.time()

            budget_s = self._solve_budget(timeout)
            loads = self._managed_load_configs(managed_loads)
            # Beyond the first day the solver works in hourly steps: the request and
            # the loads go onto that grid here, the plan comes back off it below, and
            # everything outside this method keeps seeing one value per slot.
            grid = self._horizon_grid(evopt_request, loads)
            self._grid = grid
            solver_request = grid.compress_request(evopt_request)
            solver_loads = [grid.compress_load(load) for load in loads]
            # Worked out here rather than per run: the charging curve may solve
            # several times, and every run has to be held against the same previous
            # plan, lined up from the same instant.
            plan_start = self._plan_start()
            optimizer, solver_response = self._solve_with_charge_curve(
                solver_request, eos_request, budget_s, solver_loads,
                managed_load_budget_w, charge_power_limit, plan_start,
            )

            elapsed = time.time() - start_time
            minutes, seconds = divmod(elapsed, 60)
            status_text = (
                "best plan found within the time limit"
                if solver_response.get("time_limit_reached")
                else solver_response.get("status", "unknown")
            )
            logger.info(
                "[OPT-LocalEVopt] Solved in %d min %.2f sec (budget %s) — status: %s "
                "(cbc: %s) — %s",
                int(minutes),
                seconds,
                f"{budget_s:.0f} s" if budget_s is not None else "none",
                status_text,
                self.cbc_path or "unresolved",
                grid.describe(),
            )
            rounds = getattr(optimizer, "power_curve_rounds", 0) if optimizer else 0
            if rounds:
                logger.info(
                    "[OPT-LocalEVopt] Power curve: %d re-solve(s) to match heat pump "
                    "power to the planned temperature",
                    rounds,
                )

            # Update rolling average runtime
            if all(r == 0 for r in self.last_optimization_runtimes):
                self.last_optimization_runtimes = [elapsed] * 5
            else:
                self.last_optimization_runtimes[self.last_optimization_runtime_number] = elapsed
            self.last_optimization_runtime_number = (self.last_optimization_runtime_number + 1) % 5
            avg_runtime = sum(self.last_optimization_runtimes) / 5

            # Guard: handle infeasible / non-optimal result
            status = solver_response.get("status", "")
            status_lower = status.lower() if isinstance(status, str) else ""
            if status_lower in ("infeasible", "unbounded", "undefined", "not solved"):
                logger.warning(
                    "[OPT-LocalEVopt] Solver returned non-optimal status '%s'; "
                    "returning safe EOS infeasible payload.",
                    status,
                )
                return self._infeasible_eos_response(solver_response), avg_runtime

            # Back to one value per slot, as if the solver had planned in slots.
            evopt_response = grid.expand_response(
                solver_response, solver_request, solver_loads
            )
            self._write_debug_file(evopt_response, "optimize_response_local_evopt.json")
            self.plan_memory.remember(plan_start, grid.expand_plan(optimizer.plan_series()))

            eos_response = self._transform_response_from_evopt_to_eos(
                evopt_response, evopt_request, eos_request
            )
            eos_response["managed_loads"] = self._managed_load_schedules(evopt_response)
            # On the solver's grid: the counterfactual solves the same steps again.
            eos_response["managed_loads_cost"] = self._managed_load_cost(
                optimizer, solver_request, solver_response,
                None if budget_s is None else budget_s - (time.time() - start_time),
            )
            return eos_response, avg_runtime

        except CbcSolverUnavailableError as exc:
            # Already logged in full at construction time; keep the cyclic log terse.
            logger.error("[OPT-LocalEVopt] %s", exc)
            # The exception spells out which candidate binaries were rejected and why,
            # which means absolute paths and OSError text. Useful in the log, but this
            # dict is served by GET /json/optimize_response.json, so the UI gets the
            # actionable half only.
            return {
                "error": "No runnable CBC solver found for the built-in optimizer. "
                "Switch the optimization backend in Settings, or see the log for details."
            }, None
        except ImportError as exc:
            logger.error(
                "[OPT-LocalEVopt] PuLP is not installed — cannot run local optimizer. "
                "Install it with: pip install 'pulp>=2.7.0,<4' — error: %s", exc
            )
            return {"error": "PuLP not installed — run: pip install 'pulp>=2.7.0,<4'"}, None
        except Exception as exc:  # pylint: disable=broad-except
            # Broadest of the three: anything the solver or the transform raises lands
            # here, so the message could be arbitrary internals. Full traceback goes to
            # the log; the response says only that it failed.
            logger.error("[OPT-LocalEVopt] Optimization failed: %s", exc, exc_info=True)
            return {"error": "Local optimizer failed - see the log for details"}, None

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _plan_start(self):
        """Wall-clock start of solver slot 0: the current slot, as the request does.

        Anchor and slot come from one reading of the run's clock. Read separately,
        a run starting at 23:59:59 could pair today's last slot with tomorrow's
        midnight and place the plan a day ahead.
        """
        params = self._calculate_time_parameters()
        return (
            params["anchor"] + timedelta(seconds=params["current_slot"] * self.time_frame_base)
        ).astimezone(self.time_zone)

    def _horizon_grid(self, evopt_request, loads=()):
        """
        The solver grid of this optimization: slots for the first `fine_horizon_hours`,
        hourly steps aligned to the clock after - see local_evopt.horizon_grid.
        """
        n_slots = len((evopt_request.get("time_series") or {}).get("dt") or [])
        try:
            hours = float(getattr(self, "fine_horizon_hours", FINE_HORIZON_HOURS) or 0)
        except (TypeError, ValueError):
            hours = float(FINE_HORIZON_HOURS)
        held = max(
            [max(int(load.committed_on_slots or 0), int(load.committed_off_slots or 0),
                 int(load.min_runtime_slots or 1)) for load in loads or ()] or [0]
        )
        return HorizonGrid(
            n_slots=n_slots,
            slot_seconds=self.time_frame_base,
            fine_seconds=hours * 3600.0,
            coarse_seconds=COARSE_STEP_SECONDS,
            first_slot_of_day=self._calculate_time_parameters()["current_slot"],
            min_fine_slots=held,
        )

    def _attach_previous_plan(self, optimizer, plan_start):
        """Hand the optimizer the last plan, lined up with this one - see plan_stability."""
        scope = self.plan_stability_scope
        if scope not in plan_stability.SCOPES:
            scope = plan_stability.SCOPE_MANAGED_LOADS
        optimizer.plan_stability_scope = scope
        optimizer.plan_stability_weight = (
            0.0 if scope == plan_stability.SCOPE_OFF
            else max(0.0, float(self.plan_stability_weight or 0.0))
        )
        if optimizer.plan_stability_weight > 0:
            grid = getattr(self, "_grid", None)
            if grid is None or grid.n_steps != optimizer.T:
                optimizer.previous_plan = self.plan_memory.previous(plan_start, optimizer.T)
            else:
                # Remembered in slots; lined up in slots, then summed onto the steps.
                optimizer.previous_plan = grid.compress_previous(
                    self.plan_memory.previous(plan_start, grid.n_slots)
                )

    # pylint: disable=too-many-arguments,too-many-positional-arguments
    def _solve_with_charge_curve(self, evopt_request, eos_request, budget_s, loads,
                                 managed_load_budget_w, charge_power_limit,
                                 plan_start=None):
        """
        Solve once, or - with a charging curve - until the per-slot limits settle.

        Returns ``(optimizer, evopt_response)`` of the run whose plan is used. A
        later run that does not solve hands back the previous one, so planning the
        curve can never turn a usable plan into none.

        *plan_start* is the instant this plan's slot 0 begins, which lines every run
        up with the previous plan - see `plan_stability`. None leaves this solve out
        of that chain entirely.

        *budget_s* is the solver time for every run together (None: no limit). The
        first run of the curve gets half of it, each further run what is left, and no
        further run starts once less than ``MIN_RUN_SECONDS`` remain - the plan of the
        last run is then the one used, as when a run fails.
        """
        started = time.monotonic()

        def remaining():
            if budget_s is None:
                return None
            return budget_s - (time.monotonic() - started)

        def build_and_solve(c_max_series, time_limit_s):
            optimizer = self._build_optimizer(
                evopt_request, time_limit_s, loads,
                managed_load_budget_w=managed_load_budget_w,
                c_max_series=c_max_series,
            )
            # Every run of the curve, not just the first: a run that is not held
            # against the previous plan is free to flip, and it is one of these runs
            # whose plan goes out.
            if plan_start is not None:
                self._attach_previous_plan(optimizer, plan_start)
            return optimizer, optimizer.solve()

        if charge_power_limit is None:
            return build_and_solve(None, budget_s)

        pv_akku = eos_request.get("pv_akku") or {}
        capacity_wh = float(pv_akku.get("capacity_wh", 0) or 0)
        initial_soc = float(pv_akku.get("initial_soc_percentage", 0) or 0)
        n_slots = len(evopt_request.get("time_series", {}).get("dt") or [])
        if capacity_wh <= 0 or n_slots == 0:
            return build_and_solve(None, budget_s)

        # Run 1: the curve's limit at the current SOC for the first slot - the same
        # value the control loop applies right now - and below the curve's knee after.
        caps = [charge_power_limit(initial_soc)] + [charge_power_limit(0.0)] * (n_slots - 1)
        result = build_and_solve(
            caps, None if budget_s is None else budget_s * FIRST_RUN_BUDGET_SHARE
        )
        for run in range(2, CHARGE_CURVE_MAX_RUNS + 1):
            if not self._is_solved(result[1]):
                break
            left = remaining()
            if left is not None and left < MIN_RUN_SECONDS:
                logger.info(
                    "[OPT-LocalEVopt] Charging curve: solve budget of %.0f s spent "
                    "after run %d; using its plan",
                    budget_s,
                    run - 1,
                )
                return result
            # A limit only ever comes down. Replaced outright, the limits do not
            # settle: the plan has many equally cheap ways to place its charging, the
            # solver picks a different one each run, the SOC moves and so do the
            # limits. Lowered only, they reach a plan that keeps to the curve in
            # every slot - at the same cost on the requests this was measured on.
            from_plan = self._charge_caps_from_plan(
                result[1], capacity_wh, initial_soc, n_slots, charge_power_limit
            )
            next_caps = [min(a, b) for a, b in zip(caps, from_plan)]
            changed = [i for i, (a, b) in enumerate(zip(caps, next_caps)) if a != b]
            if not changed:
                logger.info(
                    "[OPT-LocalEVopt] Charging curve: limits stable after run %d",
                    run - 1,
                )
                return result
            logger.info(
                "[OPT-LocalEVopt] Charging curve: run %d with %d slot limit(s) changed "
                "(largest change %.0f W)",
                run,
                len(changed),
                max(abs(caps[i] - next_caps[i]) for i in changed),
            )
            caps = next_caps
            candidate = build_and_solve(caps, left)
            if not self._is_solved(candidate[1]):
                logger.warning(
                    "[OPT-LocalEVopt] Charging curve: run %d did not solve (%s); "
                    "keeping the plan of run %d",
                    run,
                    candidate[1].get("status", "unknown"),
                    run - 1,
                )
                return result
            result = candidate
        return result

    @staticmethod
    def _is_solved(evopt_response):
        status = evopt_response.get("status", "")
        status_lower = status.lower() if isinstance(status, str) else ""
        return status_lower not in ("infeasible", "unbounded", "undefined", "not solved")

    @staticmethod
    def _charge_caps_from_plan(evopt_response, capacity_wh, initial_soc, n_slots,
                               charge_power_limit):
        """
        Per-slot charge limits from the curve at the SOC planned for each slot start.

        ``state_of_charge[t]`` is the SOC at the *end* of slot t, so slot t starts at
        ``state_of_charge[t-1]``; slot 0 starts at the current SOC.
        """
        batteries = evopt_response.get("batteries") or []
        planned = (batteries[0].get("state_of_charge") if batteries else None) or []
        starts = [initial_soc] + [s / capacity_wh * 100.0 for s in planned[: n_slots - 1]]
        starts += [starts[-1]] * (n_slots - len(starts))
        return [charge_power_limit(soc) for soc in starts]

    def _build_optimizer(self, evopt_request, time_limit_s, managed_loads=None,
                         managed_load_budget_w=0.0, c_max_series=None):
        """
        Construct the Optimizer object from an EVopt-format request dict.

        *time_limit_s* is this solve's CBC time limit, already taken from the
        optimization's budget (see _solve_budget); None is no limit.
        """
        # Use configured strategies (may override what the transformation put in)
        strategy = OptimizationStrategy(
            charging_strategy=self.charging_strategy,
            discharging_strategy=self.discharging_strategy,
        )

        grid_data = evopt_request.get("grid", {})
        # Use only user-configured grid limits — never fall back to the EVopt server
        # placeholder defaults (p_max_imp=10000, p_max_exp=10000).  Those defaults
        # are only meaningful for the external EVopt server; using them here creates
        # 2×T unnecessary binary variables (z_imp_lim, z_exp_lim) that make the
        # MILP solver ~4× slower without affecting the solution quality.
        # Note: treat prc_p_exc_imp=0 as None so that user-configured grid limits
        # use hard constraints (not the demand-rate soft-limit path).
        _prc_raw = grid_data.get("prc_p_exc_imp") or grid_data.get("prc_p_imp_exc")
        grid = GridConfig(
            p_max_imp=self.max_grid_import_w,  # None = no limit (no binary vars added)
            p_max_exp=self.max_grid_export_w,  # None = no limit (no binary vars added)
            prc_p_exc_imp=_prc_raw if _prc_raw else None,
            p_max_grid_charge=getattr(self, "max_grid_charge_w", None),
        )

        batteries = []
        for bat_data in evopt_request.get("batteries", []):
            s_max = float(bat_data.get("s_max", 0))
            s_capacity = float(bat_data.get("s_capacity", s_max))

            # Emergency reserve: convert % to Wh using full capacity
            s_reserve_wh = 0.0
            if self.emergency_reserve_pct > 0 and s_capacity > 0:
                s_reserve_wh = s_capacity * (self.emergency_reserve_pct / 100.0)

            # Skip p_demand when all values are zero — avoids T binary variables
            # (z_p_demand) that are created but never activated in constraints.
            _p_demand_raw = bat_data.get("p_demand")
            _p_demand = (
                _p_demand_raw
                if _p_demand_raw and any(v > 0 for v in _p_demand_raw)
                else None
            )

            batteries.append(BatteryConfig(
                charge_from_grid=bat_data.get("charge_from_grid", False),
                discharge_to_grid=bat_data.get("discharge_to_grid", False),
                s_capacity=s_capacity,
                s_min=float(bat_data.get("s_min", 0)),
                s_max=s_max,
                s_initial=float(bat_data.get("s_initial", 0)),
                p_demand=_p_demand,
                s_goal=bat_data.get("s_goal"),
                c_min=float(bat_data.get("c_min", 0)),
                c_max=float(bat_data.get("c_max", 0)),
                d_max=float(bat_data.get("d_max", 0)),
                p_a=float(bat_data.get("p_a", 0)),
                c_priority=int(bat_data.get("c_priority", 0)),
                s_reserve=s_reserve_wh,
                c_max_series=c_max_series,
            ))

        ts_data = evopt_request.get("time_series", {})
        time_series = TimeSeriesData(
            dt=ts_data.get("dt", []),
            gt=ts_data.get("gt", []),
            ft=ts_data.get("ft", []),
            p_N=ts_data.get("p_N", []),
            p_E=ts_data.get("p_E", []),
        )

        # CBC takes no limit below a second; a budget nearly spent still gets one.
        settings = OptimizerSettings(
            num_threads=getattr(self, "num_threads", None),
            time_limit=None if time_limit_s is None else max(1.0, float(time_limit_s)),
        )

        # Compute a tight Big-M from actual problem data.
        # The default M=1e6 creates extremely weak LP relaxations (e.g. a grid
        # export bound of 500 000 Wh when y=0.5), forcing CBC to explore
        # exponentially more B&B nodes.  A value that just covers the maximum
        # realistic energy flow per slot is ~10 000× smaller and makes the
        # solver ~100× faster for 15-min (192-slot) problems.
        _max_dt = max(ts_data.get("dt") or [900])
        _max_bat_flow = 0.0
        for _bd in evopt_request.get("batteries", []):
            _max_bat_flow = max(
                _max_bat_flow,
                float(_bd.get("c_max", 0)) * _max_dt / 3600,
                float(_bd.get("d_max", 0)) * _max_dt / 3600,
            )
        # Combine both series and find the maximum value across all elements
        all_values = (ts_data.get("gt") or [0.0]) + (ts_data.get("ft") or [0.0])
        _max_energy = max(all_values) if all_values else 0.0

        # Include grid flow energy in tight_M calculation to prevent spurious Infeasible
        # When grid limits are large (e.g., 20kW), the grid flow energy can exceed
        # the Big-M constant if not explicitly included, causing unsatisfiable constraints
        _max_grid_flow = max(
            (self.max_grid_import_w or 0) * _max_dt / 3600,
            (self.max_grid_export_w or 0) * _max_dt / 3600,
        )

        # 2× safety margin so M is never inadvertently binding
        tight_M = max(_max_bat_flow + _max_energy + _max_grid_flow, 100.0) * 2
        _n_slots = len(ts_data.get("dt") or [])
        logger.debug(
            "[OPT-LocalEVopt] Building MILP: T=%d slots, dt=%ds, tight_M=%.0f "
            "(vs default M=1e6, ratio=%.0fx smaller)",
            _n_slots,
            int(_max_dt),
            tight_M,
            1e6 / tight_M if tight_M > 0 else 0,
        )

        return Optimizer(
            strategy=strategy,
            grid=grid,
            batteries=batteries,
            time_series=time_series,
            eta_c=float(evopt_request.get("eta_c", 0.95)),
            eta_d=float(evopt_request.get("eta_d", 0.95)),
            optimizer_settings=settings,
            M=tight_M,
            managed_loads=managed_loads,
            managed_load_budget_w=managed_load_budget_w,
        )

    def _managed_load_configs(self, managed_loads):
        """
        Turn the records the manager produced into solver configs.

        The masks arrive in EOS slot space - 192 slots from local midnight - and the
        solver works in a horizon that starts now, so every per-slot field makes the
        same trip as the price and load series. Getting this wrong does not fail
        loudly: it schedules the right number of hours in the wrong ones.
        """
        configs = []
        for entry in managed_loads or []:
            if not isinstance(entry, dict):
                continue
            entry = self._on_run_anchor(entry)
            try:
                power = float(entry.get("max_power_w", 0) or 0)
                demand = float(entry.get("demand_wh", 0) or 0)
                boost = max(0.0, float(entry.get("boost_wh", 0) or 0))
            except (TypeError, ValueError):
                logger.warning(
                    "[OPT-LocalEVopt] managed load %r has unreadable numbers - skipping",
                    entry.get("id"),
                )
                continue
            store = self._solver_store(entry.get("store"))
            if power <= 0 or (demand <= 0 and boost <= 0 and store is None):
                continue

            mask = entry.get("feasible")
            configs.append(ManagedLoadConfig(
                id=str(entry.get("id", "")),
                demand_wh=demand,
                value_eur_per_wh=float(entry.get("value_eur_per_wh", 0) or 0),
                feasible=(
                    self.to_solver_slots(mask, fill=False) if mask else None
                ),
                max_power_w=power,
                min_runtime_slots=max(1, int(entry.get("min_runtime_slots", 1) or 1)),
                urgent_wh=float(entry.get("urgent_wh", 0) or 0),
                start_cost_eur=float(entry.get("start_cost_eur", 0) or 0),
                start_wear_eur=max(0.0, float(entry.get("start_wear_eur", 0) or 0)),
                start_loss_wh=max(0.0, float(entry.get("start_loss_wh", 0) or 0)),
                max_slots_per_day=max(0, int(entry.get("max_slots_per_day", 0) or 0)),
                day_index=self.to_solver_slots(entry.get("day_index"), fill=-1),
                committed_on_slots=max(0, int(entry.get("committed_on_slots", 0) or 0)),
                already_running=bool(entry.get("already_running", False)),
                committed_off_slots=max(0, int(entry.get("committed_off_slots", 0) or 0)),
                efficiency=self._solver_efficiency(entry.get("efficiency")),
                exclusive_group=str(entry.get("exclusive_group", "") or "").strip(),
                stops_on_handover=bool(entry.get("stops_on_handover", False)),
                store=store,
                power_w=self._solver_power(entry.get("power_w")),
                power_curve=(
                    self._solver_power_curve(entry.get("power_curve"))
                    if store is not None else None
                ),
                boost_wh=boost if store is None else 0.0,
            ))
        if configs:
            logger.debug(
                "[OPT-LocalEVopt] scheduling %d managed load(s): %s",
                len(configs), ", ".join(c.id for c in configs),
            )
        return configs

    # Per-slot record fields and their padding; undescribed slots stay closed.
    _RECORD_SLOT_FIELDS = (("feasible", False), ("efficiency", 1.0), ("day_index", -1))
    # Physical per-slot series: the last value is carried on rather than a fill.
    _RECORD_CARRIED_FIELDS = ("power_w",)
    _STORE_SLOT_FIELDS = ("loss_w_per_k", "ambient_c", "cop", "gain_wh")

    def _on_run_anchor(self, entry):
        """
        *entry* with its per-slot fields counted from this run's midnight.

        The manager stamps its records with the midnight its own cycle counted from.
        For the first minutes of a day that is not this run's: a record from 23:59
        rotated by a 00:03 clock handed the solver yesterday's air temperatures and
        COPs. Re-indexed here, the solver sees the right hours whichever side of
        midnight the record was made. Without an anchor it is taken as on this grid.
        """
        anchor = parse_anchor(entry.get("anchor"))
        if anchor is None:
            return entry
        shift = slots_between(
            anchor, self._calculate_time_parameters()["anchor"], self.time_frame_base
        )
        if shift == 0:
            return entry
        moved = dict(entry)
        for key, fill in self._RECORD_SLOT_FIELDS:
            if moved.get(key):
                moved[key] = reanchor(moved[key], shift, fill)
        for key in self._RECORD_CARRIED_FIELDS:
            values = moved.get(key)
            if values:
                moved[key] = reanchor(values, shift, values[-1])
        curve = moved.get("power_curve")
        if isinstance(curve, dict) and curve.get("base_w"):
            moved["power_curve"] = {
                **curve, "base_w": reanchor(curve["base_w"], shift, curve["base_w"][-1]),
            }
        store = moved.get("store")
        if isinstance(store, dict):
            store = dict(store)
            for key in self._STORE_SLOT_FIELDS:
                values = store.get(key)
                if values:
                    # Carried on, not zeroed: the last air temperature beats 0 C.
                    store[key] = reanchor(values, shift, values[-1])
            moved["store"] = store
        return moved

    def _solver_store(self, store):
        """
        A store planned by temperature, in solver space, or None.

        Its per-slot physics makes the same trip as everything else indexed by slot. A
        store that cannot be read is dropped back to the ordinary demand rather than
        failing the solve: the record still carries its amount.
        """
        if not isinstance(store, dict):
            return None
        try:
            capacity = float(store.get("capacity_wh_per_k") or 0)
            if capacity <= 0:
                return None
            series = {
                key: self.to_solver_slots([float(v) for v in store.get(key) or []])
                for key in ("loss_w_per_k", "ambient_c", "cop", "gain_wh")
            }
            return ThermalStoreConfig(
                capacity_wh_per_k=capacity,
                t_initial=float(store["t_initial"]),
                t_min=float(store["t_min"]),
                t_max=float(store["t_max"]),
                t_target=(
                    float(store["t_target"]) if store.get("t_target") is not None
                    else None
                ),
                **series,
            )
        except (KeyError, TypeError, ValueError):
            logger.warning(
                "[OPT-LocalEVopt] unreadable thermal store - falling back to the "
                "load's energy demand, and where it has none the load is left to "
                "plan itself this cycle"
            )
            return None

    def _solver_power(self, series):
        """A per-slot power series in solver space, or None for a load at its rating."""
        if not series:
            return None
        try:
            values = [float(value) for value in series]
        except (TypeError, ValueError):
            logger.warning("[OPT-LocalEVopt] unreadable power series - planning at the rating")
            return None
        return self.to_solver_slots(values, fill=values[-1])

    def _solver_power_curve(self, curve):
        """
        A load's power curve in solver space, or None.

        Unreadable is not fatal: the per-slot powers the model worked out still go to
        the solver, only without being moved to the temperature it plans.
        """
        if not isinstance(curve, dict) or not curve.get("base_w"):
            return None
        try:
            base = [float(value) for value in curve["base_w"]]
            return PowerCurveConfig(
                base_w=self.to_solver_slots(base, fill=base[-1]),
                store_w_per_k=float(curve.get("store_w_per_k") or 0.0),
                ref_c=float(curve.get("ref_c") or 0.0),
                min_w=float(curve.get("min_w") or 0.0),
                max_w=float(curve.get("max_w") or 0.0),
                cop_factor=[
                    (float(power), float(factor))
                    for power, factor in (curve.get("cop_factor") or [])
                ],
            )
        except (KeyError, TypeError, ValueError):
            logger.warning(
                "[OPT-LocalEVopt] unreadable power curve - planning the load at the "
                "per-slot powers it came with"
            )
            return None

    def _solver_efficiency(self, series):
        """An efficiency series in solver space, or None for a load without one."""
        if not series:
            return None
        try:
            values = [float(value) for value in series]
        except (TypeError, ValueError):
            logger.warning("[OPT-LocalEVopt] unreadable efficiency series - ignoring it")
            return None
        return self.to_solver_slots(values, fill=1.0)

    def _managed_load_cost(self, optimizer, evopt_request, evopt_response,
                           remaining_s):
        """
        What the household actually pays extra for the loads, per Wh.

        Measured against the counterfactual: solve the same horizon again with the
        loads taken out, and take the difference in the household's own economics -
        grid bought, export sold, battery left behind. That is the number the price
        limit is a promise about, and the only one that behaves the way people expect:
        on a sunny day it falls towards the feed-in tariff, because self-consumed sun
        costs the export it gave up, and on a dark one it rises towards the cap.

        The tariff of the hours the load happens to occupy is *not* that number. It
        ignores where the energy came from, so a sunny day reads higher than a dark one
        - which is backwards, and was what the card showed.

        A second solve is affordable here: both together take under a fifth of a second
        on a two-day quarter-hourly horizon. Returns None rather than a wrong figure if
        either solve is not optimal.
        """
        schedules = evopt_response.get("managed_loads") or []
        placed_wh = sum(sum(entry.get("energy", []) or []) for entry in schedules)
        if placed_wh <= 0:
            return None

        try:
            # What is left of the optimization's budget, with a floor: the plan is
            # already settled, and this battery-only solve is fast.
            baseline = self._build_optimizer(
                evopt_request,
                None if remaining_s is None else max(BASELINE_MIN_SECONDS, remaining_s),
                None,
            )
            baseline_response = baseline.solve()
        except Exception:  # pylint: disable=broad-except
            logger.exception("[OPT-LocalEVopt] baseline solve failed - reporting no cost")
            return None
        if str(baseline_response.get("status", "")).lower() != "optimal":
            logger.debug(
                "[OPT-LocalEVopt] baseline solve was %s - reporting no cost",
                baseline_response.get("status"),
            )
            return None

        extra_eur = (
            baseline.get_clean_objective_value() - optimizer.get_clean_objective_value()
        )
        per_wh = extra_eur / placed_wh
        # Shared between the loads by energy. Exact with one, and an allocation with
        # more - their true individual costs are not separable, since two loads
        # competing for the same sunny hour change what each other can have. Measured
        # against leave-one-out solves on a deliberately split pair, the allocation
        # came within 1.4 ct/kWh, because a battery makes energy fungible across the
        # horizon and the marginal costs converge.
        return {
            "total_eur": round(extra_eur, 4),
            "energy_wh": round(placed_wh, 1),
            "eur_per_wh": per_wh,
            "shared": len([e for e in schedules if sum(e.get("energy", []) or []) > 0]) > 1,
        }

    def _managed_load_schedules(self, evopt_response):
        """The solved schedules, back in EOS slot space for everyone downstream."""
        schedules = {}
        for entry in evopt_response.get("managed_loads", []) or []:
            schedules[entry.get("id", "")] = self.from_solver_slots(
                entry.get("energy", [])
            )
        return schedules

    @staticmethod
    def _infeasible_eos_response(evopt_response):
        """Return a safe EOS-format infeasible response dict."""
        return {
            "status": "Infeasible",
            "objective_value": None,
            "limit_violations": evopt_response.get("limit_violations", {}),
            "batteries": [],
            "grid_import": [],
            "grid_export": [],
            "flow_direction": [],
            "grid_import_overshoot": [],
            "grid_export_overshoot": [],
        }

    def _write_debug_file(self, data, filename):
        """Write a debug JSON file next to the existing json/ folder."""
        debug_path = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "..", "json", filename)
        )
        try:
            with open(debug_path, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2, ensure_ascii=False)
        except OSError as exc:
            logger.debug("[OPT-LocalEVopt] Could not write debug file %s: %s", filename, exc)

    def _extend_forecast_with_morning_pv(self, evopt_request):
        """
        Extend time_series.ft (PV forecast) with synthetic morning production
        if forecast ends during nighttime hours.

        Purpose: Prevent optimizer from expensive grid charging at end-of-horizon
        when free morning PV is predictably coming. Teaches the optimizer that
        "after night comes day with PV".

        Args:
            evopt_request: EVopt format request dict

        Returns:
            Modified evopt_request with extended time_series arrays
        """
        ts = evopt_request.get("time_series", {})
        ft = ts.get("ft", [])
        dt = ts.get("dt", [])

        if not ft or not dt:
            return evopt_request

        # Calculate what hour the last forecast slot represents
        now = self._now()
        total_forecast_seconds = sum(dt)
        forecast_hours = total_forecast_seconds / 3600
        forecast_end_hour = int((now.hour + forecast_hours) % 24)

        # Check if forecast ends at night (19:00-05:00)
        is_nighttime_end = 19 <= forecast_end_hour or forecast_end_hour <= 5

        if not is_nighttime_end:
            logger.debug(
                "[OPT-LocalEVopt] Forecast ends during daytime (hour %d) - no extension needed",
                forecast_end_hour
            )
            return evopt_request

        # Check last 6 slots to confirm nighttime (minimal PV)
        last_6_pv = sum(ft[-6:]) if len(ft) >= 6 else sum(ft)
        if last_6_pv > 100:  # More than 100 Wh in last 1.5h = not really nighttime
            logger.debug(
                "[OPT-LocalEVopt] Forecast ends at hour %d but has PV (%.0f Wh) "
                "- no extension needed",
                forecast_end_hour, last_6_pv
            )
            return evopt_request

        # Extract PV capacity from the forecast for scaling the morning pattern
        # ft array contains energy (Wh) per slot, need to convert to power (W)
        # Power (W) = Energy (Wh) / (time_slot_seconds / 3600)
        max_pv_energy_wh = max(ft) if ft else 0.0
        time_slot_hours = self.time_frame_base / 3600.0
        pv_capacity_w = (
            max_pv_energy_wh / time_slot_hours if time_slot_hours > 0 else 0.0
        )

        if pv_capacity_w <= 0:
            logger.warning(
                "[OPT-LocalEVopt] Cannot determine PV capacity (max PV=%.1f Wh/slot) "
                "- skipping forecast extension",
                max_pv_energy_wh
            )
            return evopt_request

        # Generate synthetic morning PV pattern
        extension_hours = 6  # Extend 6 hours into morning (06:00-12:00)
        morning_slots = self._generate_morning_pv_pattern(
            pv_capacity=pv_capacity_w,
            time_frame_base=self.time_frame_base,
            hours=extension_hours
        )

        n_slots_added = len(morning_slots)
        original_slot_count = len(ts["ft"])

        # Extend all time_series arrays consistently
        ts["ft"].extend(morning_slots)

        # For load, prices: repeat last value (conservative assumption)
        last_load = ts["gt"][-1] if ts.get("gt") else 0.0
        last_price_import = ts["p_N"][-1] if ts.get("p_N") else 0.0
        last_price_export = ts["p_E"][-1] if ts.get("p_E") else 0.0

        ts["gt"].extend([last_load] * n_slots_added)
        ts["p_N"].extend([last_price_import] * n_slots_added)
        ts["p_E"].extend([last_price_export] * n_slots_added)
        ts["dt"].extend([self.time_frame_base] * n_slots_added)

        # Extend battery arrays (p_demand, s_goal) with zeros
        for bat in evopt_request.get("batteries", []):
            if "p_demand" in bat and isinstance(bat["p_demand"], list):
                bat["p_demand"].extend([0.0] * n_slots_added)
            if "s_goal" in bat and isinstance(bat["s_goal"], list):
                bat["s_goal"].extend([0.0] * n_slots_added)

        logger.info(
            "[OPT-LocalEVopt] Smart forecast extension: Added %d synthetic morning "
            "slots (06:00-12:00 pattern) to teach optimizer about cyclical "
            "day/night. Forecast extended from %d to %d slots. PV capacity: %.0f W",
            n_slots_added, original_slot_count, len(ts["ft"]), pv_capacity_w
        )

        return evopt_request

    def _generate_morning_pv_pattern(self, pv_capacity, time_frame_base, hours):
        """
        Generate conservative morning PV ramp pattern.

        Based on the existing fallback pattern in pv_interface.py,
        uses a conservative 10-50% ramp from 06:00 to 12:00.

        Args:
            pv_capacity: Peak PV power capacity in Watts
            time_frame_base: Time slot duration in seconds (900 or 3600)
            hours: Number of hours to generate (typically 6)

        Returns:
            list: PV energy values in Wh per slot
        """
        slots_per_hour = 3600 // time_frame_base
        total_slots = hours * slots_per_hour

        # Conservative morning ramp pattern (matches pv_interface.py fallback)
        # 06:00=10%, 07:00=20%, 08:00=30%, 09:00=40%, 10:00=50%, 11:00=50%
        hourly_pattern = [0.1, 0.2, 0.3, 0.4, 0.5, 0.5]

        pattern = []
        for hour_idx in range(hours):
            # Get the percentage factor for this hour
            if hour_idx < len(hourly_pattern):
                factor = hourly_pattern[hour_idx]
            else:
                factor = 0.5

            # Power (W) * time (s) / 3600 = Energy (Wh)
            power_w = pv_capacity * factor
            energy_wh = power_w * time_frame_base / 3600

            # Repeat for all slots in this hour
            pattern.extend([energy_wh] * slots_per_hour)

        return pattern[:total_slots]
