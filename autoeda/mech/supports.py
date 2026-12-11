"""Where the board can be held: mounting-hole candidates, what rules each one out, and ranked hole sets.

    uv run python -m autoeda.mech.supports boards/x/design.json [--count 4] [--json]

The placer puts a screw in every free corner (rectangle) or at the clock positions the design lists
(round). This module looks wider, for the agent and for the placer's opt-in searches:

- candidates: the corners and points along every edge (a rectangle), or every quarter hour on the
  screw circle (a round board), each with the first thing that rules it out: an outline notch or
  tab, a fixed or placed part's courtyard, an antenna's metal clearance, the cell under the board
  or a cable run under it (the base's post stands there), another screw.
- forbidden arcs (round): the runs of clock positions that are ruled out, with the reasons.
- sets: legal hole sets of the wanted count, ranked. Every set reports the numbers its rank comes
  from, so the choice stays the agent's:
    max_span_mm      the farthest any point of the outline is from a screw (an unsupported edge)
    centroid_mm      how far the board's centre lies inside the screws' polygon (negative: outside,
                     the board rocks)
    hull_fraction    the screws' polygon as a share of the board
    connector_mm     the farthest a connector a cable plugs into is from its nearest screw (a plug's
                     push and pull goes through the board to the screws)
    lost_mm2         keep-out area that lies inside the routing room (more than the edge band in)
  score = max_span/diag + 4 * max(0, -centroid)/diag + 0.5 * (1 - hull) + 0.5 * connector/diag
          + 0.3 * lost / (count * keep-out area); lower is better.
- fixed datums: `keep` holes are in every set (the design's own holes when it asks to keep them).
- proposals: for a corner the placer skipped, the nearest legal spot along each of its two edges,
  as a `board.mounting.extra` entry the design can take.

Design switches this module serves (read by the placer and autoeda.mech.round):
    board.mounting.slide_mm: 12        a blocked corner's screw slides along its edges up to 12 mm
    board.mounting.extra: [{"at_mm": [x, y], "why": "..."}]   further screws at fixed spots
    board.mounting.clock: [3, "auto", "auto"]   round: 3 o'clock is a fixed datum, the others searched
    board.mounting.clock: "auto", "count": 3    round: all searched

Board coordinates (mm, y down) unless a field says `at` (the mechanical frame of mechanical.json:
origin at the outline's lower-left corner, y up).
"""

from __future__ import annotations

import copy
import itertools
import json
import math
import sys
from pathlib import Path

from autoeda.kicad.footprints import load, mirrored, placed_box
from autoeda.mech import mounting

ROUND_STEP_H = 0.25      # clock positions tried on a round board
SET_STEP_H = 0.5         # ... and used to build sets (finer positions are kept when a fixed datum needs them)
EDGE_FRACTIONS = (0.25, 1 / 3, 0.5, 2 / 3, 0.75)
WEIGHTS = {"span": 1.0, "centroid": 4.0, "hull": 0.5, "connector": 0.5, "lost": 0.3}


# ---- geometry ----------------------------------------------------------------------------------------

def _rect_hits_circle(r: tuple, c: tuple[float, float], radius: float) -> bool:
    x0, y0, x1, y1 = r
    dx = max(x0 - c[0], 0.0, c[0] - x1)
    dy = max(y0 - c[1], 0.0, c[1] - y1)
    return math.hypot(dx, dy) < radius - 1e-9


def _rect_gap(r: tuple, c: tuple[float, float]) -> float:
    x0, y0, x1, y1 = r
    return math.hypot(max(x0 - c[0], 0.0, c[0] - x1), max(y0 - c[1], 0.0, c[1] - y1))


def _hull(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    pts = sorted(set(pts))
    if len(pts) < 3:
        return pts

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])
    lo, hi = [], []
    for p in pts:
        while len(lo) >= 2 and cross(lo[-2], lo[-1], p) <= 0:
            lo.pop()
        lo.append(p)
    for p in reversed(pts):
        while len(hi) >= 2 and cross(hi[-2], hi[-1], p) <= 0:
            hi.pop()
        hi.append(p)
    return lo[:-1] + hi[:-1]


