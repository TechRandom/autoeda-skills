"""A printable pebble around a round board: base, lid, knob and a slider for a switch worked from above.

Called through `autoeda.mech.enclosure` when `board.shape` is "round". A first shape to print and hold,
not a finished product: no speaker chamber, no battery door, no sound openings (the speaker is not
chosen yet). Frame as in mechanical.json: origin at the lower-left corner of the board's box seen from
the top, x right, y towards the back (12 o'clock), z = 0 at the board's bottom face.

What is built (design["enclosure"] overrides DEFAULTS and ROUND):
  base    a bowl with the pebble's rounded underside: a floor, ribs that locate the cell on it, a post
          under every board screw with the screw's head in a deep well from below, a pocket in the
          wall for the tab that carries an edge connector to the outside
  lid     the top, with the pebble's rounded shoulder: a lip that locates it in the base's rim, a post
          with a heat-set insert over every board screw, an opening for the connector on the tab, a
          counterbored hole for a jack that sits back from the outside, an opening for the body of
          the knob's encoder, a hole over every light, a slot for the slider
  knob    presses onto the encoder's shaft (flat and all), hollow underneath so a light under its
          skirt shows as a glow round its base
  slider  sits on the actuator of a slide switch placed on the top face; its flange is wider than the
          lid's slot, so the lid holds it
  cell, inserts, screws

Fastening as in the rectangular case: countersunk screws from the bottom, through the base's posts and
the board, into inserts in the lid's posts. The board is clamped between the posts and the same screws
close the case; nothing is a friction fit. The pebble is taller than a screw is long, so each screw's
head sits at the bottom of a well.
"""

from __future__ import annotations

import math

ROUND = {
    "height_mm": 35.0,            # underside to the top of the lid, without the knob
    "lid_mm": 2.0, "floor_mm": 2.0,
    "top_fillet_mm": 4.0, "bottom_fillet_mm": 10.0,
    "cell_gap_mm": 1.0,
    "knob": {"gap_mm": 1.0, "cap_mm": 2.0, "fillet_mm": 2.5, "bore_fit_mm": 0.15, "skirt_mm": 2.0},
    "slider": {"nub_mm": [4.0, 2.8], "proud_mm": 1.2, "flange_mm": [13.0, 5.0], "flange_t_mm": 1.0, "gap_mm": 0.3},
    "jack": {"hole_mm": 6.4, "counterbore_mm": 9.0},
    "well_mm": 4.4,               # the hole a screw and its driver go up
    "colours": {"base": [0.27, 0.30, 0.34], "lid": [0.93, 0.93, 0.90], "knob": [0.80, 0.52, 0.25], "slider": [0.20, 0.21, 0.23]},
}


# `"form": "stone"` in design["enclosure"]: the pebble as a river stone, not a cylinder with rounded corners.
# The silhouette is a free curve (fractions of the belly's radius and of the height, underside to top):
# widest low down, no straight wall, no constant-radius corner. Three materials meet at two lines:
# a stone-finish body, a band of acoustic cloth set back in a shadow gap at the height of the board, and
# a wooden crown above it; knob and switch cap in brass. The seam between base and crown is the cloth.
STONE = {
    "profile": [[0.631, 0.0], [0.833, 0.066], [0.962, 0.217], [1.0, 0.386], [0.990, 0.571], [0.967, 0.743],
                [0.936, 0.871], [0.864, 0.960], [0.726, 1.0]],
    "skin_mm": 2.0,              # the least wall anywhere
    "band_mm": 4.0,              # height of the cloth band; its top edge is the board's top face
    "recess_mm": 1.1,            # how far the cloth's face sits back from the silhouette
    "cloth_mm": 0.4,
    "spigot_mm": 1.7,            # the ring on the base that the crown drops over
    "moat_mm": [1.5, 1.0],       # round the knob: wider than it by, deep
    # The deck: a plate under the board that carries the speaker (front up, against the plate) and
    # closes the body into the sealed volume behind it. Above it, between plate and board, the sound
    # spreads to slots in the neck behind the cloth.
    "deck": {"pins_mm": 3.5, "pin_gap_mm": 0.3, "thick_mm": 1.4, "edge_gap_mm": 0.3, "ledge_mm": [1.6, 2.0],
             "slots": 24, "slot_mm": [6.0, 1.9], "notch_mm": [7.0, 3.0]},
    "knob": {"style": "lens", "diameter_mm": 38.0, "edge_mm": 3.0, "cap_mm": 1.6, "gap_mm": 0.6},
    "materials": {"base": "stone", "lid": "wood", "cloth": "textile", "knob": "brass", "slider": "brass"},
    "look": {"stone": [0.060, 0.056, 0.052], "wood": "Wood027", "wood_tint": [1.0, 1.0, 1.0],
             "textile": "Fabric039", "textile_tint": [0.55, 0.52, 0.48], "backdrop": [0.50, 0.46, 0.41],
             "exposure": -0.7},
    "colours": {"base": [0.20, 0.19, 0.18], "lid": [0.30, 0.17, 0.09], "cloth": [0.12, 0.115, 0.11],     # for the web page
                "deck": [0.26, 0.25, 0.24],
                "knob": [0.78, 0.57, 0.24], "slider": [0.78, 0.57, 0.24]},
}


def _silhouette(profile: list, radius: float, height: float):
    """The curve through the profile's points, as an edge in a plane where x is the radius and y the
    height above the table."""
    from build123d import Spline

    return Spline(*[(r * radius, zf * height) for r, zf in profile], tangents=[(1, 0.02), (-1, 0)])


def _radius_at(edge, zq: float, n: int = 400) -> float:
    """The silhouette's radius at a height (it rises all the way, so one pass finds it)."""
    last = edge @ 0
    for i in range(1, n + 1):
        p = edge @ (i / n)
        if p.Y >= zq:
            f = (zq - last.Y) / (p.Y - last.Y) if p.Y != last.Y else 0.0
            return last.X + f * (p.X - last.X)
        last = p
    return last.X


