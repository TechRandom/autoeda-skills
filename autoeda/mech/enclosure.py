"""A printable two-part enclosure, the battery and the fasteners, modelled around a finished board.

    uv run --group cad python -m autoeda.mech.enclosure boards/x/design.json [out_dir] [--meshes normal|fine|both]

Everything is derived from the board's mechanical data (autoeda.mech.interface.mechanical): the
outline, the screw positions, the battery under the board and its lead, the connectors, buttons,
lights and sensors the product concept placed. Frame as in mechanical.json: origin at the board's
lower-left corner seen from the top, x right, y towards the back, z = 0 at the board's bottom face.

What is built (design["enclosure"] overrides any number in DEFAULTS):
  base   tray with a floor under the cell, a post under every board screw with the screw's countersink
         in the outside of the floor, a plain post where a corner has no screw, ribs that locate the
         cell, walls up to the board's top face and a half-thickness rim above that
  lid    cap with a loose lip that locates it inside the base's rim; a post with a heat-set insert over
         every board screw; a cantilevered tongue with a post over every button, a hole over every
         light, vent slots over and beside every sensor, an opening for every edge connector: around
         its shell when its mouth is flush with the outside (the board's tab under it sits in a
         pocket in the wall), else sized for the cable's plug
  cell, lead and plug; inserts; screws

Fastening: countersunk screws go in from the bottom, through the base's posts and the board, into the
inserts in the lid's posts. The board is clamped between the two sets of posts and the same screws
hold the case shut; nothing relies on a friction fit. The screw length is picked from the standard
lengths (`screw.lengths_mm`) so that the thread reaches well into the insert.

Written to out_dir (default <board>/out/enclosure): base and lid as STEP and STL (for printing),
enclosure.step (everything, for CAD), one GLB per moving group (for the assembly) and enclosure.json
with the dimensions, assumptions and an interference check. GLBs come at one resolution:
`meshes="normal"` (default; light, for the assembly and its checks), `"fine"` (the same files finely
tessellated, for Blender renders) or `"both"` (light ones plus fine copies in fine/, as before).

Per feature (design["enclosure"]["features"][ref], all optional):
    {"opening": "none"}                 no opening: the part stays inside (a debug header on an edge)
    {"opening": "plug", "plug_mm": [w, h]}   an opening sized for the cable's plug, not the shell
    {"clear_mm": 0.4}                   clearance round a flush connector's shell
    {"hole_mm": 3.0}                    a light's hole; {"opening": "pinhole", "hole_mm": 1.2} a button
                                        worked with a pin instead of a tongue
    {"tongue_mm": [7, 13]}              a button's tongue; {"vent": {"slots": 4}} a sensor's vents
Every control used is listed in enclosure.json (`controls`); one the builder cannot apply is a finding
under `checks`, never ignored without a word.

Checks (autoeda.mech.fitcheck, in enclosure.json under `checks`): posts against the drilled holes in
one frame, screw and cable access, tolerance extremes, metal by an antenna, the lid's travel down
over the board, and geometry the case does not model. A board shape or form the builder does not
know stops the build with `built: false` and the reason; no known case is put in its place.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from autoeda.mech.interface import mechanical

DEFAULTS = {
    "wall_mm": 2.0, "floor_mm": 1.6, "lid_mm": 1.6,
    "board_gap_mm": 0.5,      # board edge to the inside of the wall
    "cell_pad_mm": 0.5,       # foam tape under the cell
    "cell_gap_mm": 0.5,       # air above the cell: a LiPo swells with age
    "top_gap_mm": 0.6,        # tallest part to the inside of the lid
    "min_headroom_mm": 3.5,   # used when no part height is known
    "corner_radius_mm": 3.0,
    "rim_mm": 1.5,            # height of the lip that locates the lid in the base
    "fit_mm": 0.3,            # clearance between printed parts that nest: loose, the screws do the holding
    "seam_gap_mm": 0.1,       # between the walls of base and lid, so the posts clamp the board first
    "cable_plug_mm": {"USB": [12.4, 6.4]},   # opening for a cable's plug body, by connector value
    "port_clear_mm": 0.3,     # around a connector whose mouth is flush with the outside
    "tab_gap_mm": 0.3,        # around a board tab in its pocket in the wall
    "button": {"tongue_mm": [7.0, 13.0], "slot_mm": 0.8, "post_mm": 3.0, "gap_mm": 0.3, "cap_mm": [5.0, 0.6]},
    "light_hole_mm": 2.0,
    "vent": {"slots": 3, "slot_mm": [1.0, 6.0], "pitch_mm": 2.2},
    # countersunk, 90 degrees: head diameter and height; length "auto" picks from lengths_mm
    "screw": {"length_mm": "auto", "lengths_mm": [4, 5, 6, 8, 10, 12, 14, 16, 18, 20], "head_mm": [3.8, 1.2],
              "clearance_mm": 2.4, "min_thread_mm": 2.0, "sink_mm": 0.1,
              "min_thread_worst_mm": 1.2},   # thread in the insert below which a worst-case stack is an error
    "colours": {"base": [0.27, 0.30, 0.34], "lid": [0.93, 0.93, 0.90]},
    # What the assembly checks assume (autoeda.mech.fitcheck).
    "tool": {"bit": "PH0", "driver_shaft_mm": [3.0, 60.0], "driver_handle_mm": 22.0},
    "tolerances": {"print_mm": 0.1, "board_thickness_mm": 0.16, "board_outline_mm": 0.2, "placement_mm": 0.15,
                   "screw_length_mm": 0.2, "insert_seat_mm": 0.2},
    "plug_envelope_mm": {"jack": [7.0, 7.0]},   # plug bodies for the cable check, beside cable_plug_mm
    "plug_length_mm": 30.0,                     # plug and strain relief outside the case
    "features": {},                             # per-feature controls, by ref (see above)
}
FEATURE_KEYS = {"opening", "plug_mm", "clear_mm", "hole_mm", "tongue_mm", "vent"}
CELL = (0.72, 0.74, 0.78)
TAPE = (0.85, 0.65, 0.15)
RED, BLACK = (0.75, 0.1, 0.1), (0.08, 0.08, 0.08)
PLUG = (0.92, 0.92, 0.88)
BRASS = (0.80, 0.63, 0.30)
STEEL = (0.62, 0.63, 0.66)


def settings(design: dict) -> dict:
    cfg = json.loads(json.dumps(DEFAULTS))
    for k, v in (design.get("enclosure") or {}).items():
        if isinstance(v, dict) and isinstance(cfg.get(k), dict):
            cfg[k].update(v)
        else:
            cfg[k] = v
    return cfg


def levels(mech: dict, cfg: dict) -> dict:
    """The z of every horizontal surface, from the outside of the floor to the top of the lid."""
    t = mech["board"]["thickness"]
    cell = ((mech.get("product") or {}).get("battery") or {}).get("size", [0, 0, 0])[2]
    under = cfg["cell_pad_mm"] + cell + cfg["cell_gap_mm"] if cell else 3.0
    tallest = max([f["height"] for f in mech["features"] if f.get("height")] + [cfg["min_headroom_mm"]])
    inside_floor = -under
    inside_lid = t + tallest + cfg["top_gap_mm"]
    return {"floor_out": inside_floor - cfg["floor_mm"], "floor_in": inside_floor, "board_bottom": 0.0, "board_top": t,
            "split": t, "rim_top": t + cfg["rim_mm"], "lid_in": inside_lid, "top": inside_lid + cfg["lid_mm"],
            "tallest_part": tallest}


def screw_fit(z: dict, cfg: dict) -> tuple[float, float]:
    """(length, z of the tip) of the countersunk screw that goes in at the outside of the floor and
    ends in the lid's insert: the shortest standard length with enough thread in the insert whose tip
    still stops inside the lid."""
    sc = cfg["screw"]
    start = z["floor_out"] + sc["sink_mm"]           # a countersunk screw's length includes its head
    least = z["board_top"] + sc["min_thread_mm"]
    most = z["top"] - 0.8 - 0.5                       # 0.8 mm of lid left over the hole, 0.5 mm past the tip
    lengths = sc["lengths_mm"] if sc["length_mm"] == "auto" else [sc["length_mm"]]
    for length in sorted(lengths):
        if least <= start + length <= most:
            return float(length), start + length
    raise ValueError(f"no screw length in {lengths} reaches from the floor ({start:.1f}) to between "
                     f"{least:.1f} and {most:.1f} mm; set enclosure.screw.length_mm or lengths_mm")


def _stated_height(part: dict) -> float | None:
    from autoeda.checks.design_check import load_model
    model = load_model(part.get("mpn", "")) or {}
    m = model.get("mechanical") or {}
    return (m.get("body") or {}).get("height", m.get("height_mm", (model.get("limits") or {}).get("height_mm")))


def assumed(design: dict, cfg: dict, mech: dict, z: dict, unknown_height_mm: float | str) -> list[dict]:
    """The numbers the case is built on, each with where it came from and what it decides: a table an
    agent can question line by line, beside the prose `assumptions`."""
    asked = design.get("enclosure") or {}
    mount_asked = design["board"].get("mounting") or {}
    rows: list[dict] = []

    def row(what, value, source, affects):
        rows.append({"what": what, "value": value, "source": source, "affects": affects})

    def src(key):
        return "design.enclosure" if key in asked else "default (enclosure.DEFAULTS)"
    row("wall", cfg["wall_mm"], src("wall_mm"), "outside size, wall strength")
    row("board edge to wall", cfg["board_gap_mm"], src("board_gap_mm"), "outside size, the board's fit")
    row("lid lip clearance", cfg["fit_mm"], src("fit_mm"), "how freely the lid drops in (no friction fit)")
    row("seam between the walls", cfg["seam_gap_mm"], src("seam_gap_mm"), "that the posts clamp the board before the walls meet")
    tall = (mech.get("heights") or {}).get("tallest_known", {}).get("top")
    if tall and abs(tall["height"] - z["tallest_part"]) < 1e-6:
        row("tallest part above the board", tall["height"], f"part model of {tall['ref']}", "the lid's height")
    else:
        row("tallest part above the board", z["tallest_part"],
            "min_headroom_mm (no part model states a taller height)" if z["tallest_part"] == cfg["min_headroom_mm"] else "computed",
            "the lid's height")
    unknown = sorted((p["ref"] for p in design["parts"] if "at_mm" in p and not p.get("dnp") and _stated_height(p) is None),
                     key=lambda r: (r.rstrip("0123456789"), len(r), r))
    if unknown:
        row("height of parts whose model states none", unknown_height_mm, "assumed",
            f"interference with the lid: {len(unknown)} parts ({', '.join(unknown[:12])}{' ...' if len(unknown) > 12 else ''})")
    bat = (mech.get("product") or {}).get("battery")
    if bat:
        row("cell", bat["size"], "design.product.battery", "floor height, ribs")
        row("cell tape and swelling room", [cfg["cell_pad_mm"], cfg["cell_gap_mm"]], src("cell_gap_mm"), "floor height")
    m = mech.get("mounting") or {}
    if m:
        sc = cfg["screw"]
        row("screw", f"{m.get('screw')} countersunk, head {sc['head_mm'][0]:g} mm",
            "design.board.mounting" if "screw" in mount_asked else "mounting.DEFAULT_SCREW (M2 default)", "holes, posts")
        row("screw lengths on hand", sc["lengths_mm"] if sc["length_mm"] == "auto" else [sc["length_mm"]], src("screw"),
            "the length picked and its thread in the insert")
        row("heat-set insert", [m["insert"]["diameter"], m["insert"]["length"]],
            "design.board.mounting.insert_mm" if "insert_mm" in mount_asked else "mounting.SCREWS (brands differ: measure yours)",
            "the lid's insert bores, the screw length")
    t = cfg["tool"]
    row("screwdriver", f"{t['bit']}, shaft {t['driver_shaft_mm'][0]:g} x {t['driver_shaft_mm'][1]:g} mm", src("tool"),
        "screw access check")
    row("tolerances", cfg["tolerances"], src("tolerances"), "worst-case fits (checks: tolerances)")
    row("cable plug outside the case", cfg["plug_length_mm"], src("plug_length_mm"), "cable access check")
    return rows


def part_boxes(design: dict, mech: dict) -> list[tuple]:
    """(ref, x0, y0, x1, y1, height) of every placed part's courtyard in the mechanical frame; the
    height is the datasheet's where the part model gives one, else 1 mm."""
    from autoeda.kicad.footprints import load, placed_box

    ox, oy = design["board"]["origin_mm"]
    h = design["board"]["size_mm"][1]
    tall = {f["ref"]: f["height"] for f in mech["features"] if f.get("height")}
    out = []
    for p in design["parts"]:
        if "at_mm" not in p:
            continue
        x0, y0, x1, y1 = placed_box(load(p["footprint"]), tuple(p["at_mm"]), p.get("rot_deg", 0))
        out.append((p["ref"], x0 - ox, oy + h - y1, x1 - ox, oy + h - y0, tall.get(p["ref"], 1.0)))
    return out


