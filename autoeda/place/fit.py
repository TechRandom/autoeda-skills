"""Find the smallest board outline that still gives a legal placement.

Turned on by design["board"]["size_mm"] = "auto" (or "auto_size" already present from an earlier
fit). Settings, all optional, in design["board"]["auto_size"]:
    margin_mm       copper-free band around the parts beyond the placer's edge clearance (default 0.5)
    step_mm         size resolution (default 0.5)
    label_room_mm   strip kept free above each part for its reference label (default 1.9: a 1 mm
                    label's box is 1.7 mm tall in KiCad, plus 0.15 mm clearance; 0 packs tightest
                    and lets labels be hidden)
    compact_weight  pull on the parts' bounding box while searching (default 0.3)
    trial_effort    share of the full iteration count spent on each trial size (default 0.33)
    trial_seeds     independent runs per trial size; the size is legal if any of them is (default 2)
    labels          which parts get the label strip: "all" (default), "not_passives" (resistor and
                    capacitor labels go wherever there is room, or are hidden), or "none"
    aspects         width/height ratios to try (default [0.6, 0.8, 1.0, 1.25, 1.6])
    min_mm, max_mm  size limits [w, h] (defaults [5, 5] and [100, 100])

Search:
  1. Every aspect ratio shrinks its area in steps (20%, then 10%, then 5% once a step fails), each
     trial warm-started from that ratio's last legal layout squeezed into the new outline. Keep the
     smallest legal area.
  2. From the best one, trim width and height separately, several candidate sizes per round, then
     try giving one side a little more and trimming the other, keeping any outline with less area.
     With parts pinned in advance, outlines those parts cannot fit are skipped without a search,
     and a last pass closes in on the smallest outline among all those they do fit.
  3. Place once more at full quality; step up if that final run fails.
Edge connectors follow their edges, so they stay flush however the outline changes. Whether the
result routes is checked later by the pipeline, which backtracks if it does not.

Every trial is an independent annealing run, so each round's trials (all aspect ratios, all trim
candidates, all restarts) run side by side on a process pool. The outcome is the same for any
number of workers; only the wall time changes.
"""

from __future__ import annotations

import copy
import math

from autoeda.checks.design_check import _kind
from autoeda.kicad.footprints import load
from autoeda.mech import mounting
from autoeda.place.placer import (Placer, antenna_cutout_extent, effective_courtyard, make_pool, pinned_parts_fit,
                                 place_hints, run_many)

SHRINK = (0.8, 0.9, 0.95)  # area factor per step; a ratio moves to the next, finer one when a step fails
FAN = 4                    # trim candidates tried at once

DEFAULTS = {"margin_mm": 0.5, "step_mm": 0.5, "min_mm": [5.0, 5.0], "max_mm": [100.0, 100.0],
            "label_room_mm": 1.9, "compact_weight": 0.3, "aspects": [0.6, 0.8, 1.0, 1.25, 1.6],
            "trial_effort": 0.33, "trial_seeds": 2, "labels": "all"}


def is_auto(design: dict) -> bool:
    b = design["board"]
    return b.get("size_mm") == "auto" or "auto_size" in b


def settings(design: dict) -> dict:
    b = design["board"]
    raw = b.get("auto_size") if isinstance(b.get("auto_size"), dict) else {}
    return DEFAULTS | raw


def _ceil(v: float, step: float) -> float:
    return math.ceil(v / step - 1e-9) * step


