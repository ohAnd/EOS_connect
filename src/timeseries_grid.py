"""
Placing timestamped series onto the optimizer's slot grid.

Five consumers used to lay the same payload format onto the forecast grid with
three different hand-written procedures, and the positional ones are how a
series that starts yesterday ends up served as today (discussion #214). This
module is the one placement they share; only the meaning of a value stays
domain-specific, expressed as the *kind*:

- ``KIND_EXTENSIVE`` — energy per entry (Wh): a coarse entry is divided across
  the slots it spans, overlapping contributions add up. Energy is conserved in
  both directions.
- ``KIND_INTENSIVE`` — a rate (EUR/Wh, °C): slots average what covers them,
  weighted by overlap, so a coarse entry simply holds its value across every
  sub-slot.

The module lives at ``src/`` level because ``src/loads/`` must not import from
``src/interfaces/`` — placement is the one piece both sides share. It never
calls ``datetime.now()``: the anchor comes from the caller, which is what makes
a DST day or a fetch running across midnight well-defined, and what lets tests
pass an explicit anchor instead of patching the clock.

Gap policy deliberately does NOT live here. The callers genuinely differ — PV
and load want 0 for an uncovered slot, prices fill by rule and must report the
first filled slot to the UI — so `place_on_grid` reports per-slot ``coverage``
and decides nothing.
"""

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

try:  # pytz is the zone flavour the interfaces build; zoneinfo needs no help
    from pytz.exceptions import AmbiguousTimeError, NonExistentTimeError
except ImportError:  # pragma: no cover - pytz is a hard dependency in practice

    class AmbiguousTimeError(Exception):
        """Placeholder so the pytz branch degrades instead of raising NameError."""

    class NonExistentTimeError(Exception):
        """Placeholder so the pytz branch degrades instead of raising NameError."""


KIND_EXTENSIVE = "extensive"
KIND_INTENSIVE = "intensive"

#: The optimization horizon in hours. 48 h of 3600 s slots — the EVopt backend,
#: the EOS request builder and the chart all tile exactly this window.
HORIZON_HOURS = 48


class TimeseriesGridError(ValueError):
    """
    An entry that cannot be placed. The message is written for the user and
    names the entry by index; callers may re-wrap it in their own error type
    but should keep the text.
    """


@dataclass
class GridPlacement:
    """What landed where — and how much of each slot the source actually covered."""

    values: list  # slot_count floats; uncovered slots are 0.0
    coverage: list  # slot_count fractions in [0.0, 1.0]
    dropped: int  # entries entirely outside the horizon
    source_count: int  # entries offered by the source


def horizon_slots(time_frame_base, hours=HORIZON_HOURS):
    """Slots in the optimization horizon: 48 hourly, 192 quarter-hourly."""
    return int(hours * 3600) // int(time_frame_base)


def local_midnight(tz, now=None):
    """
    True local midnight of *now*'s day in *tz* — slot 0 of the forecast grid.

    ``now.replace(hour=0, ...)`` is NOT this: on a pytz datetime it keeps
    *now's* UTC offset, so on a DST day the "midnight" it produces is an hour
    off, and ``(now - anchor)`` collapses back to the wall clock. Localizing
    the date fresh attaches midnight's own offset.

    Where the local day *starts* with a transition the date is not enough
    either. A handful of zones shift at or across midnight — America/Havana and
    Atlantic/Azores fall back at 01:00 and 00:00 local, so 00:00 happens twice —
    and pytz's default (``is_dst=False``) picks the second, standard-time one.
    That is an hour after the day actually began, which makes every slot an hour
    late and, during that first hour, ``now - anchor`` NEGATIVE: slot ``-1``
    indexes the last slot of the horizon instead of the first. Slot 0 must be
    the EARLIEST instant of the local day, so the DST reading wins. Where
    midnight does not exist at all (a forward shift at 00:00), the day starts
    at the instant the clocks jump to.
    """
    if now is None:
        now = datetime.now(tz)
    day = now.astimezone(tz)
    naive = datetime(day.year, day.month, day.day)
    if hasattr(tz, "localize"):
        try:
            return tz.localize(naive, is_dst=None)
        except AmbiguousTimeError:
            return tz.localize(naive, is_dst=True)
        except NonExistentTimeError:
            # Walk forward to the first local time that does exist.
            for minutes in range(1, 24 * 60):
                try:
                    return tz.localize(
                        naive + timedelta(minutes=minutes), is_dst=None
                    )
                except (AmbiguousTimeError, NonExistentTimeError):
                    continue
            return tz.localize(naive, is_dst=True)
    # zoneinfo and friends: fold=0 already selects the first occurrence.
    return naive.replace(tzinfo=tz, fold=0)


