"""A round board: the product concept in clock positions.

A round product has no left or right edge. Its user finds things by where they are round the rim, so
the concept says it that way: 12 o'clock is the back (away from the user), 6 o'clock the front, 3
o'clock the user's right. Turned on by

    design["board"] = {"shape": "round", "diameter_mm": 70, "origin_mm": [100, 100], ...}

(`origin_mm` is the top-left corner of the square around the circle, as for a rectangular board;
`size_mm` is kept equal to [diameter, diameter] for the tools that read it.)

design["product"]["anchors"] on a round board:

    {"refs": ["J1"], "face": "rim", "clock": 12, "out": "+y", "flush": "enclosure", "why": "..."}
    {"refs": ["J3"], "face": "rim", "clock": 9.5, "out": "+y", "inset_mm": 5, "why": "..."}
    {"refs": ["SW1"], "face": "top", "clock": 12, "r_mm": 0, "datum_mm": [7.5, 2.5], "cap_mm": 30, "why": "..."}

- `clock`: hours, fractions allowed (1.5 is half past one).
- `face: "rim"`: the part looks out through the rim. `out` is the footprint's own direction that
  points outward ("+x", "-x", "+y", "-y"; a part model's `mechanical.board_edge.facing` is used when
  the anchor gives none). Its mouth (the model's `origin_to_mouth_mm`, the anchor's `mouth_mm`, else
  the courtyard's outer side) sits with both courtyard corners on the rim, `inset_mm` further in when
  given. `"flush": "enclosure"` carries the mouth out to the outside of the case instead (board gap +
  wall, from `design.enclosure`); the board then grows a tab under the connector that ends where its
  datasheet puts the board edge (`mouth_past_edge_mm`).
- `face: "top"`: a part on the face of the board, `r_mm` from the centre at `clock`. `datum_mm` is
  the point of the footprint that goes there (default: the middle of its courtyard); `rot_deg`
  turns it, or `out` points one of its sides outward. `cap_mm` is the diameter of what the user
  touches (a knob), drawn on the sketch.

design["product"]["cables"] with `"through": "notch"` cut a slot from the connector's mouth to the
rim, as wide as its plug (`plug_mm` on the cable, the model's plug width, else the courtyard) plus
1 mm, for a lead that comes up from under the board.

design["board"]["mounting"] = {"screw": "M2", "clock": [3, 7, 11], "edge_mm": 4} puts the screws on
a circle `edge_mm` inside the rim. `"clock": [3, "auto", "auto"]` keeps 3 o'clock and searches the
others round the forbidden arcs (`"clock": "auto", "count": 3`: all of them); autoeda.mech.supports
says why each arc is forbidden and how the sets compare.

Everything here is geometry only (no KiCad, no placer), so the concept can be drawn and checked
before any part is chosen. Parts may stand at any angle; their courtyards are handled as turned
rectangles.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

from autoeda.kicad.footprints import load, place_point, rotate

MODELS = Path(__file__).resolve().parents[1] / "library" / "models"
_OUT = {"+x": (1.0, 0.0), "-x": (-1.0, 0.0), "+y": (0.0, 1.0), "-y": (0.0, -1.0)}
RIM_MARGIN_MM = 0.3      # a part on the face keeps this far inside the rim
NOTCH_EXTRA_MM = 1.0     # a cable notch is this much wider than the plug


def is_round(design: dict) -> bool:
    return design.get("board", {}).get("shape") == "round"


def radius(design: dict) -> float:
    return design["board"]["diameter_mm"] / 2


def centre(design: dict) -> tuple[float, float]:
    ox, oy = design["board"].get("origin_mm", [100, 100])
    r = radius(design)
    return ox + r, oy + r


def outward(clock: float) -> tuple[float, float]:
    """Unit vector from the centre towards a clock position (board coordinates, y down)."""
    t = math.radians(clock * 30.0)
    return math.sin(t), -math.cos(t)


def clock_point(design: dict, clock: float, r_mm: float) -> tuple[float, float]:
    cx, cy = centre(design)
    ux, uy = outward(clock)
    return cx + r_mm * ux, cy + r_mm * uy


def _model(part: dict) -> dict:
    mpn = part.get("mpn")
    f = MODELS / f"{mpn}.json" if mpn else None
    return json.loads(f.read_text(encoding="utf-8")) if f and f.exists() else {}


def _outside_mm(design: dict) -> float:
    """Board rim to the outside of the case."""
    from autoeda.mech.enclosure import settings
    cfg = settings(design)
    return cfg["board_gap_mm"] + cfg["wall_mm"]


def _turn_to(out: str, clock: float) -> float:
    """rot_deg that points the footprint's `out` direction at the clock position."""
    ux, uy = _OUT[out]
    rx, ry = outward(clock)
    return round((math.degrees(math.atan2(uy, ux)) - math.degrees(math.atan2(ry, rx))) % 360.0, 4)


