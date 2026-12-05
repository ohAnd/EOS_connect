# -*- coding: utf-8 -*-
"""
This module provides the `FeedInPriceInterface` class for retrieving and processing electricity
feed-in (export) price data from various sources.

Supported sources:
    - Elpris (Dänemark): Spot-Preise für stromexport (served in EUR/kWh)
    - Strømligning (Denmark): sale price after production tariffs (DKK/kWh)
    - EPEX-Spot (EU/AT): Netto-Börsenpreise via Akkudoktor (in ct/kWh)
    - EVCC: Real-time feed-in tariffs from EVCC charger (in EUR/kWh)
    - Fixed: Statischer Einspeisepreis (in ct/kWh)

Features:
    - Fetches and updates feed-in prices from external APIs
    - All prices use ct/kWh (cent per kilowatt-hour) for consistent user experience
    - Provides dynamic price array to optimizer (instead of constant value)
    - Background thread for periodic price updates with retry and fallback logic
    - Supports both hourly (48h) and 15-minute intervals (96h/192 slots)
    - Handles negative prices and fallback scenarios

Usage:
    config = {
        "source": "elpris_dk",
        "zone": "DK1",
        "static_adder_ct_kwh": 3.5,  # 3.5 ct/kWh (standard unit)
        "multiplier": 1.0,
    }
    feed_in_interface = FeedInPriceInterface(config, time_frame_base=3600, timezone="Europe/Berlin")
    feed_in_interface.update_prices(tgt_duration=48)  # anchors at local midnight
    current_feedin = feed_in_interface.get_current_feedin_prices()
"""

from datetime import datetime, timedelta, timezone as dt_timezone
import logging
import threading
import requests
import pytz

try:  # running from src/ — src/ is on sys.path
    from timeseries_grid import carry_to_anchor, horizon_slots, local_midnight
except ImportError:  # imported as src.interfaces (tests)
    from ..timeseries_grid import carry_to_anchor, horizon_slots, local_midnight
try:  # running from src/ — src/ is on sys.path
    from timeseries_grid import KIND_INTENSIVE, TimeseriesGridError, place_on_grid
except ImportError:  # imported as src.interfaces (tests)
    from ..timeseries_grid import KIND_INTENSIVE, TimeseriesGridError, place_on_grid
try:  # running from src/ — src/ is on sys.path
    from interfaces.http_fetch import bearer_request_kwargs
except ImportError:  # imported as src.interfaces (tests)
    from .http_fetch import bearer_request_kwargs
from .forecast_metadata import ForecastMetadataMixin, carried_metadata
from .price_interface import (
    STROMLIGNING_HEADERS,
    STROMLIGNING_RESOLUTION_MINUTES,
    fill_price_gaps,
    stromligning_forecast_marker,
)
from .timeseries_normalizer import (
    PRICE_UNIT_TO_EUR_PER_WH,
    TEMPLATE_DOCS_URL,
    TimeseriesFormatError,
    convert_price_values,
    detect_resolution_seconds,
    extract_json_path,
    median_span_seconds,
    normalize_entries,
)

logger = logging.getLogger("__main__")
logger.info("[FEEDIN-IF] loading module")

ELPRIS_API_BASE = "https://www.elprisenligenu.dk/api/v1/prices"
AKKUDOKTOR_API_PRICES = "https://api.akkudoktor.net/prices"
STROMLIGNING_PRODUCTION_API = "https://stromligning.dk/api/prices/production"

# Currency each source serves, where the source itself decides it. Sources the
# user configures the unit for (fixed, evcc, timeseries) are left out on purpose:
# guessing there would warn about setups that are correct.
FEED_IN_SOURCE_CURRENCY = {
    "elpris_dk": "EUR",
    "epex_spot": "EUR",
    "stromligning": "DKK",
}
# The same for grid price sources with a fixed currency. Tibber reports its
# account currency at runtime; evcc, timeseries and fixed_24h carry the user's
# unit, and PriceInterface only defaults them to EUR.
GRID_SOURCE_CURRENCY = {
    "smartenergy_at": "EUR",
    "stromligning": "DKK",
}

# Only used when a record carries DKK but no EXR of its own. Every record the
# API actually serves carries both EUR_per_kWh and EXR, so this is a last
# resort, not the conversion path - a rate frozen into the source silently
# drifts away from the one the prices were published with.
ELPRIS_FALLBACK_DKK_PER_EUR = 7.46


