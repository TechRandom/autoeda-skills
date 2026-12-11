"""Checks of the case as something to put together: holes against posts, screw and cable access,
tolerance extremes, metal by the antenna, geometry the case does not model, and the assembly order.

    uv run python -m autoeda.mech.fitcheck boards/x/design.json            # needs out/enclosure/enclosure.json
    uv run python -m autoeda.mech.fitcheck boards/x/design.json --json

`autoeda.mech.enclosure.write` runs `run()` and puts the result in enclosure.json under `checks`;
`autoeda.mech.assembly.write` adds `assembly()` (order, approach and orientation, from the GLBs) to
assembly.json. Everything is computed in the mechanical frame (mechanical.json: mm, origin at the
outline's lower-left corner, x right, y towards the back, z = 0 at the board's bottom face) from
numbers the enclosure and the design already carry: no CAD kernel, so it runs anywhere.

Each finding is {"check", "severity" (error | warning | info), "message", "refs", "numbers"}.
An error is something that cannot be assembled or will not hold; a warning a margin that the stated
tolerances can eat; info the numbers behind a check that passed.

The tools and tolerances assumed are in `enclosure.DEFAULTS` ("tool", "tolerances", "plug_envelope_mm") and
can be set in design.enclosure; every result names the values it used.
"""

from __future__ import annotations

import json
import math
import re
import sys
from pathlib import Path


def _r(v: float) -> float:
    return round(v, 3) + 0.0          # no "-0.00" in a message


def finding(check: str, severity: str, message: str, refs: list[str] | None = None, **numbers) -> dict:
    return {"check": check, "severity": severity, "message": message, "refs": refs or [],
            "numbers": {k: (round(v, 3) if isinstance(v, float) else v) for k, v in numbers.items()}}


# ---- holes in the board against posts in the case -------------------------------------------------

def drilled_holes(design: dict, pcb: Path) -> dict[str, list[float]]:
    """Mounting holes as drilled in the built board (KiCad file), in the mechanical frame."""
    ox, oy = design["board"]["origin_mm"]
    h = design["board"]["size_mm"][1]
    text = pcb.read_text(encoding="utf-8")
    out = {}
    for block in re.split(r"\n\t\(footprint ", text)[1:]:
        name = block.split("\n", 1)[0]
        if "MountingHole" not in name:
            continue
        at = re.search(r"\n\t\t\(at ([-\d.]+) ([-\d.]+)", block)
        ref = re.search(r'\(property "Reference" "([^"]*)"', block)
        if at and ref:
            out[ref.group(1)] = [round(float(at.group(1)) - ox, 3), round(oy + h - float(at.group(2)), 3)]
    return out


def holes_vs_bosses(design: dict, mech: dict, info: dict, pcb: Path | None = None, tol: float = 0.05) -> list[dict]:
    """Every post in the case over a hole in the board, in one frame: design.json, the built board's
    drill positions, and the enclosure's posts must agree to `tol` mm."""
    out = []
    planned = {x["ref"]: x["at"] for x in (mech.get("mounting") or {}).get("holes", [])}
    posts = {b["ref"]: b["at"] for b in info.get("bosses", [])}
    drilled = drilled_holes(design, pcb) if pcb and pcb.exists() else None
    if drilled is None:
        out.append(finding("holes_vs_posts", "info", "no built board to compare with: posts checked against design.json only"))
    for ref in sorted(set(planned) | set(posts) | set(drilled or {})):
        p, b = planned.get(ref), posts.get(ref)
        d = (drilled or {}).get(ref) if drilled is not None else p
        if b is None:
            out.append(finding("holes_vs_posts", "error", f"{ref}: a hole in the board with no post in the case", [ref], at=d or p))
            continue
        if d is None:
            out.append(finding("holes_vs_posts", "error", f"{ref}: a post in the case with no hole in the board"
                               + (" as built" if drilled is not None else ""), [ref], at=b))
            continue
        off = math.dist(d, b)
        if off > tol:
            out.append(finding("holes_vs_posts", "error", f"{ref}: the post is {off:.2f} mm from the drilled hole", [ref],
                               hole=d, post=b, offset_mm=off))
        if p is not None and drilled is not None and math.dist(p, d) > tol:
            out.append(finding("holes_vs_posts", "error", f"{ref}: the board was built with the hole {math.dist(p, d):.2f} mm from "
                               "where design.json has it (stale build?)", [ref], planned=p, drilled=d))
    if not any(f["severity"] == "error" for f in out) and posts:
        out.append(finding("holes_vs_posts", "info", f"{len(posts)} posts on their holes within {tol:g} mm", sorted(posts)))
    return out


