"""
Validation of a manual mode override request (``POST /controls/mode_override``).

Kept apart from the Flask route so the rules can be tested on their own. The route
used to accept every mode the inverter state select knows, any duration and any
charge power: its checks were written with ``and`` where they needed ``or``.
"""

try:  # running from src/ - src/ is on sys.path
    from interfaces.base_control import OVERRIDABLE_MODES
except ImportError:  # imported as src.interfaces (tests)
    from .base_control import OVERRIDABLE_MODES

#: Mode -2 hands control back to the optimizer.
MODE_BACK_TO_AUTO = -2

#: The longest override the dialog offers, in minutes.
MAX_DURATION_MIN = 12 * 60

REQUIRED_KEYS = ("mode", "duration", "grid_charge_power")


def parse_duration(text):
    """Minutes from ``"HH:MM"``; ValueError for anything else."""
    hours, minutes = str(text).split(":")
    hours, minutes = int(hours), int(minutes)
    if hours < 0 or not 0 <= minutes < 60:
        raise ValueError(f"invalid duration {text!r}")
    return hours * 60 + minutes


def validate_mode_override(data):
    """
    Check an override request.

    Returns ``(request, None)`` with ``mode`` (int), ``duration`` (minutes) and
    ``grid_charge_power`` (kW) when it is valid, else ``(None, reason)``.

    The charge power counts only for charging from the grid and must be above 0
    there; the inverter's limits cap it when it is applied, as for a planned charge.
    """
    if not isinstance(data, dict) or any(key not in data for key in REQUIRED_KEYS):
        return None, "Invalid payload"
    try:
        mode = int(data["mode"])
        duration = parse_duration(data["duration"])
        grid_charge_power = float(data["grid_charge_power"])
    except (TypeError, ValueError):
        return None, "Invalid payload"

    if mode != MODE_BACK_TO_AUTO and mode not in OVERRIDABLE_MODES:
        return None, "Invalid mode value"
    if mode != MODE_BACK_TO_AUTO and not 0 < duration <= MAX_DURATION_MIN:
        return None, "Duration must be greater than 0 and less/ equal than 12 hours"
    if grid_charge_power != grid_charge_power or grid_charge_power < 0:  # NaN, negative
        return None, "Grid charge power must not be negative"
    if mode == 0 and grid_charge_power <= 0:
        return None, "Grid charge power must be greater than 0"
    return {
        "mode": mode,
        "duration": duration,
        "grid_charge_power": grid_charge_power,
    }, None
