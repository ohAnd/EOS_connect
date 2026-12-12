"""
Time-variable grid fees (§14a EnWG module 3) on top of the import price (#51).

Under module 3 the grid operator sets, per quarter, windows in which the grid fee
per kWh is higher (HT) or lower (NT) than the standard fee (ST). Price sources that
deliver a final tariff - Tibber, Strømligning, EVCC, a hand-typed fixed_24h array -
carry the standard fee, so their price in such a window is

    source price - ST + window fee

The fees are entered net, as the operator's price sheet lists them, and VAT is
applied to the difference. Everything here is pure: no I/O, no config store.
"""

import logging
import re
from datetime import timedelta, timezone

logger = logging.getLogger("__main__")

#: The resolution module 3 is billed in. A slot is weighted over steps of this
#: width, so a window starting at 17:30 is exact on hourly slots too.
STEP_SECONDS = 900

#: One window: ``HT 17:00-20:00`` or ``NT 22:00-06:00`` (crossing midnight).
_WINDOW = re.compile(r"^(HT|NT)\s+(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})$", re.I)

#: The same syntax for a whole field, for the schema's pattern validation.
WINDOWS_PATTERN = (
    r"^\s*$|^\s*(?:[HhNn][Tt]\s+\d{1,2}:\d{2}\s*-\s*\d{1,2}:\d{2})"
    r"(?:\s*,\s*[HhNn][Tt]\s+\d{1,2}:\d{2}\s*-\s*\d{1,2}:\d{2})*\s*$"
)

QUARTERS = (1, 2, 3, 4)


def _minutes(hours, minutes, text, allow_end_of_day=False):
    hours, minutes = int(hours), int(minutes)
    if allow_end_of_day and hours == 24 and minutes == 0:
        return 1440
    if hours > 23 or minutes > 59:
        raise ValueError(f"'{text}': {hours:02d}:{minutes:02d} is not a time of day")
    return hours * 60 + minutes


def parse_windows(text):
    """
    Read one quarter's windows, e.g. ``"NT 00:00-06:00, HT 17:00-20:00"``.

    A window whose end lies before its start crosses midnight. ``24:00`` is
    accepted as an end. An empty text is a quarter without module 3.

    Returns:
        list[tuple[str, int, int]]: ``(tariff, start_minute, end_minute)`` with
        the tariff upper-cased; a midnight-crossing window keeps ``end < start``.

    Raises:
        ValueError: on a malformed window, an empty window or overlapping windows.
    """
    windows = []
    for part in (text or "").split(","):
        part = part.strip()
        if not part:
            continue
        match = _WINDOW.match(part)
        if not match:
            raise ValueError(f"'{part}' is not a window like 'HT 17:00-20:00'")
        tariff, start_h, start_m, end_h, end_m = match.groups()
        start = _minutes(start_h, start_m, part)
        end = _minutes(end_h, end_m, part, allow_end_of_day=True)
        if start == end % 1440:
            raise ValueError(f"'{part}' is empty or covers the whole day")
        windows.append((tariff.upper(), start, end))

    covered = {}
    for tariff, start, end in windows:
        for minute in _covered_minutes(start, end):
            if minute in covered:
                raise ValueError(
                    f"'{tariff}' overlaps '{covered[minute]}' at "
                    f"{minute // 60:02d}:{minute % 60:02d}"
                )
            covered[minute] = tariff
    return windows


def _covered_minutes(start, end):
    if end > start:
        return range(start, end)
    return list(range(start, 1440)) + list(range(0, end))


def _quarter(month):
    return (month - 1) // 3 + 1


class GridFeeSchedule:
    """The configured module 3 fees and each quarter's windows."""

    def __init__(self, standard_ct, high_ct, low_ct, vat_pct, windows):
        """
        Args:
            standard_ct (float): ST, net ct/kWh.
            high_ct (float): HT, net ct/kWh.
            low_ct (float): NT, net ct/kWh.
            vat_pct (float): VAT applied to the fee difference, in percent.
            windows (dict[int, list]): Per quarter, the result of ``parse_windows``.
        """
        gross = 1 + vat_pct / 100.0
        # The difference to ST, gross, in EUR/Wh - the unit every price series uses.
        self._delta = {
            "HT": (high_ct - standard_ct) * gross / 100000,
            "NT": (low_ct - standard_ct) * gross / 100000,
        }
        # Per quarter, the tariff of each minute of the day that is not ST.
        self._minute_tariff = {
            quarter: self._expand(windows.get(quarter) or []) for quarter in QUARTERS
        }

    @staticmethod
    def _expand(windows):
        tariffs = {}
        for tariff, start, end in windows:
            for minute in _covered_minutes(start, end):
                tariffs[minute] = tariff
        return tariffs

    @classmethod
    def from_config(cls, price_config):
        """
        Build the schedule from the ``price`` config section.

        Returns:
            GridFeeSchedule or None: None while the feature is off, and when the
            configuration cannot be read - prices then stay as the source sent
            them, and the log says why.
        """
        config = price_config or {}
        if not config.get("grid_fee_schedule_enabled", False):
            return None
        try:
            standard = float(config.get("grid_fee_standard_ct", 0) or 0)
            high = float(config.get("grid_fee_high_ct", 0) or 0)
            low = float(config.get("grid_fee_low_ct", 0) or 0)
            vat = float(config.get("grid_fee_vat_pct", 19) or 0)
        except (TypeError, ValueError) as err:
            logger.error(
                "[PRICE-IF] Grid fees (module 3) not applied - a fee is not a number: %s",
                err,
            )
            return None
        windows = {}
        for quarter in QUARTERS:
            text = config.get(f"grid_fee_windows_q{quarter}", "") or ""
            try:
                windows[quarter] = parse_windows(text)
            except ValueError as err:
                logger.error(
                    "[PRICE-IF] Grid fees (module 3) not applied - Q%d windows: %s",
                    quarter,
                    err,
                )
                return None
        if not any(windows.values()):
            logger.warning(
                "[PRICE-IF] Grid fees (module 3) are on, but no quarter has a window"
                " - prices stay as the source sends them"
            )
        return cls(standard, high, low, vat, windows)

    def delta_at(self, local_time):
        """The fee difference to ST at *local_time*, gross, in EUR/Wh."""
        tariff = self._minute_tariff[_quarter(local_time.month)].get(
            local_time.hour * 60 + local_time.minute
        )
        return self._delta.get(tariff, 0.0)

    def adjust(self, prices, anchor, slot_seconds, time_zone):
        """
        Add each slot's fee difference to *prices*.

        Slot *i* starts ``i * slot_seconds`` of real time after *anchor* (local
        midnight), so a DST day keeps every slot at its true local time. A slot
        wider than a quarter hour gets the average over its quarter hours.

        Returns:
            list[float]: A new list; *prices* is not changed.
        """
        start_utc = anchor.astimezone(timezone.utc)
        steps = max(1, int(slot_seconds) // STEP_SECONDS)
        step = timedelta(seconds=int(slot_seconds) / steps)
        adjusted = []
        for index, price in enumerate(prices):
            slot_start = start_utc + timedelta(seconds=index * int(slot_seconds))
            delta = sum(
                self.delta_at((slot_start + n * step).astimezone(time_zone))
                for n in range(steps)
            ) / steps
            adjusted.append(round(price + delta, 9) if delta else price)
        return adjusted
