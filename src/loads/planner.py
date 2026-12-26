"""
Placing an energy contingent into the cheapest slots it is allowed to occupy.

The optimizer decides how to *source* energy - grid, battery, PV. It does not decide
when a pool heat pump should run, and for the local EVopt backends it cannot: neither
supports even the single schedulable appliance the EOS server does. So a managed load
brings its own placement, and this module is it.

The rule is deliberately simple and explainable, because the user has to be able to look
at the dashboard and understand why the pump is running at 13:00: rank the slots the
load may use by what the energy costs there, and fill the cheapest ones until the
demand is covered. What makes it more than a sort is the constraint set - a minimum
runtime so the compressor is not cycled once per slot, a daily cap, a per-slot power
budget shared with the other managed loads, and an urgent path that ignores price
entirely when the water is about to freeze.
"""

import logging

from .efficiency import effective_wh

logger = logging.getLogger("__main__")

STRATEGY_CHEAPEST = "cheapest_slots"
STRATEGY_PV_SURPLUS = "pv_surplus"
STRATEGY_COMBINED = "combined"

STRATEGIES = (STRATEGY_CHEAPEST, STRATEGY_PV_SURPLUS, STRATEGY_COMBINED)

# Why a slot carries no energy. Recorded per slot so the page can say which setting is
# actually holding a load back: "covers 20% of it, widen the window" is bad advice when
# the window is wide open and the price cap is doing the excluding.
SLOT_PLANNED = "planned"
SLOT_PAST = "past"
SLOT_DEADLINE = "after deadline"
SLOT_INFEASIBLE = "not allowed"
SLOT_PRICE = "above price cap"
SLOT_BUDGET = "shared power budget"
SLOT_DAILY_CAP = "daily runtime cap"
SLOT_NOT_NEEDED = "not needed"
# Feasible, and the optimizer looked at it and decided the energy was not worth what it
# would have cost. Distinct from the per-slot cap: nothing refused this slot, it simply
# lost on price against everything else in the horizon. Only used while the load is
# still short - a slot left over once the demand is met is SLOT_NOT_NEEDED, not a
# price verdict.
SLOT_NOT_WORTH_IT = "costs more than it is worth"

# Reasons that are nobody's fault: the slot has gone, or the demand was already met.
# Everything else represents a setting standing in the way, and a load short of energy
# is limited by whichever of those excluded the most slots.
#
# Defined as the exception rather than the rule on purpose. Listing the blocking reasons
# instead meant the model's own, more specific ones - "outside allowed hours" in place of
# a generic "not allowed" - were not on the list, so the very cases worth naming were the
# ones that came back as nothing at all.
NON_BLOCKING_REASONS = (SLOT_PLANNED, SLOT_PAST, SLOT_NOT_NEEDED)


def reasons_for_schedule(plan, demand, ctx):
    """
    Describe a schedule somebody else produced, slot by slot.

    Without this the card kept showing the fallback planner's reasoning next to the
    optimizer's plan, and the two disagreed: on a live install ten slots carried energy
    while every one of them was labelled "above price cap". Bars drawn in slots the same
    card coloured as blocked, under a heading naming a limit that had not applied.
    """
    mask = list(demand.feasible or [])
    detail = list(demand.feasible_reason or [])

    # Once the plan covers the demand the leftover slots were not refused on price -
    # there was simply nothing left to ask for, and saying "costs more than it is
    # worth" of them reads as the load being priced out of hours it never wanted. The
    # two look alike because the slots dropped are the dearest either way. Measured on
    # a live pool: 36,280 Wh placed against 36,293 needed, and four blocked evening
    # hours labelled a price verdict, two of them *below* the configured cap.
    slot_wh = demand.max_power_w * ctx.hours_per_slot()
    outstanding = demand.total_wh - effective_wh(plan, demand.efficiency)
    covered = outstanding < slot_wh if slot_wh > 0 else outstanding <= 0
    # The solver is given the mask closed after the deadline (see the manager's
    # `_until_deadline`), so the slots it left out there were the deadline's doing.
    deadline = demand.deadline_slot if demand.store is None else None

    reasons = []
    for index in range(ctx.slot_count):
        if index < ctx.current_slot:
            reasons.append(SLOT_PAST)
        elif index < len(plan) and plan[index] > 0:
            reasons.append(SLOT_PLANNED)
        elif deadline is not None and index > deadline:
            reasons.append(SLOT_DEADLINE)
        elif index < len(mask) and not mask[index]:
            reasons.append(
                (detail[index] if index < len(detail) else None) or SLOT_INFEASIBLE
            )
        elif demand.total_wh > 0 and not covered:
            reasons.append(SLOT_NOT_WORTH_IT)
        else:
            reasons.append(SLOT_NOT_NEEDED)
    return reasons

