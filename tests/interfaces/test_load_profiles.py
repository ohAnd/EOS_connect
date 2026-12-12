"""Tests for the named load profiles."""

from datetime import datetime

import pytest
import pytz

from src.config_web.schema import ConfigSchema
from src.interfaces.load_profiles import (
    BLOCKS,
    DEFAULT_PROFILES,
    MAX_DAYS,
    MAX_PROFILES,
    MAX_WATT,
    STANDARD,
    LoadProfiles,
    normalize_profiles,
)

TZ = pytz.timezone("Europe/Berlin")
NOW = TZ.localize(datetime(2026, 12, 4, 20, 0))
NEXT_NIGHT = TZ.localize(datetime(2026, 12, 5, 1, 0))
DAY = [1000] * 24
TWO_DAYS = DAY * 2
EVENING = [0] * 9 + [600] * 3  # 18-24
OFFICE = [0] * 4 + [300] * 5 + [0] * 3  # 08-18


@pytest.fixture(name="profiles")
def profiles_fixture():
    return LoadProfiles(
        TZ,
        [
            {"name": "Office", "blocks": OFFICE},
            {"name": "Guests", "blocks": EVENING},
        ],
    )


def _hourly(blocks):
    """A profile's Wh per hour slot over one day."""
    return [watt for watt in blocks for _ in range(2)]


# ---------------------------------------------------------------------------
# Profiles
# ---------------------------------------------------------------------------


def test_without_stored_profiles_the_defaults_apply():
    assert LoadProfiles(TZ).profiles == DEFAULT_PROFILES


def test_the_schema_default_is_the_module_default():
    assert ConfigSchema().get("load.profiles").default == DEFAULT_PROFILES


def test_unusable_stored_profiles_fall_back_to_the_defaults():
    assert LoadProfiles(TZ, [{"name": "x"}]).profiles == DEFAULT_PROFILES


def test_normalize_trims_names_and_rounds_watts():
    assert normalize_profiles([{"name": " Office ", "blocks": ["100.4"] * BLOCKS}]) == [
        {"name": "Office", "blocks": [100] * BLOCKS}
    ]


@pytest.mark.parametrize(
    "value",
    [
        None,
        {"name": "x", "blocks": [0] * BLOCKS},
        [{"name": "", "blocks": [0] * BLOCKS}],
        [{"name": "x" * 33, "blocks": [0] * BLOCKS}],
        [{"name": "x", "blocks": [0] * 11}],
        [{"name": "x", "blocks": [-1] + [0] * 11}],
        [{"name": "x", "blocks": [MAX_WATT + 1] + [0] * 11}],
        [{"name": "x", "blocks": [True] + [0] * 11}],
        [{"name": "x", "blocks": ["lots"] + [0] * 11}],
        [{"name": "x", "blocks": [0] * 12}, {"name": "X", "blocks": [0] * 12}],
        [{"name": "standard", "blocks": [0] * 12}],
        [{"name": f"p{i}", "blocks": [0] * 12} for i in range(MAX_PROFILES + 1)],
    ],
)
def test_bad_profiles_raise_and_change_nothing(profiles, value):
    before = profiles.profiles
    with pytest.raises((ValueError, TypeError)):
        profiles.set_profiles(value)
    assert profiles.profiles == before


def test_a_renamed_profile_keeps_its_days(profiles):
    profiles.activate("Guests", "tomorrow", 2, NOW)
    renamed = profiles.profiles
    renamed[1]["name"] = "Party"
    profiles.set_profiles(renamed)
    assert profiles.state(NOW)["tomorrow"] == "Party"


def test_a_deleted_profile_s_days_lapse(profiles):
    profiles.activate("Office", "tomorrow", 1, NOW)
    profiles.set_profiles([{"name": "Guests", "blocks": EVENING}])
    assert profiles.state(NOW)["tomorrow"] is None
    assert profiles.raise_profile(TWO_DAYS, 3600, NOW)[1] == [0] * 48


def test_deleting_the_first_profile_does_not_rename_the_second(profiles):
    profiles.activate("Guests", "tomorrow", 1, NOW)
    profiles.set_profiles([{"name": "Guests", "blocks": EVENING}])
    assert profiles.state(NOW)["tomorrow"] == "Guests"


# ---------------------------------------------------------------------------
# Days
# ---------------------------------------------------------------------------


def test_nothing_is_active_by_default(profiles):
    assert profiles.raise_profile(TWO_DAYS, 3600, NOW) == (TWO_DAYS, [0] * 48)
    state = profiles.state(NOW)
    assert (state["today"], state["tomorrow"], state["days"]) == (None, None, {})


def test_a_profile_for_tomorrow_adds_its_blocks_at_their_hours(profiles):
    profiles.activate("Guests", "tomorrow", 1, NOW)
    raised, added = profiles.raise_profile(TWO_DAYS, 3600, NOW)
    assert added == [0] * 24 + _hourly(EVENING)
    assert raised == [1000 + extra for extra in added]


def test_a_profile_for_today_adds_to_today(profiles):
    profiles.activate("Office", "today", 1, NOW)
    assert profiles.raise_profile(TWO_DAYS, 3600, NOW)[1] == _hourly(OFFICE) + [0] * 24
    assert profiles.state(NOW)["today"] == "Office"


def test_raise_profile_does_not_mutate_its_input(profiles):
    profiles.activate("Office", "today", 1, NOW)
    profile = list(TWO_DAYS)
    profiles.raise_profile(profile, 3600, NOW)
    assert profile == TWO_DAYS


def test_one_profile_per_day_the_last_one_wins(profiles):
    profiles.activate("Office", "tomorrow", 1, NOW)
    profiles.activate("guests", "tomorrow", 1, NOW)
    assert profiles.state(NOW)["tomorrow"] == "Guests"


