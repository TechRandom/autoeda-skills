"""Product concept: how the device is used, and what that fixes on the board before layout.

An engineer starts a board from the outside in: how the product sits in front of its user, where
the cable leaves, where a finger lands, what must be seen, where the battery lies. Those parts get
their places first, in the user's terms, and everything else fills the room that is left.

design["product"]:
    {
      "use": "Lies flat on a desk under a lid, parts side up. ...",       free text, shown on the sketch
      "front": "bottom",                 board edge (KiCad top view) that faces the user; default "bottom"
      "anchors": [
        {"refs": ["J1"], "face": "back", "at": 0.65, "why": "cable leaves away from the user"},
        {"refs": ["SW1", "SW2"], "face": "front", "at": "right", "inset_mm": 6, "pitch_mm": 10, "why": "..."},
        {"refs": ["U1"], "face": "left", "antenna": "cutout", "why": "..."}
      ],
      "battery": {"name": "LiPo 502535", "size_mm": [35, 25, 5], "under": "front-right",
                  "inset_mm": [5.8, 1.5], "long_axis": "depth", "why": "..."},
      "cables": [
        {"name": "battery lead", "from": "battery", "to": "J3", "route": "under", "through": "notch",
         "why": "..."}
      ],
      "internal": ["TP1", "D2"]          interface-looking parts that deliberately have no place of their own
    }

Faces are the user's: "front" is the edge nearest them, "left" and "right" are theirs. `at` runs
0..1 from the user's left to right on the front and back faces, and from back to front on the side
faces ("centre", "left", "right", "back", "front" are 0.5, 0.2, 0.8, 0.2, 0.8). `at_mm` gives the
position as a distance from that same end instead (negative: from the other end), for a part that
belongs next to something fixed and should not drift as the outline changes. `inset_mm` is the gap
from that edge to the part's courtyard; without it a connector whose model has an edge position sits
flush and any other part sits just inside the edge. Several refs are spread around `at`, `pitch_mm`
apart, in the order given. An anchored part is fixed: the placer computes its position from the
outline (so it follows an automatic board size) and never moves it.

`"flush": "enclosure"` on an edge connector brings its mouth out to the outside of the enclosure
(the gap around the board plus the wall), so the opening only has to clear its shell and not a
cable's plug. The connector overhangs its board edge by what its datasheet draws
(`mechanical.board_edge.mouth_past_edge_mm` in the part model); what is still missing becomes a tab
on the outline under it (`board.tabs`, written by the placer), so its legs keep the board they need.

A battery under the board is a rectangle tucked into the named corner, `inset_mm` = [from the side
face, from the front or back face], long axis front-to-back ("depth") or side-to-side ("width").
`leads` names the end of the cell its wires leave from (a face, default "back").
The placer keeps through-hole parts and mounting screws off it and checks the antenna's clearance.

A round board (`board.shape: "round"`) has no edges to name: its anchors are clock positions on the
rim or on the face. See `autoeda/mech/round.py`.

Cables are planned, not left to the assembler. Each entry says where a cable starts and which
connector it ends at. With "route": "under" and "through": "notch" the placer cuts a notch into the
board edge in front of that connector (its model gives the plug's width and how far the plug and the
wire bend reach past the mouth), plans the run under the board to the battery's lead end, keeps pins
and screws off that run, and reports the lead length the cell needs. The plan is written back into
each cable as `plan` (notch, path, lead length).

Off-board parts are chosen early, with the product concept, not after layout: the speaker, the motor,
the cell, a display. Their real size shapes the case, what they need may shape the board (a magnet keeps
inductors away), and their plugs decide the connectors. Each is a record in
`autoeda/library/offboard/<MPN>.json` (maker, what it is, the body from the data sheet's drawing with
the page, mass, leads, where to buy, and `review` for what is not yet certain), and the concept lists:
      "fitted": [
        {"ref": "LS1", "mpn": "AS03604AR", "to": "J4", "at": {"clock": 12, "r_mm": 0}, "why": "..."}
      ]
`to` is the board connector its lead plugs into; `at` where its axis is under or over the board (clock
and radius on a round board, `at_mm` [x, y] from the outline's lower-left corner otherwise). A cable
that stays inside the product must end at a fitted part or at `battery` with an `mpn`: the design check
says so, and repeats every `review` line until it is settled.
"""