def _part_area(design: dict, cfg: dict) -> tuple[float, float]:
    """Summed area of courtyards with spacing and label strips, and the largest part dimension."""
    spacing = design.get("placement", {}).get("spacing_mm", 0.5)
    area, biggest = 0.0, 0.0
    hints = place_hints(design)
    for p in design["parts"]:
        x0, y0, x1, y1 = effective_courtyard(p, hints[p["ref"]])
        strip = cfg["labels"] == "all" or (cfg["labels"] == "not_passives" and _kind(p) not in ("resistor", "capacitor"))
        w, h = (x1 - x0) + spacing, (y1 - y0) + spacing + (cfg["label_room_mm"] if strip else 0.0)
        area += w * h
        biggest = max(biggest, x1 - x0, y1 - y0)
        notch = antenna_cutout_extent(p, hints[p["ref"]])
        if notch:  # the outline notch around an antenna is board area no part can use
            area += notch[1] * notch[2]
    if design["board"].get("mounting"):  # so are the corners taken by mounting holes
        sp = mounting.spec(design["board"]["mounting"], design.get("placement", {}).get("edge_clearance_mm", 0.5))
        area += len(sp["corners"]) * (2 * sp["courtyard_r_mm"] + spacing) ** 2
    return area, biggest


def start_size(design: dict) -> list[float]:
    """Generous square: about 2.5x the parts' summed area, never smaller than the biggest part."""
    area, biggest = _part_area(design, settings(design))
    side = max(math.sqrt(area * 2.5), biggest + 4.0)
    return [side, side]


def lower_bounds(design: dict) -> list[float]:
    """No board can be narrower than its biggest part's short side plus edge clearance."""
    clear = design.get("placement", {}).get("edge_clearance_mm", 0.5)
    m = 0.0
    floor = [0.0, 0.0]
    hints = place_hints(design)
    for p in design["parts"]:
        x0, y0, x1, y1 = effective_courtyard(p, hints[p["ref"]])
        m = max(m, min(x1 - x0, y1 - y0))
        notch = antenna_cutout_extent(p, hints[p["ref"]])
        if notch:  # an antenna notch spans the module width plus its clearance along that edge
            floor[notch[0]] = max(floor[notch[0]], notch[1] + 2 * clear)
    return [max(m + 2 * clear, floor[0]), max(m + 2 * clear, floor[1])]


