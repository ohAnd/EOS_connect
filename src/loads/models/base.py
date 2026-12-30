"""
What a managed load has to answer, and what it gets told in order to answer it.

A demand model converts sensor readings and forecasts into an `EnergyDemand`. It does
not know about MQTT, the optimizer, or how its energy will be placed in time - that is
the planner's and the gate's job. Keeping the model at this altitude is what lets a pool
heat pump, a sauna and a hot water tank share one implementation, and what lets a
space-heating model be added later without touching the framework.
"""

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field

logger = logging.getLogger("__main__")

# Kinds a model may return. Mirrors the constants in ``loads.contribution``; repeated
# here so a model module never has to import the registry.
KIND_CONTINGENT = "contingent"
KIND_PROFILE = "profile"


@dataclass
class DemandContext:
    """
    Everything a model is allowed to look at when asked for its demand.

    Passing this as one object rather than a dozen arguments keeps the model signature
    stable as the framework learns to supply more - a model that ignores a new field
    keeps working unchanged.

    Attributes:
        now: Aware local time the evaluation is for.
        anchor: Local midnight that slot 0 corresponds to.
        slot_count: Length of every per-slot series below.
        time_frame_base: Seconds per slot (900 or 3600).
        current_slot: Index of the slot ``now`` falls in, relative to ``anchor``.
        ambient_temp_c: Per-slot ambient temperature forecast, degrees Celsius.
        price_eur_per_wh: Per-slot grid purchase price.
        feed_in_eur_per_wh: Per-slot export price - the opportunity cost of using PV.
        pv_surplus_wh: Per-slot PV generation left after the base household load.
        readings: Current sensor values, keyed by the config field that named them.
        history: Recorded samples for calibration, oldest first.
    """

    now: object
    anchor: object
    slot_count: int
    time_frame_base: int
    current_slot: int
    ambient_temp_c: list = field(default_factory=list)
    # Where ambient_temp_c came from: "forecast", "sensor" or "fallback". A model that
    # reports its inputs lets a wrong answer be diagnosed from the page rather than
    # from the log - the flat-default bug hid behind a number that looked fine.
    ambient_source: str = ""
    # The two raw inputs behind ambient_temp_c, kept so the disagreement between them
    # can be recorded, learned from and audited later. Storing only the derived value
    # left the bias estimate unable to survive a restart.
    ambient_measured_c: object = None
    ambient_forecast_c: object = None
    # The air a heat pump draws its heat from, where that is not the store's own
    # surroundings - an indoor hot water tank heated by an outdoor unit. Empty means
    # "the same air", and the COP follows ambient_temp_c as before.
    cop_air_temp_c: list = field(default_factory=list)
    cop_air_measured_c: object = None
    cop_air_forecast_c: object = None
    price_eur_per_wh: list = field(default_factory=list)
    feed_in_eur_per_wh: list = field(default_factory=list)
    pv_surplus_wh: list = field(default_factory=list)
    # Per-slot PV forecast, standing in for the irradiance sensor nobody has. The
    # fitted gain absorbs the array size, the water's absorptivity and the cover.
    solar_wh: list = field(default_factory=list)
    # The outdoor forecast, raw, for every load - including the ones whose own ambient
    # is indoor. A load with no model can still prefer the warm hours for a heat pump
    # it controls; see `loads.efficiency`.
    outdoor_temp_c: list = field(default_factory=list)
    readings: dict = field(default_factory=dict)
    history: list = field(default_factory=list)

    def slots_per_hour(self):
        """How many slots make up an hour at the running resolution."""
        return 3600 // self.time_frame_base

    def hours_per_slot(self):
        """Fraction of an hour one slot covers - the W to Wh conversion factor."""
        return self.time_frame_base / 3600.0

    def slots_per_day(self):
        """Slots in a local day. Slot 0 is midnight, so `index // this` is the day."""
        return max(1, 86400 // self.time_frame_base)


@dataclass
class EnergyDemand:
    """
    A model's answer: how much energy is needed, and where it may go.

    For ``kind == "contingent"`` the framework owns the placement: ``total_wh`` is the
    energy still outstanding and ``feasible`` marks the slots the planner may use. For
    ``kind == "profile"`` the placement is already decided and ``profile_wh`` is injected
    as given - ``feasible`` and ``max_power_w`` are then ignored.

    Attributes:
        kind: ``contingent`` or ``profile``.
        total_wh: Contingent only. Electrical energy still needed over the horizon.
        profile_wh: Profile only. Per-slot electrical energy, already placed.
        feasible: Per-slot mask. False where the load must not run - outside its
            allowed window, below its minimum ambient temperature, out of season, or
            past its daily runtime cap.
        max_power_w: Electrical power draw while running. Bounds how much energy the
            planner may put into a single slot.
        power_w: Per slot, the draw while running, for an appliance whose power is its
            controller's choice (a modulating heat pump, see `loads.power_curve`): the
            plan only switches it, and in each slot it runs it draws this. Empty means
            ``max_power_w`` everywhere. Never above ``max_power_w``.
        power_curve: The formula behind ``power_w``, for a solver that follows the
            store's temperature and can therefore work the power out from the
            temperature it plans: ``{"base_w": [per slot], "store_w_per_k", "ref_c",
            "min_w", "max_w", "cop_factor": [[power_w, factor], ...]}``. None without.
        deadline_slot: Contingent only. Last slot the energy may occupy, or None for
            "anywhere in the horizon".
        efficiency: Contingent only. Per-slot worth of a Wh relative to the best slot,
            1.0 at best; empty means 1.0 everywhere. With it, ``total_wh`` is stated in
            units of the best slot - see `loads.efficiency`.
        urgent: Skip price optimization and run as soon as feasible. Frost protection
            and a missed deadline both set this - being cheap is worthless if the pool
            freezes.
        uncapped: Contingent only. The price limit does not hold: a store under its
            soft or hard limit is charged whatever the energy costs. Where the charge
            belongs is the feasibility mask's business; inside it the cheapest slots
            still win.
        reason: Short human-readable explanation, surfaced on MQTT and the dashboard.
        detail: Model-specific extras for the status API.
    """

    kind: str = KIND_CONTINGENT
    total_wh: float = 0.0
    profile_wh: list = None
    feasible: list = field(default_factory=list)
    # Per slot, why it is not feasible - so a shortfall can name the setting behind it
    # rather than sending the user to widen a window that was never the problem.
    feasible_reason: list = field(default_factory=list)
    # Filled in by the planner: what became of every slot. See `loads.planner`.
    slot_reasons: list = field(default_factory=list)
    max_power_w: float = 0.0
    # An appliance whose power its own controller decides: the draw per slot while
    # running, and the formula behind it (see `loads.power_curve`). Empty and None for
    # an appliance that runs at max_power_w.
    power_w: list = field(default_factory=list)
    power_curve: dict = None
    efficiency: list = field(default_factory=list)
    # Contingent only, and only for a store planned by its temperature rather than by
    # an amount: the physics the solver needs to follow the store slot by slot - see
    # `ThermalStorageModel.thermal_store`. None for everything else.
    store: dict = None
    deadline_slot: object = None
    urgent: bool = False
    uncapped: bool = False
    # Contingent only, and only for a solver that can place it: electricity the load
    # takes on top of total_wh when energy is nearly free - PV that would otherwise be
    # exported once the battery is full (a hot water tank's pv_boost_temp_c). In the
    # same units as total_wh. 0 for everything else.
    boost_wh: float = 0.0
    reason: str = ""
    detail: dict = field(default_factory=dict)

    def power_at(self, index):
        """The draw while running in slot *index*: its own power, else the rating."""
        rated = float(self.max_power_w or 0.0)
        if self.power_w and 0 <= index:
            value = self.power_w[index] if index < len(self.power_w) else self.power_w[-1]
            if value is not None and value > 0:
                return min(float(value), rated) if rated > 0 else float(value)
        return rated

    def is_empty(self):
        """True when there is nothing to inject and nothing to schedule."""
        if self.kind == KIND_PROFILE:
            return not self.profile_wh or not any(self.profile_wh)
        return self.total_wh <= 0.0


class BaseDemandModel(ABC):
    """
    Interface every managed-load model implements.

    Subclasses are constructed with the entry's config dict and are expected to degrade
    rather than raise: a missing sensor means "no demand right now", not a traceback in
    the optimizer path. The framework calls `demand` once per cycle and `observe`
    whenever a fresh sample arrives.
    """

    #: Which kind of `EnergyDemand` this model produces.
    kind = KIND_CONTINGENT

    #: Config keys naming sensors the framework should read before calling `demand`.
    #: Values land in `DemandContext.readings` under the same key.
    sensor_keys = ()

    def __init__(self, entry_id, config):
        self.id = entry_id
        self.config = dict(config or {})

    def reconfigure(self, config):
        """
        Take an updated configuration without losing anything learned.

        Called when a hot-reloadable setting changes. Fields the schema marks
        restart-required - an id, a type, the physical dimensions a calibration is
        anchored to - never arrive here.
        """
        self.config = dict(config or {})

    @abstractmethod
    def demand(self, ctx):
        """Return an `EnergyDemand` for the horizon described by *ctx*."""

    def observe(self, sample):
        """
        Take one recorded sample for calibration. Default: ignore it.

        Models with nothing to learn - anything driven entirely by pushed data - inherit
        this and never think about it again.
        """

    def status(self):
        """Serializable model state for the REST API. Default: nothing to report."""
        return {}