# ---- a screwdriver from below ----------------------------------------------------------------------

def _rect_circle_gap(r: list[float], c: list[float], radius: float) -> float:
    dx = max(r[0] - c[0], 0.0, c[0] - r[2])
    dy = max(r[1] - c[1], 0.0, c[1] - r[3])
    return math.hypot(dx, dy) - radius


def bottom_parts(design: dict, mech: dict) -> list[tuple[str, list[float]]]:
    """(ref, courtyard) of every part on the bottom face, in the mechanical frame."""
    from autoeda.kicad.footprints import load, mirrored, placed_box
    ox, oy = design["board"]["origin_mm"]
    h = design["board"]["size_mm"][1]
    out = []
    for p in design["parts"]:
        if p.get("side") != "bottom" or "at_mm" not in p or p.get("dnp"):
            continue
        x0, y0, x1, y1 = placed_box(mirrored(load(p["footprint"])), tuple(p["at_mm"]), p.get("rot_deg", 0))
        out.append((p["ref"], [x0 - ox, oy + h - y1, x1 - ox, oy + h - y0]))
    return out


def screw_access(design: dict, mech: dict, info: dict, cfg: dict) -> list[dict]:
    """Each screw goes in from below: its post must stand clear of the cell, parts on the bottom face
    and cable runs, and the driver must reach the head (a well deeper than the shaft is long, or
    narrower than the shaft, is no access)."""
    out = []
    tool = cfg["tool"]
    shaft_d, shaft_len = tool["driver_shaft_mm"]
    bat = ((mech.get("product") or {}).get("battery") or {}).get("rect")
    leads = [c for c in (mech.get("product") or {}).get("cables", []) if c.get("path")]
    under = bottom_parts(design, mech)
    for b in info.get("bosses", []):
        ref, at, r = b["ref"], b["at"], b["post_mm"] / 2
        if bat:
            gap = _rect_circle_gap(bat, at, r)
            out.append(finding("screw_access", "error" if gap < 0 else "info",
                               f"{ref}: the post under the board {'stands on' if gap < 0 else f'is {gap:.1f} mm from'} the cell",
                               [ref], gap_mm=gap))
        for pref, box in under:
            gap = _rect_circle_gap(box, at, r)
            if gap < 0:
                out.append(finding("screw_access", "error", f"{ref}: the post under the board meets {pref} on the bottom face",
                                   [ref, pref], gap_mm=gap))
        for c in leads:
            pts = c["path"]
            for a, z in zip(pts, pts[1:]):
                strip = [min(a[0], z[0]) - 2.0, min(a[1], z[1]) - 2.0, max(a[0], z[0]) + 2.0, max(a[1], z[1]) + 2.0]
                if _rect_circle_gap(strip, at, r) < 0:
                    out.append(finding("screw_access", "error", f"{ref}: the post stands in the run of {c.get('name') or 'a cable'}",
                                       [ref], cable=c.get("name")))
                    break
        well = b.get("well_mm")
        depth = b.get("well_depth_mm", 0.0)
        if well is not None:
            if well < shaft_d + 0.3:
                out.append(finding("screw_access", "error", f"{ref}: the {well:g} mm well is too narrow for a {shaft_d:g} mm driver "
                                   "shaft", [ref], well_mm=well, shaft_mm=shaft_d))
            if depth > shaft_len - 5.0:
                out.append(finding("screw_access", "error", f"{ref}: the head is {depth:g} mm up its well; a {shaft_len:g} mm shaft "
                                   "leaves the handle against the case", [ref], depth_mm=depth, shaft_mm=shaft_len))
        if b.get("head_mm", 0) > (well or 99):
            out.append(finding("screw_access", "error", f"{ref}: the screw head does not pass its well", [ref]))
    if info.get("bosses") and not any(f["severity"] == "error" for f in out):
        depth = max((b.get("well_depth_mm", 0.0) for b in info["bosses"]), default=0.0)
        out.append(finding("screw_access", "info", f"{len(info['bosses'])} screws reachable from below with a {tool['bit']} driver, "
                           f"{shaft_d:g} x {shaft_len:g} mm shaft" + (f"; heads up to {depth:g} mm up their wells" if depth else ""),
                           [b["ref"] for b in info["bosses"]], shaft_mm=[shaft_d, shaft_len]))
    return out


# ---- cables -----------------------------------------------------------------------------------------

def inside_connectors(design: dict) -> set[str]:
    """Connectors whose cable stays inside the product: listed as internal, the end of a lead routed
    under the board or through a notch, or where a fitted part (speaker, motor) plugs in."""
    prod = design.get("product") or {}
    return (set(prod.get("internal", []))
            | {c.get("to") for c in prod.get("cables", []) if c.get("route") == "under" or c.get("through") == "notch"}
            | {f.get("to") for f in prod.get("fitted", []) if f.get("to")})


