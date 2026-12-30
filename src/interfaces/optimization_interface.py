"""
optimization_interface.py
This module provides the OptimizationInterface class, which serves as the main abstraction layer
for interacting with different optimization backends. It accepts and returns requests and responses
in the EOS format, handles backend selection, and delegates transformation logic to the selected
backend. The interface also manages control data, home appliance scheduling, and calculates the next
optimal run time for the optimization process.
Classes:
    OptimizationInterface: Abstraction for optimization backends supporting EOS-format requests and
    responses.
Usage:
    Instantiate OptimizationInterface with configuration and timezone, then use its methods to
    perform optimization, retrieve control data, and manage scheduling.
Example:
    interface = OptimizationInterface(config, timezone)
    response, avg_runtime = interface.optimize(eos_request)
"""

import logging
from datetime import datetime, timedelta

try:  # running from src/ — src/ is on sys.path
    from timeseries_grid import local_midnight
    from input_readiness import describe, empty_series_in_request
except ImportError:  # imported as src.interfaces (tests)
    from ..timeseries_grid import local_midnight
    from ..input_readiness import describe, empty_series_in_request

from .optimization_backends.optimization_backend_eos import EOSBackend
from .optimization_backends.optimization_backend_evopt import EVOptBackend
from .optimization_backends.optimization_backend_local_evopt import (
    DEFAULT_TERMINAL_SOC_VALUE,
    LocalEVOptBackend,
)

logger = logging.getLogger("__main__")

#: How many seconds before a slot boundary the quarter-aligned run is timed to
#: finish. Runtimes scatter around their average, so a run timed to finish on
#: the boundary usually finished just after it: for that moment the previous
#: run's entry applied and the inverter was written twice. Finished early, the
#: running slot keeps its values (examine_response_to_control_data) and the new
#: entry is ready on the boundary. Below the EOS backend's
#: PLAN_AHEAD_MARGIN_SECONDS, so the run is still planned from the next hour.
#: In a week of an EOS server setup, 4 of 1621 runs took more than 20 s longer
#: than their average.
ALIGNED_RUN_LEAD_SECONDS = 20


def _shift_left(series, slots):
    """*series* moved back by *slots*, padded with zeros so its length is kept."""
    if not isinstance(series, list) or slots <= 0:
        return series
    return series[slots:] + [0] * min(slots, len(series))


def _align_result(result, offset):
    """
    Start every ``result`` series at the current slot, in place.

    *offset* is how far the current slot lies past the series' first slot: the
    slots that ended while the run was out are dropped, and a run that finished
    just before the slot it was planned from is padded at the front.
    """
    if not offset or not isinstance(result, dict):
        return
    for key, series in result.items():
        if isinstance(series, list):
            result[key] = series[offset:] if offset > 0 else [0.0] * (-offset) + series