# Ranking cost for a slot with no price information. Above any realistic tariff, so
# priced slots always win, but finite so a missing price series still yields a plan
# rather than no heating at all.
_UNKNOWN_PRICE = 10.0


class PlanOptions:
    """
    The constraints a contingent is placed under.

    Attributes:
        strategy: One of `STRATEGIES`.
        min_runtime_slots: Shortest contiguous run the load may be released for.
        max_slots_per_day: Cap on released slots per local day, 0 for none.
        max_price_eur_per_wh: Refuse any slot above this. None disables the cap.

            A blunt rule, and knowingly so. Bounding the plan's *average* instead was
            tried and reverted: the average only looks forward, so the cheap hours that
            were meant to pay for a dear evening are in the past by the time the evening
            arrives - on a real install, 0.0 kWh planned at 19:52 with every sub-budget
            hour already spent. Where the optimizer can schedule the load itself it
            weighs the cost properly and this cap is not used at all; this is the rule
            for the backends that cannot.
    """

    def __init__(self, strategy=STRATEGY_COMBINED, min_runtime_slots=1,
                 max_slots_per_day=0, max_price_eur_per_wh=None):
        self.strategy = strategy if strategy in STRATEGIES else STRATEGY_COMBINED
        self.min_runtime_slots = max(1, int(min_runtime_slots or 1))
        self.max_slots_per_day = max(0, int(max_slots_per_day or 0))
        self.max_price_eur_per_wh = max_price_eur_per_wh


def _series(values, length, fill=0.0):
    """Pad or truncate a forecast series to the horizon length."""
    if not values:
        return [fill] * length
    out = list(values[:length])
    while len(out) < length:
        out.append(out[-1] if out else fill)
    return out


def _efficiency_at(efficiency, index):
    if efficiency and index < len(efficiency) and efficiency[index] > 0:
        return float(efficiency[index])
    return 1.0


def _slot_costs(ctx, options, caps, efficiency=None):
    """
    Cost per Wh of running in each slot, under the chosen strategy.

    PV surplus is valued at the *feed-in* tariff rather than at zero: the energy is not
    free, it is worth what the grid would have paid for it. That is what makes a slot
    with surplus beat a cheap grid slot without inventing a preference.

    With an efficiency the cost is per Wh *delivered*: a slot at 0.9 needs a ninth more
    electricity for the same result, so its price ranks a ninth higher.
    """
    costs = _raw_slot_costs(ctx, options, caps)
    if not efficiency:
        return costs
    weighted = []
    for index, cost in enumerate(costs):
        share = _efficiency_at(efficiency, index)
        if isinstance(cost, tuple):
            weighted.append((cost[0] * share, cost[1] / share))
        else:
            weighted.append(cost / share)
    return weighted


def _raw_slot_costs(ctx, options, caps):
    """Cost per Wh drawn in each slot, before any efficiency."""
    length = ctx.slot_count
    price = _series(ctx.price_eur_per_wh, length, _UNKNOWN_PRICE)
    feed_in = _series(ctx.feed_in_eur_per_wh, length, 0.0)
    surplus = _series(ctx.pv_surplus_wh, length, 0.0)

    costs = []
    for index in range(length):
        cap = caps[index]
        if cap <= 0:
            costs.append(float("inf"))
            continue

        grid_price = price[index]
        if options.strategy == STRATEGY_CHEAPEST:
            costs.append(grid_price)
            continue

        covered = max(0.0, min(cap, surplus[index]))
        remainder = cap - covered
        if options.strategy == STRATEGY_PV_SURPLUS:
            # Surplus first, and among equally sunny slots the cheaper one. Slots with
            # no surplus stay available so a target temperature is still reached on a
            # week of rain - they just rank last.
            costs.append((-covered, grid_price))
            continue

        blended = (covered * feed_in[index] + remainder * grid_price) / cap
        costs.append(blended)
    return costs