class _Search:
    def __init__(self, design: dict, seed: int, iterations: int, restarts: int, pool=None):
        self.design = design
        self.cfg = settings(design)
        self.seed, self.iterations, self.restarts = seed, iterations, restarts
        self.pool = pool
        self.history: list[dict] = []
        self.cache: dict[tuple, tuple] = {}
        self.pinned: dict[tuple, bool] = {}
        lo, hi, step = self.cfg["min_mm"], self.cfg["max_mm"], self.cfg["step_mm"]
        floor = lower_bounds(design)
        self.lo = [max(lo[0], floor[0]), max(lo[1], floor[1])]
        self.hi = hi
        self.step = step

    def clamp(self, s) -> tuple[float, float]:
        return (min(max(_ceil(s[0], self.step), self.lo[0]), self.hi[0]),
                min(max(_ceil(s[1], self.step), self.lo[1]), self.hi[1]))

    def _design_at(self, size, warm_from: dict | None, quick: bool) -> dict:
        d = copy.deepcopy(self.design)
        d["board"]["size_mm"] = list(size)
        d.setdefault("placement", {})
        d["placement"]["label_room_mm"] = self.cfg["label_room_mm"]
        d["placement"]["labels"] = self.cfg["labels"]
        d["placement"]["compact_weight"] = self.cfg["compact_weight"] if quick else 0.0
        if warm_from is not None:  # squeeze the previous layout into the new outline
            ox, oy = d["board"]["origin_mm"]
            ow, oh = warm_from["board"]["size_mm"]
            prev = {p["ref"]: p for p in warm_from["parts"]}
            for p in d["parts"]:
                q = prev.get(p["ref"])
                if q and "at_mm" in q and not p.get("place", {}).get("fixed"):
                    p["at_mm"] = [ox + (q["at_mm"][0] - ox) * size[0] / ow,
                                  oy + (q["at_mm"][1] - oy) * size[1] / oh]
                    p["rot_deg"] = q.get("rot_deg", 0)
        return d

    def pinned_fit(self, size) -> bool:
        """Do the parts that are fixed in advance fit this outline at all? (cached)"""
        size = self.clamp(size)
        if size not in self.pinned:
            self.pinned[size] = pinned_parts_fit(self._design_at(size, None, True))
        return self.pinned[size]

    def attempts(self, jobs: list[tuple], quick: bool = True, thorough: bool = False) -> list[tuple]:
        """Try several board sizes at once. Each job is (size, layout to warm-start from or None).

        Quick trials run two seeds, both from the warm layout when there is one: all that matters is
        whether the size is feasible. The full-quality trial runs `restarts` seeds, the first warm and
        the rest from scratch. Returns (ok, placed design, report, size) per job, in order.

        `thorough` is for the last few candidate outlines, where the answer decides the board size:
        eight full-length runs each, half warm and half from scratch. Near the limit one run in four
        to eight succeeds, so two quick ones would call most workable outlines impossible."""
        its = int(self.iterations * self.cfg["trial_effort"]) if quick and not thorough else self.iterations
        seeds = tuple(self.seed + 100 * n for n in range(self.cfg["trial_seeds"])) if quick else tuple(
            range(self.seed, self.seed + self.restarts))
        if thorough:
            seeds = tuple(self.seed + 100 * n for n in range(8))
        out: list = [None] * len(jobs)
        tasks, owner, first = [], [], {}
        for k, (size, warm_from) in enumerate(jobs):
            size = self.clamp(size)
            if quick and (size, thorough) in self.cache:
                out[k] = self.cache[(size, thorough)]
            elif quick and self.cache.get((size, False), (False,))[0]:
                out[k] = self.cache[(size, False)]  # a quick trial already placed it
            elif not self.pinned_fit(size):  # no search can make this outline work
                out[k] = (False, None, {"ok": False, "wire_mm": None}, size)
                self.history.append({"size_mm": list(size), "ok": False, "wire_mm": None, "quick": quick,
                                     "pinned_parts_fit": False})
            elif size in first:  # same size asked twice in one round
                out[k] = first[size]
            else:
                first[size] = out[k] = ("pending", k, size)
                d = self._design_at(size, warm_from, quick)
                for n, sd in enumerate(seeds):
                    warm = warm_from is not None and (n % 2 == 0 if thorough else (quick or n == 0))
                    tasks.append((d, sd, its, warm))
                    owner.append(k)
        runs = run_many(tasks, self.pool)
        done = {}
        for k in sorted(set(owner)):
            size = out[k][2]
            _, placed, rep = min((r for r, o in zip(runs, owner) if o == k), key=lambda r: r[0])
            placed["placement"] = copy.deepcopy(self.design.get("placement", {}))
            done[k] = (rep["ok"], placed, rep, size)
            self.history.append({"size_mm": list(size), "ok": rep["ok"], "wire_mm": rep["wire_mm"],
                                 "quick": quick})
            if quick:
                self.cache[(size, thorough)] = done[k]
        return [done[x[1]] if x[0] == "pending" else x for x in out]


def fit(design: dict, seed: int = 1, iterations: int = 40000, restarts: int = 3,
        workers: int | None = None) -> tuple[dict, dict]:
    """Smallest legal outline for the design. `workers`: processes to use (default: one per core, up
    to 8; 1 runs everything in this process)."""
    pool = make_pool(workers)
    try:
        return _fit(_Search(design, seed, iterations, restarts, pool))
    finally:
        if pool is not None:
            pool.shutdown()


