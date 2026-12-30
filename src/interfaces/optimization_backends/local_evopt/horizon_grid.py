"""
A coarser solver grid for the far end of the horizon (EOS_connect extension).

The solver plans two days ahead in quarter hours: up to 216 slots once the morning
extension is on, each with its battery, grid and heat-pump binaries. Its time grows
much faster than the slot count - on a live install the same model took 2-4 s with
~100 slots in the evening and 6-38 s with ~200 after midnight. Yet only the next
hours are ever acted on, and every plan is replaced a few minutes later: tomorrow
evening needs to be planned well enough to place today's decisions against it, not to
the quarter hour.

So beyond ``fine_seconds`` (24 h) consecutive slots are merged into steps of
``coarse_seconds`` (1 h), aligned to the wall-clock hour. The solver already works
with a length per step (``dt``) everywhere - energies, power limits, the thermal
store, the charging curve - so a merged step is simply a longer slot. What does not
scale on its own is turned into durations by the optimizer (minimum runtime, daily
caps); this module only moves data between the two grids:

- ``compress_*``: request, managed loads and the previous plan, from slots to steps.
- ``expand_*``: the solved plan, from steps back to slots, so everything downstream
  keeps seeing one value per slot.

With ``coarse_seconds <= slot_seconds`` or a horizon inside ``fine_seconds`` the grid
is the identity and nothing changes.
"""

from __future__ import annotations

import copy
from dataclasses import replace
from typing import Dict, List, Optional, Sequence, Tuple