from __future__ import annotations

FRONTS = {  # which board edge each of the user's faces is, by the edge that faces the user
    "bottom": {"front": "bottom", "back": "top", "left": "left", "right": "right"},
    "top": {"front": "top", "back": "bottom", "left": "right", "right": "left"},
    "left": {"front": "left", "back": "right", "left": "top", "right": "bottom"},
    "right": {"front": "right", "back": "left", "left": "bottom", "right": "top"},
}
# Does the user's left-to-right (front/back faces) or back-to-front (side faces) run against the
# board's own x or y direction?
_FLIP_ACROSS = {"bottom": False, "top": True, "left": False, "right": True}
_FLIP_DEPTH = {"bottom": False, "top": True, "left": True, "right": False}
_WORDS = {"centre": 0.5, "center": 0.5, "left": 0.2, "right": 0.8, "back": 0.2, "front": 0.8}
INTERFACE_LIBS = ("Connector", "Button_Switch", "LED", "RF_Module", "Sensor", "Display", "Buzzer")


def faces(design: dict) -> dict[str, str]:
    front = (design.get("product") or {}).get("front", "bottom")
    if front not in FRONTS:
        raise ValueError(f"product.front is {front!r}; use one of {', '.join(FRONTS)}")
    return FRONTS[front]


def _fraction(at, face: str, front: str) -> float:
    f = _WORDS[at] if isinstance(at, str) else float(at)
    flip = _FLIP_ACROSS[front] if face in ("front", "back") else _FLIP_DEPTH[front]
    return 1.0 - f if flip else f


def anchor_hints(design: dict) -> dict[str, dict]:
    """Per part: {"edge", "along" (0..1 in board terms), "offset_mm" (along the edge, board terms),
    "inset_mm" or None, "antenna" or None, "rot_deg" or None, "why"}."""
    prod = design.get("product") or {}
    if design.get("board", {}).get("shape") == "round":
        return {}  # a round board's anchors are clock positions: autoeda.mech.round.layout places them
    front = prod.get("front", "bottom")
    edge_of = faces(design)
    out: dict[str, dict] = {}
    for a in prod.get("anchors", []):
        face = a["face"]
        if face not in edge_of:
            raise ValueError(f"product anchor {a.get('refs')}: face {face!r} is not front, back, left or right")
        flip = _FLIP_ACROSS[front] if face in ("front", "back") else _FLIP_DEPTH[front]
        refs = a["refs"]
        for k, ref in enumerate(refs):
            step = (k - (len(refs) - 1) / 2) * a.get("pitch_mm", 0.0)
            mm = a.get("at_mm")  # a fixed distance from the user's left (front, back) or from the back (sides)
            out[ref] = {"edge": edge_of[face], "along": _fraction(a.get("at", "centre"), face, front),
                        "along_mm": None if mm is None else (-mm if flip else mm),
                        "offset_mm": -step if flip else step, "inset_mm": a.get("inset_mm"),
                        "antenna": a.get("antenna"), "rot_deg": a.get("rot_deg"), "face": face,
                        "reach_mm": edge_reach(design, a["flush"]) if a.get("flush") else None,
                        "why": a.get("why", "")}
    return out


def edge_reach(design: dict, flush: str) -> float:
    """How far past the board's edge a connector's mouth has to stand to end flush with `flush`.
    "enclosure": the outside of the case, i.e. the gap around the board plus the wall."""
    if flush != "enclosure":
        raise ValueError(f"product anchor: flush is {flush!r}; the only choice is 'enclosure'")
    from autoeda.mech.enclosure import settings   # here, not at the top: enclosure imports this module
    cfg = settings(design)
    return cfg["board_gap_mm"] + cfg["wall_mm"]


