"""
Time-variable grid fees (§14a EnWG module 3) on the import price (#51).

The grid operator sets HT/NT windows per quarter; inside them the grid fee
differs from the standard fee ST. A final-tariff source carries ST, so its price
becomes ``source - ST + window fee``. Fees come net from the price sheet, VAT is
applied to the difference.
"""

# pylint: disable=protected-access

import logging
from datetime import datetime, timedelta

import pytest
import pytz

from src.interfaces.grid_fees import WINDOWS_PATTERN, GridFeeSchedule, parse_windows
from src.interfaces.price_interface import PriceInterface

BERLIN = pytz.timezone("Europe/Berlin")
# Net ct/kWh: ST 10, HT 20, NT 4, 19 % VAT -> HT +11.9 ct, NT -7.14 ct gross.
HT_DELTA = 10 * 1.19 / 100000
NT_DELTA = -6 * 1.19 / 100000


def _config(**overrides):
    config = {
        "grid_fee_schedule_enabled": True,
        "grid_fee_standard_ct": 10.0,
        "grid_fee_high_ct": 20.0,
        "grid_fee_low_ct": 4.0,
        "grid_fee_vat_pct": 19.0,
        "grid_fee_windows_q1": "NT 00:00-06:00, HT 17:00-20:00",
        "grid_fee_windows_q2": "",
        "grid_fee_windows_q3": "",
        "grid_fee_windows_q4": "NT 22:00-06:00, HT 17:00-20:00",
    }
    config.update(overrides)
    return config


def _midnight(year, month, day):
    return BERLIN.localize(datetime(year, month, day))


# ----------------------------------------------------------------------
# Reading the windows
# ----------------------------------------------------------------------


class TestParseWindows:
    """Reading one quarter's windows."""

    def test_two_windows(self):
        assert parse_windows("NT 00:00-06:00, HT 17:00-20:00") == [
            ("NT", 0, 360),
            ("HT", 1020, 1200),
        ]

    def test_case_and_spacing_do_not_matter(self):
        assert parse_windows(" ht 7:15 - 9:45 ") == [("HT", 435, 585)]

    def test_midnight_can_be_crossed(self):
        assert parse_windows("NT 22:00-06:00") == [("NT", 1320, 360)]

    def test_the_end_of_the_day_is_24_00(self):
        assert parse_windows("NT 22:00-24:00") == [("NT", 1320, 1440)]

    def test_an_empty_quarter_has_no_windows(self):
        assert not parse_windows("")
        assert not parse_windows("   ")

    @pytest.mark.parametrize(
        "text",
        ["XT 10:00-12:00", "HT 10-12", "HT 25:00-26:00", "HT 10:60-11:00", "HT 10:00-10:00"],
    )
    def test_malformed_windows_are_refused(self, text):
        with pytest.raises(ValueError):
            parse_windows(text)

    def test_overlapping_windows_are_refused(self):
        with pytest.raises(ValueError, match="overlaps"):
            parse_windows("NT 22:00-06:00, HT 05:00-08:00")

    @pytest.mark.parametrize(
        "text, valid",
        [
            ("", True),
            ("NT 00:00-06:00, HT 17:00-20:00", True),
            ("ht 7:15-9:45", True),
            ("HT 17-20", False),
            ("HT 17:00-20:00,", False),
        ],
    )
    def test_the_schema_pattern_agrees(self, text, valid):
        import re  # pylint: disable=import-outside-toplevel

        assert bool(re.match(WINDOWS_PATTERN, text)) is valid


# ----------------------------------------------------------------------
# Building the schedule
# ----------------------------------------------------------------------


class TestFromConfig:
    """Building the schedule from the price section."""

    def test_off_is_no_schedule(self):
        assert GridFeeSchedule.from_config(_config(grid_fee_schedule_enabled=False)) is None
        assert GridFeeSchedule.from_config({}) is None

    def test_bad_windows_mean_no_schedule_and_say_which_quarter(self, caplog):
        with caplog.at_level(logging.ERROR):
            schedule = GridFeeSchedule.from_config(_config(grid_fee_windows_q2="HT 1-2"))
        assert schedule is None
        assert any("Q2" in r.message for r in caplog.records)

    def test_on_without_windows_warns(self, caplog):
        empty = {f"grid_fee_windows_q{q}": "" for q in (1, 2, 3, 4)}
        with caplog.at_level(logging.WARNING):
            schedule = GridFeeSchedule.from_config(_config(**empty))
        assert schedule is not None
        assert any("no quarter has a window" in r.message for r in caplog.records)


# ----------------------------------------------------------------------
# Adjusting prices
# ----------------------------------------------------------------------