def _area(poly: list[tuple[float, float]]) -> float:
    return abs(sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(poly, poly[1:] + poly[:1]))) / 2


def _inside_margin(poly: list[tuple[float, float]], p: tuple[float, float]) -> float:
    """Signed distance from p to the convex polygon's boundary: positive inside."""
    if len(poly) < 3:
        return -min((math.dist(p, q) for q in poly), default=math.inf)
    d = math.inf
    inside = True
    area2 = sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(poly, poly[1:] + poly[:1]))
    sign = 1.0 if area2 > 0 else -1.0
    for a, b in zip(poly, poly[1:] + poly[:1]):
        ex, ey = b[0] - a[0], b[1] - a[1]
        n = math.hypot(ex, ey) or 1.0
        side = sign * (ex * (p[1] - a[1]) - ey * (p[0] - a[0])) / n
        if side < 0:
            inside = False
        t = max(0.0, min(1.0, ((p[0] - a[0]) * ex + (p[1] - a[1]) * ey) / (n * n)))
        d = min(d, math.hypot(p[0] - a[0] - t * ex, p[1] - a[1] - t * ey))
    return d if inside else -d


# ---- the board as obstacles ------------------------------------------------------------------------

def _placed(design: dict) -> bool:
    parts = [p for p in design["parts"] if not p.get("dnp")]
    return bool(parts) and all("at_mm" in p for p in parts)


def _part_box(p: dict, grow: float = 0.0) -> tuple:
    fp = load(p["footprint"])
    if p.get("side") == "bottom":
        fp = mirrored(fp)
    x0, y0, x1, y1 = placed_box(fp, tuple(p["at_mm"]), p.get("rot_deg", 0))
    return (x0 - grow, y0 - grow, x1 + grow, y1 + grow)


def board_model(design: dict, placed: bool = True) -> dict:
    """The outline and everything a screw must keep off, in board coordinates.

    {"shape", "outline": rect or (centre, radius), "obstacles": [(kind, shape, why)], "under":
    [(rect, why)], "antennas": [(rect, clearance, ref)], "connectors": [(ref, (x, y))], ...}.
    Obstacles are rectangles a screw's courtyard must not touch; `under` the room under the board a
    base post must stay off (the cell, cable runs). `placed=False` leaves out parts the placer put
    (only the concept's fixed parts count): what a screw search before or during placement needs."""
    from autoeda.mech import product
    from autoeda.mech import round as rb

    d = copy.deepcopy(design)
    b = d["board"]
    ox, oy = b["origin_mm"]
    w, h = b["size_mm"]
    clear = d.get("placement", {}).get("edge_clearance_mm", 0.5)
    spacing = d.get("placement", {}).get("spacing_mm", 0.5)
    m = dict(b.get("mounting") or {})
    out: dict = {"origin": (ox, oy), "size": (w, h), "edge_clear": clear, "spacing": spacing,
                 "obstacles": [], "under": [], "antennas": [], "connectors": [], "fixed_refs": [], "placed": _placed(d)}
    if rb.is_round(d):
        out["shape"] = "round"
        out["centre"] = rb.centre(d)
        out["radius"] = rb.radius(d)
        # the concept's own parts and cuts, at any angle (as polygons), without the screws
        b["mounting"] = {k: v for k, v in m.items() if k not in ("clock", "holes", "skipped")} | {"clock": []}
        lay = rb.layout(d)
        out["layout"] = lay
        for ref, e in lay["parts"].items():
            out["obstacles"].append(("polygon", e["polygon"], f"{ref} ({e['face']}, {e['clock']:g} o'clock)"))
            out["fixed_refs"].append(ref)
        for t in lay["tabs"]:
            out["obstacles"].append(("polygon", t["polygon"], f"the board's tab under {t['ref']}"))
        for n in lay["notches"]:
            out["obstacles"].append(("polygon", n["polygon"], f"the cable notch for {n['cable'] or n['to']}"))
        bat = product.battery_rect(d, ox, oy, w, h)
        if bat:
            out["under"].append((bat, "the cell under the board"))
        anchored = {r for a in (d.get("product") or {}).get("anchors", []) for r in a["refs"]}
        libs = {p["ref"]: p["footprint"].split(":", 1)[0] for p in d["parts"]}
        for ref, e in lay["parts"].items():
            if ref in anchored and e["face"] == "rim" and libs.get(ref, "").startswith("Connector"):
                out["connectors"].append((ref, tuple(e["at_mm"])))
    else:
        out["shape"] = "rect"
        from autoeda.place.placer import Placer
        b.pop("mounting", None)
        pl = Placer(d)
        libs = {p["ref"]: p["footprint"].split(":", 1)[0] for p in d["parts"]}
        for i, it in enumerate(pl.items):
            if it.fixed and not it.hole and not it.ghost:
                out["obstacles"].append(("rect", pl.box(i, it.extra, False), f"{it.ref} is fixed there"))
                out["fixed_refs"].append(it.ref)
                if it.anchor and it.edge and libs.get(it.ref, "").startswith("Connector"):
                    x0, y0, x1, y1 = pl.box(i, 0.0, False)
                    out["connectors"].append((it.ref, ((x0 + x1) / 2, (y0 + y1) / 2)))
        for rect, _, why in pl.cutouts:
            out["obstacles"].append(("cut", rect, f"the outline is cut away there ({why})"))
        for rect, _, why in pl.tabs:
            out["obstacles"].append(("cut", rect, f"the board's tab ({why})"))
        for j, area, clr in pl.antennas:
            out["antennas"].append((area, clr, pl.items[j].ref))
        for what, _, rect in pl.under:
            out["under"].append((rect, what))
        out["obstacles"].sort(key=lambda o: o[0] != "cut")   # the outline's reason first, as the placer gives it
    if out["placed"] and placed:
        fixed = set(out["fixed_refs"])
        for p in d["parts"]:
            if p.get("dnp") or p["ref"] in fixed:
                continue
            out["obstacles"].append(("rect", _part_box(p), f"{p['ref']} is placed there"))
    out["spec"] = mounting.spec({k: v for k, v in m.items() if k in ("screw", "edge_mm", "boss_mm", "insert_mm")}, clear)
    return out