def plug_envelopes(mech: dict, info: dict, cfg: dict, inside: set[str] = frozenset()) -> list[dict]:
    """The room a plugged-in cable takes outside the case: a box from the case's outside, outwards
    along the connector's facing, as wide and high as the plug body and `plug_length_mm` long.
    Connectors in `inside` (their cables stay in the case) have none."""
    z = info["levels_mm"]
    g, wall = cfg["board_gap_mm"], cfg["wall_mm"]
    L = cfg["plug_length_mm"]
    w, h = mech["board"]["size"]
    controls = cfg.get("features") or {}
    out = []
    round_case = mech["board"].get("shape") == "round"
    R_out = info["outside_mm"][0] / 2
    for f in mech["features"]:
        if f["role"] != "connector" or f["ref"] in inside:
            continue
        ctl = controls.get(f["ref"], {})
        if ctl.get("opening") == "none":
            continue
        size = ctl.get("plug_mm") or next((v for k, v in {**cfg["cable_plug_mm"], **cfg["plug_envelope_mm"]}.items()
                                                 if k.lower() in f["what"].lower()), None)
        if round_case:
            if f.get("face") != "rim" or "clock" not in f:
                continue
            a = math.radians(f["clock"] * 30.0)
            ux, uy = math.sin(a), math.cos(a)
            cx, cy = mech["board"]["centre"]
            start = R_out
            pw, ph = size or [(f.get("body") or [8.0, 3.0])[0] + 2.0, (f.get("body") or [8.0, 3.0])[1] + 2.0]
            zc = z["board_top"] + (f.get("height") or 3.0) / 2
            corners = [(cx + ux * (start + t) + -uy * s, cy + uy * (start + t) + ux * s) for t in (0, L) for s in (-pw / 2, pw / 2)]
        else:
            if not f.get("edge") or not f.get("past_edge"):
                continue
            pw, ph = size or [f["footprint_box"][2] - f["footprint_box"][0] + 1.0, (f.get("height") or 3.0) + 1.0]
            zc = z["board_top"] + (f.get("height") or ph) / 2
            x, y = f["at"]
            o = g + wall
            corners = {"top": [(x - pw / 2, h + o), (x + pw / 2, h + o + L)], "bottom": [(x - pw / 2, -o - L), (x + pw / 2, -o)],
                       "left": [(-o - L, y - pw / 2), (-o, y + pw / 2)], "right": [(w + o, y - pw / 2), (w + o + L, y + pw / 2)]}[f["edge"]]
        xs, ys = [c[0] for c in corners], [c[1] for c in corners]
        out.append({"ref": f["ref"], "what": f["what"], "box": [min(xs), min(ys), zc - ph / 2, max(xs), max(ys), zc + ph / 2],
                    "plug_mm": [pw, ph], "assumed": size is None})
    return out


def cable_access(mech: dict, info: dict, cfg: dict, inside: set[str] = frozenset()) -> list[dict]:
    """With every cable plugged in: do the plugs clear each other, does the device still stand on its
    underside, and can it lie on its top while the screws are driven?"""
    out = []
    env = plug_envelopes(mech, info, cfg, inside)
    z = info["levels_mm"]
    for i, a in enumerate(env):
        for b in env[i + 1:]:
            A, B = a["box"], b["box"]
            if all(min(A[k + 3], B[k + 3]) - max(A[k], B[k]) > 0 for k in range(3)):
                out.append(finding("cable_access", "error", f"the plugs of {a['ref']} and {b['ref']} need the same room: both "
                                   "cables cannot be in at once", [a["ref"], b["ref"]]))
        below = z["floor_out"] - a["box"][2]
        if below > 0:
            out.append(finding("cable_access", "error", f"{a['ref']}'s plug reaches {below:.1f} mm below the underside: the device "
                               "cannot stand with the cable in", [a["ref"]], below_mm=below))
        above = a["box"][5] - z["top"]
        out.append(finding("cable_access", "warning" if above > 0 else "info",
                           f"{a['ref']}: with the cable in, the device " + (
                               f"cannot lie flat on its top to drive the screws (the plug stands {above:.1f} mm proud)" if above > 0 else
                               "can lie on its top while the screws are driven"), [a["ref"]],
                           plug_mm=a["plug_mm"], plug_assumed=a["assumed"], plug_length_mm=cfg["plug_length_mm"]))
    return out


# ---- tolerances ---------------------------------------------------------------------------------------

