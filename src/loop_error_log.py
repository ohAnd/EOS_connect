"""
Logging for a loop that keeps running through its errors.

The control loop runs every second. When a pass fails for a lasting reason - the
inverter offline, a register it refuses - a full traceback every second buries
everything else in the log. This logs the traceback once per distinct error, a
short reminder while the same error goes on, and one line when a pass succeeds again.
"""

import time

REPEAT_INTERVAL_S = 600.0


class LoopErrorLog:
    """Tracks the error of one loop and decides how much of it to log."""

    def __init__(self, logger, prefix, repeat_interval_s=REPEAT_INTERVAL_S, clock=None):
        self._logger = logger
        self._prefix = prefix
        self._repeat_interval_s = repeat_interval_s
        self._clock = clock or time.monotonic
        self._error = None
        self._count = 0
        self._logged_at = 0.0

    def failed(self, error: BaseException) -> None:
        """A pass failed with *error*. Call it from inside the except block."""
        signature = f"{type(error).__name__}: {error}"
        now = self._clock()
        if signature != self._error:
            self._error = signature
            self._count = 1
            self._logged_at = now
            self._logger.exception(
                "%s Unexpected error while running control loop - continuing",
                self._prefix,
            )
            return
        self._count += 1
        if now - self._logged_at >= self._repeat_interval_s:
            self._logged_at = now
            self._logger.error(
                "%s Control loop still failing after %d passes: %s",
                self._prefix,
                self._count,
                signature,
            )

    def succeeded(self) -> None:
        """A pass went through; ends a run of failures."""
        if self._error is None:
            return
        self._logger.info(
            "%s Control loop running again after %d failed pass(es)",
            self._prefix,
            self._count,
        )
        self._error = None
        self._count = 0