def blocked(model: dict, at: tuple[float, float], others: list[tuple[float, float]] = ()) -> str | None:
    """Why a screw cannot go at `at` (board coordinates), or None."""
    sp = model["spec"]
    r = sp["courtyard_r_mm"]
    g = model["spacing"] / 2
    boss = sp["boss_mm"] / 2 + 0.5
    if model["shape"] == "round":
        cx, cy = model["centre"]
        if math.hypot(at[0] - cx, at[1] - cy) + r > model["radius"] - model["edge_clear"] + 1e-6:
            return "too near the rim"
    else:
        ox, oy = model["origin"]
        w, h = model["size"]
        ec = min(model["edge_clear"], sp["edge_mm"] - r)   # as near the edge as the corner screws
        if at[0] - r < ox + ec - 1e-6 or at[0] + r > ox + w - ec + 1e-6 or at[1] - r < oy + ec - 1e-6 or at[1] + r > oy + h - ec + 1e-6:
            return "too near the edge"
    from autoeda.mech import round as rb
    for kind, shape, why in model["obstacles"]:
        if kind == "polygon":
            if rb._circle_hits(shape, at, r + g):
                return why
        elif _rect_hits_circle(shape, at, r + (model["edge_clear"] if kind == "cut" else g)):
            return why
    for rect, clr, ref in model["antennas"]:
        gap = _rect_gap(rect, at) - sp["keepout_mm"] / 2
        if gap < clr:
            return f"a metal screw would sit {gap:.1f} mm from {ref}'s antenna (needs {clr:g})"
    for rect, what in model["under"]:
        if _rect_hits_circle(rect, at, boss):
            return f"the base's post would stand on {what}"
    for o in others:
        if math.dist(o, at) < 2 * r + model["spacing"]:
            return "another screw is there"
    return None


def _frame(model: dict, at: tuple[float, float]) -> list[float]:
    ox, oy = model["origin"]
    h = model["size"][1]
    return [round(at[0] - ox, 3), round(oy + h - at[1], 3)]