def _on_board(mech: dict, x: float, y: float) -> bool:
    w, h = mech["board"]["size"]
    if not (0 <= x <= w and 0 <= y <= h):
        return False
    return not any(c["rect"][0] <= x <= c["rect"][2] and c["rect"][1] <= y <= c["rect"][3] for c in mech["board"]["cutouts"])


def build(design: dict) -> dict:
    """{"parts": {name: [(solid, colour, label), ...]}, "info": {...}} for the design's placed board."""
    from build123d import Align, Box, Cone, Cylinder, Pos, RectangleRounded, Rot, Sphere, extrude, fillet

    mech = mechanical(design)
    cfg = settings(design)
    z = levels(mech, cfg)
    w, h = mech["board"]["size"]
    g, wall, r = cfg["board_gap_mm"], cfg["wall_mm"], cfg["corner_radius_mm"]
    fit, seam = cfg["fit_mm"], cfg["seam_gap_mm"]
    low = (Align.CENTER, Align.CENTER, Align.MIN)
    cx, cy = w / 2, h / 2
    in_w, in_h = w + 2 * g, h + 2 * g
    out_w, out_h = in_w + 2 * wall, in_h + 2 * wall
    notes: list[str] = []

    def plate(width, height, radius, z0, z1):
        return Pos(cx, cy, z0) * extrude(RectangleRounded(width, height, max(radius, 0.2)), z1 - z0)

    def box(x0, y0, x1, y1, z0, z1):
        return Pos((x0 + x1) / 2, (y0 + y1) / 2, z0) * Box(x1 - x0, y1 - y0, z1 - z0, align=low)

    def rod(x, y, z0, z1, dia):
        return Pos(x, y, z0) * Cylinder(dia / 2, z1 - z0, align=low)

    # ---- base -------------------------------------------------------------------------------
    base = plate(out_w, out_h, r, z["floor_out"], z["split"]) - plate(in_w, in_h, r - wall, z["floor_in"], z["split"] + 1)
    half = wall / 2
    base += plate(out_w, out_h, r, z["split"], z["rim_top"]) - plate(in_w + 2 * half, in_h + 2 * half, r - half,
                                                                     z["split"] - 1, z["rim_top"] + 1)
    mount = mech.get("mounting") or {}
    boss, insert = mount.get("boss_diameter", 6.0), mount.get("insert", {"diameter": 3.2, "length": 3.0})
    inserts, screws = [], []
    sc = cfg["screw"]
    screw_len, tip = screw_fit(z, cfg) if mount.get("holes") else (0.0, 0.0)
    head_d = sc["head_mm"][0]
    sink_d = head_d + 2 * sc["sink_mm"]
    sink_h = (sink_d - sc["clearance_mm"]) / 2          # 90 degree countersink
    head_z = z["floor_out"] + sc["sink_mm"]

    def corner_post(x, y, z0, z1, tie_z0):
        """A round post tied into the nearest walls so it cannot snap off. A wall further away than
        1.5 post diameters (a screw moved along an edge, or one in the middle) gets no tie: a long
        rib across the bay would cross the cell or the parts."""
        wx = -g if x < cx else w + g
        wy = -g if y < cy else h + g
        post = rod(x, y, z0, z1, boss)
        if abs(x - wx) <= 1.5 * boss:
            post += box(min(x, wx), y - boss / 2, max(x, wx), y + boss / 2, tie_z0, z1)
        if abs(y - wy) <= 1.5 * boss:
            post += box(x - boss / 2, min(y, wy), x + boss / 2, max(y, wy), tie_z0, z1)
        return post

    bosses = []
    for hole in mount.get("holes", []):
        x, y = hole["at"]
        bosses.append({"ref": hole["ref"], "at": [x, y], "post_mm": boss, "screw_clearance_mm": sc["clearance_mm"],
                       "head_mm": head_d, "head_z": round(head_z, 3), "insert_mm": [insert["diameter"], insert["length"]]})
        base += corner_post(x, y, z["floor_in"], 0.0, z["floor_in"])
        base -= rod(x, y, z["floor_out"] - 1, 0.01, sc["clearance_mm"])
        base -= Pos(x, y, z["floor_out"] - 0.01) * Cone(sink_d / 2 + 0.01, sc["clearance_mm"] / 2, sink_h + 0.01, align=low)
        screw = Pos(x, y, head_z) * Cone(head_d / 2, 1.0, (head_d - 2.0) / 2, align=low) + rod(x, y, head_z, head_z + screw_len, 2.0)
        for turn in (0, 90):                             # the cross recess
            screw -= Pos(x, y, head_z - 0.01) * Rot(0, 0, turn) * Box(2.2, 0.45, 0.6, align=low)
        screws.append((screw, STEEL, f"screw {hole['ref']}"))
    for tab in mech["board"].get("tabs", []):
        # the tab under a connector that reaches out: a pocket in the wall, open upwards so the board
        # drops in, with the wall left under it as a ledge
        gt = cfg["tab_gap_mm"]
        tx0, ty0, tx1, ty1 = tab["rect"]
        base -= box(tx0 - gt, ty0 - gt, tx1 + gt, ty1 + gt, -0.15, z["rim_top"] + 1)
        skin = min(tx0 - gt + g + wall, w + g + wall - tx1 - gt, ty0 - gt + g + wall, h + g + wall - ty1 - gt)
        notes.append(f"board tab ({tab['why']}) in a pocket in the wall, {skin:.2f} mm of wall left outside it")
    for miss in mount.get("corners_without_a_hole", []):
        edge_mm = mount["holes"][0]["at"][0] if mount.get("holes") else 3.0
        edge_mm = min(edge_mm, w - edge_mm)
        x = edge_mm if "left" in miss["corner"] else w - edge_mm
        y = edge_mm if "bottom" in miss["corner"] else h - edge_mm
        step = 0.5 if x < cx else -0.5
        while not all(_on_board(mech, x + dx, y) for dx in (-2.0, 0.0, 2.0)) and 0 < x < w:
            x += step  # move along the edge until there is board to stand under
        base += rod(x, y, z["floor_in"], 0.0, 4.0)
        notes.append(f"plain support post under the board at ({x:g}, {y:g}): no screw in the {miss['corner']} corner")
    bat = (mech.get("product") or {}).get("battery")
    cell_parts = []
    if bat and bat.get("rect"):
        bx0, by0, bx1, by1 = bat["rect"]
        rib_h, rib_t, play = 2.5, 1.2, 0.4
        for (x0, y0, x1, y1) in (
                (bx0 - play - rib_t, by0 + 8, bx0 - play, by1 - 8), (bx1 + play, by0 + 8, bx1 + play + rib_t, by1 - 8),
                (bx0 + 6, by0 - play - rib_t, bx1 - 6, by0 - play)):
            x0, x1 = max(x0, -g), min(x1, w + g)
            y0, y1 = max(y0, -g), min(y1, h + g)
            if x1 - x0 > 0.3 and y1 - y0 > 0.3:
                base += box(x0, y0, x1, y1, z["floor_in"], z["floor_in"] + rib_h)
        cz0 = z["floor_in"] + cfg["cell_pad_mm"]
        cell = box(bx0, by0, bx1, by1, cz0, cz0 + bat["size"][2])
        cell = fillet(cell.edges(), 0.8)
        cell_parts.append((cell, CELL, "cell"))
        lead = next((c for c in (mech.get("product") or {}).get("cables", []) if c.get("from") == "battery"), None)
        lead_end = lead["path"][-1] if lead and lead.get("path") else ((bx0 + bx1) / 2, by1)
        at_back = abs(lead_end[1] - by1) < 0.5 or abs(lead_end[1] - by0) < 0.5
        if at_back:  # the protection board under tape, across the end the leads leave from
            ty = by1 if abs(lead_end[1] - by1) < 0.5 else by0
            cell_parts.append((box(bx0 + 1, min(ty, ty - 3 if ty == by1 else ty + 3), bx1 - 1, max(ty, ty - 3 if ty == by1 else ty + 3),
                                   cz0 + 0.6, cz0 + bat["size"][2] - 0.6) + box(0, 0, 0.01, 0.01, 0, 0.01), TAPE, "protection board"))
    else:
        cz0, lead = z["floor_in"], None

    # ---- lid --------------------------------------------------------------------------------
    lid = plate(out_w, out_h, r, z["lid_in"], z["top"])
    lid += plate(out_w, out_h, r, z["rim_top"] + seam, z["lid_in"]) - plate(in_w, in_h, r - wall, z["rim_top"] - 1, z["lid_in"])
    lid += plate(in_w + 2 * half - 2 * fit, in_h + 2 * half - 2 * fit, r - half, z["split"] + fit, z["rim_top"] + seam + 0.1) \
        - plate(in_w, in_h, r - wall, z["split"] - 1, z["rim_top"] + seam + 1)
    for hole in mount.get("holes", []):
        # the post that presses on the board from above and holds the insert the screw ends in
        x, y = hole["at"]
        lid += corner_post(x, y, z["board_top"], z["lid_in"] + 0.1, z["split"] + fit)
        bore_top = min(max(z["board_top"] + insert["length"] + 1.5, tip + 0.5), z["top"] - 0.8)
        lid -= rod(x, y, z["board_top"] - 0.01, bore_top, insert["diameter"] - 0.3)   # the insert melts its way into a smaller hole
        nut = rod(x, y, z["board_top"], z["board_top"] + insert["length"], insert["diameter"]) \
            - rod(x, y, z["board_top"] - 1, z["board_top"] + insert["length"] + 1, 1.6)
        inserts.append((nut, BRASS, f"insert {hole['ref']}"))

    openings = []
    plugs = []
    controls_used: dict[str, dict] = {}
    control_notes: list[str] = []
    applies = {"connector": {"opening", "plug_mm", "clear_mm"}, "button": {"opening", "hole_mm", "tongue_mm"},
               "led": {"opening", "hole_mm"}, "sensor": {"opening", "vent"}}
    for f in mech["features"]:
        x, y = f["at"]
        x0, y0, x1, y1 = f["footprint_box"]
        top = z["board_top"] + (f.get("height") or 1.0)
        ctl = (cfg.get("features") or {}).get(f["ref"]) or {}
        if ctl:
            controls_used[f["ref"]] = ctl
            for k in sorted(set(ctl) - applies.get(f["role"], {"opening"})):
                control_notes.append(f"{f['ref']} ({f['role']}): enclosure.features key {k!r} does not apply in the box case")
        if ctl.get("opening") == "none":
            openings.append(f"{f['ref']} {f['what']}: no opening (enclosure.features)")
        elif f["role"] == "connector" and f.get("edge") and f.get("past_edge", 0) > 0:
            across = f["edge"] in ("top", "bottom")
            flush = f.get("body") and abs(f.get("mouth_past_edge", 0.0) - (g + wall)) < 0.31 and ctl.get("opening") != "plug"
            if flush:
                # the mouth is at the outside of the wall: the opening only has to clear the shell.
                # Rounded like the shell, but square below its middle in the lid, which comes down over it.
                c = ctl.get("clear_mm", cfg["port_clear_mm"])
                pw, ph = round(f["body"][0] + 2 * c, 2), round(f["body"][1] + 0.2 + c, 2)
                zc = z["board_top"] - 0.2 + ph / 2
                hole = Pos(x, y, zc) * Rot(0, 0, 0 if across else 90) * Rot(90, 0, 0) \
                    * extrude(RectangleRounded(pw, ph, min(1.3, ph / 2 - 0.05)), 12.0, both=True)
                square = box(x - pw / 2, y - 12, x + pw / 2, y + 12, zc - ph / 2, zc) if across else \
                    box(x - 12, y - pw / 2, x + 12, y + pw / 2, zc - ph / 2, zc)
                base -= hole
                lid -= hole + square
                openings.append(f"{f['ref']} {f['what']}: {pw:g} x {ph:g} mm opening in the {f.get('face', f['edge'])} wall, "
                                "around the connector's shell; its mouth is flush with the outside")
                continue
            # a connector whose mouth is at the board's edge: an opening in that wall for the cable's plug
            pw, ph = ctl.get("plug_mm") or next((v for k, v in cfg["cable_plug_mm"].items() if k.lower() in f["what"].lower()),
                                                [x1 - x0 + 1.0, (f.get("height") or 3.0) + 1.0])
            zc = z["board_top"] + (f.get("height") or ph) / 2
            if across:
                yy = h + g if f["edge"] == "top" else -g - wall
                cut = box(x - pw / 2, yy - 0.5, x + pw / 2, yy + wall + 0.5, zc - ph / 2, zc + ph / 2)
            else:
                xx = w + g if f["edge"] == "right" else -g - wall
                cut = box(xx - 0.5, y - pw / 2, xx + wall + 0.5, y + pw / 2, zc - ph / 2, zc + ph / 2)
            base -= cut
            lid -= cut
            openings.append(f"{f['ref']} {f['what']}: {pw:g} x {ph:g} mm opening in the {f.get('face', f['edge'])} wall")
        elif f["role"] == "connector" and ctl.get("opening"):
            control_notes.append(f"{f['ref']}: opening {ctl['opening']!r} asked for, but the connector does not reach the "
                                 "board's edge: no opening cut")
        elif f["role"] == "button" and ctl.get("opening") == "pinhole":
            d = ctl.get("hole_mm", 1.2)
            lid -= rod(x, y, z["lid_in"] - 1, z["top"] + 1, d)
            openings.append(f"{f['ref']} {f['what']}: {d:g} mm pin hole over the switch (enclosure.features)")
        elif f["role"] == "button":
            b = cfg["button"]
            tw, tl = ctl.get("tongue_mm", b["tongue_mm"])
            s = b["slot_mm"]
            front = y - 3.5                      # the free end, towards the user; the hinge is at the back
            lid -= box(x - tw / 2 - s, front - s, x + tw / 2 + s, front, z["lid_in"] - 1, z["top"] + 1)
            lid -= box(x - tw / 2 - s, front - s, x - tw / 2, front + tl, z["lid_in"] - 1, z["top"] + 1)
            lid -= box(x + tw / 2, front - s, x + tw / 2 + s, front + tl, z["lid_in"] - 1, z["top"] + 1)
            lid += rod(x, y, top + b["gap_mm"], z["lid_in"] + 0.1, b["post_mm"])
            lid += rod(x, y, z["top"] - 0.1, z["top"] + b["cap_mm"][1], b["cap_mm"][0])
            openings.append(f"{f['ref']} {f['what']}: flexing tongue with a post {b['gap_mm']:g} mm above the switch")
        elif f["role"] == "led":
            d = ctl.get("hole_mm", cfg["light_hole_mm"])
            lid -= rod(x, y, z["lid_in"] - 1, z["top"] + 1, d)
            openings.append(f"{f['ref']}: {d:g} mm light hole")
        elif f["role"] == "sensor":
            v = {**cfg["vent"], **(ctl.get("vent") or {})}
            sw, sl = v["slot_mm"]
            for k in range(v["slots"]):
                dx = (k - (v["slots"] - 1) / 2) * v["pitch_mm"]
                lid -= box(x + dx - sw / 2, y - sl / 2 + 1, x + dx + sw / 2, y + sl / 2 + 1, z["lid_in"] - 1, z["top"] + 1)
                if f.get("edge") in ("top", "bottom"):   # and through the wall it sits behind
                    yy = h + g if f["edge"] == "top" else -g - wall
                    lid -= box(x + dx - sw / 2, yy - 0.5, x + dx + sw / 2, yy + wall + 0.5, z["rim_top"] + 0.8, z["lid_in"] - 0.6)
            openings.append(f"{f['ref']} {f['what']}: {v['slots']} vent slots above it and through the wall beside it")
        if f["role"] == "connector" and not f.get("past_edge") and lead and lead.get("to") == f["ref"] and lead.get("notch"):
            # the battery plug in its header, tail over the notch, and the lead down through the notch
            nx0, ny0, nx1, ny1 = lead["notch"]
            yc, zc = (ny0 + ny1) / 2, z["board_top"] + 2.55
            to_right = nx0 >= x
            mouth = nx0 if to_right else nx1
            sign = 1 if to_right else -1
            plug = box(min(mouth - sign * 6.0, mouth + sign * 2.0), yc - 2.9, max(mouth - sign * 6.0, mouth + sign * 2.0), yc + 2.9,
                       zc - 2.25, zc + 2.25)
            plugs.append((plug, PLUG, "plug"))
            px, py = lead["path"][0]
            pts = [(mouth + sign * 2.0, yc, zc), (px, yc, zc), (px, py, -3.0)] + [(qx, qy, -3.0) for qx, qy in lead["path"][1:]]
            ex, ey = lead["path"][-1]
            pts.append((ex, ey - 0.6 if ey > (bat["rect"][1] + bat["rect"][3]) / 2 else ey + 0.6, -3.0))
            split = 2  # the first two points move with the plug; the rest lie with the cell
            for colour, off in ((RED, 0.5), (BLACK, -0.5)):
                moved = [(qx - off, qy + off, qz) for qx, qy, qz in pts]
                for group, chain in ((plugs, moved[:split + 1]), (cell_parts, moved[split:])):
                    wire = None
                    for a, c in zip(chain, chain[1:]):
                        length = max(abs(c[0] - a[0]), abs(c[1] - a[1]), abs(c[2] - a[2]))
                        if length < 1e-6:
                            continue
                        mid = ((a[0] + c[0]) / 2, (a[1] + c[1]) / 2, (a[2] + c[2]) / 2)
                        turn = Rot(0, 90, 0) if abs(c[0] - a[0]) > 1e-6 else Rot(90, 0, 0) if abs(c[1] - a[1]) > 1e-6 else Rot(0, 0, 0)
                        seg = Pos(*mid) * turn * Cylinder(0.65, length)
                        seg += Pos(*c) * Sphere(0.65)
                        wire = seg if wire is None else wire + seg
                    if wire is not None:
                        group.append((wire, colour, "lead"))

    info = {
        "outside_mm": [round(out_w, 2), round(out_h, 2), round(z["top"] - z["floor_out"], 2)],
        "levels_mm": {k: round(v, 2) for k, v in z.items()},
        "screws": {"thread": mount.get("screw"), "head": "countersunk", "from": "bottom", "length_mm": screw_len,
                   "thread_in_insert_mm": round(tip - z["board_top"], 2), "count": len(screws),
                   "insert_mm": [insert["diameter"], insert["length"]], "inserts_in": "lid"},
        "openings": openings, "notes": notes, "bosses": bosses,
        "controls": controls_used, "control_problems": control_notes,
        "assumptions": [
            f"heat-set inserts {mount.get('screw')} x {insert['length']:g} mm long, {insert['diameter']:g} mm outside diameter, "
            "pressed into the lid's posts",
            f"screws {mount.get('screw')} x {screw_len:g} mm countersunk, head up to {head_d:g} mm across, in from the bottom: "
            f"{tip - z['board_top']:.1f} mm of thread in the insert",
            f"lid located by a loose lip ({fit:g} mm clearance) and held by the screws alone; no friction fit",
            "USB-C opening sized for a cable plug body of 12.4 x 6.4 mm"
            if any("USB" in o and "flush" not in o for o in openings) else "",
            "printed in a plastic with some spring for the button tongues (PETG or similar)",
        ],
    }
    for miss in mount.get("corners_without_a_hole", []):
        notes.append(f"the lid has no screw at the {miss['corner']} corner; the lip alone locates it there")
    info["assumptions"] = [a for a in info["assumptions"] if a]
    info["assumed"] = assumed(design, cfg, mech, z, unknown_height_mm=1.0)
    parts = {"base": [(base, tuple(cfg["colours"]["base"]), "base")], "lid": [(lid, tuple(cfg["colours"]["lid"]), "lid")],
             "battery": cell_parts, "plug": plugs, "inserts": inserts, "screws": screws}
    return {"parts": {k: v for k, v in parts.items() if v}, "info": info, "mech": mech, "levels": z,
            "part_boxes": part_boxes(design, mech)}


