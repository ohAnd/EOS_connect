"""
One time grid per optimization run.

A run is asked for at one instant and answered at another. The scheduler times it
to finish on a slot boundary, so the two regularly fall in different slots - and
once a night on different days. Every test here pins the request and the answer
to *different* clocks, which no test did before:

- the backends count the whole run from the instant it was asked for, and say so
  in ``plan_anchor`` / ``plan_slot``;
- ``OptimizationInterface.rebase_response`` puts the answer on the grid of the
  moment it is applied, which is what the control data, the chart and MQTT read.

Before this, EVopt and local_evopt put their answer back on the grid with the
clock of the answer - every array one slot late, the new slot planned with what
the solver meant for the remainder of the old one - and EOS answers read after
midnight applied yesterday's 00:00 to today's.
"""

# pylint: disable=protected-access

import logging
from datetime import datetime
from unittest.mock import Mock, patch

import pytest
import pytz

from src.interfaces.optimization_backends.optimization_backend_eos_genetic import (
    EOSGeneticPath,
)
from src.interfaces.optimization_backends.optimization_backend_evopt import EVOptBackend
from src.interfaces.optimization_backends.optimization_backend_local_evopt import (
    LocalEVOptBackend,
)
from src.interfaces.optimization_interface import OptimizationInterface
from src.loads.manager import ManagedLoadManager

TZ = pytz.timezone("Europe/Berlin")
EVOPT_DATETIME = "src.interfaces.optimization_backends.optimization_backend_evopt.datetime"


def _at(*args):
    return TZ.localize(datetime(*args))


def _stepping_clock(first, then):
    """A datetime whose now() is *first* once, and *then* on every later call."""
    calls = []

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            moment = first if not calls else then
            calls.append(moment)
            return moment.astimezone(tz) if tz is not None else moment

    return _Clock


# ---------------------------------------------------------------------------
# Backends: one clock for the whole run
# ---------------------------------------------------------------------------


def _request():
    return {
        "ems": {
            "pv_prognose_wh": [0.0] * 48,
            "strompreis_euro_pro_wh": [0.0003] * 48,
            "einspeiseverguetung_euro_pro_wh": [0.00008] * 48,
            "gesamtlast": [400.0] * 48,
            "preis_euro_pro_wh_akku": 0.0002,
        },
        "pv_akku": {
            "device_id": "battery1",
            "capacity_wh": 10000,
            "charging_efficiency": 0.95,
            "discharging_efficiency": 0.95,
            "max_charge_power_w": 5000,
            "initial_soc_percentage": 50,
            "min_soc_percentage": 5,
            "max_soc_percentage": 100,
        },
    }


def test_local_evopt_counts_the_whole_run_from_its_start():
    """
    Asked at 10:59:58, answered at 11:00:01: the plan starts at slot 10.

    With the answer's clock the padding was 11 slots and ``result`` one shorter,
    so the solver's first slot - the two seconds left of 10:00 - became 11:00.
    """
    clock = _stepping_clock(_at(2026, 9, 4, 10, 59, 58), _at(2026, 9, 4, 11, 0, 1))
    logging.disable(logging.CRITICAL)
    try:
        with patch(EVOPT_DATETIME, clock):
            response, _ = LocalEVOptBackend(time_frame_base=3600, time_zone=TZ).optimize(
                _request(), timeout=60
            )
    finally:
        logging.disable(logging.NOTSET)

    assert response["plan_slot"] == 10
    assert response["plan_anchor"] == _at(2026, 9, 4).isoformat()
    assert len(response["result"]["akku_soc_pro_stunde"]) == 48 - 10
    assert len(response["ac_charge"]) == 48


def test_the_solver_round_trip_inside_a_run_keeps_every_slot():
    """The probe that found it: out at 06:14:50, back at 06:15:01, quarter-hourly."""
    backend = EVOptBackend.__new__(EVOptBackend)
    backend.time_zone = TZ
    backend.time_frame_base = 900
    series = list(range(192))

    backend._run_now = _at(2026, 9, 12, 6, 14, 50)
    with patch(EVOPT_DATETIME, _stepping_clock(_at(2026, 9, 12, 6, 15, 1),
                                               _at(2026, 9, 12, 6, 15, 1))):
        back = backend.from_solver_slots(backend.to_solver_slots(series))
    backend._run_now = None

    assert back[24] == 24
    assert back[25] == 25