class TestAdjust:
    """The fee difference per slot."""

    def _adjust(self, prices, anchor, slot_seconds=3600, **overrides):
        schedule = GridFeeSchedule.from_config(_config(**overrides))
        return schedule.adjust(prices, anchor, slot_seconds, BERLIN)

    def test_ht_nt_and_st_on_hourly_slots(self):
        prices = self._adjust([0.0003] * 24, _midnight(2026, 1, 15))
        assert prices[3] == pytest.approx(0.0003 + NT_DELTA)
        assert prices[10] == 0.0003, "ST hours keep the source price"
        assert prices[18] == pytest.approx(0.0003 + HT_DELTA)

    def test_a_quarter_without_windows_is_left_alone(self):
        prices = [0.0003] * 24
        assert self._adjust(prices, _midnight(2026, 5, 15)) == prices

    def test_the_input_list_is_not_changed(self):
        prices = [0.0003] * 24
        self._adjust(prices, _midnight(2026, 1, 15))
        assert prices == [0.0003] * 24

    def test_no_vat_applies_the_net_difference(self):
        prices = self._adjust([0.0] * 24, _midnight(2026, 1, 15), grid_fee_vat_pct=0)
        assert prices[18] == pytest.approx(10 / 100000)

    def test_the_quarter_changes_at_midnight(self):
        """31 March is Q1 (HT at 18:00), 1 April is Q2 (no module 3)."""
        prices = self._adjust([0.0] * 48, _midnight(2026, 3, 31))
        assert prices[18] == pytest.approx(HT_DELTA)
        # No DST change in between (it was on 29 March): slot 42 is 1 April 18:00.
        assert prices[24 + 18] == 0.0

    def test_a_half_hour_window_weighs_half_an_hourly_slot(self):
        prices = self._adjust(
            [0.0] * 24, _midnight(2026, 1, 15), grid_fee_windows_q1="HT 17:30-20:00"
        )
        assert prices[17] == pytest.approx(HT_DELTA / 2)
        assert prices[18] == pytest.approx(HT_DELTA)

    def test_quarter_hour_slots(self):
        prices = self._adjust(
            [0.0] * 96, _midnight(2026, 1, 15), slot_seconds=900,
            grid_fee_windows_q1="HT 17:15-17:45",
        )
        assert prices[68] == 0.0  # 17:00
        assert prices[69] == pytest.approx(HT_DELTA)  # 17:15
        assert prices[70] == pytest.approx(HT_DELTA)  # 17:30
        assert prices[71] == 0.0  # 17:45

    def test_the_window_crosses_midnight(self):
        prices = self._adjust([0.0] * 24, _midnight(2026, 11, 15))
        assert prices[23] == pytest.approx(NT_DELTA)
        assert prices[2] == pytest.approx(NT_DELTA)
        assert prices[7] == 0.0

    def test_the_long_dst_day_keeps_each_slot_at_its_real_time(self):
        """25 October 2026 has 25 hours: slot 18 is 17:00 local, not 18:00."""
        prices = self._adjust([0.0] * 25, _midnight(2026, 10, 25))
        start = _midnight(2026, 10, 25)
        assert (start + timedelta(hours=18)).astimezone(BERLIN).hour == 17
        assert prices[18] == pytest.approx(HT_DELTA)
        assert prices[20] == pytest.approx(HT_DELTA)  # 19:00
        assert prices[21] == 0.0  # 20:00

    def test_the_short_dst_day_keeps_each_slot_at_its_real_time(self):
        """29 March 2026 has 23 hours: slot 16 is 17:00 local."""
        prices = self._adjust([0.0] * 23, _midnight(2026, 3, 29))
        assert prices[15] == 0.0  # 16:00
        assert prices[16] == pytest.approx(HT_DELTA)  # 17:00
        assert prices[19] == 0.0  # 20:00


# ----------------------------------------------------------------------
# In the price interface
# ----------------------------------------------------------------------


def _interface(monkeypatch, source="fixed_24h", **config):
    monkeypatch.setattr(
        "src.interfaces.price_interface.PriceInterface._PriceInterface__start_update_service",
        lambda self: None,
    )
    base = {"source": source, "fixed_24h_array": ",".join(["30"] * 24)}
    base.update(config)
    return PriceInterface(base, time_frame_base=3600, timezone=BERLIN)


class TestPriceInterface:
    """The schedule inside the price interface."""

    def test_off_leaves_the_prices_exactly_as_before(self, monkeypatch):
        iface = _interface(monkeypatch)
        iface.update_prices(48, _midnight(2026, 1, 15))
        assert iface.get_current_prices() == [0.0003] * 48

    def test_a_final_tariff_source_gets_the_windows(self, monkeypatch):
        iface = _interface(monkeypatch, **_config())
        iface.update_prices(48, _midnight(2026, 1, 15))
        prices = iface.get_current_prices()
        assert prices[18] == pytest.approx(0.0003 + HT_DELTA)
        assert prices[3] == pytest.approx(0.0003 + NT_DELTA)
        assert prices[10] == pytest.approx(0.0003)

    def test_an_exchange_source_gets_its_adder_first(self, monkeypatch):
        iface = _interface(
            monkeypatch, source="timeseries", data_url="http://x", fixed_price_adder_ct=10,
            **_config(),
        )
        monkeypatch.setattr(
            iface,
            "_PriceInterface__retrieve_prices_from_url",
            lambda tgt_duration, start_time=None: [0.0001] * tgt_duration,
        )
        iface.update_prices(48, _midnight(2026, 1, 15))
        assert iface.get_current_prices()[18] == pytest.approx(0.0002 + HT_DELTA)

    def test_the_fallback_keeps_what_the_source_sent(self, monkeypatch):
        iface = _interface(monkeypatch, **_config())
        iface.update_prices(48, _midnight(2026, 1, 15))
        assert iface.last_successful_prices == [0.0003] * 48

    def test_a_new_schedule_is_served_without_fetching(self, monkeypatch):
        iface = _interface(monkeypatch)
        iface.update_prices(48, _midnight(2026, 1, 15))
        monkeypatch.setattr(
            iface,
            "_PriceInterface__retrieve_prices",
            lambda *a, **k: pytest.fail("fetched again"),
        )
        iface.reapply_grid_fees(GridFeeSchedule.from_config(_config()))
        assert iface.get_current_prices()[18] == pytest.approx(0.0003 + HT_DELTA)
        iface.reapply_grid_fees(None)
        assert iface.get_current_prices() == [0.0003] * 48

    def test_a_schedule_before_the_first_fetch_is_kept(self, monkeypatch):
        iface = _interface(monkeypatch)
        schedule = GridFeeSchedule.from_config(_config())
        iface.reapply_grid_fees(schedule)
        assert iface.grid_fee_schedule is schedule
        assert iface.get_current_prices() == []