def _as_number(value):
    """
    The value as a float, or None when it is not a usable number.

    bool is an int in Python and would convert to a 1.0 ct/kWh price, so it is
    rejected explicitly.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _utc_stamp(moment):
    """An aware datetime as the UTC ISO stamp Strømligning takes for from/to."""
    return moment.astimezone(dt_timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class FeedInPriceInterface(ForecastMetadataMixin):
    """
    The FeedInPriceInterface class manages electricity feed-in (export) price data retrieval
    and processing from various sources.

    All prices are consistently represented in ct/kWh (cent per kilowatt-hour) for user clarity.

    Attributes:
        source (str): Source of the feed-in price data
            ('elpris_dk', 'epex_spot', 'evcc', 'timeseries', 'stromligning', 'fixed')
        zone (str): Price zone for Elpris (DK1 or DK2)
        static_adder_ct_kwh (float): Static adjustment in the minor unit per kWh —
            ct/kWh, or øre/kWh for stromligning (e.g., 3.5 for transport costs)
        multiplier (float): Relative multiplier (1.0 = no change, 1.05 = +5%)
        time_frame_base (int): Time frame in seconds (3600 = hourly, 900 = 15-min slots)
        time_zone (pytz.timezone): Timezone for date operations
        current_feedin_prices (list): Current feed-in prices per Wh, in the
            source's currency (see get_price_currency)
        default_prices (list): Default fallback prices
        last_successful_prices (list): Last successfully fetched prices for fallback
        consecutive_failures (int): Counter for consecutive API failures
    """

    def __init__(self, config, time_frame_base, timezone="UTC", evcc_interface=None):
        """
        Initialize the FeedInPriceInterface.

        Args:
            config (dict): Configuration dictionary with keys:
                - source: 'elpris_dk', 'epex_spot', 'fixed', 'evcc', 'timeseries'
                  or 'stromligning'
                - zone: 'DK1' or 'DK2' (for elpris_dk only)
                - token: 'supplierId' or 'supplierId/productId' (for stromligning only)
                - static_adder_ct_kwh: Static adjustment in ct/kWh (standard unit)
                - multiplier: Relative multiplier (default 1.0)
                - fixed_price_ct_kwh: Fixed price in ct/kWh (for 'fixed' source)
                - negative_price_switch: Boolean to clamp negative prices to 0 (default: False)
            time_frame_base (int): 3600 for hourly, 900 for 15-minute slots
            timezone (str): Timezone identifier (e.g., 'UTC', 'Europe/Berlin')
            evcc_interface: Optional EVCC interface instance for feed-in price retrieval
        """
        # Defensive check: ensure config is a dict before calling .get() on it
        if not isinstance(config, dict):
            logger.error(
                "[FEEDIN-IF] Configuration is not a dict (got %s). Using empty config. "
                "This indicates a critical configuration loading issue that should be reported.",
                type(config).__name__,
            )
            config = {}

        self.source = config.get("source", "fixed")
        self.zone = config.get("zone", "DK1")
        self.evcc_interface = evcc_interface

        # Primary: ct/kWh format (standard, user-facing unit)
        # Fallback: Support legacy øre format for backward compatibility
        if "static_adder_ct_kwh" in config:
            self.static_adder_ct_kwh = config.get("static_adder_ct_kwh", 0.0)
        else:
            # Legacy: øre format (øre / 100 = ct/kWh)
            self.static_adder_ct_kwh = config.get("static_adder_oere", 0.0) / 100.0

        self.multiplier = config.get("multiplier", 1.0)

        # Fixed price in ct/kWh
        fixed_price_ct_kwh = config.get("fixed_price_ct_kwh", 0.0)
        # Also try legacy key
        if fixed_price_ct_kwh == 0.0 and "fixed_price" in config:
            fixed_price_ct_kwh = config.get("fixed_price", 0.0)
        self.fixed_price_ct_kwh = fixed_price_ct_kwh

        # Negative price switching: if True, clamps negative market prices to 0
        self.negative_price_switch = config.get("negative_price_switch", False)

        # Timeseries source connection (central-HA mode is resolved by the
        # merger into data_url/data_token before this dict is built).
        self.data_url = str(config.get("data_url", "") or "").strip()
        self.data_path = str(config.get("data_path", "") or "attributes.data").strip()
        self.data_token = str(config.get("data_token", "") or "").strip()
        self.value_unit = str(config.get("value_unit", "") or "EUR/kWh").strip()

        # Strømligning: grid supplier, optionally followed by a production agreement.
        self.token = str(config.get("token", "") or "").strip()

        self._init_forecast_metadata()

        self.time_frame_base = time_frame_base
        # Handle both string and pytz.timezone objects
        if isinstance(timezone, str):
            self.time_zone = pytz.timezone(timezone)
        else:
            # Already a pytz timezone object
            self.time_zone = timezone
        self.current_feedin_prices = []
        # The local midnight slot 0 of current_feedin_prices belongs to.
        self._current_anchor = None
        # (grid, feed-in) currency pair last warned about, so a mismatch is
        # logged once per configuration and not on every optimization cycle.
        self._warned_currency_pair = None

        # Default fallback prices (0.5 ct/kWh = 0.000005 EUR/Wh)
        self.default_prices = [0.000005] * 48

        # Retry mechanism
        self.last_successful_prices = []
        self._last_successful_anchor = None
        self.consecutive_failures = 0
        self.max_failures = 24  # Max consecutive failures before using default

        # Warn once per process about a missing Elpris exchange rate rather
        # than on every record of every 15-minute cycle.
        self._elpris_exr_warned = False

        # Background thread attributes
        self._update_thread = None
        self._stop_event = threading.Event()
        self.update_interval = 900  # 15 minutes in seconds

        self._validate_config()
        logger.info(
            "[FEEDIN-IF] Initialized with source: %s, zone: %s, adder: %.2f ct/kWh, "
            "multiplier: %.2f",
            self.source,
            self.zone,
            self.static_adder_ct_kwh,
            self.multiplier,
        )

        # Start background update service
        self._start_update_service()

    def _validate_config(self):
        """Validate configuration parameters."""
        valid_sources = [
            "fixed",
            "elpris_dk",
            "epex_spot",
            "evcc",
            "timeseries",
            "stromligning",
        ]
        if self.source not in valid_sources:
            logger.error(
                "[FEEDIN-IF] Invalid source: %s. Defaulting to 'fixed'.", self.source
            )
            self.source = "fixed"

        if self.source == "elpris_dk" and self.zone not in ["DK1", "DK2"]:
            logger.error(
                "[FEEDIN-IF] Invalid zone for Elpris: %s. Defaulting to DK1.",
                self.zone,
            )
            self.zone = "DK1"

    def _start_update_service(self):
        """Start background thread for periodic price updates."""
        if self._update_thread is None or not self._update_thread.is_alive():
            self._stop_event.clear()
            self._update_thread = threading.Thread(
                target=self._update_prices_loop, daemon=True
            )
            self._update_thread.start()
            logger.debug("[FEEDIN-IF] Background update service started")

    def stop(self):
        """Stop the background update service."""
        self._stop_event.set()
        if self._update_thread and self._update_thread.is_alive():
            self._update_thread.join(timeout=5)
            logger.debug("[FEEDIN-IF] Background update service stopped")

    # Anything a source can throw at the loop. Kept as one tuple so the
    # initial update and the periodic one cannot drift apart.
    _UPDATE_ERRORS = (
        requests.RequestException,
        KeyError,
        ValueError,
        AttributeError,
        TypeError,
        OSError,
        RuntimeError,
    )

    def _update_prices_loop(self):
        """
        Background loop that periodically updates feed-in prices.
        Runs every 15 minutes (900 seconds).

        Each update is guarded on its own. The guard used to wrap the whole
        loop, so the first unexpected API response ended feed-in price updates
        for the lifetime of the process — which is what issue #321 reported:
        one ERROR, one "restarting…", then silence. A bad cycle now costs that
        cycle and nothing more.
        """
        try:
            # Initial update on startup
            self.update_prices(
                horizon_slots(self.time_frame_base),
                local_midnight(self.time_zone),
            )
            logger.debug("[FEEDIN-IF] Initial feed-in price update completed")
        except self._UPDATE_ERRORS as e:
            logger.error(
                "[FEEDIN-IF] Price fetch failed: %s | Config: #price | ACTION REQUIRED",
                e,
            )

        while not self._stop_event.is_set():
            try:
                # Wait for update interval or stop signal
                if self._stop_event.wait(timeout=self.update_interval):
                    break

                # Periodic update
                self.update_prices(
                    horizon_slots(self.time_frame_base),
                    local_midnight(self.time_zone),
                )
                logger.debug("[FEEDIN-IF] Periodic feed-in price update completed")

            except self._UPDATE_ERRORS as e:
                logger.error(
                    "[FEEDIN-IF] Price fetch failed: %s | Config: #price | ACTION REQUIRED",
                    e,
                )
                # Keep looping — the next cycle retries.

        if not self._stop_event.is_set():
            # Unreachable through the guards above. The old code called
            # _start_update_service() here, which could never work: it runs on
            # the very thread it is trying to replace, so the is_alive() guard
            # declines and "restarting…" restarted nothing. Say what actually
            # happened instead of promising a recovery that never came.
            logger.error(
                "[FEEDIN-IF] Background price update thread ended unexpectedly; "
                "feed-in prices will not refresh until EOS Connect is restarted"
            )

    def update_prices(self, tgt_duration, start_time=None):
        """
        Update current feed-in prices based on source and configuration.

        Args:
            tgt_duration (int): Number of hours (48) or 15-min slots (192)
            start_time (datetime, optional): Start time (default: now at midnight)
        """
        if start_time is None:
            # Midnight, not the current hour: the grid is midnight-anchored.
            start_time = local_midnight(self.time_zone)

        prices = self._retrieve_prices(tgt_duration, start_time)

        if not prices:
            self.consecutive_failures += 1

            if (self.consecutive_failures <= self.max_failures and
                    self.last_successful_prices):
                logger.warning(
                    "[FEEDIN-IF] No prices retrieved (failure %d/%d). "
                    "Using last successful prices.",
                    self.consecutive_failures,
                    self.max_failures,
                )
                # On the grid of the day they were fetched - yesterday's, after
                # midnight - for as long as the fallback lasts, which is hours.
                kept, invented_from = carry_to_anchor(
                    self.last_successful_prices,
                    self._last_successful_anchor,
                    start_time,
                    self.time_frame_base,
                )
                if invented_from is not None:
                    self._set_forecast_metadata(*carried_metadata(
                        self.forecast_start_index, self.forecast_type,
                        self.forecast_source, len(kept), invented_from,
                    ))
                prices = kept[:tgt_duration]
            else:
                logger.error(
                    "[FEEDIN-IF] Failed to retrieve prices after %d attempts. "
                    "Using default prices.",
                    self.max_failures,
                )
                # default_prices is a 48-entry hourly array; stretch it to
                # whatever the configured resolution asks for rather than
                # testing for the literal 192.
                prices = self.default_prices
                if self.time_frame_base != 3600:
                    per_hour = 3600 // self.time_frame_base
                    prices = [p for p in prices for _ in range(per_hour)]
                prices = prices[:tgt_duration]
        else:
            self.consecutive_failures = 0
            self.last_successful_prices = prices.copy()
            self._last_successful_anchor = start_time

        self.current_feedin_prices = prices
        self._current_anchor = start_time
        logger.debug(
            "[FEEDIN-IF] Prices updated for %d slots starting from %s",
            tgt_duration,
            start_time.strftime("%Y-%m-%d %H:%M"),
        )

    def get_current_feedin_prices(self):
        """
        Get current feed-in prices.

        Returns:
            list: Feed-in prices per Wh in the source's currency — EUR/Wh,
            or DKK/Wh for stromligning (see get_price_currency)
        """
        return self._carried()[0]

    def get_forecast_metadata(self):
        """The triple for the array get_current_feedin_prices serves - see _carried."""
        return dict(zip(
            ("forecast_start_index", "forecast_type", "forecast_source"),
            self._carried()[1:],
        ))

    def _carried(self):
        """
        The current prices and their forecast triple, read from today's midnight.

        They are refreshed every 15 minutes, not at midnight: in between, slot 0 is
        yesterday's 00:00. Carried onto today's grid, the day that ended drops out
        and the last known day stands in for tomorrow, marked as repetition.

        Returns:
            tuple: (prices, forecast_start_index, forecast_type, forecast_source)
        """
        prices = self.current_feedin_prices
        triple = (self.forecast_start_index, self.forecast_type, self.forecast_source)
        carried, invented_from = carry_to_anchor(
            prices, self._current_anchor, local_midnight(self.time_zone),
            self.time_frame_base,
        )
        if invented_from is None:
            return (prices,) + triple
        return (carried,) + carried_metadata(*triple, len(carried), invented_from)

    def get_price_currency(self):
        """
        The currency the configured source serves its prices in.

        Returns:
            str or None: ISO 4217 code, or None where the source does not say
            (fixed, evcc and timeseries carry whatever unit the user set up).
        """
        return FEED_IN_SOURCE_CURRENCY.get(self.source)

    def check_currency_match(self, grid_source, reported_currency):
        """
        Warn when feed-in and grid prices arrive in different currencies.

        The optimizer compares both arrays 1:1, so DKK feed-in prices next to
        EUR grid prices are off by the exchange rate (about 7.5) without any
        error. Logged once per currency pair; a matching or unknown pair
        clears it, so switching back and forth warns again.

        Args:
            grid_source (str): The grid price source (``price.source``).
            reported_currency (str): What ``PriceInterface.get_price_currency()``
                reports. Trusted for Tibber only, which reads it from the
                account; for the other sources it is a default, not a fact.

        Returns:
            bool: False only when both currencies are known and differ.
        """
        if grid_source == "tibber":
            grid_currency = reported_currency
        else:
            grid_currency = GRID_SOURCE_CURRENCY.get(grid_source)
        feed_in_currency = self.get_price_currency()
        known = grid_currency and feed_in_currency
        if not known or grid_currency == feed_in_currency:
            self._warned_currency_pair = None
            return True

        pair = (grid_currency, feed_in_currency)
        if pair != self._warned_currency_pair:
            self._warned_currency_pair = pair
            logger.warning(
                "[FEEDIN-IF] Feed-in prices from '%s' are in %s, grid prices in %s "
                "— the optimizer compares them 1:1. Pick sources in the same "
                "currency | Config: #price | ACTION REQUIRED",
                self.source,
                feed_in_currency,
                grid_currency,
            )
        return False

    def _retrieve_prices(self, tgt_duration, start_time):
        """
        Retrieve prices based on configured source.

        Args:
            tgt_duration (int): Target duration
            start_time (datetime): Start time for retrieval

        Returns:
            list: Prices per Wh in the source's currency (EUR/Wh, DKK/Wh for
            stromligning) or empty list on error
        """
        if self.source == "elpris_dk":
            return self._apply_adjustments(
                self._fetch_elpris_prices(tgt_duration, start_time)
            )
        elif self.source == "epex_spot":
            return self._apply_adjustments(
                self._fetch_epex_spot_prices(tgt_duration, start_time)
            )
        elif self.source == "evcc":
            # The adder/multiplier/negative-switch trio used to be a silent
            # no-op on this path (every field offered, none applied).
            return self._apply_adjustments(
                self._fetch_evcc_prices(tgt_duration, start_time)
            )
        elif self.source == "timeseries":
            return self._apply_adjustments(
                self._fetch_timeseries_prices(tgt_duration, start_time)
            )
        elif self.source == "stromligning":
            return self._apply_adjustments(
                self._fetch_stromligning_prices(tgt_duration, start_time)
            )
        elif self.source == "fixed":
            return self._fetch_fixed_price(tgt_duration, start_time)
        else:
            logger.error(
                "[FEEDIN-IF] Unknown source: %s. Defaulting to fixed price.", self.source
            )
            return self._fetch_fixed_price(tgt_duration, start_time)

    def _fetch_elpris_prices(self, tgt_duration, start_time):
        """
        Fetch feed-in prices from the Elpris API (Dänemark).

        API: https://www.elprisenligenu.dk/elpris-api — one JSON file per day
        and zone, holding 24 hourly records. Tomorrow's file appears around
        13:00 CET; until then only today exists and the day is repeated, as
        before. Both days are fetched because the optimizer's horizon is 48h
        and a repeated today is a guess, not a price.

        Returns raw EUR/Wh: the static adder, the multiplier and the negative
        clamp are applied centrally in _retrieve_prices via _apply_adjustments,
        the same way the evcc and timeseries sources do it.

        Args:
            tgt_duration (int): 48 (hourly) or 192 (15-min slots)
            start_time (datetime): Local midnight of day one

        Returns:
            list: Prices in EUR/Wh or empty list on error
        """
        prices_eur_wh = self._fetch_elpris_day(start_time)
        if not prices_eur_wh:
            logger.warning(
                "[FEEDIN-IF] Elpris returned no usable prices for %s on %s",
                self.zone,
                start_time.strftime("%Y-%m-%d"),
            )
            return []

        tomorrow = start_time + timedelta(days=1)
        prices_tomorrow = self._fetch_elpris_day(tomorrow, required=False)
        if prices_tomorrow:
            prices_eur_wh = prices_eur_wh + prices_tomorrow
        else:
            logger.debug(
                "[FEEDIN-IF] Elpris: %s not published yet, repeating today's "
                "%d values for the second day",
                tomorrow.strftime("%Y-%m-%d"),
                len(prices_eur_wh),
            )

        logger.debug(
            "[FEEDIN-IF] Fetched %d Elpris prices from %s",
            len(prices_eur_wh),
            self.zone,
        )

        # Expand to the configured resolution, cycle if only one day arrived,
        # and cut to the horizon.
        return self._extend_prices_to_duration(prices_eur_wh, tgt_duration)

    def _fetch_elpris_day(self, day, required=True):
        """
        Fetch one calendar day of Elpris prices as raw EUR/Wh.

        The v1 endpoint answers with a bare JSON array of hourly records::

            [{"DKK_per_kWh": 0.8523, "EUR_per_kWh": 0.114, "EXR": 7.476273,
              "time_start": "2026-10-11T00:00:00+02:00",
              "time_end": "2026-10-11T01:00:00+02:00"}, ...]

        This parser used to ask for a ``prices`` key holding ``price`` fields —
        a shape the API has never served. ``.get()`` on the array raised
        AttributeError on every startup and killed the price thread (#321).

        Args:
            day (datetime): Calendar day to fetch.
            required (bool): False for tomorrow, whose file simply does not
                exist before the day-ahead auction clears. A 404 is then an
                expected state, not an error worth logging as one.

        Returns:
            list: Prices in EUR/Wh, empty on any failure.
        """
        url = f"{ELPRIS_API_BASE}/{day.strftime('%Y/%m-%d')}_{self.zone}.json"

        try:
            logger.debug("[FEEDIN-IF] Fetching Elpris prices from: %s", url)
            response = requests.get(url, timeout=10)
            response.raise_for_status()
            entries = self._elpris_entries(response.json())
        except requests.RequestException as e:
            logger.log(
                logging.ERROR if required else logging.DEBUG,
                "[FEEDIN-IF] Elpris API request failed (%s): %s",
                url,
                e,
            )
            return []
        except (KeyError, ValueError, AttributeError, TypeError) as e:
            logger.error("[FEEDIN-IF] Elpris API response parsing failed: %s", e)
            return []

        prices_eur_wh = []
        skipped = []
        for entry in entries:
            price_eur_kwh = self._elpris_price_eur_kwh(entry)
            if price_eur_kwh is None:
                skipped.append(entry)
                continue
            prices_eur_wh.append(
                round(price_eur_kwh * PRICE_UNIT_TO_EUR_PER_WH["EUR/kWh"], 9)
            )

        if skipped:
            # Naming the keys that did arrive makes a provider-side rename
            # readable from the log instead of showing up as silent zeros.
            first = skipped[0]
            logger.warning(
                "[FEEDIN-IF] Elpris: skipped %d of %d entries carrying neither "
                "EUR_per_kWh nor DKK_per_kWh (keys present: %s)",
                len(skipped),
                len(entries),
                ", ".join(sorted(first)) if isinstance(first, dict)
                else type(first).__name__,
            )

        return prices_eur_wh

    @staticmethod
    def _elpris_entries(data):
        """
        Unwrap an Elpris payload into the list of hourly records.

        The array is the real shape. A wrapper object is accepted anyway so a
        future provider change degrades to "no prices this cycle" instead of
        taking the background thread down with it.
        """
        if isinstance(data, list):
            return data

        if isinstance(data, dict):
            for key in ("prices", "records", "data"):
                nested = data.get(key)
                if isinstance(nested, list):
                    return nested
            logger.warning(
                "[FEEDIN-IF] Elpris response is an object without a price "
                "array (keys: %s)",
                ", ".join(sorted(data)) or "none",
            )
            return []

        logger.warning(
            "[FEEDIN-IF] Elpris response is %s, expected a list of hourly prices",
            type(data).__name__,
        )
        return []

    def _elpris_price_eur_kwh(self, entry):
        """
        EUR/kWh for one Elpris record, or None when it carries no price.

        ``EUR_per_kWh`` is taken as published. ``DKK_per_kWh`` is converted with
        the record's own ``EXR`` — the provider's DKK/EUR rate for that very
        day — rather than with a rate pinned in this file.
        """
        if not isinstance(entry, dict):
            return None

        eur_per_kwh = _as_number(entry.get("EUR_per_kWh"))
        if eur_per_kwh is not None:
            return eur_per_kwh

        dkk_per_kwh = _as_number(entry.get("DKK_per_kWh"))
        if dkk_per_kwh is None:
            return None

        exr = _as_number(entry.get("EXR"))
        if not exr:
            exr = ELPRIS_FALLBACK_DKK_PER_EUR
            if not self._elpris_exr_warned:
                logger.warning(
                    "[FEEDIN-IF] Elpris records carry no usable EXR rate; "
                    "converting DKK with the static fallback %.2f DKK/EUR",
                    ELPRIS_FALLBACK_DKK_PER_EUR,
                )
                self._elpris_exr_warned = True

        return dkk_per_kwh / exr

    def _fetch_epex_spot_prices(self, tgt_duration, start_time):
        """
        Fetch feed-in prices from EPEX-Spot via Akkudoktor API.

        Uses Akkudoktor's netto prices (without taxes/fees) as base and
        returns raw EUR/Wh; the adder, multiplier and negative clamp are
        applied centrally in _retrieve_prices via _apply_adjustments.

        Args:
            tgt_duration (int): 48 (hourly) or 192 (15-min slots)
            start_time (datetime): Start time

        Returns:
            list: Prices in EUR/Wh or empty list on error
        """
        try:
            start_date = start_time.strftime("%Y-%m-%d")
            end_date = (start_time + timedelta(days=1)).strftime("%Y-%m-%d")
            url = f"{AKKUDOKTOR_API_PRICES}?start={start_date}&end={end_date}"

            logger.debug("[FEEDIN-IF] Fetching EPEX prices from: %s", url)
            response = requests.get(url, timeout=10)
            response.raise_for_status()

            data = response.json()
            prices_list = data.get("values", [])

            if not prices_list:
                logger.warning("[FEEDIN-IF] Akkudoktor API returned empty price list")
                return []

            # The API publishes ct/kWh (eurocentPerKWh); convert to the
            # internal EUR/Wh and leave the corrections to _apply_adjustments.
            prices_eur_wh = [
                round(
                    (_as_number(price_entry.get("marketpriceEurocentPerKWh")) or 0.0)
                    * PRICE_UNIT_TO_EUR_PER_WH["ct/kWh"],
                    9,
                )
                for price_entry in prices_list
            ]

            logger.debug(
                "[FEEDIN-IF] Fetched %d EPEX prices from Akkudoktor",
                len(prices_eur_wh),
            )

            # Extend to 48 or 96 hours if needed
            prices_eur_wh = self._extend_prices_to_duration(prices_eur_wh, tgt_duration)

            return prices_eur_wh

        except requests.RequestException as e:
            logger.error("[FEEDIN-IF] Akkudoktor API request failed: %s", e)
            return []
        except (KeyError, ValueError, AttributeError, TypeError) as e:
            logger.error("[FEEDIN-IF] Akkudoktor API response parsing failed: %s", e)
            return []

    def _apply_adjustments(self, prices):
        """
        Apply the feed-in corrections to freshly fetched dynamic prices.

        Feed-in's established convention: (price + static_adder) * multiplier —
        the multiplier is a plain factor here (1.0 = unchanged), unlike the
        grid-price side's (1 + relative) form; existing configs rely on it.
        negative_price_switch then clamps below zero to 0.

        The adder is in the minor unit of the prices' currency — ct/kWh for
        EUR, øre/kWh for DKK — and /100000 turns either into the per-Wh major
        unit the prices are in.
        """
        if not prices:
            return prices
        adder = self.static_adder_ct_kwh / 100000
        adjusted = [
            round((price + adder) * self.multiplier, 9) for price in prices
        ]
        if self.negative_price_switch:
            adjusted = [max(0.0, price) for price in adjusted]
        return adjusted

    def _fetch_timeseries_prices(self, tgt_duration, start_time):
        """
        Fetch feed-in prices from a user-provided timeseries endpoint.

        The same chain the grid-price timeseries source runs: shared normalizer
        (field aliases, authoritative ends), unit conversion, intensive overlap
        placement against the window anchor, and the established gap policy —
        with the filled tail reported through the forecast metadata.

        Returns:
            list: Prices in EUR/Wh for the full horizon, or [] on error (the
            caller's fallback chain then serves the last good data).
        """
        if not self.data_url:
            logger.error(
                "[FEEDIN-IF] feed_in_data_url not configured for the timeseries "
                "source"
            )
            return []

        try:
            response = requests.get(
                self.data_url, **bearer_request_kwargs(self.data_token)
            )
            response.raise_for_status()
            payload = response.json()
        except requests.exceptions.RequestException as exc:
            logger.error("[FEEDIN-IF] Timeseries source request failed: %s", exc)
            return []
        except ValueError:
            logger.error("[FEEDIN-IF] Timeseries source response is not valid JSON")
            return []

        raw_entries = extract_json_path(payload, self.data_path, label="FEEDIN-IF")
        if not isinstance(raw_entries, list):
            logger.error(
                "[FEEDIN-IF] No timeseries array at path '%s'", self.data_path
            )
            return []

        try:
            entries = normalize_entries(raw_entries, self.time_zone, label="FEEDIN-IF")
            convert_price_values(entries, self.value_unit)
        except TimeseriesFormatError as exc:
            logger.error("[FEEDIN-IF] Invalid feed-in timeseries: %s", exc)
            return []

        resolution_seconds = detect_resolution_seconds(
            entries
        ) or median_span_seconds(entries)
        if resolution_seconds is None:
            logger.error("[FEEDIN-IF] Could not detect feed-in series resolution")
            return []

        slot_count = tgt_duration
        try:
            placement = place_on_grid(
                entries, start_time, slot_count, self.time_frame_base, KIND_INTENSIVE
            )
        except TimeseriesGridError as exc:
            logger.error("[FEEDIN-IF] Invalid feed-in timeseries: %s", exc)
            return []

        values, _leading, forecast_start = fill_price_gaps(
            placement.values, placement.coverage, slots_per_day=slot_count // 2
        )
        if not values:
            logger.warning(
                "[FEEDIN-IF] None of %d feed-in entries fell into the %d-slot "
                "window starting %s — keeping the last good prices. If the "
                "source renders UTC without an offset, every slot is shifted. "
                "See %s",
                placement.source_count,
                slot_count,
                start_time.isoformat(),
                TEMPLATE_DOCS_URL,
            )
            return []

        if forecast_start is not None:
            self._set_forecast_metadata(
                start_index=forecast_start,
                forecast_type="simple_repetition",
                source=None,
            )
        else:
            self._set_forecast_metadata(
                start_index=None, forecast_type="all_real", source=None
            )

        return [round(value, 9) for value in values]

    def _fetch_evcc_prices(self, tgt_duration, start_time):
        """
        Fetch feed-in prices from EVCC /api/tariff/feedin endpoint with timestamp-aware conversion.

        EVCC provides real-time feed-in tariffs via REST API (typically 15-min intervals).
        This method:
        1. Extracts timestamps and prices from EVCC response
        2. Detects resolution (15-min vs hourly)
        3. Filters to the requested 48-hour window
        4. Converts 15-min to hourly using timestamp-aware slot assignment if needed
        5. Returns exactly tgt_duration slots

        Args:
            tgt_duration (int): 48 (hourly) or 192 (15-min slots)
            start_time (datetime): Start time for the requested window

        Returns:
            list: Prices in EUR/Wh or empty list on error
        """
        # Optional dependency: EVCC not required
        if not self.evcc_interface or not self.evcc_interface.url:
            logger.warning(
                "[FEEDIN-IF] EVCC interface not available or URL not configured. "
                "Cannot fetch feed-in prices from EVCC."
            )
            return []

        try:
            evcc_url = self.evcc_interface.url.rstrip("/")

            # Fetch feed-in tariff (export prices)
            feed_in_url = f"{evcc_url}/api/tariff/feedin"

            try:
                response = requests.get(feed_in_url, **bearer_request_kwargs())
                response.raise_for_status()
            except requests.exceptions.RequestException as req_err:
                logger.error(f"[FEEDIN-IF] Failed to fetch EVCC feed-in tariff: {req_err}")
                return []

            feed_in_data = response.json()

            # Parse EVCC response format
            # Expected format: {"rates": [{"start": "...", "end": "...", "value": 0.125}, ...]}
            if not isinstance(feed_in_data, dict):
                logger.error(f"[FEEDIN-IF] Invalid EVCC response format: {type(feed_in_data)}")
                return []

            rates = feed_in_data.get("rates", [])
            if not isinstance(rates, list) or not rates:
                logger.error("[FEEDIN-IF] No rates found in EVCC feed-in response")
                return []

            # Log concise summary
            if rates:
                first_rate = rates[0].get("start", "unknown")
                last_rate = rates[-1].get("start", "unknown")
                prices_in_kwh = [float(r.get("value", 0)) for r in rates if "value" in r]
                if prices_in_kwh:
                    avg_price = sum(prices_in_kwh) / len(prices_in_kwh)
                    min_price = min(prices_in_kwh)
                    max_price = max(prices_in_kwh)
                    logger.debug(
                        "[FEEDIN-IF] EVCC feed-in tariff: %d rates from %s to %s, "
                        "avg=%.4f EUR/kWh, range=[%.4f, %.4f]",
                        len(rates),
                        first_rate,
                        last_rate,
                        avg_price,
                        min_price,
                        max_price,
                    )

            # Parse timestamps and convert EUR/kWh to EUR/Wh through the shared
            # normalizer. EVCC renders offsets like '+02:00'; the hand-rolled
            # parser this replaces split the offset off and re-stamped the rest
            # with the zone object, whose pytz default is the LMT offset
            # (+00:53 for Europe/Berlin) - every summer entry landed an hour late.
            try:
                # Lenient for the same reason as the grid-price EVCC path: one
                # malformed rate must not cost the whole fetch.
                entries = normalize_entries(
                    rates, self.time_zone, label="FEEDIN-IF", lenient=True
                )
                convert_price_values(entries, "EUR/kWh")
            except TimeseriesFormatError as exc:
                logger.error("[FEEDIN-IF] Invalid EVCC feed-in rates: %s", exc)
                return []

            # Place by timestamp, exactly as the grid-price and timeseries
            # feed-in paths do. This was the last consumer still laying entries
            # out by POSITION: the timestamps were parsed above and then thrown
            # away, so a series that also published yesterday, or started
            # mid-day, landed on the wrong slots - the #214 defect, on the
            # export side. Overlap placement also makes the resolution
            # conversions below unnecessary: a coarse rate simply holds its
            # value across the slots it spans.
            slot_count = tgt_duration
            try:
                placement = place_on_grid(
                    entries,
                    start_time,
                    slot_count,
                    self.time_frame_base,
                    KIND_INTENSIVE,
                )
            except TimeseriesGridError as exc:
                logger.error("[FEEDIN-IF] Invalid EVCC feed-in rates: %s", exc)
                return []

            prices, _leading, forecast_start = fill_price_gaps(
                placement.values, placement.coverage, slots_per_day=slot_count // 2
            )
            if not prices:
                logger.warning(
                    "[FEEDIN-IF] None of %d EVCC feed-in rates fell into the "
                    "%d-slot window starting %s — keeping the last good prices",
                    placement.source_count,
                    slot_count,
                    start_time.isoformat(),
                )
                return []

            if forecast_start is not None:
                self._set_forecast_metadata(
                    start_index=forecast_start,
                    forecast_type="simple_repetition",
                    source=None,
                )
            else:
                self._set_forecast_metadata(
                    start_index=None, forecast_type="all_real", source=None
                )

            logger.debug(
                "[FEEDIN-IF] Placed %d EVCC feed-in rates onto %d slots "
                "(%d covered)",
                placement.source_count,
                slot_count,
                sum(1 for fraction in placement.coverage if fraction > 0),
            )

            return prices

        except requests.RequestException as e:
            logger.error("[FEEDIN-IF] EVCC feed-in API request failed: %s", e)
            return []
        except (KeyError, ValueError) as e:
            logger.error("[FEEDIN-IF] EVCC feed-in API response parsing failed: %s", e)
            return []

    def _fetch_stromligning_prices(self, tgt_duration, start_time):
        """
        Fetch feed-in prices from Strømligning's production price API.

        API: https://stromligning.dk/api/docs/ (``/api/prices/production``) —
        the spot price excluding VAT, less Energinet's and the grid supplier's
        production tariffs (with their VAT), i.e. what a Danish household is
        paid per exported kWh. With a production agreement's productId the
        electricity company's own deduction is subtracted as well. Published
        prices come per quarter hour; ``forecast=true`` continues the series
        with Strømligning's hourly price forecast.

        The values are DKK/kWh and are passed on as DKK/Wh, exactly as the
        grid-price Stromligning source does, so both sides share one currency.

        Returns:
            list: Prices per slot, or [] on error (the caller's fallback chain
            then serves the last good data).
        """
        parts = [part.strip() for part in self.token.split("/")]
        if not parts[0] or len(parts) > 2 or "" in parts:
            logger.error(
                "[FEEDIN-IF] Stromligning feed-in needs price.feed_in_token as "
                "'supplierId' or 'supplierId/productId' (got %r) | Config: #price "
                "| ACTION REQUIRED",
                self.token,
            )
            return []

        horizon_end = start_time + timedelta(
            seconds=tgt_duration * self.time_frame_base
        )
        params = {
            "supplierId": parts[0],
            "from": _utc_stamp(start_time),
            "to": _utc_stamp(horizon_end),
            "forecast": "true",
            "lean": "true",
        }
        if len(parts) == 2:
            params["productId"] = parts[1]

        try:
            response = requests.get(
                STROMLIGNING_PRODUCTION_API,
                params=params,
                headers=STROMLIGNING_HEADERS,
                timeout=10,
            )
            response.raise_for_status()
            data = response.json()
        except requests.HTTPError as e:
            # The API names the problem in plain text ("Supplier not found",
            # "Company not found for product id: …"); the status line alone
            # does not tell the user which part of the token is wrong.
            status, detail = None, ""
            if e.response is not None:
                status = e.response.status_code
                detail = (e.response.text or "").strip()[:200]
            if status is not None and 400 <= status < 500:
                logger.error(
                    "[FEEDIN-IF] Stromligning rejected price.feed_in_token %r: "
                    "HTTP %s %s | Config: #price | ACTION REQUIRED",
                    self.token,
                    status,
                    detail,
                )
            else:
                logger.error(
                    "[FEEDIN-IF] Stromligning API request failed: HTTP %s %s",
                    status,
                    detail,
                )
            return []
        except requests.RequestException as e:
            logger.error("[FEEDIN-IF] Stromligning API request failed: %s", e)
            return []
        except ValueError as e:
            logger.error("[FEEDIN-IF] Stromligning response is not valid JSON: %s", e)
            return []

        if not isinstance(data, list):
            logger.error(
                "[FEEDIN-IF] Stromligning response is %s, expected a list of prices",
                type(data).__name__,
            )
            return []

        entries = []
        forecast_from = None
        for entry in data:
            try:
                start = datetime.fromisoformat(entry["date"].replace("Z", "+00:00"))
                minutes = STROMLIGNING_RESOLUTION_MINUTES[entry["resolution"]]
                value = float(entry["price"]) / 1000.0
            except (KeyError, TypeError, ValueError, AttributeError):
                logger.debug(
                    "[FEEDIN-IF] Skipping malformed Stromligning entry: %s", entry
                )
                continue
            entries.append(
                {
                    "start": start,
                    "end": start + timedelta(minutes=minutes),
                    "value": value,
                }
            )
            if entry.get("forecast") and (
                forecast_from is None or start < forecast_from
            ):
                forecast_from = start

        slot_count = tgt_duration
        try:
            placement = place_on_grid(
                entries, start_time, slot_count, self.time_frame_base, KIND_INTENSIVE
            )
        except TimeseriesGridError as exc:
            logger.error("[FEEDIN-IF] Invalid Stromligning prices: %s", exc)
            return []

        values, _leading, gap_start = fill_price_gaps(
            placement.values, placement.coverage, slots_per_day=slot_count // 2
        )
        if not values:
            logger.warning(
                "[FEEDIN-IF] None of %d Stromligning prices fell into the %d-slot "
                "window starting %s — keeping the last good prices",
                placement.source_count,
                slot_count,
                start_time.isoformat(),
            )
            return []

        self._set_forecast_metadata(
            *stromligning_forecast_marker(
                forecast_from, start_time, slot_count, self.time_frame_base, gap_start
            )
        )
        return [round(value, 9) for value in values]

    def _fetch_fixed_price(self, tgt_duration, start_time):
        """
        Use fixed feed-in price for all time slots.

        Applies static_adder_ct_kwh and multiplier for consistency with dynamic sources.
        If negative_price_switch enabled, applies clamping based on market prices from
        Akkudoktor.

        Args:
            tgt_duration (int): Target duration
            start_time (datetime): Start time (not used for fixed prices)

        Returns:
            list: Fixed prices in EUR/Wh
        """
        # Apply static adder and multiplier (consistent with dynamic sources)
        price_ct_kwh = (self.fixed_price_ct_kwh + self.static_adder_ct_kwh) * self.multiplier
        # ct/kWh → EUR/Wh (1 ct/kWh = 0.00001 EUR/Wh)
        price_eur_wh = round(price_ct_kwh / 100000, 9)
        prices = [price_eur_wh] * tgt_duration

        logger.debug(
            "[FEEDIN-IF] Using fixed feed-in price: %.2f ct/kWh "
            "(base=%.2f, adder=%.2f, mult=%.2f) = %.9f EUR/Wh",
            price_ct_kwh,
            self.fixed_price_ct_kwh,
            self.static_adder_ct_kwh,
            self.multiplier,
            price_eur_wh,
        )

        # If negative_price_switch enabled, clamp to 0 where market prices are negative
        if self.negative_price_switch:
            market_prices = self._fetch_market_prices_for_reference(tgt_duration, start_time)
            if market_prices:
                # Clamp feed-in to 0 where market price < 0
                prices = [
                    0.0 if market_prices[i] < 0 else prices[i]
                    for i in range(min(len(prices), len(market_prices)))
                ]
                logger.debug(
                    "[FEEDIN-IF] Applied negative_price_switch to fixed prices "
                    "(clamped %d slots to 0 based on market prices)",
                    sum(1 for p in market_prices if p < 0),
                )
            else:
                logger.warning(
                    "[FEEDIN-IF] negative_price_switch enabled but failed to fetch "
                    "market prices"
                )

        return prices

    def _fetch_market_prices_for_reference(self, tgt_duration, start_time):
        """
        Fetch Akkudoktor market prices as reference for negative price detection
        (fixed source only).

        Used to determine when to clamp fixed feed-in prices to 0 when market prices
        are negative.

        Args:
            tgt_duration (int): Target duration
            start_time (datetime): Start time

        Returns:
            list: Prices in EUR/Wh or empty list on error
        """
        try:
            start_date = start_time.strftime("%Y-%m-%d")
            end_date = (start_time + timedelta(days=1)).strftime("%Y-%m-%d")
            url = f"{AKKUDOKTOR_API_PRICES}?start={start_date}&end={end_date}"

            logger.debug("[FEEDIN-IF] Fetching Akkudoktor market prices for reference: %s", url)
            response = requests.get(url, timeout=10)
            response.raise_for_status()

            data = response.json()
            prices_list = data.get("values", [])

            if not prices_list:
                logger.warning(
                    "[FEEDIN-IF] Akkudoktor returned empty market price list for "
                    "reference"
                )
                return []

            prices_eur_wh = []
            for price_entry in prices_list:
                # API returns prices in ct/kWh (without tax)
                price_ct_kwh = price_entry.get("marketpriceEurocentPerKWh", 0.0)
                # Convert ct/kWh → EUR/Wh (1 ct/kWh = 0.00001 EUR/Wh)
                price_eur_wh = round(price_ct_kwh / 100000, 9)
                prices_eur_wh.append(price_eur_wh)

            logger.debug(
                "[FEEDIN-IF] Fetched %d Akkudoktor market prices for reference",
                len(prices_eur_wh),
            )

            # Extend to target duration if needed
            prices_eur_wh = self._extend_prices_to_duration(prices_eur_wh, tgt_duration)
            return prices_eur_wh

        except requests.RequestException as e:
            logger.error("[FEEDIN-IF] Failed to fetch Akkudoktor market prices: %s", e)
            return []
        except (KeyError, ValueError, AttributeError, TypeError) as e:
            logger.error("[FEEDIN-IF] Failed to parse Akkudoktor response: %s", e)
            return []

    def _extend_prices_to_duration(self, prices, tgt_duration):
        """
        Extend price list to target duration by cycling.

        If prices is 24h and target is 48h, duplicate them.
        If time_frame_base is 900 (15-min), expand each hour to 4 slots.

        Args:
            prices (list): Input prices
            tgt_duration (int): Target duration in slots

        Returns:
            list: Extended price list
        """
        if not prices:
            return []

        # For 15-min resolution: expand hourly prices to 4 slots each
        if self.time_frame_base == 900:
            prices = [p for p in prices for _ in range(4)]
            tgt_duration = tgt_duration * 4 if tgt_duration < 100 else tgt_duration

        # If still short, cycle through available prices. Repeating until the
        # horizon is full, rather than extending once: a source shorter than
        # half the horizon used to come back short, and a short array reads
        # downstream as a truncated forecast rather than a repeated one.
        while 0 < len(prices) < tgt_duration:
            prices.extend(prices[: tgt_duration - len(prices)])

        # And never longer than the horizon: on a DST changeover day the
        # providers publish 23 or 25 hourly values, so two days are 47 or 49.
        return prices[:tgt_duration]