def tolerances(mech: dict, info: dict, cfg: dict) -> list[dict]:
    """The fastening and the fits at their worst, with print, board and hardware tolerances."""
    t = cfg["tolerances"]
    pr, bt, outline, place = t["print_mm"], t["board_thickness_mm"], t["board_outline_mm"], t["placement_mm"]
    sc = info.get("screws") or {}
    z = info["levels_mm"]
    out = []
    if sc.get("count"):
        nominal = sc["thread_in_insert_mm"]
        worst = nominal - t["screw_length_mm"] - pr - bt - t["insert_seat_mm"]
        need = cfg["screw"]["min_thread_mm"]
        sev = "error" if worst < cfg["screw"]["min_thread_worst_mm"] else "warning" if worst < need else "info"
        out.append(finding("tolerances", sev, f"thread in the insert: {nominal:.2f} mm nominal, {worst:.2f} mm at worst "
                           f"(screw short by {t['screw_length_mm']:g}, floor thick by {pr:g}, board thick by {bt:g}, insert seated "
                           f"{t['insert_seat_mm']:g} deep)", [], nominal_mm=nominal, worst_mm=worst, need_mm=need))
        tip = z["board_top"] + nominal
        tip_max = tip + t["screw_length_mm"] + pr
        cover = z["top"] - tip_max
        out.append(finding("tolerances", "error" if cover < 0.3 else "info",
                           f"screw tip at worst {cover:.2f} mm under the lid's top face", [], cover_mm=cover))
    seam = cfg["seam_gap_mm"]
    seam_min = _r(seam - 2 * pr - bt)
    out.append(finding("tolerances", "warning" if seam_min < 0 else "info",
                       f"the posts meet before the walls down to {seam_min:+.2f} mm of seam: " + (
                           f"at worst the walls touch first and the board may move by {-seam_min:.2f} mm (raise seam_gap_mm, or "
                           "trust the screws' clamp)" if seam_min < 0 else "the board is clamped at every extreme"), [],
                       seam_mm=seam, worst_mm=seam_min))
    gap = _r(cfg["board_gap_mm"] - outline - pr)
    out.append(finding("tolerances", "error" if gap < 0 else "info", f"board edge to wall at worst {gap:.2f} mm", [], worst_mm=gap))
    lip = _r(cfg["fit_mm"] - 2 * pr)
    out.append(finding("tolerances", "warning" if lip < 0.05 else "info", f"lid lip in the base's rim at worst {lip:.2f} mm", [],
                       worst_mm=lip))
    for tab in mech["board"].get("tabs", []):
        worst = _r(cfg["tab_gap_mm"] - outline - pr)
        out.append(finding("tolerances", "warning" if worst < 0.05 else "info", f"board tab ({tab.get('why', '')}) in its pocket at "
                           f"worst {worst:.2f} mm", [], worst_mm=worst))
    flush = [f for f in mech["features"] if f.get("mouth_past_edge") and f.get("body")]
    for f in flush:
        clear = ((cfg.get("features") or {}).get(f["ref"]) or {}).get("clear_mm", cfg["port_clear_mm"])
        worst = _r(clear - place - pr)
        out.append(finding("tolerances", "warning" if worst < 0.05 else "info", f"{f['ref']}'s shell in its opening at worst "
                           f"{worst:.2f} mm", [f["ref"]], worst_mm=worst))
    return out


# ---- metal and the antenna ------------------------------------------------------------------------------

def antenna_metal(mech: dict, info: dict) -> list[dict]:
    out = []
    for k in mech.get("keep_clear", []):
        for b in info.get("bosses", []):
            r = max(b.get("insert_mm", [3.2])[0], b.get("head_mm", 3.8)) / 2
            gap = _rect_circle_gap(k["rect"], b["at"], r)
            if gap < k["metal_clearance"]:
                out.append(finding("antenna_metal", "error", f"{b['ref']}: its screw and insert are {gap:.1f} mm from {k['ref']}'s "
                                   f"antenna (needs {k['metal_clearance']:g})", [b["ref"], k["ref"]], gap_mm=gap))
    return out


# ---- what the case does not model ----------------------------------------------------------------------

ROUND_FORMS = (None, "pebble", "stone")
RECT_FORMS = (None, "box")