def _fit(s: _Search) -> tuple[dict, dict]:
    design, cfg = s.design, s.cfg
    area_floor, _ = _part_area(design, cfg)

    start = s.clamp(start_size(design))
    ok, base, _, start = s.attempts([(start, None)])[0]
    while not ok:
        if start[0] >= s.hi[0] and start[1] >= s.hi[1]:
            return design, {"ok": False, "history": s.history, "reason": "no legal placement up to max_mm"}
        ok, base, _, start = s.attempts([((start[0] * 1.3, start[1] * 1.3), None)])[0]

    # 1. All aspect ratios descend together, one trial each per round. A ratio shrinks by SHRINK[k];
    #    when a trial fails it moves to the next, finer factor, and stops after the finest fails.
    def size_for(area: float, r: float) -> tuple[float, float]:
        return math.sqrt(area * r), math.sqrt(area / r)

    ratios = sorted(cfg["aspects"])
    a0 = start[0] * start[1]
    state: dict[float, list] = {}  # ratio -> [best layout, its size, index into SHRINK]
    todo = ratios
    for area in (a0, a0 * 1.5):  # ratios that fail at the starting area get one try with more room
        res = s.attempts([(size_for(area, r), base) for r in todo])
        state.update({r: [x[1], x[3], 0] for r, x in zip(todo, res) if x[0]})
        todo = [r for r in todo if r not in state]
        if not todo:
            break
    active = sorted(state)
    while active:
        jobs, who = [], []
        for r in active:
            best, size, k = state[r]
            area = size[0] * size[1]
            trial = None
            while k < len(SHRINK):
                trial = s.clamp(size_for(area * SHRINK[k], r))
                if area_floor <= trial[0] * trial[1] < area - 1e-9:
                    break
                k += 1  # this factor no longer changes the size (or dips under the parts' own area)
            state[r][2] = k
            if k < len(SHRINK):
                jobs.append((trial, best))
                who.append(r)
        if not jobs:
            break
        for r, (ok, placed, _, size) in zip(who, s.attempts(jobs)):
            if ok:
                state[r][0], state[r][1] = placed, size
            else:
                state[r][2] += 1
        active = who
    candidates = [(sz[0] * sz[1], sz, layout) for layout, sz, _ in (state[r] for r in sorted(state))]
    if not candidates:
        candidates.append((start[0] * start[1], start, base))
    _, size, best = min(candidates, key=lambda c: c[0])

    # 2. Trim width and height separately. Each round tries up to FAN evenly spaced values between
    #    the largest known failure and the current size, and keeps the smallest that is legal.
    def trim(size, best, dim):
        lo, hi = s.lo[dim], size[dim]
        while hi - lo > s.step + 1e-9:
            between = int(round((hi - lo) / s.step)) - 1
            n = min(FAN, between)
            cands = sorted({_ceil(lo + (hi - lo) * (j + 1) / (n + 1), s.step) for j in range(n)})
            cands = [c for c in cands if lo + 1e-9 < c < hi - 1e-9]
            if not cands:
                break
            jobs = []
            for c in cands:
                trial = list(size)
                trial[dim] = c
                jobs.append((trial, best))
            res = s.attempts(jobs)
            legal = [(c, x) for c, x in zip(cands, res) if x[0]]
            if legal:
                c, (_, placed, _, got) = legal[0]
                lo = max([f for f in cands if f < c], default=lo)
                hi, size, best = c, got, placed
            else:
                lo = cands[-1]
        return size, best

    for dim in (0, 1, 0, 1):
        size, best = trim(size, best, dim)

    # 2b. Trade one dimension for the other. Trimming one side at a time stops at the first outline
    #     where neither side alone can shrink, which need not be the smallest: parts pinned by the
    #     product concept can make a slightly wider board a good deal shallower. Give one side 1, 2
    #     or 4 mm more, trim the other again, and keep the result when the area drops.
    for _ in range(4):
        gained = False
        for dim in (0, 1):
            for extra in (2 * s.step, 4 * s.step, 8 * s.step):
                wider = list(size)
                wider[dim] += extra
                ok, placed, _, got = s.attempts([(wider, best)])[0]
                if not ok:
                    continue
                got, placed = trim(got, placed, 1 - dim)
                if got[0] * got[1] < size[0] * size[1] - 1e-6:
                    size, best, gained = got, placed, True
                    break
        if not gained:
            break

    # 2c. Close in on the smallest outline. The steps above move one side at a time with two quick
    #     runs per trial, which near the limit calls most workable outlines impossible; and with parts
    #     pinned in advance (a product concept) "big enough" is not even monotonic: a connector at a
    #     fixed spot collides with a module at one width and clears it at the next. So: list every
    #     smaller outline the pinned parts fit, smallest area first, and test FAN evenly spaced
    #     entries per round, thoroughly, always including the smallest not yet ruled out.
    if True:
        area = size[0] * size[1]
        cands = []
        w = s.lo[0]
        while w <= size[0] + 8 * s.step + 1e-9:
            h = s.lo[1]
            while h <= size[1] + 8 * s.step + 1e-9:
                c = s.clamp((w, h))
                if area_floor <= c[0] * c[1] < area - 1e-6 and s.pinned_fit(c):
                    cands.append(c)
                h += s.step
            w += s.step
        cands = sorted(set(cands), key=lambda c: (c[0] * c[1], abs(c[0] - c[1])))
        lo, hi = -1, len(cands)  # index of the largest known failure, of the smallest known success
        while hi - lo > 1:
            n = min(FAN, hi - lo - 1)
            picks = sorted({lo + 1 + int((hi - lo - 1) * (j + 1) / (n + 1)) for j in range(n)} | {lo + 1})
            picks = [k for k in picks if lo < k < hi][:FAN]
            res = s.attempts([(cands[k], best) for k in picks], thorough=True)
            legal = [(k, x) for k, x in zip(picks, res) if x[0]]
            if legal:
                k, (_, placed, _, got) = legal[0]
                lo = max([f for f in picks if f < k], default=lo)
                hi, size, best = k, got, placed
            else:
                lo = picks[-1]

    # 3. Full-quality placement at the chosen size (no compaction pull: wire length decides). If
    #    that fails, the legal layout the search already has for this size is kept; the board is
    #    never grown to make up for an unlucky last run.
    ok, placed, rep, size = s.attempts([(size, best)], quick=False)[0]
    if not ok:
        kept = copy.deepcopy(best)
        kept.setdefault("placement", {})["label_room_mm"] = cfg["label_room_mm"]
        kept["placement"]["labels"] = cfg["labels"]
        pl = Placer(kept, warm=True)
        pl._initial()
        rep = pl.report() | {"seed": s.seed, "kept_from_search": True}
        placed = best
        if not rep["ok"]:
            return design, {"ok": False, "history": s.history, "reason": "final placement failed"}

    placed["board"]["size_mm"] = list(size)
    placed["board"]["auto_size"] = {k: v for k, v in settings(design).items() if k != "min_mm"} | (
        {"min_mm": settings(design)["min_mm"]})
    return placed, rep | {"board_mm": list(size), "history": s.history,
                          "aspects_tried": [{"area_mm2": round(a, 1), "size_mm": list(sz)} for a, sz, _ in candidates]}


def grow(design: dict, axes: tuple[int, ...] = (0, 1), by_mm: float | None = None) -> dict:
    """Raise the size floor of an auto board on the given axes and clear positions for a retry."""
    d = copy.deepcopy(design)
    cfg = settings(d)
    by = by_mm if by_mm is not None else cfg["step_mm"]
    w, h = d["board"]["size_mm"]
    floor = list(cfg["min_mm"])
    if 0 in axes:
        floor[0] = max(floor[0], w + by)
    if 1 in axes:
        floor[1] = max(floor[1], h + by)
    cfg["min_mm"] = floor
    d["board"]["auto_size"] = cfg
    for p in d["parts"]:
        if not p.get("place", {}).get("fixed"):
            p.pop("at_mm", None)
            p.pop("rot_deg", None)
    return d