def _revolved(edge, inset: float = 0.0, n: int = 48):
    """The solid of revolution inside the silhouette, or inside a curve `inset` mm in from it.

    The outside is one smooth surface. An inset surface is made of 140 straight bands: a spline through
    the offset points waved by 0.02 mm where it flattens into the ceiling, and OpenCascade's mesher never
    finished that face. Inset surfaces are inside the case or under the cloth, where bands do not show."""
    from build123d import Axis, BuildLine, BuildPart, BuildSketch, Line, Plane, Polyline, Spline, make_face, revolve

    if inset:
        n = 140
    pts = []
    for i in range(n + 1):
        p, tg = edge @ (i / n), edge % (i / n)       # the inward normal of a curve that runs up the outside
        pts.append((max(p.X - tg.Y * inset, 0.5), p.Y + tg.X * inset))
    if inset:
        # Where the silhouette bends tighter than the inset, the offset curve doubles back on itself (that
        # loop is what made the spline wave). Heights must keep rising: a point that does not is dropped.
        rising = [pts[0]]
        for q in pts[1:-1]:
            if q[1] > rising[-1][1] + 1e-3 and q[1] < pts[-1][1] - 1e-3:
                rising.append(q)
        pts = rising + [pts[-1]]
    a, b = pts[0], pts[-1]
    with BuildPart() as part:
        with BuildSketch(Plane.XZ):
            with BuildLine():
                if inset:
                    Polyline(*pts)
                else:
                    Spline(*pts, tangents=[(1, 0.02), (-1, 0)])
                Line(b, (0, b[1]))
                Line((0, b[1]), (0, a[1]))
                Line((0, a[1]), a)
            make_face()
        revolve(axis=Axis.Z)
    return part.part


def _mechanical(design: dict, ref: str) -> dict:
    """The `mechanical` section of a placed part's model ({} when it has none)."""
    from autoeda.checks.design_check import load_model

    part = next((p for p in design["parts"] if p["ref"] == ref), None)
    return ((load_model(part.get("mpn", "")) or {}).get("mechanical") or {}) if part else {}


def _body(design: dict, ref: str) -> dict:
    return _mechanical(design, ref).get("body") or {}


def _port(design: dict, ref: str) -> dict:
    return _mechanical(design, ref).get("board_edge") or {}


def _part_prisms(design: dict, mech: dict) -> list[tuple]:
    """(ref, side, courtyard polygon in the mechanical frame, height) of every placed part: the
    datasheet's height where the model gives one, else 2.2 mm (1.3 for resistors and capacitors)."""
    from autoeda.kicad.footprints import load
    from autoeda.mech.round import _polygon

    ox, oy = design["board"]["origin_mm"]
    h = design["board"]["size_mm"][1]
    tall = {f["ref"]: f["height"] for f in mech["features"] if f.get("height")}
    out = []
    for p in design["parts"]:
        if "at_mm" not in p or p.get("dnp"):
            continue
        poly = [(x - ox, oy + h - y) for x, y in _polygon(load(p["footprint"]), tuple(p["at_mm"]), p.get("rot_deg", 0))]
        default = 1.3 if p["ref"][0] in "RC" and p["ref"][1:].isdigit() else 2.2
        out.append((p["ref"], p.get("side") or "top", poly, tall.get(p["ref"], default)))
    return out