def test_local_evopt_plan_start_reads_the_clock_once():
    """Anchor and slot from one reading, even with midnight between two reads."""
    backend = LocalEVOptBackend(time_frame_base=900, time_zone=TZ)
    clock = _stepping_clock(_at(2026, 9, 12, 23, 59, 59), _at(2026, 9, 13, 0, 0, 1))
    with patch(EVOPT_DATETIME, clock):
        start = backend._plan_start()

    assert start == _at(2026, 9, 12, 23, 45)


def test_the_genetic_path_reports_the_grid_it_planned_on():
    """/v1/optimize already counted from one instant; now it also says which."""
    path = EOSGeneticPath("http://eos:8503", 900, TZ, lambda key: None,
                          lambda key, value: True)
    response = Mock()
    response.json.return_value = {"ac_charge": [0.0] * 8, "result": {}}
    with patch.object(path, "_mirror_devices"), \
            patch.object(path, "_apply_run_settings", return_value=48), \
            patch.object(path, "_build_body", return_value={}), \
            patch("src.interfaces.optimization_backends."
                  "optimization_backend_eos_genetic.requests.post",
                  return_value=response):
        result, _ = path.optimize({"ems": {}}, timeout=5, now=_at(2026, 9, 12, 6, 14, 50))

    assert result["plan_anchor"] == _at(2026, 9, 12).isoformat()
    assert result["plan_slot"] == 24


# ---------------------------------------------------------------------------
# rebase_response: the answer, on the grid of the moment it is applied
# ---------------------------------------------------------------------------


@pytest.fixture(name="interface")
def fixture_interface():
    """An hourly interface with no backend behind it."""
    with patch("src.interfaces.optimization_interface.EOSBackend"):
        return OptimizationInterface(
            {"source": "eos_server", "server": "localhost", "port": 1234}, 3600, TZ
        )


def _response(plan_day=4, plan_slot=23, **extra):
    ac_charge = [0.0] * 48
    ac_charge[23] = 0.4   # yesterday 23:00 when read after midnight
    ac_charge[24] = 0.7   # 00:00 of the next day
    ac_charge[25] = 0.9
    response = {
        "ac_charge": ac_charge,
        "dc_charge": [0.0] * 48,
        "discharge_allowed": [1] * 48,
        "start_solution": [0, 0],
        "result": {
            "Last_Wh_pro_Stunde": list(range(plan_slot, 48)),
            "Gesamtbilanz_Euro": 1.5,
        },
        "plan_anchor": _at(2026, 9, plan_day).isoformat(),
        "plan_slot": plan_slot,
    }
    response.update(extra)
    return response


def test_a_slot_change_drops_the_slots_that_ended(interface):
    """Planned from 10:00, applied at 11:00:01: result starts at 11:00."""
    response = _response(plan_slot=10)
    interface.rebase_response(response, _at(2026, 9, 4, 11, 0, 1))

    assert response["current_slot"] == 11
    assert response["anchor"] == _at(2026, 9, 4).isoformat()
    assert response["result"]["Last_Wh_pro_Stunde"][0] == 11
    assert response["result"]["Gesamtbilanz_Euro"] == 1.5
    assert response["ac_charge"][24] == 0.7, "same day: the control arrays stay put"


def test_after_midnight_the_day_that_ended_is_dropped(interface):
    """Planned at 23:59 on the 4th, applied at 00:00:01 on the 5th."""
    interface.last_eos_request = {"ems": {"gesamtlast": list(range(48)), "scalar": 1.0}}
    response = _response(
        washingstart=30,
        managed_loads={"pool": [0.0] * 24 + [500.0] + [0.0] * 23},
        eauto_obj={"charge_array": [0.0] * 24 + [1.0] + [0.0] * 23},
    )
    interface.rebase_response(response, _at(2026, 9, 5, 0, 0, 1))

    assert response["anchor"] == _at(2026, 9, 5).isoformat()
    assert response["current_slot"] == 0
    assert response["ac_charge"][0] == 0.7
    assert response["ac_charge"][1] == 0.9
    assert len(response["ac_charge"]) == 48
    assert response["washingstart"] == 6
    assert response["managed_loads"]["pool"][0] == 500.0
    assert response["eauto_obj"]["charge_array"][0] == 1.0
    assert interface.last_eos_request["ems"]["gesamtlast"][0] == 24
    assert interface.last_eos_request["ems"]["scalar"] == 1.0
    assert response["result"]["Last_Wh_pro_Stunde"][0] == 24
    assert interface.get_plan_anchor() == _at(2026, 9, 5)