def unsupported(design: dict, mech: dict, cfg: dict) -> list[dict]:
    """Geometry the enclosure builder cannot make. An error stops the build (nothing is substituted);
    a warning is a feature the case leaves without its opening or handling."""
    out = []
    b = design["board"]
    shape = b.get("shape", "rect")
    form = (design.get("enclosure") or {}).get("form")
    if shape not in ("rect", "rectangle", "round"):
        out.append(finding("unsupported", "error", f"board.shape {shape!r}: the enclosure knows rectangular and round boards only"))
        return out
    forms = ROUND_FORMS if shape == "round" else RECT_FORMS
    if form not in forms:
        out.append(finding("unsupported", "error", f"enclosure.form {form!r} on a {shape} board: known forms are "
                           + ", ".join(str(f) for f in forms if f) + " (none of them is substituted)"))
    if shape != "round" and b.get("outline"):
        out.append(finding("unsupported", "error", "board.outline (arcs and lines) on a rectangular board: the box case follows "
                           "the rectangle only"))
    if shape != "round" and b.get("corner_radius_mm", 0) > cfg["corner_radius_mm"] - cfg["board_gap_mm"]:
        out.append(finding("unsupported", "warning", f"board corners rounded {b['corner_radius_mm']:g} mm, more than the case's "
                           f"inside ({cfg['corner_radius_mm'] - cfg['wall_mm']:g} mm): the gap at the corners is larger than "
                           "board_gap_mm"))
    prod = design.get("product") or {}
    anchored = {r for a in prod.get("anchors", []) for r in a["refs"]}
    internal = inside_connectors(design)   # their leads stay in the case: no opening wanted
    on_tab = {f["ref"] for f in mech["features"] if "clock" in f
              and any(abs(f["clock"] - tb.get("clock", -99)) < 0.01 for tb in mech["board"].get("tabs", []))}
    controls = cfg.get("features") or {}
    for ref in controls:
        if ref not in {p["ref"] for p in design["parts"]}:
            out.append(finding("unsupported", "warning", f"enclosure.features names {ref}, which is not a part", [ref]))
    for f in mech["features"]:
        ref, role = f["ref"], f["role"]
        ctl = controls.get(ref, {})
        if ref in internal or ctl.get("opening") == "none":
            continue
        if f.get("side") == "bottom" and role in ("button", "led", "sensor"):
            out.append(finding("unsupported", "warning", f"{ref} ({role}) is on the bottom face: the case has no opening under the "
                               "board", [ref]))
            continue
        if shape == "round":
            if role == "button":
                out.append(finding("unsupported", "warning", f"{ref}: the round case has no button tongue (knob, slide switch, "
                                   "lights and rim ports only)", [ref]))
            elif role == "sensor":
                out.append(finding("unsupported", "warning", f"{ref}: the round case cuts no vents for a sensor", [ref]))
            elif role == "connector" and ref in anchored and f.get("face") == "rim" and ref not in on_tab \
                    and "jack" not in f["what"].lower() and not ctl.get("opening"):
                out.append(finding("unsupported", "warning", f"{ref} looks out through the rim but is neither on a tab nor a jack: "
                                   "the round case cuts no opening for it", [ref]))
        else:
            if role == "connector" and ref in anchored and not f.get("past_edge") and not ctl.get("opening"):
                out.append(finding("unsupported", "warning", f"{ref} is anchored on the {f.get('face', '?')} face but does not reach "
                                   "the board's edge: the case cuts no opening for it (list it under product.internal, or give "
                                   "enclosure.features an opening)", [ref]))
    return out


# ---- the assembly: order, approach and orientation --------------------------------------------------------

def _pose(keys: list[dict], t: float) -> dict:
    """Where a part is at time t (linear between keys; enough to tell rest from motion)."""
    if t <= keys[0]["t"]:
        return keys[0]
    for a, b in zip(keys, keys[1:]):
        if t < b["t"]:
            k = (t - a["t"]) / ((b["t"] - a["t"]) or 1.0)
            return {"off": [u + (v - u) * k for u, v in zip(a.get("off", [0.0] * 3), b.get("off", [0.0] * 3))],
                    "rx": a.get("rx", 0.0) + (b.get("rx", 0.0) - a.get("rx", 0.0)) * k}
    return keys[-1]


def _at_rest(keys: list[dict], t: float) -> bool:
    k = _pose(keys, t)
    return all(abs(v) < 0.01 for v in k.get("off", [0.0] * 3)) and abs(k.get("rx", 0.0)) % 360 < 0.01


def _mech_box(b: tuple) -> list[float]:
    """glTF box in metres (x right, y up, z to the front) to the mechanical frame in mm."""
    x0, y0, z0, x1, y1, z1 = b
    return [x0 * 1000, -z1 * 1000, y0 * 1000, x1 * 1000, -z0 * 1000, y1 * 1000]


FASTENERS = ("screws", "inserts")


GRID_MM = 0.5


