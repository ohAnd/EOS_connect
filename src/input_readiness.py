"""
Whether the optimizer's input series are there yet.

Every backend gets the same EOS-format request, and every backend goes wrong on
an empty series, each in its own way: the EOS server rejects the request with
422 because the lists differ in length, the genetic path drops the series, and
EVopt pads it with zeros, which for the PV forecast means planning for a day
without sun (#412). An input that is still empty is one whose source has not
delivered yet, typically the PV forecast in the first minute after a start, so
the optimization waits for it instead of running on it.

A series that is present but shorter than the horizon is only reported. Every
source fills its series to the horizon on its own, and the backends that
tolerate a short one have always run with it, so holding the optimization back
for it would stop installations that work today.

The module lives at ``src/`` level and decides nothing about scheduling: the
run loop asks it before building a request, the optimization facade asks it
before handing a request to a backend.
"""

from dataclasses import dataclass
from datetime import timedelta

#: How long the optimization waits before checking the inputs again.
INPUT_RETRY_SECONDS = 15

#: After this long without complete inputs the wait is logged as a warning.
INPUT_WAIT_WARNING_SECONDS = 300

#: The series every backend needs, by their key in the request's ``ems`` section.
REQUIRED_EMS_INPUTS = {
    "pv_prognose_wh": "PV forecast",
    "strompreis_euro_pro_wh": "electricity prices",
    "einspeiseverguetung_euro_pro_wh": "feed-in prices",
    "gesamtlast": "load profile",
}

#: The top-level series of the request, checked only where they are sent.
OPTIONAL_TOP_LEVEL_INPUTS = {
    "temperature_forecast": "temperature forecast",
}

STATE_WAITING = "waiting for input data"


@dataclass(frozen=True)
class InputGap:
    """One input series that is missing or shorter than the horizon."""

    key: str
    label: str
    have: int
    need: int

    @property
    def missing(self):
        """True when there is nothing at all - the source has not delivered."""
        return self.have == 0


def _length(series):
    try:
        return len(series)
    except TypeError:
        return 0


def find_input_gaps(series_by_key, slots, labels=None):
    """
    Every series in *series_by_key* that is missing, empty or shorter than *slots*.

    *series_by_key* maps an input key to its series; ``None`` counts as missing.
    *labels* names the keys for the user and defaults to the known inputs.
    """
    names = labels or {**REQUIRED_EMS_INPUTS, **OPTIONAL_TOP_LEVEL_INPUTS}
    gaps = []
    for key, series in series_by_key.items():
        have = _length(series)
        if have < slots:
            gaps.append(InputGap(key, names.get(key, key), have, slots))
    return gaps


def missing_inputs(gaps):
    """The gaps that hold the optimization back: series with no values at all."""
    return [gap for gap in gaps if gap.missing]


def empty_series_in_request(request):
    """
    The required series a request carries as an empty list.

    The last check before a backend is called, so no backend is ever handed an
    empty series. Only keys present in the request are judged: a request that
    leaves a series out is the caller's choice, an empty list is a source that
    has not delivered.
    """
    if not isinstance(request, dict):
        return []
    ems = request.get("ems")
    if not isinstance(ems, dict):
        return []
    return [
        InputGap(key, label, 0, 0)
        for key, label in REQUIRED_EMS_INPUTS.items()
        if key in ems and isinstance(ems[key], list) and not ems[key]
    ]


def describe(gaps):
    """The labels of *gaps*, joined for a log line or a message."""
    return ", ".join(gap.label for gap in gaps)


def waiting_response(
    gaps,
    retry_seconds=INPUT_RETRY_SECONDS,
    *,
    checked=None,
    since=None,
    now=None,
):
    """
    The placeholder the UI shows while the first optimization waits for inputs.

    Shaped like the scheduler's start-up placeholder, ``status`` and
    ``message``, so every client that renders those keeps working. The other
    keys feed the dashboard's waiting view:

    - ``inputs``: every series the check asked for (*checked*, request keys, in
      that order) with ``ready`` - what has arrived and what is still missing;
    - ``waiting_since`` / ``next_check_at``: ISO times, from *since* and *now*;
    - ``retry_seconds``: the length of one wait, for the countdown;
    - ``overdue``: the wait has outlasted ``INPUT_WAIT_WARNING_SECONDS``.
    """
    labels = [gap.label for gap in gaps]
    names = " and ".join([", ".join(labels[:-1]), labels[-1]] if len(labels) > 1 else labels)
    missing_keys = {gap.key for gap in gaps}
    keys = list(checked) if checked is not None else [gap.key for gap in gaps]
    by_key = {gap.key: gap.label for gap in gaps}
    response = {
        "status": "Waiting for input data",
        "message": (
            f"Not available yet: {names}. The first optimization starts automatically "
            f"as soon as the data is there - next check in {retry_seconds} s."
        ),
        "waiting_for": [gap.key for gap in gaps],
        "inputs": [
            {
                "key": key,
                "label": by_key.get(key) or REQUIRED_EMS_INPUTS.get(key, key),
                "ready": key not in missing_keys,
            }
            for key in keys
        ],
        "retry_seconds": retry_seconds,
        "overdue": False,
    }
    if since is not None:
        response["waiting_since"] = since.isoformat()
    if now is not None:
        response["next_check_at"] = (now + timedelta(seconds=retry_seconds)).isoformat()
        if since is not None:
            response["overdue"] = (now - since).total_seconds() >= INPUT_WAIT_WARNING_SECONDS
    return response