def interference(built: dict) -> list[str]:
    """Places where solids occupy the same room: printed parts against each other, against the cell
    and against every part on the board (its courtyard, as tall as its datasheet says, else 1 mm)."""
    from build123d import Align, Box, Pos

    parts, mech, z = built["parts"], built["mech"], built["levels"]
    solid = {k: v[0][0] for k, v in parts.items()}
    found = []

    def overlap(a, b):
        try:
            return (a & b).volume
        except Exception:
            return 0.0

    pairs = [("base", "lid")] + [("base", k) for k in ("battery",) if k in solid] + [("lid", "battery")] * ("battery" in solid)
    for a, b in pairs:
        v = overlap(solid[a], solid[b])
        if v > 0.05:
            found.append(f"{a} and {b} overlap by {v:.2f} mm3")
    w, h = mech["board"]["size"]
    low = (Align.CENTER, Align.CENTER, Align.MIN)
    board = Pos(w / 2, h / 2, 0) * Box(w, h, mech["board"]["thickness"], align=low)
    for tab in mech["board"].get("tabs", []):
        tx0, ty0, tx1, ty1 = tab["rect"]
        board += Pos((tx0 + tx1) / 2, (ty0 + ty1) / 2, 0) * Box(tx1 - tx0, ty1 - ty0, mech["board"]["thickness"], align=low)
    for name in ("base", "lid"):
        v = overlap(solid[name], board)
        if v > 0.05:
            found.append(f"{name} and the board overlap by {v:.2f} mm3")
    for ref, x0, y0, x1, y1, height in built["part_boxes"]:
        x0, y0, x1, y1 = max(x0, 0), max(y0, 0), min(x1, w), min(y1, h)
        if x1 - x0 < 0.05 or y1 - y0 < 0.05:
            continue  # nothing of it over the board
        body = Pos((x0 + x1) / 2, (y0 + y1) / 2, z["board_top"]) * Box(x1 - x0, y1 - y0, height, align=low)
        v = overlap(solid["lid"], body)
        if v > 0.05:
            found.append(f"lid and {ref} overlap by {v:.2f} mm3")
    return found