class OptimizationInterface:
    """
    Main abstraction for optimization backends.
    Accepts and returns EOS-format requests/responses.
    Handles backend selection and delegates all transformation logic to the backend.
    """

    def __init__(
        self,
        config,
        time_frame_base,
        timezone,
        inverter_max_grid_charge_rate_w=None,
        inverter_max_pv_charge_rate_w=None,
    ):
        self.eos_source = config.get("source", "eos_server")
        self.base_url = (
            f"http://{config.get('server', '192.168.1.1')}:{config.get('port', 8503)}"
        )
        self.time_frame_base = time_frame_base
        self.time_zone = timezone
        self.config = config  # Store config for accessing optimization settings

        # Store hot-reloadable optimizer settings as instance attributes
        self.timeout = config.get("timeout", 180)
        self.dyn_override_discharge_allowed = config.get(
            "dyn_override_discharge_allowed_pv_greater_load", False
        )
        self.pv_battery_charge_control_enabled = config.get(
            "pv_battery_charge_control_enabled", False
        )
        # What the EVopt plans may do with the grid (see apply_grid_permissions).
        self.battery_charge_from_grid = config.get("battery_charge_from_grid", True)
        self.battery_discharge_to_grid = config.get("battery_discharge_to_grid", False)
        # Set by the scheduler before each run: the inverter can be replaced while
        # the application runs (the display-only fallback), so it is asked anew.
        self.inverter_supports_force_discharge = False
        self._discharge_gate_warned = False

        # Store inverter limits for smart defaults (used if grid limits are 0/not set)
        self.inverter_max_grid_charge_rate_w = inverter_max_grid_charge_rate_w or 5000
        self.inverter_max_pv_charge_rate_w = inverter_max_pv_charge_rate_w or 5000

        if self.eos_source == "local_evopt":
            # Parse local_evopt-specific settings; 0 means "not set" for int fields
            _num_threads = config.get("local_evopt_num_threads") or None
            _time_limit = config.get("local_evopt_time_limit") or None
            _max_imp = config.get("local_evopt_max_grid_import_w") or 0
            _max_exp = config.get("local_evopt_max_grid_export_w") or 0

            # Import: 0 means no limit. The grid charge rate used to stand in here,
            # but as an import limit it capped the whole house - load peaks and
            # managed loads included - at the inverter's charge rate. The solver
            # now bounds grid charging with that rate directly (max_grid_charge_w).
            _max_imp = _max_imp if _max_imp > 0 else None
            # Export: 0 still falls back to the inverter limit.
            if not _max_exp or _max_exp <= 0:
                _max_exp = self.inverter_max_pv_charge_rate_w
            # Extract strategies to comply with line length limits
            _charging_strat = config.get(
                "local_evopt_charging_strategy", "charge_before_export"
            )
            _discharging_strat = config.get(
                "local_evopt_discharging_strategy", "discharge_before_import"
            )
            _terminal_soc_value = config.get(
                "local_evopt_terminal_soc_value", DEFAULT_TERMINAL_SOC_VALUE
            )
            self.backend = LocalEVOptBackend(
                time_frame_base=self.time_frame_base,
                time_zone=self.time_zone,
                num_threads=_num_threads,
                time_limit=_time_limit,
                charging_strategy=_charging_strat,
                discharging_strategy=_discharging_strat,
                emergency_reserve_pct=config.get(
                    "local_evopt_emergency_reserve_pct", 0
                ),
                terminal_soc_value=_terminal_soc_value,
                max_grid_import_w=_max_imp,
                max_grid_export_w=_max_exp,
                # The raw setting, not the attribute: its "or 5000" would turn an
                # explicit 0 into a limit.
                max_grid_charge_w=inverter_max_grid_charge_rate_w,
                plan_stability_weight=config.get(
                    "local_evopt_plan_stability_weight", 0.25
                ),
                plan_stability_scope=config.get(
                    "local_evopt_plan_stability_scope", "managed_loads"
                ),
            )
            self.backend_type = "local_evopt"
            logger.info(
                "[OPTIMIZATION] Using Local EVopt backend (built-in MILP, no external server)"
            )
        elif self.eos_source == "evopt":
            # Smart defaults: if grid limits are 0 (not configured), use inverter limits
            # Experts can override with explicit values > 0
            _max_imp = config.get("external_evopt_max_grid_import_w") or 0
            _max_exp = config.get("external_evopt_max_grid_export_w") or 0

            # Use inverter limits as defaults if grid limits not explicitly configured
            # (0 means not set by the user)
            if not _max_imp or _max_imp <= 0:
                _max_imp = self.inverter_max_grid_charge_rate_w
            if not _max_exp or _max_exp <= 0:
                _max_exp = self.inverter_max_pv_charge_rate_w

            self.backend = EVOptBackend(
                self.base_url, self.time_frame_base, self.time_zone,
                max_grid_import_w=_max_imp,
                max_grid_export_w=_max_exp,
                terminal_soc_value=config.get(
                    "external_evopt_terminal_soc_value", DEFAULT_TERMINAL_SOC_VALUE
                ),
            )
            self.backend_type = "evopt"
            logger.info("[OPTIMIZATION] Using EVopt backend")
        elif self.eos_source == "eos_server":
            self.backend = EOSBackend(
                self.base_url, self.time_frame_base, self.time_zone
            )
            self.backend_type = "eos_server"
            logger.info("[OPTIMIZATION] Using EOS Server backend")
        else:
            raise ValueError(f"Unknown backend source: {self.eos_source}")

        self.last_start_solution = None
        self.home_appliance_released = False
        self.home_appliance_start_hour = None
        self.last_eos_request = None  # Store last request for dynamic override logic
        # The local midnight the last applied response is counted from; None until
        # the first one. See rebase_response.
        self.plan_anchor = None
        self.last_control_data = [
            {
                "ac_charge_demand": 0,
                "dc_charge_demand": 0,
                "discharge_allowed": False,
                # The ac_charge convention (slot energy against the battery limit
                # for an hour); 0 where the plan does not feed battery energy into
                # the grid, and for the EOS backends.
                "discharge_to_grid_demand": 0,
                "discharge_to_grid_export_demand": 0,
                "dyn_override_active": False,
                "error": False,
                "hour": -1,
                "slot": -1,
                # None until the first optimization response; the control loop
                # reads that as "still starting up" and stays quiet.
                "valid_from": None,
                "valid_until": None,
            },
            {
                "ac_charge_demand": 0,
                "dc_charge_demand": 0,
                "discharge_allowed": False,
                # The ac_charge convention (slot energy against the battery limit
                # for an hour); 0 where the plan does not feed battery energy into
                # the grid, and for the EOS backends.
                "discharge_to_grid_demand": 0,
                "discharge_to_grid_export_demand": 0,
                "dyn_override_active": False,
                "error": False,
                "hour": -1,
                "slot": -1,
                # None until the first optimization response; the control loop
                # reads that as "still starting up" and stays quiet.
                "valid_from": None,
                "valid_until": None,
            },
        ]

    @property
    def schedules_managed_loads(self):
        """
        Whether the backend can place contingent loads itself.

        Read through to the backend rather than declared here: this class is a facade
        over three of them and only the in-process solver can do it. Answering for
        them from out here would mean remembering to update two places.
        """
        return bool(getattr(self.backend, "schedules_managed_loads", False))

    @property
    def places_home_appliance(self):
        """
        Whether the backend places the Additional Load and reports where.

        Read through to the backend for the same reason as above. Defaults to False -
        the conservative answer, because a backend that does not place it and is
        assumed to leaves the appliance subtracted from the household profile with
        nothing adding it back, and the energy simply disappears.
        """
        return bool(getattr(self.backend, "places_home_appliance", False))

    @property
    def plans_charging_curve(self):
        """
        Whether the backend plans with the battery's charging curve slot by slot.

        Only the in-process solver can: EOS and EVopt take one charge limit for the
        whole horizon, so they are sent the fixed maximum instead.
        """
        return bool(getattr(self.backend, "plans_charging_curve", False))

    def set_scheduler_interval(self, seconds):
        """
        Tell the backend how often it is run.

        Only the in-process solver uses it: it caps its solve time at a share of the
        interval, so a plan arrives before the next run is due. The external backends
        are bounded by the request timeout alone.
        """
        if hasattr(self.backend, "scheduler_interval"):
            self.backend.scheduler_interval = seconds

    # pylint: disable-next=too-many-arguments
    def optimize(self, eos_request, timeout=None, managed_loads=None,
                 managed_load_budget_w=0.0, charge_power_limit=None, *, run_now=None):
        """
        Main entry point for optimization.
        Accepts EOS-format request, returns EOS-format response.
        If timeout is not provided, uses the configured timeout value.

        *managed_loads* are contingent loads for the backend to schedule, and only
        reach one that says it can - they are passed beside the request rather than
        inside it because that dict is posted verbatim to an EOS server, which
        validates what it is sent. *managed_load_budget_w* travels the same way: it
        belongs to the installation rather than to any one load.

        *charge_power_limit* is the charging curve (``soc_percent -> W``) and reaches
        only a backend that plans with it; the others get the fixed limit inside the
        request.

        *run_now* is the instant the request was built for. The backend counts every
        slot of the run from it, and reports the grid it used as ``plan_anchor`` and
        ``plan_slot`` - see ``rebase_response``.
        """
        if timeout is None:
            timeout = self.timeout
        # No backend may be handed an empty series: the EOS server rejects the
        # request, EVopt plans with zeros - for the PV forecast a day without sun.
        # The run loop waits for its inputs before it builds a request; this is the
        # net for every other way a request could arrive here.
        empty = empty_series_in_request(eos_request)
        if empty:
            logger.error(
                "[OPTIMIZATION] Request not sent - no data for: %s", describe(empty)
            )
            return {"error": f"missing input data: {describe(empty)}"}, None
        self.last_eos_request = eos_request  # Store for dynamic override logic
        extra = {}
        if managed_loads is not None and self.schedules_managed_loads:
            extra["managed_loads"] = managed_loads
            extra["managed_load_budget_w"] = managed_load_budget_w
        if charge_power_limit is not None and self.plans_charging_curve:
            extra["charge_power_limit"] = charge_power_limit
        if run_now is not None:
            extra["now"] = run_now
        self.apply_grid_permissions()
        eos_response, avg_runtime = self.backend.optimize(eos_request, timeout, **extra)
        return eos_response, avg_runtime

    def apply_grid_permissions(self):
        """
        Hand the backend what its plan may do with the grid.

        The EVopt backends plan grid charging and battery feed-in as separate
        decisions; the EOS server plans battery feed-in on builds that can (see
        ``supports_battery_feed_in``) and has no grid-charging switch.
        Discharging into the grid reaches the plan only where the inverter can
        force a discharge - elsewhere the plan would sell energy the battery never
        delivers. A setting that cannot take effect is reported once.
        """
        if not hasattr(self.backend, "battery_discharge_to_grid"):
            return
        wanted = bool(getattr(self, "battery_discharge_to_grid", False))
        supported = bool(getattr(self, "inverter_supports_force_discharge", False))
        self.backend.battery_charge_from_grid = bool(
            getattr(self, "battery_charge_from_grid", True)
        )
        self.backend.battery_discharge_to_grid = wanted and supported
        if wanted and not supported:
            if not getattr(self, "_discharge_gate_warned", False):
                logger.warning(
                    "[OPTIMIZATION] 'Discharge battery to grid' is on, but this"
                    " inverter cannot force a discharge - the plan keeps the"
                    " battery for the house"
                )
                self._discharge_gate_warned = True
        else:
            self._discharge_gate_warned = False

    def rebase_response(self, response, now=None):
        """
        Put a response on the grid of the moment it is applied, in place.

        A run is asked for at one instant and answered at another, and the
        scheduler times it to finish on a slot boundary - so the two regularly lie
        in different slots, and once a night on different days. The backend lays
        its arrays on the grid of the request and says which one:
        ``plan_anchor`` (that local midnight) and ``plan_slot`` (where
        ``result[0]`` sits on it). Everything downstream - the control data, the
        chart, MQTT, the schedule - reads a response as "midnight-anchored arrays
        counted from today's midnight, ``result`` starting at the current slot",
        and ``anchor``/``current_slot`` say which midnight and slot that is.

        This is the one place that makes that true:

        - after midnight, every midnight-anchored array moves back by the length
          of the day that ended (yesterday's slot 24 is today's slot 0), and so do
          ``washingstart``, the managed-load schedules and the request's ``ems``
          series the response is drawn against;
        - ``result`` loses the slots that ended while the run was out, or - for a
          run that finishes just before the slot it was planned from - is padded
          at the front until it reaches the current slot.

        A response without ``plan_anchor`` (an error, an older backend) is left
        as it is and only stamped with ``anchor``/``current_slot``.
        """
        now = now or datetime.now(self.time_zone)
        anchor = local_midnight(self.time_zone, now)
        current_slot = int((now - anchor).total_seconds()) // self.time_frame_base
        if not isinstance(response, dict):
            return response
        response["anchor"] = anchor.isoformat()
        response["current_slot"] = current_slot
        if "error" in response:
            return response
        self.plan_anchor = anchor

        plan_anchor = response.get("plan_anchor")
        plan_slot = response.get("plan_slot")
        if plan_anchor is None or not isinstance(plan_slot, int):
            return response
        try:
            shift = int(
                (anchor - datetime.fromisoformat(plan_anchor)).total_seconds()
            ) // self.time_frame_base
        except (TypeError, ValueError):
            logger.warning("[OPTIMIZATION] Unreadable plan_anchor %r - response not rebased",
                           plan_anchor)
            return response

        if shift:
            self._move_back_a_day(response, shift)
        _align_result(response.get("result"), current_slot - (plan_slot - shift))
        return response

    def _move_back_a_day(self, response, shift):
        """
        Move every midnight-anchored series back by *shift* slots, in place.

        *shift* is the length of the day that ended, in slots: yesterday's slot
        24 (or 25 after an autumn transition) is today's slot 0.
        """
        for container, keys in (
            (
                response,
                (
                    "ac_charge",
                    "dc_charge",
                    "discharge_allowed",
                    "discharge_to_grid",
                    "discharge_to_grid_export",
                ),
            ),
            (response.get("eauto_obj"), ("charge_array", "discharge_array")),
            (response.get("managed_loads"), None),
            ((self.last_eos_request or {}).get("ems"), None),
        ):
            if not isinstance(container, dict):
                continue
            for key in keys or list(container):
                if isinstance(container.get(key), list):
                    container[key] = _shift_left(container[key], shift)
        start = response.get("washingstart")
        if isinstance(start, int) and not isinstance(start, bool):
            # A start in the day that ended is no start any more.
            response["washingstart"] = start - shift if start >= shift else None
        logger.info(
            "[OPTIMIZATION] Response planned before midnight - moved back by %d slots",
            shift,
        )

    def get_plan_anchor(self):
        """The local midnight the last applied response counts from, or None."""
        return self.plan_anchor

    def examine_response_to_control_data(self, optimized_response_in):
        """
        Examines the optimized response data for control parameters.

        Returns the tuple of _extract_control_data. A run timed to end on a slot
        boundary is planned from the slot after it (EOSBackend._plan_start).
        Should it end a few seconds early, its plan has nothing for the slot
        still running - EOS zeroes everything before start_hour - so that slot
        keeps what the previous run decided.

        The kept values are also written back into the response's arrays, which
        the chart, the MQTT plan series and optimize_response.json are built
        from: otherwise they show "nothing to do" for a slot that is still
        being charged.
        """
        previous = dict(self.last_control_data[0])
        result = self._extract_control_data(optimized_response_in)
        current = self.last_control_data[0]
        plan_start = optimized_response_in.get("plan_start")
        if (
            plan_start is None
            or current["valid_until"] != datetime.fromisoformat(plan_start)
            or current["valid_from"] != previous["valid_from"]
        ):
            return result
        previous.pop("dyn_override_allowed_array", None)
        current.update(previous)
        slot = previous["slot"]
        for key, value in (
            ("ac_charge", previous["ac_charge_demand"]),
            ("dc_charge", previous["dc_charge_demand"]),
            ("discharge_allowed", int(bool(previous["discharge_allowed"]))),
            ("discharge_to_grid", previous["discharge_to_grid_demand"]),
            ("discharge_to_grid_export", previous["discharge_to_grid_export_demand"]),
        ):
            series = optimized_response_in.get(key)
            if isinstance(series, list) and 0 <= slot < len(series):
                series[slot] = value
        upcoming = self.last_control_data[1]
        logger.info(
            "[CHARGE_DEMAND] Run ended before the slot it was planned from (%s):"
            " %s keeps ac=%.3f dc=%.3f discharge=%s from the previous run;"
            " %s from this plan ac=%.3f",
            plan_start,
            previous["valid_from"].strftime("%H:%M"),
            previous["ac_charge_demand"],
            previous["dc_charge_demand"],
            bool(previous["discharge_allowed"]),
            upcoming["valid_from"].strftime("%H:%M"),
            upcoming["ac_charge_demand"],
        )
        return (
            previous["ac_charge_demand"],
            previous["dc_charge_demand"],
            bool(previous["discharge_allowed"]),
            *result[3:],
        )

    def _extract_control_data(self, optimized_response_in):
        """
        Examines the optimized response data for control parameters.

        Returns tuple: (ac_charge, dc_charge, discharge_allowed, response_error, dyn_override_array)
            - ac_charge (float): AC charge demand as relative value
            - dc_charge (float): DC charge demand as relative value
            - discharge_allowed (bool): Whether discharge is allowed (may include dynamic override)
            - response_error (bool): Whether an error occurred during processing
            - dyn_override_array (list[bool]): Dynamic override state for each time slot (PV > Load condition)
        """
        # current_hour = datetime.now(self.time_zone).hour
        # ac_charge_demand_relative = None
        # dc_charge_demand_relative = None
        # discharge_allowed = None
        # response_error = False

        # if "ac_charge" in optimized_response_in:
        #     ac_charge_demand_relative = optimized_response_in["ac_charge"]
        #     self.last_control_data[0]["ac_charge_demand"] = ac_charge_demand_relative[
        #         current_hour
        #     ]
        #     self.last_control_data[1]["ac_charge_demand"] = ac_charge_demand_relative[
        #         current_hour + 1 if current_hour < 23 else 0
        #     ]
        #     ac_charge_demand_relative = ac_charge_demand_relative[current_hour]
        #     logger.debug(
        #         "[OPTIMIZATION] AC charge demand for current hour %s:00 -> %s %%",
        #         current_hour,
        #         ac_charge_demand_relative * 100,
        #     )
        # if "dc_charge" in optimized_response_in:
        #     dc_charge_demand_relative = optimized_response_in["dc_charge"]
        #     self.last_control_data[0]["dc_charge_demand"] = dc_charge_demand_relative[
        #         current_hour
        #     ]
        #     self.last_control_data[1]["dc_charge_demand"] = dc_charge_demand_relative[
        #         current_hour + 1 if current_hour < 23 else 0
        #     ]
        #     dc_charge_demand_relative = dc_charge_demand_relative[current_hour]
        #     logger.debug(
        #         "[OPTIMIZATION] DC charge demand for current hour %s:00 -> %s %%",
        #         current_hour,
        #         dc_charge_demand_relative * 100,
        #     )
        # if "discharge_allowed" in optimized_response_in:
        #     discharge_allowed = optimized_response_in["discharge_allowed"]
        #     self.last_control_data[0]["discharge_allowed"] = discharge_allowed[
        #         current_hour
        #     ]
        #     self.last_control_data[1]["discharge_allowed"] = discharge_allowed[
        #         current_hour + 1 if current_hour < 23 else 0
        #     ]
        #     discharge_allowed = bool(discharge_allowed[current_hour])
        #     logger.debug(
        #         "[OPTIMIZATION] Discharge allowed for current hour %s:00 %s",
        #         current_hour,
        #         discharge_allowed,
        #     )

        now = datetime.now(self.time_zone)
        # The current step counts absolute time since true local midnight: the
        # arrays it indexes are midnight-anchored, and the wall clock sits one
        # slot off against them for ~21 hours after each DST transition.
        today_midnight = local_midnight(self.time_zone, now)
        current_step = int(
            (now - today_midnight).total_seconds()
        ) // self.time_frame_base
        # astimezone() re-normalizes the pytz offset: midnight + 16 h on the
        # 25-hour day is 15:00 CET, not a 16:00 stamped with the stale offset.
        current_step_time = (
            today_midnight + timedelta(seconds=current_step * self.time_frame_base)
        ).astimezone(self.time_zone)

        next_step = (
            current_step + 1
            if current_step
            < len(optimized_response_in.get("discharge_allowed", [])) - 1
            else 0
        )
        # next_step indexes the 48-hour array, so on a normal day it never
        # wraps - current_step only reaches 23 (or 95). The wrap exists for the
        # very last slot of the horizon, where there is no successor.

        ac_charge_demand_relative = None
        dc_charge_demand_relative = None
        discharge_allowed = None
        dyn_override_allowed_array = []  # Array to store override states for all slots
        response_error = False

        if "ac_charge" in optimized_response_in:
            ac_charge = optimized_response_in["ac_charge"]
            self.last_control_data[0]["ac_charge_demand"] = ac_charge[current_step]
            self.last_control_data[1]["ac_charge_demand"] = ac_charge[next_step]
            ac_charge_demand_relative = ac_charge[current_step]
            logger.info(
                "[CHARGE_DEMAND] Optimizer response extraction: ac_charge[step=%d] = %.3f (%.1f%%) "
                "(time=%s, next_step=%d with value=%.3f)",
                current_step,
                ac_charge_demand_relative,
                ac_charge_demand_relative * 100,
                current_step_time.strftime("%Y-%m-%d %H:%M"),
                next_step,
                ac_charge[next_step],
            )
            logger.debug(
                "[OPTIMIZATION] AC charge demand for current step %s (%s) -> %s %%",
                current_step,
                current_step_time.strftime("%Y-%m-%d %H:%M"),
                ac_charge_demand_relative * 100,
            )
        if "dc_charge" in optimized_response_in:
            dc_charge = optimized_response_in["dc_charge"]
            self.last_control_data[0]["dc_charge_demand"] = dc_charge[current_step]
            self.last_control_data[1]["dc_charge_demand"] = dc_charge[next_step]
            dc_charge_demand_relative = dc_charge[current_step]
            logger.debug(
                "[OPTIMIZATION] DC charge demand for current step %s (%s) -> %s %%",
                current_step,
                current_step_time.strftime("%Y-%m-%d %H:%M"),
                dc_charge_demand_relative * 100,
            )
        # Battery feed-in (EVopt backends only): read like the others, 0 where the
        # response has no such series.
        for key, field in (
            ("discharge_to_grid", "discharge_to_grid_demand"),
            ("discharge_to_grid_export", "discharge_to_grid_export_demand"),
        ):
            series = optimized_response_in.get(key)
            if not isinstance(series, list):
                series = []
            for entry, step in ((0, current_step), (1, next_step)):
                self.last_control_data[entry][field] = (
                    float(series[step]) if 0 <= step < len(series) else 0
                )
        if self.last_control_data[0]["discharge_to_grid_demand"]:
            logger.info(
                "[OPTIMIZATION] Discharge to grid for current step %s (%s): %.1f%%"
                " of the discharge limit (export %.1f%%)",
                current_step,
                current_step_time.strftime("%Y-%m-%d %H:%M"),
                self.last_control_data[0]["discharge_to_grid_demand"] * 100,
                self.last_control_data[0]["discharge_to_grid_export_demand"] * 100,
            )
        if "discharge_allowed" in optimized_response_in:
            discharge_allowed_arr = optimized_response_in["discharge_allowed"]
            self.last_control_data[0]["discharge_allowed"] = discharge_allowed_arr[
                current_step
            ]
            self.last_control_data[1]["discharge_allowed"] = discharge_allowed_arr[
                next_step
            ]
            discharge_allowed = bool(discharge_allowed_arr[current_step])
            logger.debug(
                "[OPTIMIZATION] Discharge allowed for current step %s (%s): %s",
                current_step,
                current_step_time.strftime("%Y-%m-%d %H:%M"),
                discharge_allowed,
            )

            # Dynamic override: Calculate for ALL slots if configured and request data available
            # NOTE: Dynamic override priority is enforced at the state determination stage.
            # Manual override (if active) takes precedence over dynamic override.
            # BaseControl.__set_current_overall_state() checks manual override FIRST and returns
            # early if active, ensuring manual override always wins regardless of dynamic override state.
            dyn_override_enabled = self.dyn_override_discharge_allowed
            dyn_override_active = False

            # Initialize array with all False - will be updated for overridden slots
            dyn_override_allowed_array = [False] * len(discharge_allowed_arr)

            if dyn_override_enabled and self.last_eos_request:
                try:
                    ems_data = self.last_eos_request.get("ems", {})
                    pv_prognose = ems_data.get("pv_prognose_wh", [])
                    gesamtlast = ems_data.get("gesamtlast", [])
                    managed_schedules = optimized_response_in.get(
                        "managed_loads", {}
                    )
                    if not isinstance(managed_schedules, dict):
                        managed_schedules = {}

                    if pv_prognose and gesamtlast:
                        # Check all slots for potential overrides
                        for slot_idx in range(
                            min(
                                len(pv_prognose),
                                len(gesamtlast),
                                len(discharge_allowed_arr),
                            )
                        ):
                            pv_forecast = pv_prognose[slot_idx]
                            # The optimizer schedules these separately from
                            # gesamtlast, so include them when checking for PV surplus.
                            managed_draw = sum(
                                float(schedule[slot_idx] or 0)
                                for schedule in managed_schedules.values()
                                if isinstance(schedule, list)
                                and slot_idx < len(schedule)
                            )
                            load_forecast = gesamtlast[slot_idx] + managed_draw

                            # Override applies if: PV > Load AND optimizer said no discharge
                            # BUT NOT if AC charging is requested (grid charging takes precedence)
                            ac_charge_at_slot = (
                                optimized_response_in.get(
                                    "ac_charge", [None] * len(discharge_allowed_arr)
                                )[slot_idx]
                                if slot_idx
                                < len(optimized_response_in.get("ac_charge", []))
                                else 0
                            )
                            if (
                                pv_forecast > load_forecast
                                and not discharge_allowed_arr[slot_idx]
                                and (
                                    ac_charge_at_slot is None or ac_charge_at_slot <= 0
                                )
                            ):
                                dyn_override_allowed_array[slot_idx] = True

                                # Log for current slot
                                if slot_idx == current_step:
                                    dyn_override_active = True
                                    logger.info(
                                        "[OPTIMIZATION] Dynamic PV>Load override ACTIVATED for "
                                        "step %s (%s): PV=%.0f Wh > Load=%.0f Wh "
                                        "(managed loads %.0f Wh) "
                                        "- discharge allowed overridden to TRUE",
                                        slot_idx,
                                        (
                                            today_midnight
                                            + timedelta(
                                                seconds=slot_idx * self.time_frame_base
                                            )
                                        ).strftime("%Y-%m-%d %H:%M"),
                                        pv_forecast,
                                        load_forecast,
                                        managed_draw,
                                    )
                except (KeyError, IndexError, TypeError, ValueError) as e:
                    logger.warning(
                        "[OPTIMIZATION] Error calculating dynamic override array: %s",
                        str(e),
                    )

            # Update the stored discharge_allowed value with the override result for current slot
            # NOTE: Even if override is applied here, AC charging takes final precedence in
            # BaseControl.__set_current_overall_state() which checks ac_charge_demand FIRST
            if dyn_override_allowed_array and current_step < len(
                dyn_override_allowed_array
            ):
                if dyn_override_allowed_array[current_step]:
                    discharge_allowed = True
                    dyn_override_active = True

            self.last_control_data[0]["discharge_allowed"] = discharge_allowed
            # Store the dynamic override state for later use (e.g., in web UI)
            self.last_control_data[0]["dyn_override_active"] = dyn_override_active

            # The control loop switches to entry 1 at the slot boundary, which can
            # be minutes before the next run refreshes entry 0. Carry the override
            # into it, or the plain optimizer value reaches the inverter meanwhile.
            next_override_active = next_step < len(
                dyn_override_allowed_array
            ) and bool(dyn_override_allowed_array[next_step])
            if next_override_active:
                self.last_control_data[1]["discharge_allowed"] = True
            self.last_control_data[1]["dyn_override_active"] = next_override_active
            # Store the array of override states for all slots
            self.last_control_data[0][
                "dyn_override_allowed_array"
            ] = dyn_override_allowed_array

        # EOS 0.4 sends the key with null when it has no warm start for the next run,
        # so the value is checked, not just the key (#430).
        start_solution = optimized_response_in.get("start_solution")
        if start_solution and len(start_solution) > 1:
            self.set_last_start_solution(start_solution)

        # Whether the run produced a plan is told by its control arrays. The start
        # solution stood in for them, which held while every backend sent one; EOS
        # 0.4 answers a good plan with start_solution null, and every run would have
        # been flagged and skipped by the control loop.
        if not all(
            isinstance(optimized_response_in.get(key), list)
            for key in ("ac_charge", "dc_charge", "discharge_allowed")
        ):
            logger.error("[OPTIMIZATION] No control data in optimized response")
            response_error = True

        # A bool, as the control loop tests it: stored as int(True) it read 1, which
        # `is not True` let through, and a failed run was applied as 0/0/False.
        self.last_control_data[0]["error"] = bool(response_error)
        self.last_control_data[1]["error"] = bool(response_error)
        # The slot label is what the fast control loop matches against; "hour"
        # stays as a wall-clock mirror for anything external still reading it.
        next_step_time = (
            today_midnight + timedelta(seconds=next_step * self.time_frame_base)
        ).astimezone(self.time_zone)
        self.last_control_data[0]["slot"] = current_step
        self.last_control_data[1]["slot"] = next_step
        self.last_control_data[0]["hour"] = current_step_time.hour
        self.last_control_data[1]["hour"] = next_step_time.hour
        # The instants these two entries actually describe. The fast control
        # loop matches on these, not on the slot label.
        #
        # A slot number is only meaningful against the midnight it was counted
        # from. An optimization at 23:40 labels its two entries 23 and 24; at
        # 00:00 the loop recounts against the NEW midnight and gets 0, which
        # matches neither - so it took the skip branch and logged a warning
        # once a second until the next optimization run. Entry 1 held exactly
        # the right data all along: slot 24 of yesterday's array IS 00:00
        # today, and as an absolute instant it says so.
        self.last_control_data[0]["valid_from"] = current_step_time
        self.last_control_data[1]["valid_from"] = next_step_time
        self.last_control_data[0]["valid_until"] = current_step_time + timedelta(
            seconds=self.time_frame_base
        )
        self.last_control_data[1]["valid_until"] = next_step_time + timedelta(
            seconds=self.time_frame_base
        )

        if "washingstart" in optimized_response_in:
            self.home_appliance_start_hour = optimized_response_in["washingstart"]
            # washingstart indexes the hourly midnight-anchored arrays, so it is
            # compared against the absolute hour slot, not the wall clock.
            current_hour_slot = int((now - today_midnight).total_seconds()) // 3600
            self.home_appliance_released = (
                self.home_appliance_start_hour == current_hour_slot
            )
            logger.debug(
                "[OPTIMIZATION] Home appliance - current hour slot %s - start slot %s"
                " - is Released: %s",
                current_hour_slot,
                self.home_appliance_start_hour,
                self.home_appliance_released,
            )

        return (
            ac_charge_demand_relative,
            dc_charge_demand_relative,
            discharge_allowed,
            response_error,
            dyn_override_allowed_array,
        )

    def set_last_start_solution(self, last_start_solution):
        """
        Sets the last start solution for the optimization process.

        Args:
            last_start_solution: The solution to be stored as the last start solution.
        """
        self.last_start_solution = last_start_solution

    def get_last_start_solution(self):
        """
        Returns the last start solution used in the optimization process.

        Returns:
            Any: The last start solution stored in the instance.
        """
        return self.last_start_solution

    def get_last_control_data(self):
        """
        Retrieve the most recent control data.

        Returns:
            Any: The last control data stored in the instance.
        """
        return self.last_control_data

    def get_home_appliance_released(self):
        """
        Returns the value of the home_appliance_released attribute.

        Returns:
            Any: The current value of home_appliance_released.
        """
        return self.home_appliance_released

    def get_home_appliance_start_hour(self):
        """
        Returns the start hour for the home appliance.

        Returns:
            int: The hour at which the home appliance is scheduled to start.
        """
        return self.home_appliance_start_hour

    def calculate_next_run_time(self, current_time, avg_runtime, update_interval):
        """
        Calculate the next run time prioritizing quarter-hour alignment with improved gap filling.
        """
        # Fallback if avg_runtime is None
        if avg_runtime is None:
            logger.warning(
                "[OPTIMIZATION] avg_runtime is None, using default value 60s"
            )
            avg_runtime = 60  # or another reasonable default

        # Calculate minimum time between runs
        try:
            min_gap_seconds = max((update_interval + avg_runtime) * 0.7, 30)
        except Exception as e:
            logger.error("[OPTIMIZATION] Failed to calculate min_gap_seconds: %s", e)
            min_gap_seconds = 30

        # Find next quarter-hour from current time
        next_quarter = current_time.replace(second=0, microsecond=0)
        current_minute = next_quarter.minute

        minutes_past_quarter = current_minute % 15
        if minutes_past_quarter == 0 and current_time.second > 0:
            minutes_to_add = 15
        elif minutes_past_quarter == 0:
            minutes_to_add = 15
        else:
            minutes_to_add = 15 - minutes_past_quarter

        next_quarter += timedelta(minutes=minutes_to_add)

        run_ahead = timedelta(seconds=avg_runtime + ALIGNED_RUN_LEAD_SECONDS)
        quarter_aligned_start = next_quarter - run_ahead

        # **BUG FIX**: Check if quarter_aligned_start is in the past
        if quarter_aligned_start <= current_time:
            # Move to the next quarter-hour
            next_quarter += timedelta(minutes=15)
            quarter_aligned_start = next_quarter - run_ahead
            logger.debug(
                "[OPTIMIZATION] Quarter start was in past, moved to next: %s",
                next_quarter.strftime("%H:%M:%S"),
            )

        # Skip a quarter that is too close to reach. This must happen before the
        # gap-fill check: otherwise a run finishing a few seconds before a
        # boundary fails the gap-fill check against the near quarter, is then
        # moved to the following one, and no run happens for a full slot.
        absolute_min_seconds = max(avg_runtime * 0.5, 30)
        if (
            quarter_aligned_start - current_time
        ).total_seconds() < absolute_min_seconds:
            next_quarter += timedelta(minutes=15)
            quarter_aligned_start = next_quarter - run_ahead
            logger.debug(
                "[OPTIMIZATION] Quarter too close, moved to next: %s",
                next_quarter.strftime("%H:%M:%S"),
            )

        time_until_quarter_start = (
            quarter_aligned_start - current_time
        ).total_seconds()

        # Debug logging
        logger.debug(
            "[OPTIMIZATION] Debug: current=%s, next_quarter=%s, quarter_start=%s, time_until=%.1fs",
            current_time.strftime("%H:%M:%S"),
            next_quarter.strftime("%H:%M:%S"),
            quarter_aligned_start.strftime("%H:%M:%S"),
            time_until_quarter_start,
        )

        # More aggressive gap-filling: if we have at least 2x the update interval,
        # try a gap-fill run
        if (
            time_until_quarter_start >= (2 * update_interval)
            and time_until_quarter_start >= min_gap_seconds
        ):
            normal_next_start = current_time + timedelta(seconds=update_interval)
            logger.info(
                "[OPTIMIZATION] Gap-fill run: start %s (quarter-aligned run follows at %s)",
                normal_next_start.strftime("%H:%M:%S"),
                next_quarter.strftime("%H:%M:%S"),
            )
            return normal_next_start

        # Otherwise, use quarter-aligned timing
        logger.info(
            "[OPTIMIZATION] Quarter-hour aligned run: start %s, finish at %s",
            quarter_aligned_start.strftime("%H:%M:%S"),
            (next_quarter - timedelta(seconds=ALIGNED_RUN_LEAD_SECONDS)).strftime(
                "%H:%M:%S"
            ),
        )
        return quarter_aligned_start

    def get_eos_version(self):
        """
        Returns the EOS version from the backend if available.
        """
        if hasattr(self.backend, "get_eos_version"):
            return self.backend.get_eos_version()
        return None

    def is_eos_version_at_least(self, version_str):
        """
        Checks if the EOS version from the backend is at least the specified version.

        Args:
            version_str (str): The version string to compare against.
        Returns:
            bool: True if the EOS version is at least the specified version, False otherwise.
        """
        if hasattr(self.backend, "is_eos_version_at_least"):
            result = self.backend.is_eos_version_at_least(version_str)
            return result
        return False