def _polygon(fp, at, rot) -> list[tuple[float, float]]:
    x0, y0, x1, y1 = fp.courtyard
    return [place_point(x, y, at, rot) for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))]


def _strip(design: dict, clock: float, half_w: float, r_in: float, r_out: float, shift: float = 0.0):
    """A rectangle lying along a radius: `half_w` either side of it, from r_in to r_out."""
    cx, cy = centre(design)
    ux, uy = outward(clock)
    tx, ty = -uy, ux
    return [(cx + r * ux + (shift + s) * tx, cy + r * uy + (shift + s) * ty)
            for r, s in ((r_in, -half_w), (r_out, -half_w), (r_out, half_w), (r_in, half_w))]


def layout(design: dict) -> dict:
    """Where the concept puts things: {"parts": {ref: {...}}, "holes": [...], "tabs": [...],
    "notches": [...]}. Each part: at_mm, rot_deg, polygon (courtyard corners), face, clock, why,
    and for a rim part the radius of its mouth."""
    prod = design.get("product") or {}
    if prod.get("front", "bottom") != "bottom":
        raise ValueError("a round board's concept is written in clock positions with the front at 6 "
                         "o'clock: leave product.front at 'bottom'")
    parts = {p["ref"]: p for p in design["parts"]}
    R = radius(design)
    out: dict = {"parts": {}, "holes": [], "tabs": [], "notches": []}
    for a in prod.get("anchors", []):
        face = a.get("face")
        if face not in ("rim", "top"):
            raise ValueError(f"product anchor {a.get('refs')}: on a round board face is 'rim' or 'top', not {face!r}")
        if "clock" not in a:
            raise ValueError(f"product anchor {a.get('refs')}: needs a clock position")
        for ref in a["refs"]:
            if ref not in parts:
                raise KeyError(f"product anchor names {ref}, which is not a part")
            part = parts[ref]
            fp = load(part["footprint"])
            edge = (_model(part).get("mechanical") or {}).get("board_edge") or {}
            x0, y0, x1, y1 = fp.courtyard
            entry = {"face": face, "clock": a["clock"], "why": a.get("why", ""), "cap_mm": a.get("cap_mm")}
            if face == "rim":
                facing = a.get("out") or edge.get("facing")
                if facing not in _OUT:
                    raise ValueError(f"product anchor {ref}: say which way the part looks out (out: +x, -x, +y or -y)")
                ux, uy = _OUT[facing]
                along_x = ux != 0
                far = (x1 if ux > 0 else -x0) if along_x else (y1 if uy > 0 else -y0)  # courtyard's outer side
                mouth = a.get("mouth_mm", edge.get("origin_to_mouth_mm", far))
                lo, hi = (y0, y1) if along_x else (x0, x1)
                half_w, mid = (hi - lo) / 2, (lo + hi) / 2
                datum = (ux * mouth, mid) if along_x else (mid, uy * mouth)
                rot = _turn_to(facing, a["clock"])
                if a.get("flush"):
                    if a["flush"] != "enclosure":
                        raise ValueError(f"product anchor {ref}: flush is {a['flush']!r}; the only choice is 'enclosure'")
                    rho = R + _outside_mm(design)
                    past = a.get("mouth_past_edge_mm", edge.get("mouth_past_edge_mm", 0.0))
                    tab_to = rho - past
                    if tab_to > R + 1e-6:
                        # A wider tab can be needed for copper clearance at side pads.
                        # Keep the part datum and opening independent of the PCB width.
                        tab_half = a.get("tab_width_mm", 2 * half_w) / 2
                        if tab_half < half_w or not tab_half < R:
                            raise ValueError(f"{ref}: tab must span the courtyard and be narrower than the board")
                        out["tabs"].append({"ref": ref, "clock": a["clock"], "to_radius_mm": round(tab_to, 3),
                                            "width_mm": round(2 * tab_half, 3),
                                            "polygon": _strip(design, a["clock"], tab_half, R - 2.0, tab_to),
                                            "why": f"{ref} carried out to the outside of the case"})
                else:
                    rho = math.sqrt(max(R * R - half_w * half_w, 0.0)) - a.get("inset_mm", 0.0)
                entry.update({"mouth_radius_mm": round(rho, 3), "half_width_mm": round(half_w, 3),
                              "flush": a.get("flush"), "out": facing})
            else:
                rho = a.get("r_mm", 0.0)
                datum = tuple(a["datum_mm"]) if "datum_mm" in a else ((x0 + x1) / 2, (y0 + y1) / 2)
                rot = _turn_to(a["out"], a["clock"]) if a.get("out") else float(a.get("rot_deg", 0.0))
            px, py = clock_point(design, a["clock"], rho)
            dx, dy = rotate(datum[0], datum[1], rot)
            at = (round(px - dx, 4), round(py - dy, 4))
            entry.update({"at_mm": at, "rot_deg": rot, "polygon": _polygon(fp, at, rot),
                          "datum_at_mm": (round(px, 4), round(py, 4))})
            out["parts"][ref] = entry
    for c in prod.get("cables", []):
        if c.get("through") != "notch" or c.get("to") not in out["parts"]:
            continue
        e = out["parts"][c["to"]]
        if e["face"] != "rim" or e.get("flush"):
            continue
        plug = (((_model(parts[c["to"]]).get("mechanical") or {}).get("board_edge") or {}).get("plug") or {})
        width = c.get("plug_mm", plug.get("width_mm", 2 * e["half_width_mm"])) + NOTCH_EXTRA_MM
        out["notches"].append({"cable": c.get("name", ""), "to": c["to"], "clock": e["clock"],
                               "width_mm": round(width, 3), "depth_mm": round(R - e["mouth_radius_mm"], 3),
                               "polygon": _strip(design, e["clock"], width / 2, e["mouth_radius_mm"], R + 0.5)})
    mount = design["board"].get("mounting")
    if mount and mount.get("clock"):
        from autoeda.mech import mounting
        sp = mounting.spec({k: v for k, v in mount.items() if k not in ("clock", "holes", "skipped", "count", "auto_clock")})
        clocks = mount["clock"]
        if clocks == "auto" or "auto" in clocks:
            # searched round the forbidden arcs; numbers in the list stay where they are (autoeda.mech.supports)
            from autoeda.mech.supports import round_clocks
            clocks, _ = round_clocks(design, clocks, mount.get("count"))
            out["auto_clock"] = clocks
        for k, clock in enumerate(clocks):
            x, y = clock_point(design, clock, R - sp["edge_mm"])
            out["holes"].append({"ref": f"H{k + 1}", "clock": clock, "at_mm": (round(x, 4), round(y, 4)),
                                 "courtyard_r_mm": sp["courtyard_r_mm"], "hole_mm": sp["hole_mm"],
                                 "boss_mm": sp["boss_mm"], "screw": sp["screw"]})
    return out