def height_map(tris_mm, grid: float = GRID_MM):
    """A part as columns: a vertical line through the middle of every grid cell of the top view, and
    the lowest and highest point where it meets the part (keys, zmin, zmax as numpy arrays). Exact at
    the line (no averaging over the cell), so two parts side by side never share a column unless they
    overlap in plan, a ring stays a ring and a slot stays open."""
    import numpy as np
    t = tris_mm
    if len(t) == 0:
        return None
    a, b, c = t[:, 0], t[:, 1], t[:, 2]
    det = (b[:, 0] - a[:, 0]) * (c[:, 1] - a[:, 1]) - (c[:, 0] - a[:, 0]) * (b[:, 1] - a[:, 1])
    flat = np.abs(det) > 1e-9                                 # faces seen edge-on from above add nothing
    a, b, c, det = a[flat], b[flat], c[flat], det[flat]
    lo = np.minimum(np.minimum(a, b), c)
    hi = np.maximum(np.maximum(a, b), c)
    ix0 = np.ceil(lo[:, 0] / grid - 0.5).astype(np.int64)
    iy0 = np.ceil(lo[:, 1] / grid - 0.5).astype(np.int64)
    nx = np.maximum(np.floor(hi[:, 0] / grid - 0.5).astype(np.int64) - ix0 + 1, 0)
    ny = np.maximum(np.floor(hi[:, 1] / grid - 0.5).astype(np.int64) - iy0 + 1, 0)
    count = nx * ny
    keys, zs = [], []
    chunk = 2_000_000
    first = 0
    while first < len(count):                                 # in chunks: a big face covers many columns
        total = np.cumsum(count[first:])
        last = first + max(1, int(np.searchsorted(total, chunk)))
        cnt = count[first:last]
        tri = np.repeat(np.arange(first, last), cnt)
        local = np.arange(int(cnt.sum())) - np.repeat(np.cumsum(cnt) - cnt, cnt)
        cx = ix0[tri] + local % nx[tri]
        cy = iy0[tri] + local // nx[tri]
        px, py = (cx + 0.5) * grid, (cy + 0.5) * grid
        u = ((px - a[tri, 0]) * (c[tri, 1] - a[tri, 1]) - (c[tri, 0] - a[tri, 0]) * (py - a[tri, 1])) / det[tri]
        v = ((b[tri, 0] - a[tri, 0]) * (py - a[tri, 1]) - (px - a[tri, 0]) * (b[tri, 1] - a[tri, 1])) / det[tri]
        inside = (u >= -1e-9) & (v >= -1e-9) & (u + v <= 1 + 1e-9)
        z = a[tri, 2] + u * (b[tri, 2] - a[tri, 2]) + v * (c[tri, 2] - a[tri, 2])
        keys.append((cx * 1_000_000 + cy)[inside])
        zs.append(z[inside])
        first = last
    key, z = np.concatenate(keys), np.concatenate(zs)
    if not len(key):
        return None
    order = np.argsort(key, kind="stable")
    key, z = key[order], z[order]
    starts = np.flatnonzero(np.r_[True, key[1:] != key[:-1]])
    return {"keys": key[starts], "zmin": np.minimum.reduceat(z, starts), "zmax": np.maximum.reduceat(z, starts)}


def height_maps(folder: Path, names: list[str]) -> dict | None:
    """Height maps of the parts' GLBs (mechanical frame), or None without numpy."""
    from autoeda.mech import glb
    out = {}
    for n in names:
        f = folder / f"{n}.glb"
        if not f.exists():
            continue
        t = glb.triangles(f)
        if t is None:
            return None
        mm = t * 1000.0
        mech = mm[:, :, [0, 2, 1]].copy()          # glTF (x, y up, z front) to (x, y back, z up)
        mech[:, :, 1] *= -1.0
        out[n] = height_map(mech)
    return out


def _vertical_clash(P: dict, Q: dict, dist: float, from_above: bool, tol: float = 0.05) -> int:
    """Columns where Q has material in the room P sweeps on its way down (or up) to its place. `tol`
    allows for two tessellations of one steep contact face: the stone's cloth band on its neck, a
    face nearly upright, meets it up to 0.73 mm "deep" in the light meshes."""
    import numpy as np
    if P is None or Q is None:
        return 0
    keys, ip, iq = np.intersect1d(P["keys"], Q["keys"], return_indices=True)
    if not len(keys):
        return 0
    pz0, pz1 = P["zmin"][ip], P["zmax"][ip]
    qz0, qz1 = Q["zmin"][iq], Q["zmax"][iq]
    if from_above:
        hit = (qz1 > pz0 + tol) & (qz0 < pz1 + dist)
    else:
        hit = (qz0 < pz1 - tol) & (qz1 > pz0 - dist)
    return int(hit.sum())


