"""
Slot arithmetic shared by the chart, the schedule and the dashboard tiles (slots.js).

Every slot bug so far (#329, #362, #374) came from a view doing this arithmetic itself,
slightly differently from the next one. These pin down the one copy that is left.

The page runs in a browser pinned to UTC (conftest), so "HH:MM" is UTC here.
"""

import pytest

import tests.web.wizard_driver as wz  # noqa: F401  (keeps the shared skip behaviour)


def _call(page, expression, *args):
    return page.evaluate(f"(args) => {expression}", list(args))


def _fold(page, series, start_slot, reducer, base=900):
    return _call(
        page,
        "Slots.foldToHours(args[0], args[1], args[2], Slots[args[3]])",
        series, start_slot, base, reducer,
    )


# --- resolution -------------------------------------------------------------------------

@pytest.mark.parametrize(
    "base, per_hour, per_day", [(900, 4, 96), (3600, 1, 24), (None, 1, 24), (0, 1, 24)]
)
def test_slots_per_hour_and_day(page, base, per_hour, per_day):
    """An unknown width falls back to hourly, as the backend's default does."""
    assert _call(page, "Slots.slotsPerHour(args[0])", base) == per_hour
    assert _call(page, "Slots.slotsPerDay(args[0])", base) == per_day


# --- folding a midnight-anchored array (#374) -------------------------------------------

def test_a_midnight_slot_stays_in_its_clock_hour(page):
    series = [0] * 192
    series[20] = 400.0                  # 05:00-05:15
    hours = _fold(page, series, 0, "SUM")
    assert len(hours) == 48
    assert hours[5] == 400.0
    assert sum(hours) == 400.0


def test_the_reported_case_ends_at_five(page):
    """#374: charging at 04:30 and 04:45 - nothing left at 05:00."""
    series = [0] * 192
    series[18] = 440.0
    series[19] = 440.0
    hours = _fold(page, series, 0, "SUM")
    assert hours[4] == 880.0
    assert hours[5] == 0


def test_a_flag_is_set_for_the_hour_if_any_quarter_has_it(page):
    series = [0] * 192
    series[21] = 1                      # 05:15-05:30
    assert _fold(page, series, 0, "MEAN")[5] == 0.25
    hours = _fold(page, series, 0, "ANY")
    assert hours[4] == 0
    assert hours[5] == 1


# --- folding a result array, which starts at the current slot ---------------------------

def test_a_series_starting_mid_hour_begins_with_what_is_left_of_it(page):
    """Slot 70 is 17:30: the first hour is 17:30 and 17:45, full hours follow."""
    assert _fold(page, [1, 2, 3, 4, 5, 6], 70, "SUM") == [3, 18]


def test_a_series_starting_on_the_hour_folds_in_fours(page):
    assert _fold(page, [1, 1, 1, 1, 3, 3, 3, 3], 68, "MEAN") == [1, 3]


def test_the_last_bucket_may_be_short(page):
    assert _fold(page, [1, 1, 1, 1, 2, 2], 0, "SUM") == [4, 4]


def test_hourly_data_is_returned_as_it_is(page):
    """No folding and no normalising at 3600 - the flags keep their own values."""
    assert _fold(page, [0, 2, 5], 13, "ANY", base=3600) == [0, 2, 5]


def test_an_absent_series_folds_to_nothing(page):
    assert _fold(page, None, 0, "SUM") == []


# --- absolute slots into a series -------------------------------------------------------

@pytest.mark.parametrize(
    "absolute, start, step, expected",
    [
        (140, 70, 1, 70),               # chart: slots from the response's slot
        (140, 70, 4, 35 - 17),          # schedule: hours from the response's hour
        (60, 70, 1, 0),                 # already behind the series
        (30, 13, 1, 17),                # hourly install
    ],
)
def test_offset_from(page, absolute, start, step, expected):
    assert _call(page, "Slots.offsetFrom(args[0], args[1], args[2])", absolute, start, step) == expected


# --- naming a slot ----------------------------------------------------------------------

def test_a_slot_is_named_from_the_anchor_on_a_dst_day(page):
    """2026-10-25 has 25 hours in Berlin: hourly slot 16 starts at 15:00 CET, 14:00 UTC."""
    start = _call(
        page,
        "Slots.slotStartTime({anchor: '2026-10-25T00:00:00+02:00'}, 16, 3600).toISOString()",
    )
    assert start == "2026-10-25T14:00:00.000Z"


def test_quarter_hour_slots_are_named_hh_mm(page):
    label = _call(
        page,
        "Slots.hhmm(Slots.slotStartTime({anchor: '2026-11-08T00:00:00+00:00'}, 70, 900))",
    )
    assert label == "17:30"


def test_the_current_slot_comes_from_the_payload_not_the_clock(page):
    assert _call(page, "Slots.payloadSlot({current_slot: 5}, 900, new Date('2026-11-08T17:39:00Z'))") == 5
    assert _call(page, "Slots.payloadSlot({}, 900, new Date('2026-11-08T17:39:00Z'))") == 70
    assert _call(page, "Slots.payloadSlot(null, 3600, new Date('2026-11-08T17:39:00Z'))") == 17
