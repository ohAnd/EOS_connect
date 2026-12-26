"""
An infeasible answer from CBC is checked before it costs the household its plan.

CBC's integer preprocessing calls some models infeasible that have an obvious solution.
A house without a battery and an import price below zero at noon is one of them: nothing
is to be decided there, yet close to half of the plans were lost. The same model solves at
once without that step.
"""

import math
import random
from unittest.mock import patch

import pulp
import pytest

from src.interfaces.optimization_backends.local_evopt import checked_cbc
from src.interfaces.optimization_backends.local_evopt.optimizer import (
    GridConfig,
    OptimizationStrategy,
    Optimizer,
    OptimizerSettings,
    TimeSeriesData,
)

SLOTS = 48


def _house_without_battery(seed=0, time_limit=None):
    """
    Two days of hourly slots with PV and a negative price at noon.

    The load carries every digit, as a forecast averaged from sensor readings does;
    rounded to whole Wh the same days solve in the first run.
    """
    rng = random.Random(seed)
    noon = range(10, 15)
    return Optimizer(
        strategy=OptimizationStrategy(),
        grid=GridConfig(p_max_exp=5000),
        batteries=[],
        time_series=TimeSeriesData(
            dt=[3600] * SLOTS,
            gt=[rng.uniform(50, 300) for _ in range(SLOTS)],
            ft=[
                max(0.0, math.sin((t % 24 / 24 - 0.25) * 2 * math.pi)) * 900
                for t in range(SLOTS)
            ],
            p_N=[-0.00005 if t % 24 in noon else 0.00025 for t in range(SLOTS)],
            p_E=[0.00008] * SLOTS,
        ),
        M=12000,
        optimizer_settings=OptimizerSettings(time_limit=time_limit),
    )


@pytest.mark.parametrize("seed", range(12))
def test_a_house_without_a_battery_gets_its_plan_at_negative_prices(seed):
    """Nothing to decide: what PV does not cover is bought, what is left is sold."""
    optimizer = _house_without_battery(seed)
    result = optimizer.solve()
    assert result["status"] == "Optimal"
    series = optimizer.time_series
    for t in range(SLOTS):
        missing = series.gt[t] - series.ft[t]
        assert result["grid_import"][t] == pytest.approx(max(0.0, missing), abs=0.1)
        assert result["grid_export"][t] == pytest.approx(max(0.0, -missing), abs=0.1)


def _solve_answering(optimizer, answers, seconds=0.0):
    """Solve with CBC replaced by *answers*, returning the result and what CBC was told."""
    clock = [100.0]
    calls = []

    def run(solver, problem, **_kwargs):
        calls.append((list(solver.options), solver.timeLimit))
        clock[0] += seconds
        problem.assignStatus(answers[len(calls) - 1])
        return problem.status

    with patch.object(pulp.COIN_CMD, "actualSolve", run), patch.object(
        checked_cbc.time, "monotonic", lambda: clock[0]
    ):
        return optimizer.solve(), calls


def test_a_plan_found_at_once_is_not_solved_twice():
    result, calls = _solve_answering(_house_without_battery(), [pulp.LpStatusOptimal])
    assert result["status"] == "Optimal"
    assert calls == [([], None)]


def test_an_infeasible_answer_is_checked_without_the_preprocessing():
    result, calls = _solve_answering(
        _house_without_battery(), [pulp.LpStatusInfeasible, pulp.LpStatusOptimal]
    )
    assert result["status"] == "Optimal"
    assert calls == [([], None), (["preprocess off"], None)]


def test_infeasible_twice_stays_infeasible():
    result, calls = _solve_answering(
        _house_without_battery(), [pulp.LpStatusInfeasible] * 2
    )
    assert result["status"] == "Infeasible"
    assert len(calls) == 2


@pytest.mark.parametrize("spent, left", [(20.0, 40.0), (60.0, 1.0)])
def test_the_second_run_gets_what_is_left_of_the_time(spent, left):
    _, calls = _solve_answering(
        _house_without_battery(time_limit=60),
        [pulp.LpStatusInfeasible, pulp.LpStatusOptimal],
        seconds=spent,
    )
    assert [limit for _, limit in calls] == [60, left]


def test_a_solver_used_again_starts_as_it_was_set_up():
    """The second run's settings are its own, not those of the next solve."""
    solver = checked_cbc.CheckedCbc(path="cbc", msg=0, timeLimit=60)
    problem = _house_without_battery()
    problem.create_model()
    with patch.object(
        pulp.COIN_CMD, "actualSolve", lambda *_a, **_k: pulp.LpStatusInfeasible
    ):
        assert solver.actualSolve(problem.problem) == pulp.LpStatusInfeasible
    assert (solver.timeLimit, solver.options) == (60, [])