class HorizonGrid:
    """
    How solver slots are grouped into solver steps.

    Args:
        n_slots: Slots of the horizon in the base resolution (``slot_seconds``).
        slot_seconds: The base slot length, 900 for quarter hours.
        fine_seconds: Leading part of the horizon kept at the base resolution.
            0 or less keeps everything fine.
        coarse_seconds: Length of a step beyond it.
        first_slot_of_day: Slot index since local midnight of solver slot 0, so the
            steps start on whole multiples of ``coarse_seconds``.
        min_fine_slots: Never fewer leading slots than this at the base resolution -
            the head of the horizon carries the commitments (a run that may not be
            stopped, a rest that may not be broken), and those count in slots.
    """

    def __init__(
        self,
        n_slots: int,
        slot_seconds: int,
        fine_seconds: float = 0,
        coarse_seconds: int = 3600,
        first_slot_of_day: int = 0,
        min_fine_slots: int = 0,
    ):
        self.n_slots = max(0, int(n_slots))
        self.slot_seconds = max(1, int(slot_seconds))
        factor = int(coarse_seconds) // self.slot_seconds if coarse_seconds else 1
        groups: List[Tuple[int, int]] = []
        if factor <= 1 or fine_seconds is None or fine_seconds <= 0:
            fine = self.n_slots
        else:
            fine = int(-(-float(fine_seconds) // self.slot_seconds))  # ceil
            fine = max(fine, int(min_fine_slots or 0))
            # Up to the next whole coarse step on the wall clock.
            fine += (-(int(first_slot_of_day) + fine)) % factor
            fine = min(fine, self.n_slots)
        groups.extend((t, 1) for t in range(fine))
        start = fine
        while start < self.n_slots:
            length = min(factor, self.n_slots - start)
            groups.append((start, length))
            start += length
        self.groups = groups
        self.fine_slots = fine
        self.factor = max(1, factor)

    # ------------------------------------------------------------------ basics

    @property
    def n_steps(self) -> int:
        """Solver steps."""
        return len(self.groups)

    @property
    def identity(self) -> bool:
        """Whether every step is one slot."""
        return self.n_steps == self.n_slots

    def describe(self) -> str:
        """What the log says about the grid, e.g. ``118 steps (96 x 15 min + 22 x 1 h)``."""
        coarse = self.n_steps - self.fine_slots
        if coarse <= 0:
            return f"{self.n_steps} steps"
        return (
            f"{self.n_steps} steps ({self.fine_slots} x {self.slot_seconds // 60} min"
            f" + {coarse} x {self.factor * self.slot_seconds // 60} min,"
            f" from {self.n_slots} slots)"
        )

    def _chunks(self, series: Sequence) -> List[list]:
        values = list(series)
        return [values[s : s + n] for s, n in self.groups]

    def _fits(self, series) -> bool:
        return isinstance(series, (list, tuple)) and len(series) == self.n_slots

    # ---------------------------------------------------------- slot -> step

    def sum(self, series):
        """Per step, the sum of its slots - energies (Wh per slot)."""
        if not self._fits(series):
            return series
        return [
            float(sum(float(v or 0.0) for v in chunk)) for chunk in self._chunks(series)
        ]

    def mean(self, series):
        """Per step, the mean of its slots - prices, powers, temperatures, factors."""
        if not self._fits(series):
            return series
        out = []
        for chunk in self._chunks(series):
            present = [float(v) for v in chunk if v is not None]
            out.append(sum(present) / len(present) if present else None)
        return out

    def minimum(self, series):
        """Per step, the smallest of its slots - a limit has to hold in all of them."""
        if not self._fits(series):
            return series
        return [min(float(v) for v in chunk) for chunk in self._chunks(series)]

    def maximum(self, series):
        """Per step, the largest of its slots - a goal is the strictest one in it."""
        if not self._fits(series):
            return series
        return [max(float(v or 0.0) for v in chunk) for chunk in self._chunks(series)]

    def every(self, series):
        """Per step, whether all of its slots allow it - a mask stays conservative."""
        if not self._fits(series):
            return series
        return [all(bool(v) for v in chunk) for chunk in self._chunks(series)]

    def first(self, series):
        """Per step, its first slot's value - labels such as the calendar day."""
        if not self._fits(series):
            return series
        return [chunk[0] for chunk in self._chunks(series)]

    def seconds(self) -> List[int]:
        """Length of every step in seconds."""
        return [n * self.slot_seconds for _, n in self.groups]

    # ---------------------------------------------------------- step -> slot

    def _fits_steps(self, values) -> bool:
        return isinstance(values, (list, tuple)) and len(values) == self.n_steps

    def split(self, values):
        """An energy per step spread evenly over its slots."""
        if self.identity or not self._fits_steps(values):
            return values
        out = []
        for (_, n), value in zip(self.groups, values):
            share = (float(value) if value is not None else 0.0) / n
            out.extend([share] * n)
        return out

    def repeat(self, values):
        """A state or a power per step held through its slots."""
        if self.identity or not self._fits_steps(values):
            return values
        out = []
        for (_, n), value in zip(self.groups, values):
            out.extend([value] * n)
        return out

    def interpolate(self, values, initial: Optional[float] = None):
        """
        A level at the *end* of each step (state of charge, temperature) at the end of
        each of its slots, linear from where the step started.
        """
        if self.identity or not self._fits_steps(values):
            return values
        out = []
        previous = initial
        for (_, n), value in zip(self.groups, values):
            if n == 1 or value is None or previous is None:
                out.extend([value] * n)
            else:
                start, end = float(previous), float(value)
                out.extend(start + (end - start) * (j + 1) / n for j in range(n))
            previous = value if value is not None else previous
        return out

    def first_slot_only(self, values):
        """An event per step (a start) on its first slot, nothing on the others."""
        if self.identity or not self._fits_steps(values):
            return values
        out = []
        for (_, n), value in zip(self.groups, values):
            out.append(value)
            out.extend([0] * (n - 1))
        return out

    # ------------------------------------------------------------- requests

    def compress_request(self, evopt_request: Dict) -> Dict:
        """The EVopt request on the solver grid; the original is left untouched."""
        if self.identity:
            return evopt_request
        request = copy.deepcopy(evopt_request)
        ts = request.get("time_series") or {}
        if self._fits(ts.get("dt")):
            ts["dt"] = self.sum(ts["dt"])
        for key in ("gt", "ft"):
            ts[key] = self.sum(ts.get(key))
        for key in ("p_N", "p_E"):
            ts[key] = self.mean(ts.get(key))
        for bat in request.get("batteries") or []:
            if bat.get("p_demand") is not None:
                bat["p_demand"] = self.sum(bat["p_demand"])
            if bat.get("s_goal") is not None:
                bat["s_goal"] = self.maximum(bat["s_goal"])
        return request

    _LAST = object()

    def _padded(self, series, fill):
        """
        *series* exactly ``n_slots`` long, padded the way the optimizer reads a slot
        past its end. A load's series covers the real horizon only; the request is
        longer by the synthetic morning slots, and a series left short would not be
        compressed at all - every step would then read the slot of its own index.
        ``_LAST`` carries the last value on, as ThermalStoreConfig.at does.
        """
        values = list(series)
        if len(values) >= self.n_slots:
            return values[: self.n_slots]
        pad = values[-1] if fill is self._LAST else fill
        return values + [pad] * (self.n_slots - len(values))

    def _efficiency(self, series):
        """Per step: 0 where any slot is blocked (efficiency <= 0), else the mean."""
        out = []
        for chunk in self._chunks(series):
            values = [1.0 if v is None else float(v) for v in chunk]
            out.append(
                0.0 if any(v <= 0 for v in values) else sum(values) / len(values)
            )
        return out

    def compress_load(self, load):
        """A ManagedLoadConfig on the solver grid (a copy; the original is kept)."""
        min_runtime_s = float(load.min_runtime_slots) * self.slot_seconds
        if self.identity:
            return replace(load, min_runtime_s=min_runtime_s)
        last = self._LAST
        store = load.store
        if store is not None:

            def per_step(values, combine):
                return combine(self._padded(values, last)) if values else values

            store = replace(
                store,
                loss_w_per_k=per_step(store.loss_w_per_k, self.mean),
                ambient_c=per_step(store.ambient_c, self.mean),
                cop=per_step(store.cop, self.mean),
                gain_wh=per_step(store.gain_wh, self.sum),
            )
        curve = load.power_curve
        if curve is not None and curve.base_w:
            curve = replace(curve, base_w=self.mean(self._padded(curve.base_w, last)))
        return replace(
            load,
            # Past its end a mask is closed, an efficiency 1.0, a day label none (-1)
            # and a power the rating (None) - see ManagedLoadConfig.
            feasible=(
                self.every(self._padded(load.feasible, False))
                if load.feasible
                else load.feasible
            ),
            efficiency=(
                self._efficiency(self._padded(load.efficiency, 1.0))
                if load.efficiency
                else load.efficiency
            ),
            day_index=(
                self.first(self._padded(load.day_index, -1))
                if load.day_index
                else load.day_index
            ),
            power_w=(
                self.mean(self._padded(load.power_w, None))
                if load.power_w
                else load.power_w
            ),
            power_curve=curve,
            store=store,
            min_runtime_s=min_runtime_s,
        )

    def compress_previous(self, previous: Dict[str, List[Optional[float]]]):
        """A previous plan in slots (energies, None where unknown) on the solver grid."""
        if self.identity or not previous:
            return previous
        out = {}
        for key, values in previous.items():
            values = list(values or [])
            values += [None] * (self.n_slots - len(values))
            row = []
            for chunk in self._chunks(values[: self.n_slots]):
                row.append(None if any(v is None for v in chunk) else float(sum(chunk)))
            out[key] = row
        return out

    def expand_plan(self, series: Dict[str, List[float]]):
        """A solved plan series (energies per step) back in slots, for the plan memory."""
        if self.identity:
            return series
        return {key: self.split(values) for key, values in (series or {}).items()}

    def expand_response(
        self, response: Dict, solver_request: Dict, solver_loads: Sequence = ()
    ) -> Dict:
        """
        The solved plan back on the slot grid, as if the solver had planned in slots.

        Energies are spread evenly over a step's slots, levels (state of charge,
        temperature) interpolated from where the step started, states and powers held,
        a start put on the step's first slot.
        """
        if self.identity or not isinstance(response, dict):
            return response
        out = dict(response)
        for key in (
            "grid_import",
            "grid_export",
            "grid_import_overshoot",
            "grid_export_overshoot",
        ):
            if key in out:
                out[key] = self.split(out[key])
        if "flow_direction" in out:
            out["flow_direction"] = self.repeat(out["flow_direction"])

        requested = solver_request.get("batteries") or []
        batteries = []
        for i, bat in enumerate(out.get("batteries") or []):
            bat = dict(bat)
            initial = None
            if i < len(requested):
                try:
                    initial = float(requested[i].get("s_initial"))
                except (TypeError, ValueError):
                    initial = None
            for key in ("charging_power", "discharging_power"):
                if key in bat:
                    bat[key] = self.split(bat[key])
            if "state_of_charge" in bat:
                bat["state_of_charge"] = self.interpolate(
                    bat["state_of_charge"], initial
                )
            batteries.append(bat)
        if "batteries" in out:
            out["batteries"] = batteries

        initial_temps = {
            load.id: load.store.t_initial
            for load in solver_loads or ()
            if getattr(load, "store", None) is not None
        }
        loads = []
        for entry in out.get("managed_loads") or []:
            entry = dict(entry)
            if "energy" in entry:
                entry["energy"] = self.split(entry["energy"])
            if "power" in entry:
                entry["power"] = self.repeat(entry["power"])
            if "starts" in entry:
                entry["starts"] = self.first_slot_only(entry["starts"])
            if "temperature" in entry:
                entry["temperature"] = self.interpolate(
                    entry["temperature"], initial_temps.get(entry.get("id"))
                )
            loads.append(entry)
        if "managed_loads" in out:
            out["managed_loads"] = loads
        return out
