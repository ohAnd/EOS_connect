"""
Forecast caches read between midnight and their next refresh.

Every forecast here is built for the local midnight of the moment it was fetched and
handed out unchanged until the next fetch - every 15 minutes for prices, up to six
hours for PV on Solcast, and for hours when a price source is failing and the last
good prices are kept. Right after midnight that is yesterday's grid: yesterday's
00:00 read as today's, today's real values where tomorrow should be, tomorrow
missing. Each getter now carries its array onto today's midnight and fills the end
with the last known day - never zeros, which read as free energy or no sun.
"""

# pylint: disable=protected-access

from datetime import date, datetime, timedelta
from unittest.mock import Mock

import pytest
import pytz

from src.interfaces.feed_in_price_interface import FeedInPriceInterface
from src.interfaces.forecast_metadata import carried_metadata
from src.interfaces.price_interface import PriceInterface
from src.interfaces.pv_interface import PvInterface
from src.timeseries_grid import carry_to_anchor, local_midnight

TZ = pytz.timezone("Europe/Berlin")


def _midnights():
    """Today's and yesterday's local midnight, and the slots between them."""
    today = local_midnight(TZ)
    yesterday = local_midnight(TZ, datetime.now(TZ) - timedelta(days=1))
    return today, yesterday, int((today - yesterday).total_seconds()) // 3600


# ---------------------------------------------------------------------------
# The two helpers
# ---------------------------------------------------------------------------


class TestCarryToAnchor:
    """timeseries_grid.carry_to_anchor"""

    def test_one_day_on_drops_the_day_and_repeats_the_last_one(self):
        """Hourly, one day on: today, then today again for tomorrow."""
        series, invented_from = carry_to_anchor(
            list(range(48)), TZ.localize(datetime(2026, 9, 4)),
            TZ.localize(datetime(2026, 9, 5)), 3600,
        )
        assert series == list(range(24, 48)) * 2
        assert invented_from == 24

    def test_quarter_hours_move_by_96(self):
        """The same at quarter-hour resolution."""
        series, invented_from = carry_to_anchor(
            list(range(192)), TZ.localize(datetime(2026, 9, 4)),
            TZ.localize(datetime(2026, 9, 5)), 900,
        )
        assert series[0] == 96 and series[96] == 96
        assert invented_from == 96

    def test_the_long_autumn_day_moves_by_25(self):
        """The day that ended had 25 hours; its slot 25 is the new 00:00."""
        series, invented_from = carry_to_anchor(
            list(range(48)), TZ.localize(datetime(2026, 10, 25)),
            TZ.localize(datetime(2026, 10, 26)), 3600,
        )
        assert series[0] == 25
        assert len(series) == 48 and invented_from == 23

    @pytest.mark.parametrize(
        "from_anchor, to_anchor",
        [
            (TZ.localize(datetime(2026, 9, 5)), TZ.localize(datetime(2026, 9, 5))),
            (None, TZ.localize(datetime(2026, 9, 5))),
            # Nothing of a series two days old describes today.
            (TZ.localize(datetime(2026, 9, 3)), TZ.localize(datetime(2026, 9, 5))),
        ],
        ids=["same-day", "no-anchor", "too-old"],
    )
    def test_otherwise_the_series_is_left_as_it_is(self, from_anchor, to_anchor):
        """Same day, no anchor, or nothing of it left that describes today."""
        series, invented_from = carry_to_anchor(list(range(48)), from_anchor, to_anchor, 3600)
        assert series == list(range(48))
        assert invented_from is None


class TestCarriedMetadata:
    """forecast_metadata.carried_metadata"""

    def test_an_all_real_series_gains_a_repeated_tail(self):
        """The repeated day is invention and is marked as such."""
        assert carried_metadata(None, "all_real", "src", 48, 24) == (
            24, "simple_repetition", "src")

    def test_existing_invention_moves_back_with_the_array(self):
        """A forecast tail that was already there starts a day earlier."""
        assert carried_metadata(40, "smart_forecast", "src", 48, 24) == (
            16, "smart_forecast", "src")

    def test_nothing_carried_changes_nothing(self):
        """No carry, no change."""
        assert carried_metadata(40, "smart_forecast", "src", 48, None) == (
            40, "smart_forecast", "src")


# ---------------------------------------------------------------------------
# Grid price
# ---------------------------------------------------------------------------


@pytest.fixture(name="price")
def fixture_price(monkeypatch):
    """A PriceInterface with no update thread."""
    monkeypatch.setattr(
        PriceInterface, "_PriceInterface__start_update_service", lambda self: None
    )
    return PriceInterface({"source": "default"}, time_frame_base=3600, timezone=TZ)


def test_prices_published_yesterday_are_read_from_today(price):
    """Between midnight and the next refresh, slot 0 is today."""
    _, yesterday, day = _midnights()
    price._published = (list(range(48)), None, "all_real", None, yesterday)

    prices = price.get_current_prices()
    assert prices[0] == day
    assert len(prices) == 48
    assert price.get_forecast_metadata()["forecast_start_index"] == 48 - day
    assert price.get_forecast_metadata()["forecast_type"] == "simple_repetition"