def slots_between(earlier_anchor, later_anchor, time_frame_base):
    """
    Whole slots from one midnight anchor to another - 96 across an ordinary night at
    quarter hours, 92 or 100 across a DST night. 0 when either anchor is missing.

    When only one of them carries a zone (a part of the program configured without a
    time zone counts naive local time) the two are compared as wall-clock times.
    """
    if earlier_anchor is None or later_anchor is None:
        return 0
    early_aware = earlier_anchor.tzinfo is not None
    late_aware = later_anchor.tzinfo is not None
    if early_aware and late_aware:
        # Through UTC: two datetimes sharing one zoneinfo object subtract as wall
        # time, which would make a 25-hour night 24 hours long.
        earlier_anchor = earlier_anchor.astimezone(timezone.utc)
        later_anchor = later_anchor.astimezone(timezone.utc)
    elif early_aware or late_aware:
        earlier_anchor = earlier_anchor.replace(tzinfo=None)
        later_anchor = later_anchor.replace(tzinfo=None)
    seconds = (later_anchor - earlier_anchor).total_seconds()
    return int(round(seconds / float(time_frame_base)))


def parse_anchor(value):
    """A midnight anchor from a datetime or its ISO text, or None when there is none."""
    if isinstance(value, datetime):
        return value
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def reanchor(series, shift, fill, length=None):
    """
    *series* indexed from an anchor *shift* slots later, at the same length.

    Slot-indexed arrays count from a local midnight, and two parts of the program can
    hold different midnights for a few minutes after the day turns. A positive *shift*
    moves to the later anchor: the slots before it are dropped and *fill* pads the end.
    A negative one moves to an earlier anchor and pads the front instead.
    """
    values = list(series or [])
    length = len(values) if length is None else int(length)
    if shift > 0:
        values = values[shift:]
    elif shift < 0:
        values = [fill] * (-shift) + values
    values = values[:length]
    return values + [fill] * (length - len(values))


def carry_to_anchor(values, from_anchor, to_anchor, slot_seconds):
    """
    A midnight-anchored series built at *from_anchor*, read from *to_anchor*.

    Every forecast cache here is built for the local midnight of the moment it
    was fetched, and handed out unchanged until the next fetch. Right after
    midnight that is yesterday's grid: yesterday's 00:00 is read as today's,
    today's real values sit where tomorrow should be, and tomorrow is missing.
    This drops the slots of the day that ended and fills the end with the last
    full day the series still holds - persistence, not zeros: a zero price reads
    as free energy and a zero PV slot as "no sun", and the solver acts on both.

    Returns ``(series, invented_from)``: the series, as long as *values*, and the
    index from which it repeats rather than knows (None when nothing was
    invented). *values* is returned as it is, with None, when the anchors agree,
    when one is missing, or when nothing of it describes today any more.
    """
    values = list(values or [])
    if not values or from_anchor is None or to_anchor is None:
        return values, None
    offset = int(round((to_anchor - from_anchor).total_seconds() / slot_seconds))
    if offset <= 0 or offset >= len(values):
        return values, None
    rest = values[offset:]
    day = int(round(86400 / slot_seconds))
    pattern = rest[-day:] if len(rest) >= day else rest
    filled = list(rest)
    while len(filled) < len(values):
        filled.extend(pattern[: len(values) - len(filled)])
    return filled, len(rest)


