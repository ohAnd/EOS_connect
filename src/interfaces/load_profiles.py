"""
Named load profiles: extra household load at the hours it happens.

A profile is twelve blocks of two hours, each an extra average power in W - a
home-office day adds load around midday, guests add it in the evening. One profile
can be active per calendar day. An activation is kept with its date, so it survives
a restart and lapses on its own once the day is over.

The extra energy is added to the household forecast before managed loads join it,
so a managed load is never raised.
"""

from datetime import datetime, timedelta, timezone
import logging

try:  # running from src/ — src/ is on sys.path
    from timeseries_grid import local_midnight
except ImportError:  # imported as src.interfaces (tests)
    from ..timeseries_grid import local_midnight

logger = logging.getLogger("__main__")

BLOCKS = 12
BLOCK_HOURS = 24 // BLOCKS
MAX_PROFILES = 8
MAX_WATT = 10000
MAX_NAME_LENGTH = 32
MAX_DAYS = 7
# What the dashboard and MQTT call "no profile". Reserved, so no profile can take it.
STANDARD = "Standard"

DEFAULT_PROFILES = [
    {"name": "Home office", "blocks": [0] * 4 + [300] * 5 + [0] * 3},
    {"name": "Guests evening", "blocks": [0] * 9 + [500] * 3},
    {"name": "Visitors all day", "blocks": [0] * 4 + [200] * 8},
]


def normalize_profiles(value):
    """
    Return *value* as a clean profile list, or raise ValueError saying what is wrong.

    Names are trimmed and must be unique (case ignored); every block is a whole
    number of W between 0 and MAX_WATT.
    """
    if not isinstance(value, list):
        raise ValueError("profiles must be a list")
    if len(value) > MAX_PROFILES:
        raise ValueError(f"at most {MAX_PROFILES} profiles")
    result, seen = [], set()
    for entry in value:
        if not isinstance(entry, dict):
            raise ValueError("each profile must be an object")
        name = str(entry.get("name") or "").strip()
        if not name or len(name) > MAX_NAME_LENGTH:
            raise ValueError(f"a name needs 1 to {MAX_NAME_LENGTH} characters")
        if name.casefold() in seen or name.casefold() == STANDARD.casefold():
            raise ValueError(f"the name '{name}' is taken")
        seen.add(name.casefold())
        blocks = entry.get("blocks")
        if not isinstance(blocks, list) or len(blocks) != BLOCKS:
            raise ValueError(f"'{name}' needs {BLOCKS} blocks")
        watts = []
        for block in blocks:
            if isinstance(block, bool):
                raise ValueError(f"'{name}' has a block that is not a number")
            watt = int(round(float(block)))
            if not 0 <= watt <= MAX_WATT:
                raise ValueError(f"'{name}' has a block outside 0-{MAX_WATT} W")
            watts.append(watt)
        result.append({"name": name, "blocks": watts})
    return result