def battery_rect(design: dict, ox: float, oy: float, w: float, h: float) -> tuple[float, float, float, float] | None:
    """Board-coordinate rectangle of a battery lying under the board, or None."""
    bat = (design.get("product") or {}).get("battery")
    if not bat or "under" not in bat:
        return None
    edge_of = faces(design)
    depth_face, side_face = bat["under"].split("-")  # e.g. "front-right"
    long_mm, short_mm = bat["size_mm"][0], bat["size_mm"][1]
    side_in, depth_in = bat.get("inset_mm", [1.0, 1.0])
    depth_edge, side_edge = edge_of[depth_face], edge_of[side_face]
    depth_is_y = depth_edge in ("top", "bottom")  # the front-to-back direction on the board
    along_depth = long_mm if bat.get("long_axis", "depth") == "depth" else short_mm
    along_side = short_mm if bat.get("long_axis", "depth") == "depth" else long_mm
    sx, sy = (along_side, along_depth) if depth_is_y else (along_depth, along_side)
    x_edge, x_in = (side_edge, side_in) if depth_is_y else (depth_edge, depth_in)
    y_edge, y_in = (depth_edge, depth_in) if depth_is_y else (side_edge, side_in)
    x0 = ox + x_in if x_edge == "left" else ox + w - x_in - sx
    y0 = oy + y_in if y_edge == "top" else oy + h - y_in - sy
    return x0, y0, x0 + sx, y0 + sy


def plug_reservations(design: dict) -> list[tuple[str, str, list[str]]]:
    """Check simultaneous use of explicitly sized plugs at the proposed port centres."""
    import itertools
    import math
    from autoeda.mech.fitcheck import inside_connectors
    from autoeda.mech import round as round_board

    features = (design.get("enclosure") or {}).get("features") or {}
    inside = inside_connectors(design)
    widths = {ref: f["plug_mm"][0] for ref, f in features.items()
              if ref not in inside and f.get("plug_mm") and f.get("opening") != "none"}
    if len(widths) < 2:
        return []
    board = design["board"]
    positions = {}
    if round_board.is_round(design):
        radius = board.get("diameter_mm", 0) / 2
        if not radius:
            return []
        for a in design["product"].get("anchors", []):
            if a.get("face") == "rim" and isinstance(a.get("clock"), (int, float)):
                for ref in a.get("refs", []):
                    if ref in widths:
                        positions[ref] = ("rim", math.radians(a["clock"] * 30), math.atan(widths[ref] / (2 * radius)))
    elif isinstance(board.get("size_mm"), list):
        for ref, a in anchor_hints(design).items():
            if ref not in widths:
                continue
            length = board["size_mm"][int(a["edge"] in ("left", "right"))]
            x = a["along_mm"]
            if x is None:
                x = length * a["along"]
            elif x < 0:
                x += length
            positions[ref] = (a["edge"], x + a["offset_mm"], widths[ref] / 2)
    out = []
    for (r, (edge, x, a)), (s, (other, y, b)) in itertools.combinations(positions.items(), 2):
        distance = abs(math.remainder(x - y, math.tau)) if edge == "rim" else abs(x - y)
        if edge == other and distance < a + b:
            out.append(("warning", f"{r} and {s} plug widths overlap at their proposed {edge} anchors. "
                        "Separate them or verify height and case clearances before routing.", [r, s]))
    return out


