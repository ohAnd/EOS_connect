"""
The model behind a load somebody else predicts.

This is issue #55's answer in code. EOS Connect does not know a heat pump's cooling mode,
a building's heating curve or which day the washing gets done - but the Home Assistant
instance next to it does, and it can already compute what those cost. So the model here
holds no physics at all: it takes what was pushed over HTTP or MQTT and hands it on.

Two shapes are supported, and which one a push carries decides how the framework treats
it:

- a **profile** is injected as given. Nothing schedules it, nothing gates it - the caller
  has already decided when the energy is drawn. Space heating and air conditioning belong
  here, which is why the built-in models for those can arrive later without changing
  anything around this class.
- a **contingent** is an amount of energy and a deadline. The planner places it and the
  gate emits a release signal, exactly as it would for a pool.
"""

import logging

try:
    from timeseries_grid import slots_between
except ImportError:  # imported as src.loads (tests)
    from ...timeseries_grid import slots_between

from .. import efficiency as slot_efficiency
from ..contribution import align_series
from ..injection import PushedContingent, PushedProfile
from .base import KIND_CONTINGENT, KIND_PROFILE, BaseDemandModel, EnergyDemand

logger = logging.getLogger("__main__")

REASON_NO_PUSH = "nothing pushed yet"
REASON_EXPIRED = "pushed data expired"
REASON_PUSHED = "pushed by an external system"


class ExternalPushModel(BaseDemandModel):
    """Holds the most recent push for one instance and replays it each cycle."""

    # Overridden per push; a fresh instance advertises whatever its preset configured,
    # so the UI can show the right fields before anything has ever been pushed.
    kind = KIND_PROFILE
    # Nothing. A pushed or fetched profile is the answer already - there is no reading
    # this model would do anything with, and asking for one cost a Home Assistant
    # request per cycle for a value that was then discarded.
    sensor_keys = ()

    def __init__(self, entry_id, config):
        super().__init__(entry_id, config)
        self.kind = (
            KIND_CONTINGENT
            if str(config.get("type", "")).endswith("contingent")
            else KIND_PROFILE
        )
        self._push = None
        self._anchor = None
        self._time_frame_base = None

    @property
    def job(self):
        """The push in force, to tell one job from the next; None without one."""
        return self._push

    def accept(self, parsed, anchor, time_frame_base):
        """
        Store a parsed push. Replaces whatever was there.

        Last-write-wins is the right rule for a forecast: a caller that pushes an updated
        heating profile means it to supersede the previous one, not to be added to it.
        """
        self._push = parsed
        self._anchor = anchor
        self._time_frame_base = time_frame_base
        self.kind = KIND_PROFILE if isinstance(parsed, PushedProfile) else KIND_CONTINGENT
        logger.debug("[LOADS] '%s' accepted a %s push", self.id, self.kind)

    def clear(self):
        """Drop the stored push - the DELETE endpoint and a failed re-push both use it."""
        self._push = None
        self._anchor = None

    def demand(self, ctx):
        if self._push is None:
            return self._nothing(ctx, REASON_NO_PUSH)

        if ctx.now >= self._push.valid_until:
            # Expiring in the model as well as in the registry keeps the release gate
            # from holding a pump on against a forecast nobody is maintaining any more.
            return self._nothing(ctx, REASON_EXPIRED)

        if self._time_frame_base != ctx.time_frame_base:
            logger.warning(
                "[LOADS] '%s' was pushed for %ss slots but the optimizer now runs on "
                "%ss slots - ignoring it until it is pushed again",
                self.id, self._time_frame_base, ctx.time_frame_base,
            )
            return self._nothing(ctx, "pushed at a different slot resolution")

        if isinstance(self._push, PushedProfile):
            values = align_series(
                self._push.slots_wh, self._anchor, ctx.anchor,
                ctx.time_frame_base, ctx.slot_count,
            )
            return EnergyDemand(
                kind=KIND_PROFILE,
                profile_wh=values,
                feasible=[True] * ctx.slot_count,
                reason=REASON_PUSHED,
                detail={"total_wh": round(sum(values), 1)},
            )

        push: PushedContingent = self._push
        # The deadline was counted from the midnight of the push. A dishwasher loaded at
        # 21:00 with a deadline at 04:45 crosses one: read on the new day's grid, the
        # old index named 04:45 of the day after, a whole day late.
        deadline_slot = push.deadline_slot
        if deadline_slot is not None:
            deadline_slot -= slots_between(
                self._anchor, ctx.anchor, ctx.time_frame_base
            )
        return EnergyDemand(
            kind=KIND_CONTINGENT,
            total_wh=push.total_wh,
            feasible=[True] * ctx.slot_count,
            max_power_w=float(self.config.get("rated_power_w", 0) or 0),
            # Aligned like a profile, with 0.0 - "no data" - turned back into 1.0.
            # Only where the load is configured to take it. This model has no COP of
            # its own, so `cop` has nothing to compute from - and handing the pushed
            # series over for it would make the setting say one thing and do another.
            efficiency=[
                value if value > 0 else 1.0
                for value in align_series(
                    push.efficiency, self._anchor, ctx.anchor,
                    ctx.time_frame_base, ctx.slot_count,
                )
            ] if push.efficiency and self._takes_pushed_efficiency() else [],
            deadline_slot=deadline_slot,
            reason=REASON_PUSHED,
            detail={"active": push.total_wh > 0},
        )

    def _takes_pushed_efficiency(self):
        """Whether this load is configured to plan on what the sender sent."""
        return slot_efficiency.source_of(self.config) == slot_efficiency.SOURCE_PUSHED

    def _nothing(self, ctx, reason):
        return EnergyDemand(
            kind=self.kind,
            total_wh=0.0,
            profile_wh=[0.0] * ctx.slot_count if self.kind == KIND_PROFILE else None,
            feasible=[True] * ctx.slot_count,
            max_power_w=float(self.config.get("rated_power_w", 0) or 0),
            reason=reason,
            detail={"active": False},
        )

    def status(self):
        if self._push is None:
            return {"pushed": False}
        return {
            "pushed": True,
            "kind": self.kind,
            "valid_until": self._push.valid_until.isoformat(),
            "anchor": self._anchor.isoformat() if self._anchor else None,
            "time_frame_base": self._time_frame_base,
        }
