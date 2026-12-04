"""Tests for the load forecast markup."""

from datetime import datetime

import pytest
import pytz

from src.interfaces.load_margin import LoadMargin

TZ = pytz.timezone("Europe/Berlin")
NOW = TZ.localize(datetime(2026, 12, 4, 10, 0))


@pytest.fixture(name="margin")
def margin_fixture():
    return LoadMargin(TZ)


def test_default_leaves_the_profile_alone(margin):
    assert margin.raise_profile([1000, 2000], NOW) == ([1000, 2000], [0, 0])


def test_percent_raises_every_slot(margin):
    margin.set_percent(10)
    raised, added = margin.raise_profile([1000, 2000], NOW)
    assert raised == pytest.approx([1100, 2200])
    assert added == pytest.approx([100, 200])


def test_raise_profile_does_not_mutate_its_input(margin):
    margin.set_percent(10)
    profile = [1000, 2000]
    margin.raise_profile(profile, NOW)
    assert profile == [1000, 2000]


@pytest.mark.parametrize("value, expected", [(80, 50), (-5, 0), ("12.0", 12), (25, 25)])
def test_percent_is_coerced_and_clamped(margin, value, expected):
    margin.set_percent(value)
    assert margin.percent == expected


@pytest.mark.parametrize("value", ["abc", "", None])
def test_bad_values_raise_and_change_nothing(margin, value):
    margin.set_percent(15)
    with pytest.raises((ValueError, TypeError)):
        margin.set_percent(value)
    with pytest.raises((ValueError, TypeError)):
        margin.set_boost(value, NOW)
    assert margin.state(NOW)["effective"] == 15


def test_boost_holds_until_the_end_of_tomorrow(margin):
    margin.set_boost(25, NOW)
    assert margin.state(NOW) == {
        "percent": 0,
        "boost_percent": 25,
        "boost_end_time": "2026-12-06T00:00:00+01:00",
        "effective": 25,
    }


def test_the_larger_of_setting_and_boost_wins(margin):
    margin.set_percent(30)
    margin.set_boost(10, NOW)
    assert margin.state(NOW)["effective"] == 30


def test_boost_expires(margin):
    margin.set_boost(25, NOW)
    state = margin.state(TZ.localize(datetime(2026, 12, 6, 0, 0)))
    assert state["boost_percent"] == 0
    assert state["boost_end_time"] is None
    assert state["effective"] == 0


def test_boost_zero_clears_it(margin):
    margin.set_boost(25, NOW)
    margin.set_boost(0, NOW)
    assert margin.state(NOW)["boost_percent"] == 0


def test_boost_end_follows_a_dst_change():
    margin = LoadMargin(TZ)
    margin.set_boost(10, TZ.localize(datetime(2027, 3, 27, 12, 0)))
    state = margin.state(TZ.localize(datetime(2027, 3, 27, 12, 0)))
    assert state["boost_end_time"] == "2027-03-29T00:00:00+02:00"