def _candidates(demand, ctx, caps, costs, options, reasons):
    """Slots the load may actually occupy, and why each of the others is out."""
    start = max(0, ctx.current_slot)
    end = ctx.slot_count - 1
    if demand.deadline_slot is not None:
        end = min(end, int(demand.deadline_slot))

    feasible = _series([bool(v) for v in demand.feasible], ctx.slot_count, True)
    detail = _series(list(demand.feasible_reason or []), ctx.slot_count, None)

    for index in range(ctx.slot_count):
        if index < start:
            reasons[index] = SLOT_PAST
        elif index > end:
            reasons[index] = SLOT_DEADLINE

    usable = []
    priced_out = 0
    for index in range(start, end + 1):
        if not feasible[index]:
            reasons[index] = detail[index] or SLOT_INFEASIBLE
            continue
        if caps[index] <= 0:
            reasons[index] = SLOT_BUDGET
            continue
        cost = costs[index]
        if isinstance(cost, float) and cost == float("inf"):
            reasons[index] = SLOT_BUDGET
            continue
        if (
            options.max_price_eur_per_wh is not None
            and not demand.urgent
            and not demand.uncapped
            and options.strategy != STRATEGY_PV_SURPLUS
            and cost > options.max_price_eur_per_wh
        ):
            priced_out += 1
            reasons[index] = SLOT_PRICE
            continue
        usable.append(index)

    if priced_out:
        logger.debug(
            "[LOADS] %d slots skipped for exceeding the configured price cap", priced_out
        )
    return usable, priced_out


def _blocks(candidates, length):
    """Contiguous runs of exactly *length* candidate slots."""
    if length <= 1:
        return [[index] for index in candidates]
    available = set(candidates)
    runs = []
    for index in candidates:
        run = list(range(index, index + length))
        if all(slot in available for slot in run):
            runs.append(run)
    return runs


def plan_contingent(demand, ctx, options, budget_wh=None):
    """
    Place ``demand.total_wh`` into slots, returning a per-slot Wh series.

    *budget_wh* is the residual per-slot energy left by higher-priority managed loads;
    None means unlimited. Slots are filled to at most the load's own power draw and at
    most that residual, which is what stops a pool pump and a sauna from stacking into
    the same cheap slot and forecasting a peak the house cannot draw.
    """
    length = ctx.slot_count
    plan = [0.0] * length
    # Filled in as slots are ruled out, so the page can name the setting that is
    # actually holding the load back rather than guessing.
    reasons = [SLOT_NOT_NEEDED] * length
    demand.slot_reasons = reasons
    # What the placed energy came to per Wh - reported whether or not a budget was set,
    # because a user looking at the pump running in a dear hour wants the average that
    # made it affordable, not just the fact that it was allowed.
    demand.plan_price_eur_per_wh = None
    remaining = float(demand.total_wh)
    if remaining <= 0:
        return plan

    hours = ctx.hours_per_slot()
    if demand.max_power_w * hours <= 0:
        logger.warning(
            "[LOADS] managed load has demand but no power rating - cannot place it"
        )
        return plan

    caps = []
    for index in range(length):
        # An appliance on a power curve draws its own power per slot (see
        # `EnergyDemand.power_w`); everything else its rating.
        cap = demand.power_at(index) * hours
        if budget_wh is not None:
            cap = min(cap, max(0.0, budget_wh[index]))
        caps.append(cap)

    costs = _slot_costs(ctx, options, caps, demand.efficiency)
    # What a drawn Wh costs, for reporting the plan's price - the ranking above is per
    # Wh *delivered* and would overstate it.
    drawn_costs = _raw_slot_costs(ctx, options, caps) if demand.efficiency else costs
    candidates, _ = _candidates(demand, ctx, caps, costs, options, reasons)

    if not candidates:
        logger.info(
            "[LOADS] no feasible slot for %.0f Wh of demand - check the allowed window, "
            "the ambient temperature limit and the price cap",
            remaining,
        )
        return plan

    if demand.urgent:
        # Cheapness is worthless if the pool freezes: take the next slots available.
        ordered = sorted(candidates)
        plan = _fill(plan, ordered, caps, remaining, options, ctx, reasons,
                     demand.efficiency)
        demand.plan_price_eur_per_wh = plan_price(plan, _numeric_costs(drawn_costs, options))
        return plan

    ordered_blocks = _blocks(candidates, options.min_runtime_slots)
    if not ordered_blocks:
        # The window is shorter than the minimum runtime. Running for less is better
        # than not running at all, so fall back to single slots and say so.
        logger.info(
            "[LOADS] no run of %d contiguous slots available - placing the demand in "
            "single slots instead",
            options.min_runtime_slots,
        )
        ordered_blocks = [[index] for index in candidates]

    ordered_blocks.sort(key=lambda run: (_block_cost(run, costs), run[0]))

    order = []
    seen = set()
    for run in ordered_blocks:
        if remaining <= 0:
            break
        fresh = [slot for slot in run if slot not in seen]
        if not fresh:
            continue
        for slot in run:
            if slot not in seen:
                seen.add(slot)
                order.append(slot)
        remaining -= sum(
            caps[slot] * _efficiency_at(demand.efficiency, slot) for slot in fresh
        )

    # Anything the blocks could not cover falls back to the cheapest leftover slots.
    leftovers = [index for index in candidates if index not in seen]
    leftovers.sort(key=lambda index: (costs[index], index))
    order.extend(leftovers)

    plan = _fill(plan, order, caps, float(demand.total_wh), options, ctx, reasons,
                 demand.efficiency)
    demand.plan_price_eur_per_wh = plan_price(plan, _numeric_costs(drawn_costs, options))
    return plan