def _clock_of(model: dict, at: tuple[float, float]) -> float:
    cx, cy = model["centre"]
    a = math.degrees(math.atan2(at[0] - cx, -(at[1] - cy))) % 360.0
    return round(a / 30.0, 3) % 12


# ---- candidates --------------------------------------------------------------------------------------

def candidates(model: dict, step_h: float = ROUND_STEP_H) -> list[dict]:
    """Every spot considered, legal or not, with its reason."""
    sp = model["spec"]
    e = sp["edge_mm"]
    out = []
    if model["shape"] == "round":
        from autoeda.mech import round as rb
        cx, cy = model["centre"]
        R = model["radius"]
        n = int(round(12 / step_h))
        for k in range(n):
            clock = round(k * step_h, 4)
            ux, uy = rb.outward(clock)
            at = (cx + (R - e) * ux, cy + (R - e) * uy)
            out.append({"where": f"{clock:g} o'clock", "clock": clock, "at_mm": [round(at[0], 3), round(at[1], 3)],
                        "at": _frame(model, at), "blocked": blocked(model, at)})
        return out
    ox, oy = model["origin"]
    w, h = model["size"]
    corners = mounting.corner_points((ox, oy), (w, h), e)
    for name, at in corners.items():
        out.append({"where": f"{name} corner", "corner": name, "at_mm": [round(at[0], 3), round(at[1], 3)],
                    "at": _frame(model, at), "blocked": blocked(model, at)})
    edges = {"top": ((ox + e, oy + e), (ox + w - e, oy + e)), "bottom": ((ox + e, oy + h - e), (ox + w - e, oy + h - e)),
             "left": ((ox + e, oy + e), (ox + e, oy + h - e)), "right": ((ox + w - e, oy + e), (ox + w - e, oy + h - e))}
    for edge, (a, b) in edges.items():
        for f in EDGE_FRACTIONS:
            at = (a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f)
            out.append({"where": f"{edge} edge at {f:.2f}", "edge": edge, "at_mm": [round(at[0], 3), round(at[1], 3)],
                        "at": _frame(model, at), "blocked": blocked(model, at)})
    for name, at in corners.items():   # the nearest legal spot along each edge from a blocked corner
        if blocked(model, at) is None:
            continue
        for p in slides(model, name).values():
            if p and not any(c["at_mm"] == p["at_mm"] for c in out):
                out.append(p)
    return out


def slides(model: dict, corner: str, max_mm: float | None = None, step: float = 0.5) -> dict[str, dict | None]:
    """From a blocked corner, the nearest legal spot along each of its two edges (or None)."""
    ox, oy = model["origin"]
    w, h = model["size"]
    e = model["spec"]["edge_mm"]
    at = mounting.corner_points((ox, oy), (w, h), e)[corner]
    sx = 1.0 if "left" in corner else -1.0
    sy = 1.0 if "top" in corner else -1.0
    limit = max_mm if max_mm is not None else max(w, h) / 2
    out: dict[str, dict | None] = {}
    for edge, (dx, dy) in ((("top" if sy > 0 else "bottom"), (sx, 0.0)), (("left" if sx > 0 else "right"), (0.0, sy))):
        out[edge] = None
        d = step
        while d <= limit + 1e-9:
            p = (at[0] + dx * d, at[1] + dy * d)
            if blocked(model, p) is None:
                out[edge] = {"where": f"{corner} corner moved {d:g} mm along the {edge} edge", "corner": corner, "edge": edge,
                             "moved_mm": round(d, 2), "at_mm": [round(p[0], 3), round(p[1], 3)], "at": _frame(model, p),
                             "blocked": None}
                break
            d += step
    return out


# ---- scoring ---------------------------------------------------------------------------------------