class LoadProfiles:
    """Holds the load profiles and the days they are active on, and applies them."""

    def __init__(self, time_zone, profiles=None, days=None, on_change=None):
        """
        *days* is a stored activation map ``{"YYYY-MM-DD": name}``. *on_change* is
        called with ``"profiles"`` or ``"days"`` after either has changed.
        """
        self.time_zone = time_zone
        self.on_change = on_change
        try:
            self._profiles = normalize_profiles(
                DEFAULT_PROFILES if profiles is None else profiles
            )
        except (TypeError, ValueError) as exc:
            logger.warning(
                "[LoadProfiles] Stored profiles are unusable (%s) - using the defaults",
                exc,
            )
            self._profiles = normalize_profiles(DEFAULT_PROFILES)
        self._days = {}
        for day, name in (days or {}).items() if isinstance(days, dict) else ():
            try:
                self._days[datetime.strptime(day, "%Y-%m-%d").date()] = str(name)
            except (TypeError, ValueError):
                continue

    # ------------------------------------------------------------------
    # Profiles
    # ------------------------------------------------------------------

    @property
    def profiles(self):
        """The profiles, as copies."""
        return [
            {"name": p["name"], "blocks": list(p["blocks"])} for p in self._profiles
        ]

    def names(self):
        """The profile names, in order."""
        return [profile["name"] for profile in self._profiles]

    def set_profiles(self, value):
        """
        Replace the profiles. Raises ValueError and keeps the old ones if *value* is bad.

        A profile renamed in place keeps its days: same position, old name gone, new
        name not there before. A deleted profile's days lapse.
        """
        new = normalize_profiles(value)
        old_names = self.names()
        new_names = [profile["name"] for profile in new]
        renames = {
            old: fresh
            for old, fresh in zip(old_names, new_names)
            if old != fresh and old not in new_names and fresh not in old_names
        }
        self._profiles = new
        days_changed = False
        for day, name in list(self._days.items()):
            if name in renames:
                self._days[day] = renames[name]
                days_changed = True
        self._notify("profiles")
        if days_changed:
            self._notify("days")

    def _find(self, name):
        """The profile called *name*, case ignored, or None."""
        wanted = str(name or "").strip().casefold()
        for profile in self._profiles:
            if profile["name"].casefold() == wanted:
                return profile
        return None

    # ------------------------------------------------------------------
    # Days
    # ------------------------------------------------------------------

    def _today(self, now):
        """Local midnight and date of *now*'s day; drops the days that are over."""
        midnight = local_midnight(self.time_zone, now or datetime.now(self.time_zone))
        today = midnight.date()
        past = [day for day in self._days if day < today]
        for day in past:
            del self._days[day]
        return midnight, today

    def activate(self, name, start="today", days=1, now=None):
        """
        Make *name* the profile of *days* days from *start* ("today" or "tomorrow").

        An empty name or STANDARD clears those days. Raises ValueError for an unknown
        profile, start or day count.
        """
        if start not in ("today", "tomorrow"):
            raise ValueError("start must be 'today' or 'tomorrow'")
        days = int(days)
        if not 1 <= days <= MAX_DAYS:
            raise ValueError(f"days must be 1 to {MAX_DAYS}")
        clear = not str(name or "").strip() or str(name).strip().casefold() == (
            STANDARD.casefold()
        )
        profile = None if clear else self._find(name)
        if not clear and profile is None:
            raise ValueError(f"no load profile called '{name}'")
        first = self._today(now)[1] + timedelta(days=1 if start == "tomorrow" else 0)
        for offset in range(days):
            day = first + timedelta(days=offset)
            if clear:
                self._days.pop(day, None)
            else:
                self._days[day] = profile["name"]
        self._notify("days")

    def stored_days(self):
        """The activations as stored: ``{"YYYY-MM-DD": name}``."""
        return {day.isoformat(): name for day, name in sorted(self._days.items())}

    def profile_on(self, day):
        """The profile active on *day*, or None."""
        return self._find(self._days.get(day))

    def state(self, now=None):
        """Profiles, the names active today and tomorrow, and every active day."""
        _, today = self._today(now)
        tomorrow = today + timedelta(days=1)
        active = {
            day.isoformat(): self.profile_on(day)["name"]
            for day in sorted(self._days)
            if self.profile_on(day) is not None
        }
        return {
            "profiles": self.profiles,
            "today": active.get(today.isoformat()),
            "tomorrow": active.get(tomorrow.isoformat()),
            "days": active,
            "max_profiles": MAX_PROFILES,
            "max_days": MAX_DAYS,
            "max_watt": MAX_WATT,
        }

    # ------------------------------------------------------------------
    # Forecast
    # ------------------------------------------------------------------

    def _slot_starts(self, length, slot_seconds, now):
        """Local start time of each slot of a profile anchored at *now*'s midnight."""
        midnight = self._today(now)[0].astimezone(timezone.utc)
        return [
            (midnight + timedelta(seconds=index * slot_seconds)).astimezone(
                self.time_zone
            )
            for index in range(length)
        ]

    def raise_profile(self, profile, slot_seconds, now=None):
        """
        Return the raised profile and the Wh that were added per slot.

        The profile starts at local midnight of *now*'s day. A slot takes the block of
        its local start hour, so a DST day still puts the evening block in the evening.
        """
        added = []
        for start in self._slot_starts(len(profile), slot_seconds, now):
            active = self.profile_on(start.date())
            watt = active["blocks"][start.hour // BLOCK_HOURS] if active else 0
            added.append(watt * slot_seconds / 3600)
        return [value + extra for value, extra in zip(profile, added)], added

    def block_averages(self, profile, slot_seconds, now=None):
        """
        The average power in W of *profile* (Wh per slot) per block, for today and
        tomorrow: the typical load the dashboard draws behind a profile's blocks.
        """
        _, today = self._today(now)
        sums = {today: [0.0] * BLOCKS, today + timedelta(days=1): [0.0] * BLOCKS}
        seconds = {day: [0] * BLOCKS for day in sums}
        for value, start in zip(
            profile, self._slot_starts(len(profile), slot_seconds, now)
        ):
            day = start.date()
            if day in sums:
                block = start.hour // BLOCK_HOURS
                sums[day][block] += value or 0
                seconds[day][block] += slot_seconds
        result = {}
        for key, day in (("today", today), ("tomorrow", today + timedelta(days=1))):
            result[key] = [
                round(wh * 3600 / secs) if secs else None
                for wh, secs in zip(sums[day], seconds[day])
            ]
        return result

    def _notify(self, what):
        if self.on_change is not None:
            try:
                self.on_change(what)
            except Exception:  # pylint: disable=broad-except
                logger.exception("[LoadProfiles] Change handler failed")