def place_on_grid(entries, anchor, slot_count, slot_seconds, kind):
    """
    Lay timestamped entries onto the slot grid by overlap.

    Args:
        entries: ``[{"start": datetime, "end": datetime, "value": number}]``,
            timezone-aware, ``end`` present on every entry (the normalizer
            guarantees that; `profile_from_entries` fills it from the declared
            resolution).
        anchor: The aware datetime slot 0 starts at — local midnight today.
        slot_count: Slots to produce.
        slot_seconds: Length of one slot.
        kind: KIND_EXTENSIVE or KIND_INTENSIVE.

    Returns:
        GridPlacement. ``coverage[i]`` is the fraction of slot i covered by
        source entries — the first uncovered slot is what a price caller
        reports as ``forecast_start_index``, so this function must never paper
        over a hole.

    Raises:
        TimeseriesGridError: An entry without timestamps, a non-numeric or
            non-finite value, or a span of zero or less.
    """
    if kind not in (KIND_EXTENSIVE, KIND_INTENSIVE):
        raise ValueError(f"unknown placement kind {kind!r}")

    values = [0.0] * slot_count
    covered_seconds = [0.0] * slot_count
    horizon_seconds = slot_count * slot_seconds
    anchor_epoch = anchor.timestamp()
    dropped = 0

    for index, entry in enumerate(entries):
        start = entry.get("start")
        if start is None:
            raise TimeseriesGridError(f"entry {index} has no 'start'")
        end = entry.get("end")
        if end is None:
            raise TimeseriesGridError(f"entry {index} has no 'end'")
        value = _as_number(entry.get("value"), f"entries[{index}].value")

        # Via the epoch, never by subtracting the datetimes directly. Two aware
        # datetimes that share a zoneinfo tzinfo subtract in WALL-CLOCK mode
        # (PEP 495), so the repeated hour of an autumn transition would cancel
        # itself out and two different instants would land on the same slot.
        # pytz is unaffected - it attaches a fixed offset - but the grid must
        # not depend on which flavour the caller happens to use.
        begin = start.timestamp() - anchor_epoch
        finish = end.timestamp() - anchor_epoch
        span = finish - begin
        if span <= 0:
            raise TimeseriesGridError(
                f"entry {index} ends at or before it starts - check the source's "
                "timestamps"
            )

        if finish <= 0 or begin >= horizon_seconds:
            dropped += 1
            continue

        first = max(0, int(begin // slot_seconds))
        last = min(slot_count - 1, int((finish - 1e-9) // slot_seconds))
        for slot in range(first, last + 1):
            slot_begin = slot * slot_seconds
            overlap = min(finish, slot_begin + slot_seconds) - max(begin, slot_begin)
            if overlap <= 0:
                continue
            covered_seconds[slot] += overlap
            if kind == KIND_EXTENSIVE:
                values[slot] += value * (overlap / span)
            else:
                values[slot] += value * overlap

    if kind == KIND_INTENSIVE:
        values = [
            total / seconds if seconds > 0 else 0.0
            for total, seconds in zip(values, covered_seconds)
        ]

    coverage = [
        min(1.0, seconds / slot_seconds) for seconds in covered_seconds
    ]
    return GridPlacement(
        values=values,
        coverage=coverage,
        dropped=dropped,
        source_count=len(entries),
    )


def clamp_report(values, lower, upper):
    """
    Clamp a series into [lower, upper] and report the damage in one piece.

    One aggregated warning instead of one log line per slot: a payload with a
    wrong unit produces 192 out-of-range values, and 192 WARNING records evict
    real alerts from the UI's bounded history.

    Returns:
        (clamped_values, clamped_count, worst_offender) — worst_offender is the
        original value farthest outside the band, or None when nothing clamped.
    """
    clamped = []
    count = 0
    worst = None

    def _distance(number):
        if number < lower:
            return lower - number
        return number - upper

    for value in values:
        if value < lower or value > upper:
            count += 1
            if worst is None or _distance(value) > _distance(worst):
                worst = value
            value = max(lower, min(upper, value))
        clamped.append(value)
    return clamped, count, worst


def _as_number(value, label):
    """Coerce one scalar, rejecting the values that would poison the forecast."""
    if isinstance(value, bool) or value is None:
        raise TimeseriesGridError(f"'{label}' must be a number")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise TimeseriesGridError(f"'{label}' must be a number, got {value!r}") from exc
    if not math.isfinite(number):
        raise TimeseriesGridError(f"'{label}' must be finite, got {value!r}")
    return number