def lid_travel(built: dict, heights=(0.3, 1.0, 2.0, 4.0, 8.0)) -> list[dict]:
    """The lid comes straight down to its place. At each height above it, does it meet anything that
    stands at or past the board's edge (a connector's body reaching into the wall)? Inside the outline
    the closed position is the worst case and `interference` covers it; at the walls an opening that
    is not open downwards catches the connector on the way. Box case only: the round case cuts its
    rim openings open downwards by construction."""
    from build123d import Align, Box, Pos

    from autoeda.mech.fitcheck import finding
    mech, z = built["mech"], built["levels"]
    if mech["board"].get("shape") == "round":
        return [finding("lid_travel", "info", "lid travel not checked for the round case (its rim openings are cut open "
                                              "downwards by construction)")]
    lid = built["parts"]["lid"][0][0]
    w, h = mech["board"]["size"]
    low = (Align.CENTER, Align.CENTER, Align.MIN)
    out, bodies = [], []
    for f in mech["features"]:
        # connectors only: a module's courtyard past the edge is its antenna keep-out, not a body
        if f["role"] != "connector" or not f.get("edge") or f.get("past_edge", 0) <= 0:
            continue
        x0, y0, x1, y1 = f["footprint_box"]
        if f.get("body"):                     # the shell, not the courtyard: as wide and high as the datasheet's body
            across = f["edge"] in ("top", "bottom")
            c = (x0 + x1) / 2 if across else (y0 + y1) / 2
            half = f["body"][0] / 2
            reach = f.get("mouth_past_edge", f["past_edge"])
            span = {"top": (h - 3.0, h + reach), "bottom": (-reach, 3.0), "left": (-reach, 3.0), "right": (w - 3.0, w + reach)}[f["edge"]]
            x0, x1, y0, y1 = (c - half, c + half, *span) if across else (*span, c - half, c + half)
            height = f["body"][1]
        else:
            height = f.get("height") or 1.0
        bodies.append((f["ref"], Pos((x0 + x1) / 2, (y0 + y1) / 2, z["board_top"] + 0.05)
                       * Box(x1 - x0 - 0.1, y1 - y0 - 0.1, height - 0.1, align=low)))
    for ref, body in bodies:
        hit = []
        for dz in heights:
            try:
                v = (Pos(0, 0, dz) * lid & body).volume
            except Exception:  # noqa: BLE001 - a cut the kernel refuses is reported, not taken as clear
                v = -1.0
            if v > 0.05 or v < 0:
                hit.append(dz)
        if hit:
            out.append(finding("lid_travel", "error", f"the lid meets {ref} on its way down ({', '.join(f'{d:g}' for d in hit)} mm "
                               "above its place): its opening must be open downwards", [ref], heights_mm=hit))
    if bodies and not out:
        out.append(finding("lid_travel", "info", f"the lid comes down past {', '.join(r for r, _ in bodies)} without touching",
                           [r for r, _ in bodies]))
    return out