def outline(design: dict, lay: dict | None = None) -> dict:
    """The board's edge as drawing instructions: {"lines": [[p, q], ...], "arcs": [[start, mid, end], ...]}.

    The rim is cut into arcs by the tabs and notches; each of those is three straight lines along
    and across its radius. Points are board coordinates in mm, the arcs run clockwise in the top
    view."""
    lay = lay or layout(design)
    R = radius(design)
    cx, cy = centre(design)
    feats = [(t["clock"], t["width_mm"] / 2, t["to_radius_mm"]) for t in lay["tabs"]]
    feats += [(n["clock"], n["width_mm"] / 2, R - n["depth_mm"]) for n in lay["notches"]]
    feats.sort()

    def at(clock: float, r: float, s: float = 0.0) -> list[float]:
        ux, uy = outward(clock)
        return [round(cx + r * ux - s * uy, 4), round(cy + r * uy + s * ux, 4)]

    if not feats:
        return {"lines": [], "arcs": [[at(0, R), at(6, R), at(11.999, R)]]}
    lines, ends = [], []
    for clock, hw, rf in feats:
        on = math.sqrt(R * R - hw * hw)          # where the feature's sides meet the rim
        half = math.degrees(math.asin(hw / R))
        p1, p2, p3, p4 = at(clock, on, -hw), at(clock, rf, -hw), at(clock, rf, hw), at(clock, on, hw)
        lines += [[p1, p2], [p2, p3], [p3, p4]]
        ends.append((clock * 30.0 - half, clock * 30.0 + half, p1, p4))
    arcs = []
    for k, (_, a1, _, p4) in enumerate(ends):
        b0, _, q1, _ = ends[(k + 1) % len(ends)]
        if k == len(ends) - 1:
            b0 += 360.0
        if b0 <= a1:
            raise ValueError("two features of the round outline overlap on the rim")
        arcs.append([p4, at((a1 + b0) / 2 / 30.0, R), q1])
    return {"lines": lines, "arcs": arcs}