def assembly(plan: dict, boxes: dict[str, list[float]], info: dict, mech: dict, maps: dict | None = None) -> list[dict]:
    """The plan played against the parts' real extents (their GLBs' boxes, mechanical frame):

    - order: everything that sits under the board is in before it, the lid closes after the board
      and anything it holds down, screws after the lid, a knob after the lid;
    - approach: a part travels from its first pose to its place along a straight line; a part
      already in place and in the way blocks it. With `maps` (height maps of the real meshes, see
      height_map) a vertical approach is judged column by column, so a ring, a tray or a slot is what
      it is; otherwise, and for a sideways approach, by boxes (Q in the way if its box overlaps the
      path on the side the part comes from and does not wrap round it from the far side, as a tray
      does). Fasteners are left out: they pass through holes (screw_access covers them);
    - orientation: base under the board, lid over it, cell under it, screw heads at the underside,
      the board's box the size of its outline (the GLB frame matches the mechanical one)."""
    out = []
    steps = plan["steps"]
    parts = {p["name"]: p for p in plan["parts"]}
    arrive = {}                      # the step that puts each part at its place: the last one that moves it
    for k, s in enumerate(steps):
        for name in s["moves"]:
            arrive[name] = k
    order_rules = [("battery", "pcb"), ("deck", "pcb"), ("speaker", "deck"), ("cloth", "lid"), ("pcb", "lid"), ("plug", "lid"),
                   ("slider", "lid"), ("lid", "screws"), ("inserts", "screws"), ("lid", "knob"), ("base", "pcb")]
    for a, b in order_rules:
        if a in arrive and b in arrive and arrive[a] > arrive[b] and not (a == "speaker" and arrive[a] == arrive[b]):
            out.append(finding("assembly_order", "error", f"{a} goes in at step {arrive[a] + 1} ({steps[arrive[a]]['short']}), after "
                               f"{b} at step {arrive[b] + 1}", [a, b]))
    for name in parts:
        if name not in arrive:
            out.append(finding("assembly_order", "warning", f"{name} is in the plan but no step moves it", [name]))
    # approach
    for name, p in parts.items():
        if name in FASTENERS or name not in boxes or len(p["keys"]) < 2:
            continue
        # the last leg: from the last pose away from its place (the lid set aside, then lowered) to the place
        start = next((k.get("off", [0.0] * 3) for k in reversed(p["keys"]) if any(abs(v) > 0.01 for v in k.get("off", [0.0] * 3))),
                     [0.0] * 3)
        dist = math.sqrt(sum(v * v for v in start))
        if dist < 0.5:
            continue
        end_t = p["keys"][-1]["t"]
        # glTF offset (x right, y up, z front) to the mechanical frame
        d = [start[0] / dist, -start[2] / dist, start[1] / dist]
        P = boxes[name]
        axis = max(range(3), key=lambda i: abs(d[i]))
        sgn = 1.0 if d[axis] > 0 else -1.0
        oblique = any(abs(k.get("tilt", 0.0)) > 0.01 for k in p["keys"]) or \
            math.hypot(*[d[i] for i in range(3) if i != axis]) > 0.2
        if oblique:   # a plug angled into its header: a straight-line sweep says nothing about it
            out.append(finding("assembly_approach", "warning", f"{name} arrives at an angle: its path is not checked", [name]))
            continue
        for qname, q in parts.items():
            if qname == name or qname not in boxes or qname in FASTENERS:
                continue
            if not _at_rest(q["keys"], end_t - 0.01) or q["keys"][0]["t"] > end_t:
                continue
            if maps and axis == 2 and name in maps and qname in maps:
                cells = _vertical_clash(maps[name], maps[qname], dist, sgn > 0)
                if (cells and {name, qname} == {"cloth", "base"} and
                        not _vertical_clash(maps[name], maps[qname], dist, sgn > 0, tol=0.8)):
                    out.append(finding("assembly_approach", "warning",
                                       "Cloth meets the base on a steep face. Verify the wrap and clearance on a sample.",
                                       [name, qname], cells=cells, method="meshes"))
                    continue
                if cells:
                    out.append(finding("assembly_approach", "error", f"{name} comes in from {'above' if sgn > 0 else 'below'} "
                                       f"but {qname} is already in place in its way ({cells} columns {GRID_MM:g} mm apart)",
                                       [name, qname], cells=cells, method="meshes"))
                continue
            Q = boxes[qname]
            others = [i for i in range(3) if i != axis]
            if not all(min(P[i + 3], Q[i + 3]) - max(P[i], Q[i]) > 0.3 for i in others):
                continue
            if sgn > 0:
                on_path = Q[axis + 3] > P[axis + 3] + 0.05 and Q[axis] < P[axis + 3] + dist
                wraps = Q[axis] < P[axis] - 0.05
            else:
                on_path = Q[axis] < P[axis] - 0.05 and Q[axis + 3] > P[axis] - dist
                wraps = Q[axis + 3] > P[axis + 3] + 0.05
            if on_path and not wraps:
                out.append(finding("assembly_approach", "error", f"{name} comes in from "
                                   f"{['the side', 'the back', 'above'][axis] if sgn > 0 else ['the side', 'the front', 'below'][axis]} "
                                   f"but {qname} is already in place in its way (judged by boxes)", [name, qname], method="boxes"))
    # orientation
    z = info["levels_mm"]
    w, h = mech["board"]["size"]
    pcb = boxes.get("pcb")
    if pcb:
        if abs((pcb[3] - pcb[0]) - (mech["board"].get("diameter", w) if mech["board"].get("shape") == "round" else w)) > 1.5 \
                and not mech["board"].get("tabs"):
            out.append(finding("assembly_orientation", "error", f"the board's model is {pcb[3] - pcb[0]:.1f} mm wide, the outline "
                               f"{w:g}: the GLB is not in the mechanical frame", ["pcb"]))
        if abs(pcb[2]) > 0.5 and pcb[2] > 0:
            out.append(finding("assembly_orientation", "error", "the board's model starts above z = 0: it is not at its place",
                               ["pcb"]))
    checks = [("base", lambda b: b[2] <= z["floor_out"] + 0.5, "the base's underside is not at the case's underside"),
              ("lid", lambda b: b[5] >= z["top"] - 0.5, "the lid's top is not at the case's top"),
              ("battery", lambda b: b[5] <= z["board_bottom"] + 0.1, "the cell is not under the board"),
              ("screws", lambda b: b[2] <= z["floor_out"] + 5.0 + (info.get("screws") or {}).get("well_depth_mm", 0.0),
               "the screws' heads are not at the underside"),
              ("inserts", lambda b: b[2] >= z["board_top"] - 0.1, "the inserts are not in the lid, over the board")]
    for name, ok, msg in checks:
        if name in boxes and not ok(boxes[name]):
            out.append(finding("assembly_orientation", "error", msg, [name], box=boxes[name]))
    if not any(f["severity"] != "info" for f in out):
        out.append(finding("assembly", "info", f"{len(steps)} steps in order. No obstruction found on checked paths.", sorted(parts),
                           method="meshes" if maps else "boxes (numpy missing: rings and slots look solid)"))
    return out