def check(design: dict) -> list[tuple[str, str, list[str]]]:
    """Checks that need no layout: (severity, message, refs)."""
    from autoeda.mech import round as round_board   # a round board states its concept in clock positions
    if round_board.is_round(design):
        return round_board.check(design) + fitted_check(design) + plug_reservations(design)
    prod = design.get("product")
    refs = {p["ref"]: p for p in design["parts"]}
    if not prod:
        return [("info", "no product concept (design.product): interface parts are placed wherever they fit", [])]
    out: list[tuple[str, str, list[str]]] = []
    try:
        hints = anchor_hints(design)
    except (ValueError, KeyError) as e:
        return [("error", f"product concept: {e}", [])]
    seen: set[str] = set()
    for a in prod.get("anchors", []):
        for r in a["refs"]:
            if r not in refs:
                out.append(("error", f"product anchor names {r}, which is not a part", [r]))
            if r in seen:
                out.append(("error", f"{r} is anchored twice in the product concept", [r]))
            seen.add(r)
        if not a.get("why"):
            out.append(("warning", f"product anchor {', '.join(a['refs'])} has no reason (why)", a["refs"]))
    internal = set(prod.get("internal", []))
    loose = [r for r, p in refs.items() if r not in hints and r not in internal and not p.get("dnp")
             and p["footprint"].split(":", 1)[0].startswith(INTERFACE_LIBS)]
    if loose:
        out.append(("warning", "interface parts with no place in the product concept (anchor them, or list "
                               "them under product.internal): " + ", ".join(loose), loose))
    for c in prod.get("cables", []):
        if c.get("to") not in refs:
            out.append(("error", f"product cable '{c.get('name', '?')}' ends at {c.get('to')}, which is not a part", []))
        if c.get("from") == "battery" and not (prod.get("battery") or {}).get("under"):
            out.append(("error", f"product cable '{c.get('name', '?')}' starts at a battery the concept does not place", []))
        if not c.get("why"):
            out.append(("warning", f"product cable '{c.get('name', '?')}' has no reason (why)", [c.get("to", "")]))
    if prod.get("battery") and not any(c.get("from") == "battery" for c in prod.get("cables", [])):
        out.append(("warning", "the battery has no cable plan (product.cables): where does its lead run?", []))
    bat = prod.get("battery")
    if bat:
        if len(bat.get("size_mm", [])) != 3:
            out.append(("error", "product.battery.size_mm must be [length, width, thickness]", []))
        if "under" in bat and (bat["under"].count("-") != 1 or bat["under"].split("-")[0] not in ("front", "back")
                               or bat["under"].split("-")[1] not in ("left", "right")):
            out.append(("error", "product.battery.under must be front-left, front-right, back-left or back-right", []))
    out.append(("info", f"product concept: {len(hints)} part(s) placed first"
                        + (f", battery {bat.get('name', '')} {bat['size_mm'][0]:g} x {bat['size_mm'][1]:g} x "
                           f"{bat['size_mm'][2]:g} mm" if bat and len(bat.get('size_mm', [])) == 3 else ""), sorted(hints)))
    return out + fitted_check(design) + plug_reservations(design)


OFFBOARD = __import__("pathlib").Path(__file__).resolve().parents[1] / "library" / "offboard"


def offboard_record(mpn: str) -> dict | None:
    """The library's record of a part that is not on the board (speaker, motor, cell), or None."""
    import json

    path = OFFBOARD / f"{mpn}.json"
    return json.loads(path.read_text(encoding="utf-8")) if mpn and path.exists() else None


def fitted(design: dict) -> list[dict]:
    """The concept's off-board parts with their records merged in, the battery among them when it
    names an `mpn`. Each: ref, mpn, to, at, what, body, mass_g, record (None when the library has none)."""
    prod = design.get("product") or {}
    out = []
    for f in prod.get("fitted", []):
        rec = offboard_record(f.get("mpn", ""))
        out.append({**f, "what": f.get("what") or (rec or {}).get("what", ""), "body": (rec or {}).get("body"),
                    "mass_g": (rec or {}).get("mass_g"), "record": rec})
    bat = prod.get("battery") or {}
    if bat.get("mpn"):
        rec = offboard_record(bat["mpn"])
        out.append({"ref": bat.get("ref", "BT1"), "mpn": bat["mpn"], "to": bat.get("to"), "what": "battery",
                    "body": (rec or {}).get("body"), "mass_g": (rec or {}).get("mass_g"), "record": rec})
    return out


