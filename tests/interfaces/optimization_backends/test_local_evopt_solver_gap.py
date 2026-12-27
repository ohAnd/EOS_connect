"""
What the solver's stopping gap is measured against.

CBC stops at a 1 % gap relative to the objective. A house at 21 C carried some 43 EUR of
constant credit for its temperature above 0 C, so 1 % of it was worth more than a whole
evening's prices: on a live install a full battery sat through hours at 42-45 ct while
the house bought its power, and the plan read "Optimal". Heat and charge are credited
from where they start, so the gap is a fraction of what the plan decides.
"""

import pytest

pulp = pytest.importorskip("pulp")

from src.interfaces.optimization_backends.local_evopt.optimizer import (  # noqa: E402
    BatteryConfig,
    GridConfig,
    ManagedLoadConfig,
    OptimizationStrategy,
    Optimizer,
    OptimizerSettings,
    ThermalStoreConfig,
    TimeSeriesData,
)

CT = 1e-5


def _house_store(t_initial=21.8):
    return ThermalStoreConfig(
        capacity_wh_per_k=21248.0,
        loss_w_per_k=[51.0] * 24,
        ambient_c=[4.0] * 24,
        cop=[4.0] * 24,
        gain_wh=[0.0] * 24,
        t_initial=t_initial,
        t_min=21.0,
        t_target=21.5,
        t_max=22.5,
    )


def _optimizer(store=None, settings=None, s_initial=15000.0):
    slots = 24
    loads = []
    if store is not None:
        loads.append(
            ManagedLoadConfig(
                id="wp_heizen",
                demand_wh=3000.0,
                max_power_w=2800.0,
                value_eur_per_wh=38 * CT,
                min_runtime_slots=2,
                store=store,
            )
        )
    return Optimizer(
        strategy=OptimizationStrategy(
            charging_strategy="none", discharging_strategy="none"
        ),
        grid=GridConfig(),
        batteries=[
            BatteryConfig(
                s_min=750.0,
                s_max=15000.0,
                s_initial=s_initial,
                c_max=6000.0,
                d_max=6000.0,
                p_a=38 * CT,
                charge_from_grid=True,
                discharge_to_grid=False,
            )
        ],
        time_series=TimeSeriesData(
            dt=[3600] * slots,
            gt=[500.0] * slots,
            ft=[0.0] * slots,
            p_N=[44 * CT] * 8 + [40 * CT] * 16,
            p_E=[8 * CT] * slots,
        ),
        eta_c=0.96,
        eta_d=0.96,
        managed_loads=loads,
        optimizer_settings=settings,
    )


def test_the_house_is_credited_from_where_it_starts():
    """A store that ends where it started adds nothing to the objective."""
    optimizer = _optimizer(store=_house_store(t_initial=21.3))
    optimizer.create_model()
    store_term = optimizer._store_objective(0, optimizer.managed_loads[0])
    tm_end = optimizer.variables["tm_end"][0]
    tm_end.setInitialValue(21.3)
    for t, var in enumerate(optimizer.variables["tm_lo"][0]):
        var.setInitialValue(0.0)
        optimizer.variables["tm_hi"][0][t].setInitialValue(0.0)
    assert pulp.value(store_term) == pytest.approx(0.0, abs=1e-9)


def test_a_full_battery_left_untouched_adds_nothing_either():
    optimizer = _optimizer(s_initial=15000.0)
    optimizer.solve()
    # Only what the plan bought and spent is in the objective, so its size is what a
    # relative gap is a fraction of: with no strategy terms the solved objective is
    # the reported cost, battery measured from where it started - not 5.7 EUR more.
    assert pulp.value(optimizer.problem.objective) == pytest.approx(
        optimizer.get_clean_objective_value(), abs=1e-6
    )


def test_a_dear_evening_is_served_from_the_battery_with_a_house_in_the_plan():
    """The live failure in miniature: a house store in the plan, a full battery, an
    evening dearer than the rest. The battery serves the evening."""
    optimizer = _optimizer(store=_house_store())
    result = optimizer.solve()
    assert result["status"] == "Optimal"
    discharge = result["batteries"][0]["discharging_power"]
    # The 44 ct hours come first, 500 Wh of house load each: the battery covers them.
    assert sum(discharge[:8]) >= 3500.0
    assert sum(result["grid_import"][:8]) < 600.0