def test_a_start_in_the_day_that_ended_is_no_start(interface):
    """washingstart 22 of yesterday has passed; it must not become 22 - 24."""
    response = _response(washingstart=22)
    interface.rebase_response(response, _at(2026, 9, 5, 0, 0, 1))

    assert response["washingstart"] is None


def test_a_run_ending_before_its_planned_slot_is_padded(interface):
    """The #411 case: planned from 04:00, applied at 03:59:58."""
    response = _response(plan_slot=4)
    interface.rebase_response(response, _at(2026, 9, 4, 3, 59, 58))

    assert response["current_slot"] == 3
    assert response["result"]["Last_Wh_pro_Stunde"][:2] == [0.0, 4]


def test_after_midnight_the_control_loop_reads_today(interface):
    """
    The scratch probe that started this: 00:00 got yesterday's 00:00, mostly 0.

    Rebased, slot 0 of the new day is what the plan said for it.
    """
    response = _response()
    now = _at(2026, 9, 5, 0, 0, 1)
    interface.rebase_response(response, now)

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz is not None else now

    with patch("src.interfaces.optimization_interface.datetime", _Clock):
        ac_charge, *_ = interface.examine_response_to_control_data(response)

    current, upcoming = interface.get_last_control_data()
    assert ac_charge == 0.7
    assert current["valid_from"] == _at(2026, 9, 5, 0)
    assert upcoming["ac_charge_demand"] == 0.9


@pytest.mark.parametrize(
    "response",
    [
        {"error": "Request timed out - trying again with next run"},
        {"ac_charge": [0.5] * 48, "result": {"Last_Wh_pro_Stunde": [1, 2, 3]}},
    ],
    ids=["error", "no-plan-anchor"],
)
def test_a_response_without_a_grid_is_only_stamped(interface, response):
    """An error, or a backend that does not report its grid, is left as it is."""
    before = dict(response.items())
    interface.rebase_response(response, _at(2026, 9, 5, 0, 0, 1))

    assert response["current_slot"] == 0
    for key, value in before.items():
        assert response[key] == value


def test_a_dst_day_moves_back_by_its_own_length(interface):
    """The 25-hour day: its slot 25 is the next day's 00:00."""
    response = _response(plan_day=25, plan_slot=23)
    response["plan_anchor"] = _at(2026, 10, 25).isoformat()
    response["ac_charge"][25] = 0.6
    interface.rebase_response(response, _at(2026, 10, 26, 0, 0, 1))

    assert response["ac_charge"][0] == 0.6


# ---------------------------------------------------------------------------
# Managed loads: the schedule onto the anchor of the cycle that offered it
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "anchor, ctx_anchor, expected_first",
    [
        # Offered on the 4th, answered after midnight: count on from the 4th.
        (_at(2026, 9, 5), _at(2026, 9, 4), 24),
        # Same day: unchanged.
        (_at(2026, 9, 4), _at(2026, 9, 4), 0),
    ],
    ids=["across-midnight", "same-day"],
)
def test_a_schedule_is_moved_onto_the_offering_cycles_anchor(
    anchor, ctx_anchor, expected_first
):
    """A load reads its schedule against the anchor of the cycle that offered it."""
    manager = ManagedLoadManager.__new__(ManagedLoadManager)
    manager.time_frame_base = 3600
    schedule = [500.0] + [0.0] * 47

    moved = manager._onto_anchor(schedule, anchor, ctx_anchor)

    assert moved.index(500.0) == expected_first


def test_without_an_anchor_the_schedule_is_untouched():
    """No anchor, or nothing to compare it with: the schedule stays as sent."""
    manager = ManagedLoadManager.__new__(ManagedLoadManager)
    manager.time_frame_base = 3600
    schedule = [1.0, 2.0]

    assert manager._onto_anchor(schedule, None, _at(2026, 9, 4)) is schedule
    # A manager without a time zone counts in naive local time.
    assert manager._onto_anchor(schedule, _at(2026, 9, 5), datetime(2026, 9, 4)) is schedule