def _block_cost(run, costs):
    """Mean cost of a candidate run, so long runs are not penalised for being long."""
    values = [costs[slot] for slot in run]
    if values and isinstance(values[0], tuple):
        surplus = sum(item[0] for item in values) / len(values)
        price = sum(item[1] for item in values) / len(values)
        return (surplus, price)
    return sum(values) / len(values)


def _numeric_costs(costs, options):
    """
    The per-slot costs when they are numbers, else None.

    `pv_surplus` ranks on ``(-surplus, price)`` tuples, and an average over those is not
    a defined thing - so that strategy reports no plan price.
    """
    if options.strategy == STRATEGY_PV_SURPLUS:
        return None
    return costs


def plan_price(plan, costs):
    """
    What the placed energy came to, per Wh.

    Returns None when nothing was placed, and also when the prices are not known yet:
    `ManagedLoadManager._prices` hands back an empty list until the price interface has
    fetched, deliberately, so a slot outside it is an ordinary startup state rather than
    a missing entry. Indexing into it raised straight out of `adopt_schedules` and into
    the optimizer loop - a price we cannot report is not a reason to lose the schedule.
    """
    if not costs:
        return None
    total_wh = 0.0
    total_cost = 0.0
    for slot, placed in enumerate(plan):
        if placed > 0 and slot < len(costs):
            total_wh += placed
            total_cost += placed * costs[slot]
    return total_cost / total_wh if total_wh > 0 else None


def _fill(plan, order, caps, remaining, options, ctx, reasons, efficiency=None):
    """
    Pour *remaining* Wh into *order* until it is gone, honouring the daily cap.

    *remaining* is in units of the best slot when there is an efficiency, so a slot at
    0.9 takes a ninth more electricity to deliver its share.
    """
    slots_per_day = max(1, 86400 // ctx.time_frame_base)
    used_per_day = {}

    for slot in order:
        if remaining <= 1e-6:
            break
        day = slot // slots_per_day
        if options.max_slots_per_day and used_per_day.get(day, 0) >= options.max_slots_per_day:
            reasons[slot] = SLOT_DAILY_CAP
            continue
        share = _efficiency_at(efficiency, slot)
        take = min(caps[slot], remaining / share)
        if take <= 0:
            reasons[slot] = SLOT_BUDGET
            continue
        plan[slot] = take
        reasons[slot] = SLOT_PLANNED
        remaining -= take * share
        used_per_day[day] = used_per_day.get(day, 0) + 1

    if remaining > 1e-6:
        logger.info(
            "[LOADS] %.0f Wh of demand could not be placed in the horizon - it will be "
            "carried into the next planning run",
            remaining,
        )
    return plan