MESHES = {"normal": {"linear_deflection": 0.05, "angular_deflection": 0.3},
          "fine": {"linear_deflection": 0.01, "angular_deflection": 0.04}}


def write(design_path: Path, out_dir: Path | None = None, meshes: str = "normal", checks: bool = True) -> dict:
    """Build the case, write its files and enclosure.json; `checks` runs autoeda.mech.fitcheck and the
    lid's travel. A board the builder does not know is refused (enclosure.json says why, `built`:
    false) rather than given another case."""
    from autoeda.mech import fitcheck

    if meshes not in ("normal", "fine", "both"):
        raise ValueError(f"meshes is {meshes!r}: normal, fine or both")
    design = json.loads(design_path.read_text(encoding="utf-8"))
    out = out_dir or design_path.parent / "out" / "enclosure"
    out.mkdir(parents=True, exist_ok=True)
    cfg = settings(design)
    mech = mechanical(design)
    blockers = [f for f in fitcheck.unsupported(design, mech, cfg) if f["severity"] == "error"]
    if blockers:
        info = {"built": False, "unsupported": blockers, "interference": [], "checks": fitcheck.summarise(blockers),
                "stale_files": sorted(p.name for p in out.iterdir() if p.suffix in (".step", ".stl", ".glb"))}
        (out / "enclosure.json").write_text(json.dumps(info, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return info
    from build123d import Color, Compound, export_gltf, export_step, export_stl

    if design["board"].get("shape") == "round":      # a pebble, not a box (autoeda.mech.enclosure_round)
        from autoeda.mech.enclosure_round import build as build_round
        built = build_round(design)
    else:
        built = build(design)
    printed = built["info"].get("print", ["base", "lid"])
    groups = {}
    for name, solids in built["parts"].items():
        kids = []
        for shape, colour, label in solids:
            shape.color = Color(*colour)
            shape.label = label
            kids.append(shape)
        groups[name] = Compound(label=name, children=kids)
        # One resolution unless both are asked for: light meshes for the assembly and its checks, fine
        # ones for Blender (0.3 rad facets show on a curved silhouette in a 2400 px still).
        export_gltf(groups[name], str(out / f"{name}.glb"), binary=True, **MESHES["fine" if meshes == "fine" else "normal"])
        if meshes == "both":
            (out / "fine").mkdir(exist_ok=True)
            export_gltf(groups[name], str(out / "fine" / f"{name}.glb"), binary=True, **MESHES["fine"])
    for name in printed:
        export_step(groups[name], str(out / f"{name}.step"))
        export_stl(built["parts"][name][0][0], str(out / f"{name}.stl"), tolerance=0.02)
    export_step(Compound(label=design["name"] + " enclosure", children=list(groups.values())), str(out / "enclosure.step"))
    info = built["info"] | {"interference": built["interference"] if "interference" in built else interference(built),
                            "files": sorted(p.name for p in out.iterdir() if p.suffix in (".step", ".stl", ".glb"))}
    for name in printed:
        bb = built["parts"][name][0][0].bounding_box()
        info[f"{name}_box_mm"] = [round(v, 2) for v in (bb.min.X, bb.min.Y, bb.min.Z, bb.max.X, bb.max.Y, bb.max.Z)]
        info[f"{name}_volume_cm3"] = round(built["parts"][name][0][0].volume / 1000, 2)
    info["built"] = True
    info["meshes"] = meshes
    if checks:
        res = fitcheck.run(design, info, cfg, mech, pcb=design_path.parent / "out" / f"{design['name']}.kicad_pcb")
        found = res["findings"] + lid_travel(built) + [
            fitcheck.finding("controls", "warning", n) for n in info.get("control_problems", [])]
        info["checks"] = fitcheck.summarise(found)
    (out / "enclosure.json").write_text(json.dumps(info, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return info


def main(argv: list[str]) -> int:
    args = [a for a in argv[1:] if not a.startswith("--")]
    meshes = argv[argv.index("--meshes") + 1] if "--meshes" in argv else "normal"
    if "--meshes" in argv:
        args.remove(meshes)
    info = write(Path(args[0]), Path(args[1]) if len(args) > 1 else None, meshes=meshes)
    print(json.dumps(info, indent=2, ensure_ascii=False))
    ok = info.get("built", True) and not info["interference"] and (info.get("checks") or {}).get("ok", True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
