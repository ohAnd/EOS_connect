"""
CBC that does not take its own "infeasible" at face value.

Its integer preprocessing calls some solvable models infeasible. A house without a
battery is one at a negative import price: nothing is to be decided there, yet close to
half of the plans were lost, and with them the schedule of every managed load. What CBC
says without that step is what counts.
"""

import logging
import time

import pulp

# See optimizer.py on why this is not getLogger(__name__).
logger = logging.getLogger("__main__")

# Shortest time limit handed to CBC, in seconds.
MIN_TIME_LIMIT_S = 1.0


class CheckedCbc(pulp.COIN_CMD):
    """A CBC command that solves again without preprocessing after an infeasible run."""

    def actualSolve(self, lp, **kwargs):  # pylint: disable=invalid-name
        """Solve *lp*, both runs together within the time limit; returns the status."""
        started = time.monotonic()
        status = super().actualSolve(lp, **kwargs)
        if status != pulp.LpStatusInfeasible:
            return status
        logger.info(
            "[OPT-LocalEVopt] CBC found no feasible plan - checking again without its "
            "preprocessing"
        )
        time_limit, options = self.timeLimit, self.options
        if time_limit is not None:
            left = time_limit - (time.monotonic() - started)
            self.timeLimit = max(MIN_TIME_LIMIT_S, left)
        self.options = [*options, "preprocess off"]
        try:
            return super().actualSolve(lp, **kwargs)
        finally:
            self.timeLimit, self.options = time_limit, options
