"""
A deadline reaches the solver, and stays where it was over midnight.
"""

from datetime import datetime, timedelta

from tests.loads.conftest import BERLIN, NOW

DISHWASHER = {
    "id": "dishwasher",
    "type": "external_contingent",
    "rated_power_w": 1000.0,
    "efficiency_source": "off",
}


def _manager(make_manager, clock, hours):
    manager = make_manager([DISHWASHER], clock=lambda: clock["now"])
    manager.external_scheduler = True
    manager.push("dishwasher", {"total_wh": 900, "deadline_hours": hours})
    return manager


def _offered(manager):
    manager.run_cycle()
    record = next(r for r in manager.schedulable() if r["id"] == "dishwasher")
    return [index for index, ok in enumerate(record["feasible"]) if ok]


def test_no_slot_past_the_deadline_is_offered(make_manager):
    """The solver used to see an open mask and put a wash due at 04:45 at 20:00."""
    offered = _offered(_manager(make_manager, {"now": NOW}, 8))
    assert offered[-1] == NOW.hour + 8


def test_a_deadline_pushed_yesterday_is_the_same_hour_today(make_manager):
    clock = {"now": datetime(2026, 6, 1, 21, 0, tzinfo=BERLIN)}
    manager = _manager(make_manager, clock, 8)
    assert _offered(manager)[-1] == 29  # 05:00 tomorrow
    clock["now"] += timedelta(hours=4)
    assert _offered(manager)[-1] == 5  # 05:00 today


def test_a_store_is_offered_past_its_deadline(make_manager, installation):
    """It has to be held for the rest of the horizon as well."""
    installation.sensors["sensor.room"] = 20.0
    manager = make_manager(
        [
            {
                "id": "house",
                "type": "space_heating",
                "living_area_m2": 150,
                "temp_sensor": "sensor.room",
                "target_temp": 21.0,
                "deadline_hours": 4,
                "planning_mode": "temperature",
            }
        ]
    )
    manager.external_scheduler = True
    manager.run_cycle()
    record = next(r for r in manager.schedulable() if r["id"] == "house")
    assert record["feasible"][-1] is True