def _outline_points(model: dict, step: float = 2.0) -> list[tuple[float, float]]:
    if model["shape"] == "round":
        cx, cy = model["centre"]
        R = model["radius"]
        return [(cx + R * math.sin(math.radians(a)), cy - R * math.cos(math.radians(a))) for a in range(0, 360, 5)]
    ox, oy = model["origin"]
    w, h = model["size"]
    pts = []
    nx, ny = max(1, int(w / step)), max(1, int(h / step))
    for k in range(nx + 1):
        x = ox + w * k / nx
        pts += [(x, oy), (x, oy + h)]
    for k in range(1, ny):
        y = oy + h * k / ny
        pts += [(ox, y), (ox + w, y)]
    return pts


def score(model: dict, holes: list[tuple[float, float]]) -> dict:
    sp = model["spec"]
    rim = _outline_points(model)
    span = max(min(math.dist(p, q) for q in holes) for p in rim)
    if model["shape"] == "round":
        centre = model["centre"]
        area = math.pi * model["radius"] ** 2
        diag = 2 * model["radius"]
    else:
        ox, oy = model["origin"]
        w, h = model["size"]
        centre = (ox + w / 2, oy + h / 2)
        area = w * h
        diag = math.hypot(w, h)
    hull = _hull(list(holes))
    margin = _inside_margin(hull, centre)
    hull_fraction = _area(hull) / area if len(hull) >= 3 else 0.0
    conn = {ref: round(min(math.dist(at, q) for q in holes), 2) for ref, at in model["connectors"]}
    worst_conn = max(conn.values(), default=0.0)
    # keep-out area inside the routing room: the edge band (edge clearance + 1.5 mm) is lost anyway
    r = sp["courtyard_r_mm"]
    band = model["edge_clear"] + 1.5
    lost = 0.0
    cell = 0.25
    for (hx, hy) in holes:
        k = int(r / cell) + 1
        for i in range(-k, k + 1):
            for j in range(-k, k + 1):
                px, py = hx + i * cell, hy + j * cell
                if math.hypot(px - hx, py - hy) > r:
                    continue
                if model["shape"] == "round":
                    cx, cy = model["centre"]
                    inner = math.hypot(px - cx, py - cy) < model["radius"] - band
                else:
                    inner = model["origin"][0] + band < px < model["origin"][0] + model["size"][0] - band and \
                        model["origin"][1] + band < py < model["origin"][1] + model["size"][1] - band
                lost += cell * cell if inner else 0.0
    total = (WEIGHTS["span"] * span / diag + WEIGHTS["centroid"] * max(0.0, -margin) / diag
             + WEIGHTS["hull"] * (1 - hull_fraction) + WEIGHTS["connector"] * worst_conn / diag
             + WEIGHTS["lost"] * lost / (len(holes) * math.pi * r * r))
    return {"score": round(total, 4), "max_span_mm": round(span, 2), "centroid_mm": round(margin, 2),
            "hull_fraction": round(hull_fraction, 3), "connector_mm": conn, "lost_mm2": round(lost, 1)}