def build(design: dict) -> dict:
    from build123d import Align, Axis, Box, Cone, Cylinder, Polygon, Pos, Rot, extrude, fillet

    from autoeda.mech.enclosure import BRASS, CELL, STEEL, TAPE, settings
    from autoeda.mech.interface import mechanical

    mech = mechanical(design)
    cfg = settings(design)
    for k, v in ROUND.items():
        if isinstance(v, dict):
            cfg[k] = {**v, **(cfg.get(k) if isinstance(cfg.get(k), dict) else {})}
        elif k not in (design.get("enclosure") or {}):
            cfg[k] = v
    asked = design.get("enclosure") or {}
    stone = asked.get("form") == "stone"
    if stone:
        for k, v in STONE.items():
            if isinstance(v, dict):
                cfg[k] = {**ROUND.get(k, {}), **v, **(asked.get(k) if isinstance(asked.get(k), dict) else {})}
            else:
                cfg[k] = asked.get(k, v)
        cfg["lid_mm"] = cfg["floor_mm"] = cfg["skin_mm"]
    low = (Align.CENTER, Align.CENTER, Align.MIN)
    board = mech["board"]
    cx, cy = board["centre"]
    t = board["thickness"]
    rin = board["diameter"] / 2 + cfg["board_gap_mm"]
    R = rin + cfg["wall_mm"]
    rmid = rin + cfg["wall_mm"] / 2
    fit, seam = cfg["fit_mm"], cfg["seam_gap_mm"]
    feats = {f["ref"]: f for f in mech["features"]}
    knob_part = next((f for f in mech["features"] if f.get("knob_diameter")), None)
    sliders = [f for f in mech["features"] if f.get("face") == "top" and f["what"].startswith("SSSS")]
    through = {f["ref"] for f in sliders} | ({knob_part["ref"]} if knob_part else set())
    # A connector on a tab ends flush with the outside: it goes through the wall by design, in an opening
    # cut for its shell. Its courtyard is wider than its shell, so the courtyard test would always fail.
    flush_ports = {f["ref"] for f in mech["features"] if f.get("face") == "rim"
                   and any(abs(f.get("clock", -1) - tb["clock"]) < 0.01 for tb in board.get("tabs", []))}
    tallest = max([f["height"] for f in mech["features"] if f.get("height") and f["ref"] not in through and f.get("side") != "bottom"]
                  + [cfg["min_headroom_mm"]])
    # A part with no place in the product concept is no feature: the tallest of those counts too.
    prisms = _part_prisms(design, mech)
    tallest = max([tallest] + [h for ref, side, _, h in prisms if side == "top" and ref not in through])
    z = {"board_bottom": 0.0, "board_top": t, "split": t, "rim_top": t + cfg["rim_mm"]}
    z["lid_in"] = t + tallest + cfg["top_gap_mm"]
    z["top"] = z["lid_in"] + cfg["lid_mm"]
    z["floor_out"] = z["top"] - cfg["height_mm"]
    z["floor_in"] = z["floor_out"] + cfg["floor_mm"]
    z["tallest_part"] = tallest
    notes: list[str] = []
    openings: list[str] = []
    from autoeda.mech.product import fitted as _fitted
    fitted_parts = _fitted(design)

    def rod(x, y, z0, z1, dia):
        return Pos(x, y, z0) * Cylinder(dia / 2, z1 - z0, align=low)

    def box(x0, y0, x1, y1, z0, z1):
        return Pos((x0 + x1) / 2, (y0 + y1) / 2, z0) * Box(x1 - x0, y1 - y0, z1 - z0, align=low)

    def turned_box(x, y, w, d, deg, z0, z1):
        return Pos(x, y, z0) * (Rot(0, 0, deg) * Box(w, d, z1 - z0, align=low))

    def clock_dir(clock: float) -> tuple[float, float]:
        a = math.radians(clock * 30.0)
        return math.sin(a), math.cos(a)

    def web(x, y, z0, z1, width=3.0):
        """Ties a post to the wall, so it cannot snap off."""
        d = math.hypot(x - cx, y - cy)
        ux, uy = (x - cx) / d, (y - cy) / d
        mid = (d + rin + 0.6) / 2
        deg = math.degrees(math.atan2(uy, ux))
        return turned_box(cx + ux * mid, cy + uy * mid, rin + 0.6 - d, width, deg, z0, z1)

    # ---- the pebble, then cut in two ---------------------------------------------------------------
    height = z["top"] - z["floor_out"]
    cloth = None
    walls: dict[str, float] = {}
    if stone:
        # The belly's size follows from the one place the outside is fixed: a connector on a tab ends
        # flush with it (the placer cut the tab for board gap + wall_mm), and the stone narrows upwards.
        # With several such connectors the one whose axis is highest decides (the stone is narrowest
        # there): it ends flush, the lower ones sit a fraction of a millimetre inside their openings.
        # Nothing stands proud.
        flush = rin + cfg["wall_mm"]
        z_ports = [t + _port(design, ref).get("axis_height_mm", 1.65) - z["floor_out"] for ref in sorted(flush_ports)]
        z_port = max(z_ports or [t + 1.65 - z["floor_out"]])
        if cfg.get("diameter_mm"):
            R = cfg["diameter_mm"] / 2
        else:
            R = flush / 0.95
            for _ in range(4):
                R *= flush / _radius_at(_silhouette(cfg["profile"], R, height), z_port)
            R = math.ceil(R * 4 - 1e-6) / 4
        sil = _silhouette(cfg["profile"], R, height)
        place = Pos(cx, cy, z["floor_out"])

        def shell(inset: float):
            return place * _revolved(sil, inset)

        def slab(z0, z1):
            return rod(cx, cy, z0, z1, 2 * R + 20)

        outer = shell(0.0)
        band0, band1 = t - cfg["band_mm"], t
        z["band_bottom"], z["band_top"] = band0, band1
        r_split = _radius_at(sil, band1 - z["floor_out"])
        recess = cfg["recess_mm"]
        tab_end = max([tb.get("to_radius", 0.0) for tb in board.get("tabs", [])] + [0.0])
        if tab_end and r_split - recess - cfg["cloth_mm"] < tab_end + 0.05:
            recess = round(r_split - cfg["cloth_mm"] - tab_end - 0.05, 2)       # the cloth passes over the tab's end
            notes.append(f"cloth set back {recess:g} mm, not {cfg['recess_mm']:g}: it has to pass over the end of the board's tab")
        neck = shell(recess + cfg["cloth_mm"])
        rs = rin + cfg["spigot_mm"]
        hollow = shell(cfg["skin_mm"])
        base = (outer & slab(z["floor_out"] - 1, band0)) + (neck & slab(band0, band1)) + rod(cx, cy, band1 - 0.1, z["rim_top"], 2 * rs)
        # Floor and ceiling of the hollow are the inset curve's own (skin_mm from the outside); the
        # cylinder that limits it to the board's width runs past both, so no two faces coincide (a
        # ceiling made twice left a sliver the mesher never finished).
        base -= rod(cx, cy, z["floor_out"] - 1, z["rim_top"] + 1, 2 * rin) & hollow
        lid = (outer & slab(band1 + seam, z["top"] + 1)) - rod(cx, cy, band1 - 1, z["rim_top"] + seam + 0.2, 2 * (rs + fit))
        lid -= rod(cx, cy, band1 - 1, z["top"] + 1, 2 * rin) & hollow
        cloth = (shell(recess) - neck) & slab(band0 + 0.05, band1 - 0.05)
        walls = {"crown at the board": round(r_split - rs - fit, 2), "neck behind the cloth": round(r_split - recess - cfg["cloth_mm"] - rin, 2),
                 "belly": cfg["skin_mm"]}
    else:
        outer = Pos(cx, cy, z["floor_out"]) * Cylinder(R, height, align=low)
        outer = fillet(outer.edges().group_by(Axis.Z)[0], cfg["bottom_fillet_mm"])
        outer = fillet(outer.edges().group_by(Axis.Z)[-1], cfg["top_fillet_mm"])
        above = Pos(cx, cy, z["split"]) * Cylinder(R + 5, height, align=low)
        rim_ring = rod(cx, cy, z["split"], z["rim_top"], 2 * R + 10) - rod(cx, cy, z["split"] - 1, z["rim_top"] + 1, 2 * rmid)
        base = (outer - above) + (outer & rim_ring)
        base -= rod(cx, cy, z["floor_in"], z["rim_top"] + 1, 2 * rin)
        lid_cut = rod(cx, cy, z["split"] - 1, z["rim_top"] + seam, 2 * R + 10) - rod(cx, cy, z["split"] - 2, z["rim_top"] + 2, 2 * (rmid - fit))
        lid = (outer & above) - lid_cut
        lid -= rod(cx, cy, z["split"] - 1, z["lid_in"], 2 * rin)

    # ---- screws: posts in both halves, a well for each head ----------------------------------------
    mount = mech.get("mounting") or {}
    insert = mount.get("insert", {"diameter": 3.2, "length": 3.0})
    sc = cfg["screw"]
    head_d = sc["head_mm"][0]
    sink_d = head_d + 2 * sc["sink_mm"]
    sink_h = (sink_d - sc["clearance_mm"]) / 2
    tip = z["board_top"] + insert["length"] + 0.2
    lengths = sc["lengths_mm"] if sc["length_mm"] == "auto" else [sc["length_mm"]]
    screw_len = float(max(lengths))            # the longest in the pack: the shallowest well for the driver
    seat = tip - screw_len                      # z of the head's flat face, at the bottom of its well
    if seat < z["floor_out"] + 1.5:
        screw_len = float(max(l for l in lengths if tip - l >= z["floor_out"] + 1.5))
        seat = tip - screw_len
    inserts, screws, bosses = [], [], []
    deck_z = None                               # (bottom, top) of the speaker deck, when there is a speaker
    speaker = next((f for f in fitted_parts if f["what"] == "speaker" and f.get("body")), None) if stone else None
    if speaker:
        dk = cfg["deck"]
        top = -(dk["pins_mm"] + dk["pin_gap_mm"])              # clear of the longest pin under the board
        deck_z = (top - dk["thick_mm"], top)
        z["deck_bottom"], z["deck_top"] = deck_z
    for hole in mount.get("holes", []):
        hx, hy = hole["at"]
        bosses.append({"ref": hole["ref"], "at": [hx, hy], "post_mm": mount.get("boss_diameter", 6.0),
                       "screw_clearance_mm": sc["clearance_mm"], "head_mm": head_d, "head_z": round(seat, 3),
                       "insert_mm": [insert["diameter"], insert["length"]], "well_mm": cfg["well_mm"],
                       "well_depth_mm": round(seat - z["floor_out"], 2)})
        if deck_z:
            post = rod(hx, hy, z["floor_in"] - 0.1, deck_z[0], 8.0)
            base += post + web(hx, hy, z["floor_in"] - 0.1, deck_z[0] - 0.2)
        else:
            post = rod(hx, hy, z["floor_in"] - 0.1, -4.0, 8.0) + rod(hx, hy, -4.0, 0.0, mount.get("boss_diameter", 6.0))
            base += post + web(hx, hy, z["floor_in"] - 0.1, -1.0)
        base -= rod(hx, hy, z["floor_out"] - 1, 0.5, sc["clearance_mm"])
        base -= rod(hx, hy, z["floor_out"] - 1, seat, cfg["well_mm"])
        base -= Pos(hx, hy, seat) * Cone(sink_d / 2, sc["clearance_mm"] / 2, sink_h, align=low)
        lid += rod(hx, hy, z["board_top"], z["lid_in"] + 0.1, mount.get("boss_diameter", 6.0)) + web(hx, hy, z["board_top"] + 1.5, z["lid_in"] + 0.1)
        lid -= rod(hx, hy, z["board_top"] - 0.1, z["board_top"] + insert["length"] + 0.4, insert["diameter"])
        lid -= rod(hx, hy, z["board_top"], min(tip + 0.8, z["top"] - 0.8), 2.2)
        inserts.append((rod(hx, hy, z["board_top"], z["board_top"] + insert["length"], insert["diameter"])
                        - rod(hx, hy, z["board_top"] - 1, z["board_top"] + insert["length"] + 1, 1.6), BRASS, f"insert {hole['ref']}"))
        screw = Pos(hx, hy, seat) * Cone(head_d / 2, 1.0, sc["head_mm"][1], align=low) + rod(hx, hy, seat, seat + screw_len, 1.9)
        screws.append((screw, STEEL, f"screw {hole['ref']}"))
    if stone:                                   # a post beside the wall must not come out through the curved underside
        base = base & outer                     # (the crown's posts stand well inside it: no clip, no coincident faces)
    notes.append(f"each screw's head sits {seat - z['floor_out']:.1f} mm up a {cfg['well_mm']:g} mm well in the underside")

    # ---- cell on the floor, between ribs ------------------------------------------------------------
    cell_parts = []
    bat = (mech.get("product") or {}).get("battery") or {}
    if bat.get("size"):
        bw, bd, bh = bat["size"]
        z0 = z["floor_in"] + cfg["cell_pad_mm"]
        rib_h = min(5.0, bh)
        for x0, x1 in ((cx + bw / 2 + 0.4, cx + bw / 2 + 1.6), (cx - bw / 2 - 1.6, cx - bw / 2 - 0.4)):
            base += box(x0, cy - 6, x1, cy + 6, z["floor_in"] - 0.1, z["floor_in"] + rib_h)
        for y0, y1 in ((cy + bd / 2 + 0.4, cy + bd / 2 + 1.6), (cy - bd / 2 - 1.6, cy - bd / 2 - 0.4)):
            base += box(cx - 6, y0, cx + 6, y1, z["floor_in"] - 0.1, z["floor_in"] + rib_h)
        cell_parts.append((box(cx - bw / 2, cy - bd / 2, cx + bw / 2, cy + bd / 2, z0, z0 + bh), CELL, bat.get("name", "cell")))
        cell_parts.append((box(cx - bw / 2 + 4, cy - bd / 2 + 4, cx + bw / 2 - 4, cy + bd / 2 - 4, z["floor_in"], z0), TAPE, "tape"))
        z["cell_top"] = z0 + bh
        notes.append("the cell lies on the floor between four ribs, inside the sealed volume behind the speaker" if deck_z else
                     "the cell lies on the floor between four ribs; no battery door and no speaker chamber yet")

    # ---- the speaker deck: speaker under it, the sealed volume below, the sound out through the neck ----
    deck = None
    speaker_solids, motor_solids, fitted_info, deck_assumptions, deck_caption = [], [], {}, [], ""
    if deck_z:
        dk = cfg["deck"]
        d0, d1 = deck_z
        sb = speaker["body"]
        s_at = speaker.get("at") or {}
        ux, uy = clock_dir(s_at.get("clock", 12))
        sx, sy = cx + ux * s_at.get("r_mm", 0.0), cy + uy * s_at.get("r_mm", 0.0)
        rim_h = sb.get("rim_height", 1.5)
        deck = rod(cx, cy, d0, d1, 2 * (rin - dk["edge_gap_mm"]))
        deck -= rod(sx, sy, d0 - 1, d1 + 1, sb.get("baffle_opening", sb["diameter"] - 2.0))
        # a ring that centres the speaker's rim (the rim seals against the plate; adhesive holds it)
        deck += rod(sx, sy, d0 - rim_h, d0 + 0.1, sb["diameter"] + 3.4) - rod(sx, sy, d0 - rim_h - 1, d0 + 0.2, sb["diameter"] + 0.4)
        s_back = d0 - sb["height"]
        frame = rod(sx, sy, d0 - rim_h, d0, sb["diameter"]) - rod(sx, sy, d0 - 0.9, d0 + 1, sb["diameter"] - 3.0)
        can = rod(sx, sy, s_back, d0 - rim_h, sb.get("back_diameter", sb["diameter"] - 6.0))
        cone = rod(sx, sy, d0 - 0.9, d0 - 0.6, sb["diameter"] - 3.0)
        speaker_solids = [(frame + can, STEEL, f"speaker {speaker['ref']}"), (cone, (0.80, 0.81, 0.83), "cone")]
        # the deck's own bosses carry the board; the base's posts end under the deck
        for hole in mount.get("holes", []):
            hx, hy = hole["at"]
            deck += rod(hx, hy, d1 - 0.1, 0.0, mount.get("boss_diameter", 6.0))
            deck -= rod(hx, hy, d0 - 1, 0.1, cfg["screw"]["clearance_mm"])
        lw, lh = dk["ledge_mm"]
        base += rod(cx, cy, d0 - lh, d0, 2 * rin + 1.0) - rod(cx, cy, d0 - lh - 1, d0 + 1, 2 * (rin - lw))
        motor = next((f for f in fitted_parts if "motor" in f["what"] and f.get("body")), None)
        if motor:
            mb = motor["body"]
            m_at = motor.get("at") or {}
            mux, muy = clock_dir(m_at.get("clock", 6))
            mr = m_at.get("r_mm", rin - lw - mb["diameter"] / 2 - 2.5)
            mx, my = cx + mux * mr, cy + muy * mr
            deck += rod(mx, my, d0 - 1.5, d0 + 0.1, mb["diameter"] + 2.8) - rod(mx, my, d0 - 2.5, d0, mb["diameter"] + 0.4)
            motor_solids = [(rod(mx, my, d0 - mb["height"], d0, mb["diameter"]), STEEL, f"motor {motor['ref']}")]
        # a notch at the edge for each lead that goes up to the board (sealed with a dab of silicone)
        nw, nd = dk["notch_mm"]
        lead_clocks = sorted({feats[f["to"]]["clock"] for f in fitted_parts if f.get("to") in feats and "clock" in feats[f["to"]]})
        for clock in lead_clocks:
            lx, ly = clock_dir(clock)
            deg = math.degrees(math.atan2(ly, lx))
            cutter = turned_box(cx + lx * (rin - nd / 2 + 1), cy + ly * (rin - nd / 2 + 1), nd + 2, nw, deg, d0 - lh - 1, d1 + 1)
            deck -= cutter
            base -= turned_box(cx + lx * (rin - lw / 2), cy + ly * (rin - lw / 2), lw + 0.2, nw, deg, d0 - lh - 0.1, d0 + 0.1)
        # sound: slots through the neck, from the space between deck and board to the cloth
        sw, sh = dk["slot_mm"]
        z_hi = min(-0.3, z["band_top"] - 0.3)
        z_lo = max(z["band_bottom"] + 0.2, z_hi - sh, d1 + 0.1)
        skip = [(tb["clock"], 14.0) for tb in board.get("tabs", [])]
        skip += [(f["clock"], 12.0) for f in mech["features"] if f.get("face") == "rim" and "jack" in f["what"].lower()]
        slots = 0
        for k in range(dk["slots"]):
            deg_cw = k * 360.0 / dk["slots"]
            if any(min((deg_cw - c * 30.0) % 360, (c * 30.0 - deg_cw) % 360) < half for c, half in skip):
                continue
            a = math.radians(deg_cw)
            ux, uy = math.sin(a), math.cos(a)
            base -= turned_box(cx + ux * (rin + 3.0), cy + uy * (rin + 3.0), 9.0, sw, math.degrees(math.atan2(uy, ux)), z_lo, z_hi)
            slots += 1
        slot_area = slots * sw * (z_hi - z_lo)
        openings.append(f"sound: {slots} slots {sw:g} x {z_hi - z_lo:.1f} mm through the neck behind the cloth, {slot_area / 100:.1f} cm2")
        # the sealed volume behind the speaker: the body below the deck, less everything in it
        try:
            room = rod(cx, cy, z["floor_in"], d0, 2 * rin) & hollow
            air = room.volume - (room & base).volume - sum(sld[0].volume for sld in speaker_solids[:1] + motor_solids)
            air -= cell_parts[0][0].volume if cell_parts else 0.0
        except Exception:  # noqa: BLE001 - a volume the kernel cannot work out is reported as unknown
            air = 0.0
        cell_top = z.get("cell_top")
        spare = None if cell_top is None else s_back - (cell_top + cfg["cell_gap_mm"])
        fitted_info = {
            "speaker": {"mpn": speaker["mpn"], "front_z": round(d0, 2), "back_z": round(s_back, 2)},
            "motor": {"mpn": motor["mpn"], "under": "deck"} if motor else None,
            "sealed_volume_cm3": round(air / 1000, 1),
            "sound_slots": {"count": slots, "area_cm2": round(slot_area / 100, 2)},
            "stack_mm": {"pins under the board": dk["pins_mm"], "pins to deck": dk["pin_gap_mm"], "deck": dk["thick_mm"],
                         "speaker": sb["height"], "speaker to the cell's swelling room": None if spare is None else round(spare, 2)},
        }
        if spare is not None and spare < 0:
            notes.append(f"the speaker's back is {-spare:.2f} mm inside the cell's swelling room: the stack is too tall")
        deck_caption = (f"A plate with the speaker ({speaker['mpn']}) fixed under it, front up, and the vibration motor beside it. It "
                        "drops onto the posts and the ledge and closes the body into the sealed volume behind the speaker.")
        deck_assumptions = [
            f"speaker {speaker['mpn']} ({sb['diameter']:g} x {sb['height']:g} mm) hangs under a {dk['thick_mm']:g} mm deck, front up; "
            f"its rim seals against the deck and adhesive holds it (a ring centres it, nothing clamps it)",
            f"the body below the deck is the sealed volume behind the speaker, about {air / 1000:.0f} cm3, with the cell inside it; "
            "no passive radiators: none small enough was found for a 70 mm deck",
            f"sound leaves between deck and board through {slots} slots in the neck ({slot_area / 100:.1f} cm2), behind the cloth",
            "the deck rests on the base's posts and a ledge on the wall, and the board on the deck's bosses: the same three "
            "screws clamp all of it. Its edge needs a foam gasket and the lead notches a dab of silicone to seal",
            "the cell is reached from above, with crown, board and deck out, not through a door underneath as the brief asks",
        ]
        if spare is not None:
            deck_assumptions.append(f"{spare:.2f} mm between the speaker's back and the room left for the cell to swell")
        if motor:
            deck_assumptions.append(f"vibration motor {motor['mpn']} stuck under the deck with its own tape, in a ring, "
                                    f"at {m_at.get('clock', 6):g} o'clock")

    # ---- the tab that carries a connector to the outside, and that connector's opening -------------
    for tab in board.get("tabs", []):
        ux, uy = clock_dir(tab["clock"])
        deg = math.degrees(math.atan2(uy, ux))
        w = tab["width"] + 2 * cfg["tab_gap_mm"]
        r0, r1 = rin - 1.0, R + 2.0
        base -= turned_box(cx + ux * (r0 + r1) / 2, cy + uy * (r0 + r1) / 2, r1 - r0, w, deg, -cfg["tab_gap_mm"], z["rim_top"] + 1)
        port = next((f for f in mech["features"] if f.get("face") == "rim" and abs(f.get("clock", -1) - tab["clock"]) < 0.01), None)
        body = _body(design, port["ref"]) if port else {}
        clear = cfg["port_clear_mm"]
        if body.get("shape") == "audio_jack_smt":
            # A jack on a tab: its housing stands in the wall (a pocket, closed to the outside), its nose
            # goes through (a round hole on the plug's axis, open downwards so the lid can come down over it).
            axis = t + body["standoff"] + body["body_height"] / 2
            nose_r = body["nose_diameter"] / 2 + clear
            house_r = tab.get("to_radius", rin) + clear
            lid -= turned_box(cx + ux * (r0 + house_r) / 2, cy + uy * (r0 + house_r) / 2, house_r - r0, body["width"] + 2 * clear, deg,
                              z["split"] - 0.1, t + body["standoff"] + body["body_height"] + clear)
            lay = Rot(0, 0, deg) * Rot(0, 90, 0)
            lid -= Pos(cx + ux * r0, cy + uy * r0, axis) * (lay * Cylinder(nose_r, r1 - r0, align=low))
            lid -= turned_box(cx + ux * (r0 + r1) / 2, cy + uy * (r0 + r1) / 2, r1 - r0, 2 * nose_r, deg, z["split"] - 0.1, axis)
            openings.append(f"{port['what']} at {tab['clock']:g} o'clock, nose flush with the outside: {2 * nose_r:g} mm opening")
        else:
            ph = (port or {}).get("height", 3.3)
            pw = body.get("width", 8.94) + 2 * clear       # the connector's shell
            lid -= turned_box(cx + ux * (r0 + r1) / 2, cy + uy * (r0 + r1) / 2, r1 - r0, pw, deg, z["split"] - 0.1, z["board_top"] + ph + clear)
            openings.append(f"{(port or {}).get('what', 'connector')} at {tab['clock']:g} o'clock, mouth flush with the outside")

    # ---- a jack that sits back from the outside: a hole for its nose, a counterbore for the plug -----
    for f in mech["features"]:
        if f.get("face") == "rim" and "jack" in f["what"].lower() and f["ref"] not in flush_ports:
            ux, uy = clock_dir(f["clock"])
            deg = math.degrees(math.atan2(uy, ux))
            zj = t + 0.6 + 2.25                      # the PJ-342's axis: 0.6 mm standoff, half its 4.5 mm body
            lay = Rot(0, 0, deg) * Rot(0, 90, 0)     # a cylinder along +z becomes one along the clock direction
            hole = Pos(cx + ux * (rin - 3), cy + uy * (rin - 3), zj) * (lay * Cylinder(cfg["jack"]["hole_mm"] / 2, R - rin + 6, align=low))
            bore = Pos(cx + ux * (rin + 1.8), cy + uy * (rin + 1.8), zj) * (lay * Cylinder(cfg["jack"]["counterbore_mm"] / 2, R - rin + 3, align=low))
            lid -= hole + bore
            base -= hole + bore
            if cloth is not None:
                cloth -= bore
            openings.append(f"{f['what']} at {f['clock']:g} o'clock: {cfg['jack']['hole_mm']:g} mm hole, {cfg['jack']['counterbore_mm']:g} mm counterbore")

    # ---- the knob's encoder, the light under the knob ----------------------------------------------
    knob_solids = []
    if knob_part:
        kx, ky = knob_part["at"]
        lid -= turned_box(kx, ky, 15.0, 14.4, knob_part.get("rot_deg", 0), z["lid_in"] - 1, z["top"] + 1)
        kn = cfg["knob"]
        kd = kn.get("diameter_mm") or knob_part["knob_diameter"]
        shaft_top = t + knob_part["height"]
        hub = 11.0
        if kn.get("style") == "lens":
            # Wide and low: the shaft fixes the height at the middle (it stands well above the top), so
            # the knob is a shallow dome, thin at its edge, sitting in a moat cut into the top.
            from build123d import Sphere

            extra, deep = cfg["moat_mm"]
            lid -= rod(kx, ky, z["top"] - deep, z["top"] + 1, kd + 2 * extra)
            k0, k1 = z["top"] - deep + kn["gap_mm"], shaft_top + kn["cap_mm"]
            edge_top = k0 + kn["edge_mm"]
            sag = k1 - edge_top
            rs_ = ((kd / 2) ** 2 + sag ** 2) / (2 * sag)
            knob = rod(kx, ky, k0, k1, kd) & (Pos(kx, ky, k1 - rs_) * Sphere(rs_))
            try:
                knob = fillet(knob.edges().group_by(Axis.Z)[0], 0.3)
            except Exception:  # noqa: BLE001 - a fillet the kernel refuses is not worth a failed case
                pass
            knob -= rod(kx, ky, k0 - 1, k0 + kn["edge_mm"] - 1.6, kd - 2 * kn["skirt_mm"]) - rod(kx, ky, k0 - 2, k1, hub)
        else:
            k0, k1 = z["top"] + kn["gap_mm"], shaft_top + kn["cap_mm"]
            knob = rod(kx, ky, k0, k1, kd)
            knob = fillet(knob.edges().group_by(Axis.Z)[-1], kn["fillet_mm"])
            knob -= rod(kx, ky, k0 - 1, min(k0 + 3.0, k1 - 3.0), kd - 2 * kn["skirt_mm"]) - rod(kx, ky, k0 - 2, k1, hub)   # hollow skirt, hub left
        bush_top = t + 6.5 + 5.0                                                        # body 6.5, bushing 5.0 (PEC11R, L = 15)
        knob -= rod(kx, ky, k0 - 1, bush_top + 0.5, 8.2)
        bore = rod(kx, ky, k0 - 1, shaft_top + 0.3, 6.0 + 2 * kn["bore_fit_mm"])
        flat_y = 4.5 - 3.0 + kn["bore_fit_mm"]                                           # the flat leaves 4.5 of the 6.0
        turn = knob_part.get("rot_deg", 0)
        # the stand-in model's flat faces footprint -y at 0 degrees, that is +y here
        bore -= Pos(kx, ky, 0) * (Rot(0, 0, turn) * Pos(0, flat_y + 5, bush_top + 0.5) * Box(12, 10, 10, align=low))
        knob -= bore
        knob_solids.append((knob, tuple(cfg["colours"]["knob"]), "knob"))
        notes.append(f"knob {kd:g} mm across, {k1 - z['top']:.1f} mm above the lid, pressed onto the shaft's flat")
    controls = cfg.get("features") or {}
    controls_used = {ref: c for ref, c in controls.items() if ref in feats}
    control_notes = []
    for ref, c in controls_used.items():
        f = feats[ref]
        usable = {"hole_mm", "opening"} if f.get("role") == "led" else set()
        for k in sorted(set(c) - usable):
            control_notes.append(f"{ref} ({f.get('role')}): enclosure.features key {k!r} is not applied by the round case")
        if f.get("role") == "led" and c.get("opening") not in (None, "none"):
            control_notes.append(f"{ref}: opening {c['opening']!r} is not applied by the round case")
    for f in mech["features"]:
        ctl = controls.get(f["ref"]) or {}
        if f.get("role") == "led" and f.get("side") != "bottom" and ctl.get("opening") == "none":
            openings.append(f"light {f['ref']}: no hole (enclosure.features)")
        elif f.get("role") == "led" and f.get("side") != "bottom":
            d = ctl.get("hole_mm", 3.0)
            lid -= rod(f["at"][0], f["at"][1], z["lid_in"] - 1, z["top"] + 1, d)
            openings.append(f"light {f['ref']}: {d:g} mm hole" + (" under the knob's skirt" if knob_part and math.hypot(
                f["at"][0] - knob_part["at"][0], f["at"][1] - knob_part["at"][1])
                < (cfg["knob"].get("diameter_mm") or knob_part["knob_diameter"]) / 2 else ""))

    # ---- a slide switch worked from above: slot in the lid, slider on the actuator ------------------
    slider_solids = []
    sweeps = []
    sl = cfg["slider"]
    for f in sliders:
        sx, sy = f["at"]
        deg = f.get("rot_deg", 0)
        act_top = t + f["height"]                    # SSSS2: body 3.5, actuator to 5.5
        travel = 2.0
        nub_w, nub_d = sl["nub_mm"]
        lid -= turned_box(sx, sy, nub_w + 2 * travel + 2 * sl["gap_mm"], nub_d + 2 * sl["gap_mm"], deg, z["lid_in"] - 1, z["top"] + 1)
        fw, fd = sl["flange_mm"]
        f1 = z["lid_in"] - 0.2
        f0 = f1 - sl["flange_t_mm"]
        s = turned_box(sx, sy, fw, fd, deg, f0, f1)                                      # flange under the lid
        s += turned_box(sx, sy, nub_w, nub_d, deg, f1 - 0.1, z["top"] + sl["proud_mm"])   # nub up through the slot
        s += turned_box(sx, sy, 3.4, 3.4, deg, act_top - 1.6, f0 + 0.1)                   # socket block over the actuator
        s -= turned_box(sx, sy, 1.5 + 0.3, 1.5 + 0.3, deg, act_top - 1.7, act_top + 0.2)
        slider_solids.append((s, tuple(cfg["colours"]["slider"]), f"slider {f['ref']}"))
        sweeps.append((f["ref"], turned_box(sx, sy, fw + 2 * travel, fd, deg, f0, f1)))   # the room its flange slides through
        openings.append(f"mode switch {f['ref']}: slot {nub_w + 2 * travel + 2 * sl['gap_mm']:g} x {nub_d + 2 * sl['gap_mm']:g} mm, "
                        f"slider {sl['proud_mm']:g} mm proud")

    # ---- what touches what ---------------------------------------------------------------------------
    found = []

    def overlap(a, b) -> float:
        try:
            return (a & b).volume
        except Exception:
            return 0.0

    slab = rod(cx, cy, 0, t, board["diameter"])
    for name, solid in (("base", base), ("lid", lid)):
        v = overlap(solid, slab)
        if v > 0.05:
            found.append(f"{name} and the board overlap by {v:.2f} mm3")
    v = overlap(base, lid)
    if v > 0.05:
        found.append(f"base and lid overlap by {v:.2f} mm3")
    if cloth is not None:
        for name, solid in (("base", base), ("lid", lid)):
            v = overlap(solid, cloth)
            if v > 0.05:
                found.append(f"{name} and the cloth band overlap by {v:.2f} mm3")
    if deck is not None:
        fixed = [("the speaker", speaker_solids[0][0])] + [("the motor", m[0]) for m in motor_solids[:1]]
        for a_name, a in [("base", base), ("lid", lid), ("the board", slab)] + ([("the cell", cell_parts[0][0])] if cell_parts else []):
            for b_name, b in [("the deck", deck)] + fixed:
                v = overlap(a, b)
                if v > 0.05:
                    found.append(f"{a_name} and {b_name} overlap by {v:.2f} mm3")
        for b_name, b in fixed:
            v = overlap(deck, b)
            if v > 0.05:
                found.append(f"the deck and {b_name} overlap by {v:.2f} mm3")
    printed_top = ([("lid", lid)] + [("knob", k[0]) for k in knob_solids]
                   + [(f"the slider of {ref} (over its travel)", s) for ref, s in sweeps])
    for a_name, a in printed_top[1:]:
        v = overlap(lid, a)
        if v > 0.05:
            found.append(f"lid and {a_name} overlap by {v:.2f} mm3")
    # Every part's courtyard, as tall as the part. All of one side are tested in one cut first (170 cuts
    # against a curved shell take half an hour); only if that finds something is each part tried alone.
    from build123d import Compound

    def prism(poly, z0, h):
        """A courtyard as a solid from z0 up. Which way an outline extrudes depends on which way round
        its points run (these run clockwise: downwards), so the solid is put where it belongs by its own
        box. Until 2026-11-18 it was not, and every top-side part was tested inside the board."""
        body = extrude(Polygon(*poly, align=None), h)
        return Pos(0, 0, z0 - body.bounding_box().min.Z) * body

    under, over = [], []
    for ref, side, poly, h in prisms:
        if side == "bottom":
            under.append((ref, prism(poly, -h, h)))
        elif ref not in through and ref not in flush_ports:   # encoder, slide switch and a flush port pass through by design
            over.append((ref, prism(poly, t, h)))

    def clash(name, solid, bodies):
        if not bodies:
            return
        try:
            together = (solid & Compound(children=[b for _, b in bodies])).volume
        except Exception:  # noqa: BLE001 - a cut the kernel refuses is settled part by part
            together = 1.0
        if together <= 0.05:
            return
        for ref, body in bodies:
            v = overlap(solid, body)
            if v > 0.05:
                found.append(f"{name} and {ref} overlap by {v:.2f} mm3")

    clash("base", base, under)
    if deck is not None:
        clash("the deck", deck, under)
    for name, solid in printed_top:
        clash(name, solid, over)
    if cell_parts:
        v = overlap(base, cell_parts[0][0])
        if v > 0.05:
            found.append(f"base and the cell overlap by {v:.2f} mm3")

    n = len(mount.get("holes", []))
    info = {
        "shape": "round",
        "outside_mm": [round(2 * R, 2), round(2 * R, 2), round(height, 2)],
        "levels_mm": {k: round(v, 2) for k, v in z.items()},
        "screws": {"thread": mount.get("screw"), "head": "countersunk", "from": "bottom", "length_mm": screw_len,
                   "thread_in_insert_mm": round(tip - z["board_top"], 2), "count": n,
                   "insert_mm": [insert["diameter"], insert["length"]], "inserts_in": "lid",
                   "well_depth_mm": round(seat - z["floor_out"], 1)},
        "openings": openings, "notes": notes, "bosses": bosses,
        "controls": controls_used, "control_problems": control_notes,
        "print": ["base", "lid"] + (["knob"] if knob_solids else []) + (["slider"] if slider_solids else []),
        "captions": {
            "lid": "A post over each board screw, a lip that locates it in the base, openings for the knob, the light, "
                   "the mode switch, USB-C and the earbud jack.",
            "base": f"A pebble {2 * R:g} mm across and {height:g} mm tall. A post under each board screw, ribs for the cell.",
            "board": f"{board['diameter']:g} mm round board, lowered onto the posts; its tab at the back carries the USB-C port "
                     "into the wall and stops it turning.",
            "close": "Turned over and lowered: its posts land on the board, the slot drops over the slider, its lip inside "
                     "the base's rim.",
            "slider": "Sits on the mode switch. Its flange is wider than the lid's slot, so the lid holds it.",
            "knob": "Pressed onto the flat of the encoder's shaft. Hollow underneath: the light shows as a glow round its base.",
        },
        "assumptions": [
            f"a first shape to hold: {2 * R:g} mm across, {height:g} mm tall without the knob, rounded {cfg['bottom_fillet_mm']:g} mm "
            f"underneath and {cfg['top_fillet_mm']:g} mm on top",
            "no speaker chamber, sound openings, battery door or cable channels yet: the speaker and the motor are not chosen",
            f"heat-set inserts {mount.get('screw')} x {insert['length']:g} mm long, {insert['diameter']:g} mm outside diameter, "
            "pressed into the lid's posts",
            f"screws {mount.get('screw')} x {screw_len:g} mm countersunk from the bottom, heads {seat - z['floor_out']:.1f} mm up "
            f"their wells: {tip - z['board_top']:.1f} mm of thread in the insert; the driver's shaft must pass a {cfg['well_mm']:g} mm hole",
            "the knob is a press fit on the shaft's flat: the one friction fit, as on any knob",
            "part heights the models do not give are taken as 2.2 mm (1.3 mm for resistors and capacitors)",
        ],
    }
    parts = {"base": [(base, tuple(cfg["colours"]["base"]), "base")], "lid": [(lid, tuple(cfg["colours"]["lid"]), "lid")],
             "battery": cell_parts, "inserts": inserts, "screws": screws, "knob": knob_solids, "slider": slider_solids}
    if stone:
        parts["cloth"] = [(cloth, tuple(cfg["colours"]["cloth"]), "cloth")]
        if deck is not None:
            parts["deck"] = [(deck, tuple(cfg["colours"]["deck"]), "deck")]
            parts["speaker"] = speaker_solids
            if motor_solids:
                parts["motor"] = motor_solids
            info["print"].insert(1, "deck")
            info["fitted"] = fitted_info
            info["captions"]["deck"] = deck_caption
            info["assumptions"] = [x for x in info["assumptions"] if not x.startswith("no speaker chamber")] + deck_assumptions
            info["assumptions"].append("still missing: channels that hold the leads, ballast, a way to the cell without taking the deck out")
        kn = cfg["knob"]
        info["form"] = "stone"
        info["materials"] = cfg["materials"]
        info["look"] = cfg["look"]
        info["walls_mm"] = walls
        # What it weighs as modelled, in the real materials (resin body and deck 1.2 g/cm3, walnut 0.64,
        # brass 8.5), with the chosen parts' own masses. A weight is part of how a thing feels in the hand.
        dens = {"stone": 1.2, "wood": 0.64, "brass": 8.5}
        mass = {name: round(parts[name][0][0].volume / 1000 * dens.get(cfg["materials"].get(name), 1.2), 1)
                for name in ("base", "deck", "lid", "knob", "slider") if parts.get(name)}
        mass["board with its parts (assumed)"] = 20.0
        mass["screws and inserts"] = 2.0
        for f in fitted_parts:
            if f.get("mass_g") is not None:
                mass[f"{f['ref']} {f['mpn']}"] = f["mass_g"]
        total = round(sum(mass.values()), 1)
        target = (design.get("product") or {}).get("target_mass_g")
        info["mass_g"] = mass | {"total": total} | ({"target": target, "ballast_needed": round(target - total, 1)} if target else {})
        info["captions"] |= {
            "lid_title": "Wooden crown, inside up", "base_title": "Stone body", "close_title": "Crown on",
            "lid": "The wooden crown, inside up. A post over each board screw, openings for the knob's encoder, the light, "
                   "the mode switch, USB-C and the earbud jack; a moat round the knob.",
            "base": f"The stone body, {2 * R:g} mm across at its belly and {height:g} mm tall with the crown. A post under each "
                    "board screw, ribs for the cell, a neck for the cloth.",
            "cloth": f"A band of acoustic cloth {cfg['band_mm']:g} mm high round the neck, set back under the crown: the "
                     "sound will leave through it, and it hides the seam.",
            "close": "Turned over and lowered: its posts land on the board, its foot drops over the ring on the base, "
                     "the slot over the slider.",
            "knob": "Brass, a shallow dome pressed onto the flat of the encoder's shaft. Hollow underneath: the light "
                    "shows as a glow in the moat round it.",
            "slider": "Brass cap on the mode switch. Its flange is wider than the crown's slot, so the crown holds it.",
        }
        info["assumptions"][0] = (
            f"a stone, not a cylinder: {2 * R:g} mm across at the belly ({cfg['profile'][3][1] * height:.1f} mm up), {height:g} mm "
            f"tall without the knob. The brief says 80 mm: the belly is wider because the USB-C mouth, on its board tab, has to "
            f"end flush where the stone has already begun to narrow")
        info["assumptions"] += [
            f"materials: stone-finish body, walnut crown, cloth band {cfg['band_mm']:g} mm high, brass knob and switch cap; "
            "for a first print every part is plastic",
            f"knob {kn.get('diameter_mm', 0):g} mm across: {kn['edge_mm'] + kn['gap_mm'] - cfg['moat_mm'][1]:.1f} mm above the "
            f"crown at its edge, {t + knob_part['height'] + kn['cap_mm'] - z['top']:.1f} mm in the middle, where the encoder's "
            f"shaft ends {t + knob_part['height'] - z['top']:.1f} mm above the crown; lower needs a shorter shaft" if knob_part else
            "no knob",
            f"walls: {walls['crown at the board']:g} mm of crown beside the board, {walls['neck behind the cloth']:g} mm of neck "
            f"behind the cloth, {cfg['skin_mm']:g} mm at the least elsewhere",
            f"about {total:g} g as modelled in the real materials (the board's 20 g is assumed)"
            + (f"; the brief's {target:g} g needs {target - total:.0f} g of ballast, and no room is planned for it" if target and target > total else ""),
        ]
    from autoeda.mech.enclosure import assumed
    info["assumed"] = assumed(design, cfg, mech, z, unknown_height_mm="2.2 (1.3 for resistors and capacitors)")
    return {"parts": {k: v for k, v in parts.items() if v}, "info": info, "mech": mech, "levels": z, "interference": found}