def fitted_axis(design: dict, f: dict) -> tuple[float, float] | None:
    """Where a fitted part's axis crosses the board, in KiCad coordinates (y down), or None."""
    import math

    at = f.get("at") or {}
    ox, oy = design["board"]["origin_mm"]
    w, h = design["board"]["size_mm"]
    if "clock" in at:
        a = math.radians(at["clock"] * 30.0)
        r = at.get("r_mm", 0.0)
        return ox + w / 2 + r * math.sin(a), oy + h / 2 - r * math.cos(a)
    if "at_mm" in f:
        return ox + f["at_mm"][0], oy + h - f["at_mm"][1]
    return None


def magnets(design: dict) -> list[tuple[str, float, float, float]]:
    """(ref, x, y, keep_mm) of every fitted part with a magnet: the placer keeps inductors that far off."""
    out = []
    for f in fitted(design):
        mag = (f.get("record") or {}).get("magnet")
        xy = fitted_axis(design, f)
        if mag and xy:
            out.append((f["ref"], xy[0], xy[1], float(f.get("magnet_keep_mm", mag["keep_mm"]))))
    return out


def fitted_check(design: dict) -> list[tuple[str, str, list[str]]]:
    """Are the parts at the far end of every inside cable chosen, and is each one's record complete?"""
    prod = design.get("product") or {}
    if not prod:
        return []
    out: list[tuple[str, str, list[str]]] = []
    parts = fitted(design)
    served = {f.get("to") for f in parts}
    for c in prod.get("cables", []):
        inside = c.get("through") or c.get("route") or c.get("from") == "battery"
        if inside and c.get("to") not in served:
            out.append(("warning", f"the part at the far end of '{c.get('name', '?')}' (plugs into {c.get('to')}) is not "
                                   "chosen: source it now (product.fitted, or product.battery.mpn), with a data sheet. "
                                   "Its size shapes the case and may shape the board", [c.get("to", "")]))
    # Default: every connector a cable leaves the product by ends flush with the case.
    anchored = {r: a for a in prod.get("anchors", []) for r in a.get("refs", [])}
    for c in prod.get("cables", []):
        a = anchored.get(c.get("to"))
        outside = not (c.get("through") or c.get("route") or c.get("from") == "battery")
        if outside and a and a.get("face") != "top" and a.get("flush") != "enclosure":
            out.append(("warning", f"{c['to']} takes a cable from outside ('{c.get('name', '?')}') but does not end flush with "
                                   "the case: give its anchor \"flush\": \"enclosure\"", [c["to"]]))
    for f in parts:
        rec, tag = f.get("record"), f"{f.get('ref', '?')} {f.get('mpn', '?')}"
        if rec is None:
            out.append(("error", f"{tag}: no record in autoeda/library/offboard (body from the data sheet, mass, "
                                 "leads, where to buy)", []))
            continue
        body = rec.get("body") or {}
        if not body.get("source") or not any(k in body for k in ("diameter", "length")) or "height" not in body:
            out.append(("error", f"{tag}: its record gives no body dimensions with a data sheet page", []))
        if rec.get("mass_g") is None:
            out.append(("warning", f"{tag}: no mass in its record", []))
        if not rec.get("source"):
            out.append(("warning", f"{tag}: nowhere to buy it is recorded", []))
        if f.get("to") and f["to"] not in {p["ref"] for p in design["parts"]}:
            out.append(("error", f"{tag} plugs into {f['to']}, which is not a part", []))
        for line in rec.get("review", []):
            out.append(("warning", f"{tag}: {line}", []))
    if parts:
        total = sum(f["mass_g"] or 0 for f in parts)
        out.append(("info", "off-board parts: " + ", ".join(f"{f['ref']} {f['mpn']} ({f['what']})" for f in parts)
                            + f"; {total:g} g together", []))
    return out