def cells(points: list[tuple[float, float]], size_mm: float = 3.0) -> list[tuple[float, float, float, float]]:
    """A turned rectangle (its four corners in order) as a patchwork of upright boxes that covers it:
    what a placer that only knows upright boxes can keep other parts out of. The smaller the cells,
    the closer the fit (each box overshoots the true shape by at most its own diagonal's slant)."""
    (ax, ay), (bx, by), _, (dx, dy) = points
    ux, uy, vx, vy = bx - ax, by - ay, dx - ax, dy - ay
    lu, lv = math.hypot(ux, uy), math.hypot(vx, vy)
    nu, nv = max(1, math.ceil(lu / size_mm)), max(1, math.ceil(lv / size_mm))
    out = []
    for i in range(nu):
        for j in range(nv):
            c = [(ax + ux * (i + di) / nu + vx * (j + dj) / nv, ay + uy * (i + di) / nu + vy * (j + dj) / nv)
                 for di, dj in ((0, 0), (1, 0), (1, 1), (0, 1))]
            out.append((min(p[0] for p in c), min(p[1] for p in c), max(p[0] for p in c), max(p[1] for p in c)))
    return out


def _axes(poly):
    for i in range(len(poly)):
        (x0, y0), (x1, y1) = poly[i], poly[(i + 1) % len(poly)]
        n = math.hypot(x1 - x0, y1 - y0) or 1.0
        yield (y0 - y1) / n, (x1 - x0) / n


def polygons_overlap(a, b, gap: float = 0.0) -> bool:
    """Two convex polygons closer than `gap` (separating axes; exact for gap 0, a little strict at
    corners otherwise)."""
    for ax, ay in list(_axes(a)) + list(_axes(b)):
        pa = [x * ax + y * ay for x, y in a]
        pb = [x * ax + y * ay for x, y in b]
        if max(pa) + gap <= min(pb) + 1e-9 or max(pb) + gap <= min(pa) + 1e-9:
            return False
    return True


def _circle_hits(poly, c, r: float) -> bool:
    cx, cy = c
    sides = []
    for i in range(len(poly)):
        (x0, y0), (x1, y1) = poly[i], poly[(i + 1) % len(poly)]
        ex, ey = x1 - x0, y1 - y0
        t = max(0.0, min(1.0, ((cx - x0) * ex + (cy - y0) * ey) / (ex * ex + ey * ey)))
        if math.hypot(cx - x0 - t * ex, cy - y0 - t * ey) < r - 1e-9:
            return True
        sides.append(ex * (cy - y0) - ey * (cx - x0))
    return all(s >= 0 for s in sides) or all(s <= 0 for s in sides)  # the centre is inside the polygon