def test_prices_published_today_are_untouched(price):
    """A snapshot from today is served exactly as published."""
    today, _, _ = _midnights()
    price._published = (list(range(48)), None, "all_real", None, today)

    assert price.get_current_prices() == list(range(48))
    assert price.get_forecast_metadata()["forecast_type"] == "all_real"


def test_the_price_fallback_carries_the_kept_prices_onto_today(price, monkeypatch):
    """A failing source keeps the last good prices for hours - across midnight too."""
    today, yesterday, day = _midnights()
    price.last_successful_prices = list(range(48))
    price._last_successful_anchor = yesterday
    monkeypatch.setattr(
        price, "_PriceInterface__retrieve_prices_from_akkudoktor", lambda *a: []
    )

    price.update_prices(48, today)

    assert price.get_current_prices()[0] == day
    assert min(price.get_current_prices()) > 0, "never zeros - they read as free energy"


# ---------------------------------------------------------------------------
# Feed-in price
# ---------------------------------------------------------------------------


@pytest.fixture(name="feedin")
def fixture_feedin(monkeypatch):
    """A FeedInPriceInterface with no update thread."""
    monkeypatch.setattr(FeedInPriceInterface, "_start_update_service", lambda self: None)
    return FeedInPriceInterface(
        {"source": "timeseries", "data_url": "http://x", "data_path": "a",
         "value_unit": "EUR/kWh"},
        time_frame_base=3600, timezone=TZ, evcc_interface=Mock(),
    )


def test_feedin_prices_fetched_yesterday_are_read_from_today(feedin):
    """Feed-in prices and their forecast marker move together."""
    _, yesterday, day = _midnights()
    feedin.current_feedin_prices = list(range(48))
    feedin._current_anchor = yesterday

    assert feedin.get_current_feedin_prices()[0] == day
    assert feedin.get_forecast_metadata()["forecast_start_index"] == 48 - day


def test_the_feedin_fallback_carries_the_kept_prices_onto_today(feedin, monkeypatch):
    """The kept feed-in prices land on today, like the grid price."""
    today, yesterday, day = _midnights()
    feedin.last_successful_prices = list(range(48))
    feedin._last_successful_anchor = yesterday
    monkeypatch.setattr(feedin, "_retrieve_prices", lambda *a: [])

    feedin.update_prices(48, today)

    assert feedin.get_current_feedin_prices()[0] == day


# ---------------------------------------------------------------------------
# PV and temperature
# ---------------------------------------------------------------------------

TODAY = date(2026, 11, 26)


@pytest.fixture(name="pv")
def fixture_pv(monkeypatch):
    """A PvInterface on a pinned day, with no update thread."""

    class _NoThread:  # pylint: disable=too-few-public-methods
        """Accepts the constructor call and never runs the loop."""

        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            """Never run the loop."""

    monkeypatch.setattr("threading.Thread", _NoThread)
    pv = PvInterface(
        {"source": "openmeteo"},
        [{"name": "a", "lat": 50.0, "lon": 8.0, "azimuth": 0, "tilt": 30,
          "power": 1000, "powerInverter": 1000, "inverterEfficiency": 0.9}],
        3600, {}, temperature_forecast_enabled=False, timezone="Europe/Berlin",
    )
    pv._local_today = lambda: TODAY
    return pv


def test_a_pv_forecast_published_yesterday_is_read_from_today(pv):
    """Up to six hours on Solcast: yesterday's sun must not be read as today's."""
    pv.pv_forcast_array = list(range(48))
    pv.pv_forcast_array_raw = list(range(48))
    pv._pv_forecast_day = TODAY - timedelta(days=1)

    assert pv.get_current_pv_forecast() == list(range(24, 48)) * 2
    assert pv.get_current_pv_forecast(scale=False)[0] == 24
    assert pv.get_forecast_day_totals()["today_wh"] == sum(range(24, 48))


def test_a_temperature_curve_published_yesterday_is_read_from_today(pv):
    """Same for the temperature curve, which managed loads read too."""
    pv.temp_forecast_array = list(range(48))
    pv._temp_forecast_day = TODAY - timedelta(days=1)

    assert pv.get_current_temp_forecast()[0] == 24


def test_a_forecast_published_today_is_handed_out_as_it_is(pv):
    """A forecast from today is not touched."""
    pv.pv_forcast_array = list(range(48))
    pv._pv_forecast_day = TODAY

    assert pv.get_current_pv_forecast() == list(range(48))


def test_the_getter_hands_out_a_copy(pv):
    """Callers adjust what they get; the cache must not change with them."""
    pv.temp_forecast_array = [10.0] * 48
    pv._temp_forecast_day = TODAY
    pv.get_current_temp_forecast()[0] = 99.0

    assert pv.temp_forecast_array[0] == 10.0