def test_several_days_from_tomorrow(profiles):
    profiles.activate("Office", "tomorrow", 3, NOW)
    assert profiles.state(NOW)["days"] == {
        "2026-12-05": "Office",
        "2026-12-06": "Office",
        "2026-12-07": "Office",
    }


def test_standard_clears_the_days_asked_for(profiles):
    profiles.activate("Office", "today", 3, NOW)
    profiles.activate(STANDARD, "tomorrow", 1, NOW)
    assert profiles.state(NOW)["days"] == {
        "2026-12-04": "Office",
        "2026-12-06": "Office",
    }
    profiles.activate("", "today", MAX_DAYS, NOW)
    assert profiles.state(NOW)["days"] == {}


@pytest.mark.parametrize(
    "name, start, days",
    [
        ("Nobody", "today", 1),
        ("Office", "yesterday", 1),
        ("Office", "today", 0),
        ("Office", "today", MAX_DAYS + 1),
        ("Office", "today", "many"),
    ],
)
def test_bad_activations_raise_and_change_nothing(profiles, name, start, days):
    profiles.activate("Guests", "tomorrow", 1, NOW)
    with pytest.raises((ValueError, TypeError)):
        profiles.activate(name, start, days, NOW)
    assert profiles.state(NOW)["days"] == {"2026-12-05": "Guests"}


def test_tomorrow_becomes_today_after_midnight(profiles):
    profiles.activate("Guests", "tomorrow", 1, NOW)
    assert profiles.state(NEXT_NIGHT)["today"] == "Guests"
    assert profiles.raise_profile(TWO_DAYS, 3600, NEXT_NIGHT)[1] == (
        _hourly(EVENING) + [0] * 24
    )


def test_a_day_ends_on_its_own(profiles):
    profiles.activate("Guests", "tomorrow", 1, NOW)
    after = TZ.localize(datetime(2026, 12, 6, 0, 0))
    assert profiles.state(after)["days"] == {}
    assert profiles.stored_days() == {}


def test_the_days_survive_a_restart(profiles):
    profiles.activate("Guests", "tomorrow", 2, NOW)
    stored = profiles.stored_days()
    restarted = LoadProfiles(TZ, profiles.profiles, days=stored)
    assert restarted.state(NOW)["days"] == profiles.state(NOW)["days"]


def test_unreadable_stored_days_are_skipped():
    restarted = LoadProfiles(
        TZ, days={"tomorrow": "Office", "2026-12-05": "Home office"}
    )
    assert restarted.state(NOW)["days"] == {"2026-12-05": "Home office"}
    assert LoadProfiles(TZ, days="garbage").stored_days() == {}


def test_changes_are_reported(profiles):
    seen = []
    profiles.on_change = seen.append
    profiles.activate("Office", "today", 1, NOW)
    renamed = profiles.profiles
    renamed[0]["name"] = "Work"
    profiles.set_profiles(renamed)
    assert seen == ["days", "profiles", "days"]


def test_a_failing_change_handler_does_not_undo_the_change(profiles):
    def boom(_):
        raise RuntimeError("handler")

    profiles.on_change = boom
    profiles.activate("Office", "today", 1, NOW)
    assert profiles.state(NOW)["today"] == "Office"


# ---------------------------------------------------------------------------
# Slot grid
# ---------------------------------------------------------------------------


def test_quarter_hour_slots_take_a_quarter_of_the_block_power(profiles):
    profiles.activate("Guests", "tomorrow", 1, NOW)
    added = profiles.raise_profile([100] * 192, 900, NOW)[1]
    assert added == [0] * 96 + [150 * (watt > 0) for watt in EVENING for _ in range(8)]


@pytest.mark.parametrize(
    "now, hours_today",
    [
        (datetime(2027, 3, 27, 20, 0), 24),  # tomorrow has 23 hours
        (datetime(2027, 3, 28, 12, 0), 23),  # today has 23 hours
        (datetime(2027, 10, 31, 12, 0), 25),  # today has 25 hours
    ],
)
def test_the_day_boundary_follows_a_dst_change(profiles, now, hours_today):
    now = TZ.localize(now)
    flat = [{"name": "Flat", "blocks": [100] * BLOCKS}]
    profiles.set_profiles(flat)
    profiles.activate("Flat", "tomorrow", 1, now)
    added = profiles.raise_profile(TWO_DAYS, 3600, now)[1]
    assert added[:hours_today] == [0] * hours_today
    assert added[hours_today] == pytest.approx(100)


def test_on_a_23_hour_day_the_evening_block_stays_in_the_evening(profiles):
    now = TZ.localize(datetime(2027, 3, 28, 1, 0))
    profiles.activate("Guests", "today", 1, now)
    added = profiles.raise_profile([0] * 23, 3600, now)[1]
    # 02:00 does not exist, so local 18:00 is the 17th slot, not the 18th.
    assert added[:17] == [0] * 17
    assert added[17:23] == [600] * 6


def test_block_averages_turn_a_forecast_into_watts_per_block(profiles):
    forecast = [250] * 96 + [500] * 96  # quarter hours: 1000 W today, 2000 W tomorrow
    assert profiles.block_averages(forecast, 900, NOW) == {
        "today": [1000] * BLOCKS,
        "tomorrow": [2000] * BLOCKS,
    }


def test_block_averages_leave_missing_blocks_empty(profiles):
    averages = profiles.block_averages([400] * 30, 3600, NOW)
    assert averages["today"] == [400] * BLOCKS
    assert averages["tomorrow"] == [400] * 3 + [None] * 9