def problems(design: dict, lay: dict | None = None) -> list[str]:
    """What is wrong with the concept as drawn: things placed first that collide or leave the board."""
    lay = lay or layout(design)
    R = radius(design)
    cx, cy = centre(design)
    out: list[str] = []
    refs = list(lay["parts"])
    for i, a in enumerate(refs):
        pa = lay["parts"][a]
        for b in refs[i + 1:]:
            if polygons_overlap(pa["polygon"], lay["parts"][b]["polygon"]):
                out.append(f"{a} and {b} overlap")
        for h in lay["holes"]:
            if _circle_hits(pa["polygon"], h["at_mm"], h["courtyard_r_mm"]):
                out.append(f"{a} is on the screw {h['ref']} at {h['clock']:g} o'clock")
        reach = max(math.hypot(x - cx, y - cy) for x, y in pa["polygon"])
        if pa["face"] == "top" and reach > R - RIM_MARGIN_MM:
            out.append(f"{a} reaches {reach - R + RIM_MARGIN_MM:.1f} mm too far towards the rim")
        if pa["face"] == "rim" and not pa.get("flush") and reach > R + 0.05:
            out.append(f"{a} stands {reach - R:.2f} mm past the rim")
    for n in lay["notches"]:
        for a in refs:
            if a != n["to"] and polygons_overlap(n["polygon"], lay["parts"][a]["polygon"]):
                out.append(f"the notch for {n['cable'] or n['to']} cuts into {a}")
        for h in lay["holes"]:
            if _circle_hits(n["polygon"], h["at_mm"], h["boss_mm"] / 2):
                out.append(f"the notch for {n['cable'] or n['to']} cuts into the post of screw {h['ref']}")
    for t in lay["tabs"]:
        for h in lay["holes"]:
            if _circle_hits(t["polygon"], h["at_mm"], h["courtyard_r_mm"]):
                out.append(f"the tab under {t['ref']} meets screw {h['ref']}")
    for i, h in enumerate(lay["holes"]):
        for g in lay["holes"][i + 1:]:
            if math.dist(h["at_mm"], g["at_mm"]) < 2 * h["courtyard_r_mm"]:
                out.append(f"screws {h['ref']} and {g['ref']} overlap")
    return out


def check(design: dict) -> list[tuple[str, str, list[str]]]:
    """The design check's view of a round concept: (severity, message, refs)."""
    prod = design.get("product")
    if not prod:
        return [("info", "no product concept (design.product): interface parts are placed wherever they fit", [])]
    try:
        lay = layout(design)
    except (ValueError, KeyError) as e:
        return [("error", f"product concept: {e}", [])]
    out: list[tuple[str, str, list[str]]] = []
    seen: set[str] = set()
    for a in prod.get("anchors", []):
        for r in a["refs"]:
            if r in seen:
                out.append(("error", f"{r} is anchored twice in the product concept", [r]))
            seen.add(r)
        if not a.get("why"):
            out.append(("warning", f"product anchor {', '.join(a['refs'])} has no reason (why)", a["refs"]))
    from autoeda.mech.product import INTERFACE_LIBS
    internal = set(prod.get("internal", []))
    loose = [p["ref"] for p in design["parts"] if p["ref"] not in seen and p["ref"] not in internal
             and not p.get("dnp") and p["footprint"].split(":", 1)[0].startswith(INTERFACE_LIBS)]
    if loose:
        out.append(("warning", "interface parts with no place in the product concept (anchor them, or list "
                               "them under product.internal): " + ", ".join(loose), loose))
    refs = {p["ref"] for p in design["parts"]}
    for c in prod.get("cables", []):
        if c.get("to") not in refs:
            out.append(("error", f"product cable '{c.get('name', '?')}' ends at {c.get('to')}, which is not a part", []))
        if not c.get("why"):
            out.append(("warning", f"product cable '{c.get('name', '?')}' has no reason (why)", [c.get("to", "")]))
    for p in problems(design, lay):
        out.append(("error", f"product concept: {p}", []))
    out.append(("info", f"product concept: {len(lay['parts'])} part(s) placed first on a round board, "
                        f"{len(lay['holes'])} screw(s), {len(lay['notches'])} cable notch(es), {len(lay['tabs'])} tab(s)",
                sorted(lay["parts"])))
    return out
