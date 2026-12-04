"""Tests for the load forecast markup."""

from datetime import datetime

import pytest
import pytz

from src.interfaces.load_margin import LoadMargin

TZ = pytz.timezone("Europe/Berlin")
NOW = TZ.localize(datetime(2026, 12, 4, 20, 0))
NEXT_NIGHT = TZ.localize(datetime(2026, 12, 5, 1, 0))
DAY = [1000] * 24
TWO_DAYS = DAY * 2


@pytest.fixture(name="margin")
def margin_fixture():
    return LoadMargin(TZ)


def test_default_leaves_the_profile_alone(margin):
    assert margin.raise_profile(TWO_DAYS, 3600, NOW) == (TWO_DAYS, [0] * 48)


def test_the_setting_raises_every_slot(margin):
    margin.set_percent(10)
    raised, added = margin.raise_profile(TWO_DAYS, 3600, NOW)
    assert raised == pytest.approx([1100] * 48)
    assert added == pytest.approx([100] * 48)


def test_raise_profile_does_not_mutate_its_input(margin):
    margin.set_percent(10)
    profile = list(TWO_DAYS)
    margin.raise_profile(profile, 3600, NOW)
    assert profile == TWO_DAYS


@pytest.mark.parametrize("value, expected", [(80, 50), (-5, 0), ("12.0", 12), (25, 25)])
def test_percent_is_coerced_and_clamped(margin, value, expected):
    margin.set_percent(value)
    assert margin.percent == expected


@pytest.mark.parametrize("value", ["abc", "", None])
def test_bad_values_raise_and_change_nothing(margin, value):
    margin.set_percent(15)
    margin.set_boost(25, NOW)
    with pytest.raises((ValueError, TypeError)):
        margin.set_percent(value)
    with pytest.raises((ValueError, TypeError)):
        margin.set_boost(value, NOW)
    assert margin.state(NOW) == {
        "percent": 15,
        "boost_today_percent": 0,
        "boost_tomorrow_percent": 25,
    }


def test_a_boost_raises_only_the_next_day(margin):
    margin.set_boost(25, NOW)
    added = margin.raise_profile(TWO_DAYS, 3600, NOW)[1]
    assert added == pytest.approx([0] * 24 + [250] * 24)


def test_the_boost_stays_on_its_day_after_midnight(margin):
    margin.set_boost(25, NOW)
    assert margin.state(NEXT_NIGHT)["boost_today_percent"] == 25
    added = margin.raise_profile(TWO_DAYS, 3600, NEXT_NIGHT)[1]
    assert added == pytest.approx([250] * 24 + [0] * 24)


def test_a_second_boost_for_the_day_after_keeps_the_running_one(margin):
    margin.set_boost(25, NOW)
    margin.set_boost(10, NEXT_NIGHT)
    assert margin.state(NEXT_NIGHT) == {
        "percent": 0,
        "boost_today_percent": 25,
        "boost_tomorrow_percent": 10,
    }
    added = margin.raise_profile(TWO_DAYS, 3600, NEXT_NIGHT)[1]
    assert added == pytest.approx([250] * 24 + [100] * 24)


def test_a_boost_ends_with_its_day(margin):
    margin.set_boost(25, NOW)
    after = TZ.localize(datetime(2026, 12, 6, 0, 0))
    assert margin.state(after)["boost_today_percent"] == 0
    assert margin.raise_profile(TWO_DAYS, 3600, after)[1] == [0] * 48


def test_the_larger_of_setting_and_boost_wins_per_slot(margin):
    margin.set_percent(10)
    margin.set_boost(25, NOW)
    added = margin.raise_profile(TWO_DAYS, 3600, NOW)[1]
    assert added == pytest.approx([100] * 24 + [250] * 24)
    margin.set_percent(40)
    assert margin.raise_profile(TWO_DAYS, 3600, NOW)[1] == pytest.approx([400] * 48)


def test_boost_zero_clears_every_boost(margin):
    margin.set_boost(25, NOW)
    margin.set_boost(10, NEXT_NIGHT)
    margin.set_boost(0, NEXT_NIGHT)
    assert margin.raise_profile(TWO_DAYS, 3600, NEXT_NIGHT)[1] == [0] * 48


def test_quarter_hour_slots_follow_the_same_day(margin):
    margin.set_boost(20, NOW)
    added = margin.raise_profile([100] * 192, 900, NOW)[1]
    assert added == pytest.approx([0] * 96 + [20] * 96)


@pytest.mark.parametrize(
    "now, hours_today",
    [
        (datetime(2027, 3, 27, 20, 0), 24),  # tomorrow has 23 hours
        (datetime(2027, 3, 28, 12, 0), 23),  # today has 23 hours
        (datetime(2027, 10, 31, 12, 0), 25),  # today has 25 hours
    ],
)
def test_the_day_boundary_follows_a_dst_change(margin, now, hours_today):
    now = TZ.localize(now)
    margin.set_boost(10, now)
    added = margin.raise_profile(TWO_DAYS, 3600, now)[1]
    assert added[:hours_today] == [0] * hours_today
    assert added[hours_today] == pytest.approx(100)
