"""
Logging for a loop that keeps running through its errors.

The background loops - control every second, data every 15 seconds, optimization at
each run - catch every error and go on. When a pass fails for a lasting reason - the
inverter offline, a register it refuses - a full traceback on every pass buries
everything else in the log. This logs the traceback once per distinct error, a
short reminder while the same error goes on, and one line when a pass succeeds again.
"""

import time

REPEAT_INTERVAL_S = 600.0


class LoopErrorLog:
    """Tracks the error of one loop and decides how much of it to log."""

    def __init__(
        self,
        logger,
        prefix,
        loop_name,
        *,
        repeat_interval_s=REPEAT_INTERVAL_S,
        clock=None,
    ):
        self._logger = logger
        # The log prefix, and the loop as the messages name it
        self._names = (prefix, loop_name)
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
                "%s Unexpected error while running %s - continuing",
                *self._names,
            )
            return
        self._count += 1
        if now - self._logged_at >= self._repeat_interval_s:
            self._logged_at = now
            self._logger.error(
                "%s %s still failing after %d passes: %s",
                self._names[0],
                self._names[1].capitalize(),
                self._count,
                signature,
            )

    def succeeded(self) -> None:
        """A pass went through; ends a run of failures."""
        if self._error is None:
            return
        self._logger.info(
            "%s %s running again after %d failed pass(es)",
            self._names[0],
            self._names[1].capitalize(),
            self._count,
        )
        self._error = None
        self._count = 0