def gltf_boxes(folder: Path, names: list[str]) -> dict[str, list[float]]:
    from autoeda.mech import glb
    out = {}
    for n in names:
        f = folder / f"{n}.glb"
        if f.exists():
            b = glb.union([bx for _, bx in glb.boxes(f)])
            if b is not None:
                out[n] = [round(v, 3) for v in _mech_box(b)]
    return out


# ---- all of it ------------------------------------------------------------------------------------------

def run(design: dict, info: dict, cfg: dict | None = None, mech: dict | None = None, pcb: Path | None = None) -> dict:
    from autoeda.mech.enclosure import settings
    from autoeda.mech.interface import mechanical
    cfg = cfg or settings(design)
    mech = mech or mechanical(design)
    found = (holes_vs_bosses(design, mech, info, pcb) + screw_access(design, mech, info, cfg)
             + cable_access(mech, info, cfg, inside_connectors(design))
             + tolerances(mech, info, cfg) + antenna_metal(mech, info) + unsupported(design, mech, cfg))
    return summarise(found)


def summarise(found: list[dict]) -> dict:
    count = {s: sum(f["severity"] == s for f in found) for s in ("error", "warning", "info")}
    return {"ok": count["error"] == 0, "counts": count, "findings": found}


def main(argv: list[str]) -> int:
    if not argv or argv[0].startswith("-"):
        print(__doc__)
        return 2
    design_path = Path(argv[0])
    design = json.loads(design_path.read_text(encoding="utf-8"))
    enc = design_path.parent / "out" / "enclosure" / "enclosure.json"
    if not enc.exists():
        print(f"no {enc}: run autoeda.mech.enclosure first")
        return 2
    info = json.loads(enc.read_text(encoding="utf-8"))
    res = run(design, info, pcb=design_path.parent / "out" / f"{design['name']}.kicad_pcb")
    if "--json" in argv:
        print(json.dumps(res, indent=2))
    else:
        for f in res["findings"]:
            print(f"{f['severity']:7s} {f['check']}: {f['message']}")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