def search(design: dict, count: int | None = None, keep: list[tuple[float, float]] | None = None,
           top: int = 5, model: dict | None = None) -> dict:
    """Ranked legal hole sets of `count` screws, each holding every `keep` point (board coordinates)."""
    model = model or board_model(design)
    keep = [tuple(k) for k in (keep or [])]
    cands = candidates(model)
    if model["shape"] == "round":
        pool = [c for c in cands if not c["blocked"] and abs(c["clock"] / SET_STEP_H - round(c["clock"] / SET_STEP_H)) < 1e-6]
        count = count or 3
    else:
        pool = [c for c in cands if not c["blocked"]]
        count = count or 4
    bad_keep = [{"at_mm": list(k), "why": blocked(model, k)} for k in keep if blocked(model, k)]
    pts = [tuple(c["at_mm"]) for c in pool if all(math.dist(tuple(c["at_mm"]), k) > 1e-6 for k in keep)]
    need = count - len(keep)
    sets = []
    if need >= 0 and not bad_keep:
        for combo in itertools.combinations(pts, need):
            holes = keep + list(combo)
            if any(blocked(model, holes[i], holes[:i]) == "another screw is there" for i in range(1, len(holes))):
                continue
            sets.append({"holes": holes} | score(model, holes))
    sets.sort(key=lambda s: (s["score"], [tuple(p) for p in s["holes"]]))
    by_at = {tuple(c["at_mm"]): c for c in cands}

    def describe(p):
        c = by_at.get(tuple(p))
        where = c["where"] if c else (f"{_clock_of(model, p):g} o'clock" if model["shape"] == "round" else "fixed datum")
        return {"where": where, "at_mm": [round(p[0], 3), round(p[1], 3)], "at": _frame(model, p)} | (
            {"clock": _clock_of(model, p)} if model["shape"] == "round" else {})
    out = {
        "shape": model["shape"], "screw": model["spec"]["screw"], "count": count,
        "keep": [describe(k) for k in keep], "keep_blocked": bad_keep,
        "candidates": cands,
        "sets": [{"holes": [describe(p) for p in s["holes"]]} | {k: v for k, v in s.items() if k != "holes"} for s in sets[:top]],
        "weights": WEIGHTS,
    }
    if model["shape"] == "round":
        out["forbidden_arcs"] = forbidden_arcs(cands)
    if not sets:
        out["problem"] = (f"no legal set of {count} screws" + (f" keeping {len(keep)} fixed" if keep else "")
                          + f": {len(pool)} free spot(s) of {len(cands)}"
                          + "".join(f"; the fixed one at {k['at_mm']} is ruled out: {k['why']}" for k in bad_keep))
    return out


def forbidden_arcs(cands: list[dict]) -> list[dict]:
    """Runs of blocked clock positions: [from, to] in hours with the reasons met along them."""
    arcs, run = [], None
    ordered = sorted((c for c in cands if "clock" in c), key=lambda c: c["clock"])
    for c in ordered:
        if c["blocked"]:
            if run is None:
                run = {"from": c["clock"], "to": c["clock"], "why": [c["blocked"]]}
            else:
                run["to"] = c["clock"]
                if c["blocked"] not in run["why"]:
                    run["why"].append(c["blocked"])
        elif run is not None:
            arcs.append(run)
            run = None
    if run is not None:
        if arcs and ordered and arcs[0]["from"] == ordered[0]["clock"]:   # the run wraps past 12
            arcs[0] = {"from": run["from"], "to": arcs[0]["to"], "why": run["why"] + [w for w in arcs[0]["why"] if w not in run["why"]]}
        else:
            arcs.append(run)
    return arcs


def round_clocks(design: dict, wanted: list, count: int | None = None) -> tuple[list[float], dict]:
    """Clock positions for a round board's screws: numbers in `wanted` are fixed datums, "auto"
    entries (or all of them when `wanted` is "auto") are searched around the forbidden arcs."""
    if wanted == "auto":
        wanted = ["auto"] * (count or 3)
    fixed = [float(c) for c in wanted if c != "auto"]
    key = json.dumps({"board": {k: v for k, v in design["board"].items() if k not in ("outline", "features")},
                      "product": design.get("product"), "placement": design.get("placement"), "wanted": wanted,
                      "parts": [[p["ref"], p["footprint"], p.get("mpn"), p.get("side")] for p in design["parts"]]},
                     sort_keys=True, default=str)
    if key in _CLOCK_CACHE:
        return _CLOCK_CACHE[key]
    model = board_model(design, placed=False)
    from autoeda.mech import round as rb
    cx, cy = model["centre"]
    e = model["spec"]["edge_mm"]
    R = model["radius"]
    keep = [(cx + (R - e) * rb.outward(c)[0], cy + (R - e) * rb.outward(c)[1]) for c in fixed]
    res = search(design, count=len(wanted), keep=keep, model=model, top=3)
    if not res["sets"]:
        raise ValueError(f"board.mounting.clock {wanted}: {res.get('problem', 'no legal set')}; forbidden arcs: "
                         + "; ".join(f"{a['from']:g}-{a['to']:g} ({', '.join(a['why'])})" for a in res["forbidden_arcs"]))
    best = res["sets"][0]
    clocks = fixed + [h["clock"] for h in best["holes"][len(fixed):]]
    _CLOCK_CACHE[key] = (clocks, res)
    return clocks, res


_CLOCK_CACHE: dict[str, tuple[list[float], dict]] = {}


# ---- the report ------------------------------------------------------------------------------------

def report(design: dict, count: int | None = None) -> dict:
    """The design's current screws judged by the same numbers, the best sets with and without them,
    the forbidden arcs (round), and a proposal for every corner the placer skipped."""
    model = board_model(design)
    m = design["board"].get("mounting") or {}
    current = [tuple(x["at_mm"]) for x in m.get("holes", [])]
    out: dict = {"shape": model["shape"], "screw": model["spec"]["screw"],
                 "frame": "at_mm: board coordinates (y down); at: mechanical frame (origin lower-left, y up)"}
    if current:
        out["current"] = {"holes": [{"ref": x["ref"], "where": x.get("corner", ""), "at_mm": x["at_mm"],
                                     "at": _frame(model, tuple(x["at_mm"])),
                                     "blocked": blocked(model, tuple(x["at_mm"]))} for x in m.get("holes", [])]} | score(model, current)
    best = search(design, count=count or (len(current) or None), model=model)
    out["best"] = best["sets"]
    out["candidates"] = best["candidates"]
    if "forbidden_arcs" in best:
        out["forbidden_arcs"] = best["forbidden_arcs"]
    if best.get("problem"):
        out["problem"] = best["problem"]
    if current and len(current) < (count or 4) and model["shape"] == "rect":
        more = search(design, count=count or min(4, len(current) + 1), keep=current, model=model)
        out["best_keeping_current"] = more["sets"]
    proposals = []
    if model["shape"] == "rect":
        # the placer's record when there is one; before placement, the corners this module finds blocked
        skipped = m.get("skipped") if "skipped" in m else [
            {"corner": c["corner"], "why": c["blocked"]} for c in best["candidates"]
            if c.get("corner") and c["blocked"] and c["where"].endswith(" corner")
            and c["corner"] in m.get("corners", mounting.CORNERS)]
        for skip in skipped:
            if not skip.get("corner") in mounting.CORNERS:
                continue                                   # an extra screw that did not fit: its own record says why
            sl = slides(model, skip["corner"])
            options = [p for p in sl.values() if p]
            if not options:
                proposals.append({"corner": skip["corner"], "why_skipped": skip.get("why", ""), "proposal": None,
                                  "note": "no legal spot along either edge: a plain support post or rib in the case holds that corner"})
                continue
            best_p = min(options, key=lambda p: p["moved_mm"])
            proposals.append({"corner": skip["corner"], "why_skipped": skip.get("why", ""), "proposal": best_p,
                              "options": options,
                              "design": {"board.mounting.extra": [{"at_mm": best_p["at_mm"], "why": best_p["where"]}],
                                         "or": {"board.mounting.slide_mm": best_p["moved_mm"]}}})
    out["skipped_corners"] = proposals
    return out


def main(argv: list[str]) -> int:
    if not argv or argv[0].startswith("-"):
        print(__doc__)
        return 2
    design = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
    count = int(argv[argv.index("--count") + 1]) if "--count" in argv else None
    rep = report(design, count)
    if "--json" in argv:
        print(json.dumps(rep, indent=2))
        return 0
    print(f"{rep['shape']} board, {rep['screw']} screws")
    if rep.get("current"):
        c = rep["current"]
        print(f"current: score {c['score']}, farthest edge from a screw {c['max_span_mm']} mm, centre {c['centroid_mm']} mm "
              f"inside, connectors {c['connector_mm']}")
    for k, s in enumerate(rep["best"], 1):
        print(f"set {k}: score {s['score']}: " + ", ".join(h["where"] for h in s["holes"])
              + f" (span {s['max_span_mm']} mm, centre {s['centroid_mm']} mm)")
    for a in rep.get("forbidden_arcs", []):
        print(f"forbidden {a['from']:g}-{a['to']:g} o'clock: {'; '.join(a['why'])}")
    for p in rep["skipped_corners"]:
        print(f"{p['corner']} skipped ({p['why_skipped']}): " + (p["proposal"]["where"] if p["proposal"] else p["note"]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
