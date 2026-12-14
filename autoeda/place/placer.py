"""Automatic component placement by simulated annealing.

    uv run python -m autoeda.place.placer boards/x/design.json [--out placed.json] [--seed 1]

Cost (millimetres):
  wire     half-perimeter length of every net, measured between real pad positions. Nets carried
           by copper pours (design["zones"]) are skipped; the pour connects them.
  near     datasheet requirements from part models: a capacitor within max_dist_mm of the pin it
           decouples, a pull-down near its pin. Each requirement is bound to one specific part.
  overlap  courtyard overlap, with `spacing_mm` of routing room between parts.
  outside  courtyard beyond the board outline minus `edge_clearance_mm`.

Placement hints on a part (design["parts"][i]["place"]):
  {"fixed": true}                    keep at_mm / rot_deg as given
  {"edge": "left"}                   on an edge. With model mechanical.board_edge the part sits flush or
                                     overhangs (USB-C); without it, it stays just inside (headers)
  {"near": "U1", "max_mm": 5}        extra proximity constraint to another part's centre
  {"near": "J1", "pin": "A4", "max_mm": 3}   ...or pad to pad, from this part's pad on that pin's net
  {"rotations": [0, 180]}            restrict allowed rotations
  {"edge": "top", "antenna": "cutout"}   module with a PCB antenna (model mechanical.antenna): always in
                                     the corner on its feed-point side; "overhang" (default, Espressif's
                                     preference) lets the antenna hang past the edge, "cutout" keeps it
                                     inside the outline and notches the board away around it
Board-wide settings: design["placement"] = {"spacing_mm": 0.5, "edge_clearance_mm": 0.5}.
Product concept: design["product"] (autoeda.mech.product) names the parts the user touches, sees or
plugs into and where each sits on the product's faces. Those are pinned first, at positions worked
out from the outline; every other part is then placed in the room that is left. A battery under
the board keeps through-hole parts and mounting screws off its area.
Mounting holes: design["board"]["mounting"] = {"screw": "M2"} puts a hole in every free corner
(autoeda.mech.mounting); the holes are fixed obstacles here and are written back with the layout.
`slide_mm` lets a blocked corner's screw move along its edges, `extra` adds screws at fixed spots
(autoeda.mech.supports proposes both); a round board's `clock` may hold "auto" entries.

Differential-pair channels: design["routing"]["channels"] (autoeda.place.channels,
docs/channel-placement.md) places the channel's parts first, reserves a corridor for the pair and
scores lengths, skew, polarity order and blocked escapes. Without channels nothing changes.

Speed: the search keeps every part's box in lists and refreshes only the part that moved, and
independent runs (restarts, trial board sizes) can go to a process pool (make_pool, run_many).
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import re
import os
import random
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from autoeda.checks import thermal
from autoeda.checks.design_check import _kind, load_model
from autoeda.kicad.footprints import Footprint, load, mirrored, place_point, placed_box, rotate
from autoeda.mech import mounting, product
from autoeda.place import channels
from autoeda.mech import round as round_board
from autoeda.parts.units import parse

W_OVERLAP = 60.0
W_OUTSIDE = 60.0
W_NEAR = 25.0
W_PULL = 0.3

_EDGE_ROT = {  # rotation that points local +y outward through each edge
    "left": 270, "right": 90, "top": 180, "bottom": 0,
}
_FACING_OFFSET = {"+y": 0, "-x": 90, "-y": 180, "+x": 270}
_LOCAL_DIR = {"+x": (1, 0), "-x": (-1, 0), "+y": (0, 1), "-y": (0, -1)}
_BOARD_DIR = {(1, 0): "right", (-1, 0): "left", (0, 1): "bottom", (0, -1): "top"}
TIP_GAP_MM = 0.5  # cut-out mode: outline this far past the antenna tip (Espressif allows up to 1 mm)


def _spiral() -> list[tuple[float, float]]:
    """Offsets to try around a point, nearest first: 0.25 mm grid out to 4 mm, 0.5 mm grid out to 16."""
    pts = {(x * 0.25, y * 0.25) for x in range(-16, 17) for y in range(-16, 17) if x * x + y * y <= 256}
    pts |= {(x * 0.5, y * 0.5) for x in range(-32, 33) for y in range(-32, 33) if 64 < x * x + y * y <= 1024}
    return sorted(pts, key=lambda q: (q[0] * q[0] + q[1] * q[1], q))


SPIRAL = _spiral()
REPAIR_BUDGET = 150000  # candidate spots one repair may look at (a second or so at worst)


def _ov(a: tuple, b: tuple) -> float:
    dx = min(a[2], b[2]) - max(a[0], b[0])
    dy = min(a[3], b[3]) - max(a[1], b[1])
    return dx * dy if dx > 0 and dy > 0 else 0.0


def place_hints(design: dict) -> dict[str, dict]:
    """Each part's placement hint with the product concept's edge and antenna choice merged in (the
    concept decides those for the parts it anchors)."""
    anchors = product.anchor_hints(design)
    out = {}
    for p in design["parts"]:
        hint = dict(p.get("place", {}))
        a = anchors.get(p["ref"])
        if a:
            hint["edge"] = a["edge"]
            if a["antenna"]:
                hint["antenna"] = a["antenna"]
            if a.get("reach_mm"):
                hint["reach_mm"] = a["reach_mm"]
        out[p["ref"]] = hint
    return out


def antenna_cutout_extent(part: dict, hint: dict | None = None) -> tuple[int, float, float] | None:
    """(axis along the edge, notch length, notch depth) for a part placed in antenna cut-out mode."""
    hint = part.get("place", {}) if hint is None else hint
    mech = (load_model(part.get("mpn", "")) or {}).get("mechanical", {})
    ant = mech.get("antenna")
    if not (ant and hint.get("edge") and hint.get("antenna") == "cutout"):
        return None
    x0, y0, x1, y1 = ant["area_local"]
    facing = mech["board_edge"]["facing"]
    across, deep = ((x1 - x0), (y1 - y0)) if facing[1] == "y" else ((y1 - y0), (x1 - x0))
    axis = 0 if hint["edge"] in ("top", "bottom") else 1
    return axis, across + ant["cutout"]["far_side_min_mm"] + 2.0, deep + TIP_GAP_MM


@dataclass
class Item:
    ref: str
    fp: Footprint
    pads: dict  # pad number -> net
    x: float = 0.0
    y: float = 0.0
    rot: float = 0.0
    fixed: bool = False
    edge: str | None = None       # flush/overhanging edge connector (model has mechanical data)
    soft_edge: str | None = None  # just inside an edge (headers, buttons, test pads)
    rotations: tuple = (0, 90, 180, 270)
    extra: float = 0.0            # extra clearance around this part (set by backtracking)
    start: tuple | None = None    # (x, y, rot) to warm-start from
    local_box: tuple | None = None  # courtyard clipped at its board edge (edge parts only)
    corner: str | None = None     # second board edge an antenna module is pinned against (feed side)
    hole: bool = False            # a mounting hole: fixed, no label, not part of the design's parts
    anchor: dict | None = None    # product-concept anchor that fixed this part (face, why)
    pierces: bool = False         # has through-hole pins or a screw: must not sit over a battery
    tab: float = 0.0              # depth of the board tab that carries an edge connector further out
    heat_w: float = 0.0           # estimated dissipation (autoeda.checks.thermal); 0 when not a heat source
    label: bool = True            # reserve the strip above the part for its reference label
    sides: int = 1                # which faces of the board it takes room on: 1 top, 2 bottom, 3 both
    ghost: bool = False           # one upright box of a part that stands at an odd angle (round boards)
    group: str | None = None      # the part a ghost belongs to; the part itself carries its own ref here


def effective_courtyard(part: dict, hint: dict | None = None) -> tuple[float, float, float, float]:
    """Local courtyard box the part really occupies on the board.

    For an edge part whose model gives mechanical.board_edge, the outline past the edge (an antenna
    keep-out, a connector mouth) is clipped away. `hint` is the part's merged placement hint
    (place_hints); without it only the part's own `place` is looked at."""
    fp = load(part["footprint"])
    mech = (load_model(part.get("mpn", "")) or {}).get("mechanical", {}).get("board_edge")
    hint = part.get("place", {}) if hint is None else hint
    if hint.get("edge") and mech:
        return edge_box(fp, mech, edge_position(mech, hint)[0])
    return fp.courtyard


def edge_position(mech: dict, hint: dict) -> tuple[float, float]:
    """(part origin to the board's edge, depth of the tab under the part) for an edge connector.

    Normally the model's origin_to_edge_mm and no tab. With `reach_mm` in the hint (a product anchor
    with "flush") the mouth stands that far past the edge. The connector itself may overhang its
    board by what the manufacturer draws (mouth_past_edge_mm); the rest is a tab on the outline that
    carries it out, so its legs and pads keep the board under them that the datasheet asks for."""
    off = mech["origin_to_edge_mm"]
    reach = (hint or {}).get("reach_mm")
    if not reach:
        return off, 0.0
    tab = reach - min(reach, mech.get("mouth_past_edge_mm", 0.0))
    return mech.get("origin_to_mouth_mm", off) - reach, (round(tab, 3) if tab > 0.05 else 0.0)


def edge_box(fp: Footprint, mech: dict, off: float | None = None) -> tuple[float, float, float, float]:
    """Courtyard of an edge part on the board side of the edge, which is `off` from its origin
    (default: the model's origin_to_edge_mm). With "reserve_to_edge" the box also covers the strip
    between the part and the edge: a side-entry connector set back from the edge needs that strip
    for its plug and wires."""
    off = mech["origin_to_edge_mm"] if off is None else off
    box = fp.courtyard_inside(mech["facing"], off)
    if not mech.get("reserve_to_edge"):
        return box
    x0, y0, x1, y1 = box
    return {"+y": (x0, y0, x1, max(y1, off)), "-y": (x0, min(y0, -off), x1, y1),
            "+x": (x0, y0, max(x1, off), y1), "-x": (min(x0, -off), y0, x1, y1)}[mech["facing"]]


@dataclass
class NearTerm:
    a: int
    a_pad: str | None   # pad number on part a, or None for centre
    b: int
    b_pad: str | None
    max_mm: float
    label: str
    away: bool = False  # True: max_mm is a minimum distance instead
    point: tuple[float, float] | None = None   # measure from this fixed spot, not from part b (b = a then)

    def excess(self, d: float) -> float:
        return max(0.0, self.max_mm - d) if self.away else max(0.0, d - self.max_mm)


@dataclass
class Placer:
    design: dict
    seed: int = 1
    warm: bool = False  # start from the design's at_mm/rot_deg instead of random positions
    items: list[Item] = field(default_factory=list)

    def __post_init__(self):
        d = self.design
        b = d["board"]
        self.ox, self.oy = b["origin_mm"]
        self.w, self.h = b["size_mm"]
        prefs = d.get("placement", {})
        self.spacing = prefs.get("spacing_mm", 0.5)
        # compact_weight: pull the parts' overall bounding box in (used while fitting the board)
        self.w_compact = prefs.get("compact_weight", 0.0)
        # label_room_mm: a strip above each part (board coordinates) kept free for its reference
        # label, which is where autoeda.kicad.silk tries to put the label first.
        self.label_h = prefs.get("label_room_mm", 0.0)
        self.edge_clear = prefs.get("edge_clearance_mm", 0.5)
        pour_nets = {z["net"] for z in d.get("zones", [])}
        self.rng = random.Random(self.seed)
        self.pen = 1.0  # penalty multiplier, raised as annealing cools
        self._pad_cache: dict = {}
        self._box_cache: dict = {}
        self.cutouts: list[tuple[tuple, int, str]] = []  # (x0, y0, x1, y1), owner item, reason
        # Keep components (including test pads on the opposite face) out of
        # antenna clearances without removing substrate from the board.
        self.copper_keepouts = [(tuple(k["rect_mm"]), k.get("owner"))
                                for k in b.get("copper_keepouts", [])]
        self.tabs: list[tuple[tuple, int, str]] = []     # the same for tabs added to the outline
        self.antennas: list[tuple[int, tuple, float]] = []  # item, antenna area on the board, metal clearance
        self.holes_skipped: list[dict] = []
        self.holes_moved: dict[str, dict] = {}   # a corner screw slid along an edge (board.mounting.slide_mm)
        self.boss_mm = 0.0
        self.holes_wanted = 0
        # A round board: the outline is a circle, and the concept's parts sit at clock positions,
        # at any angle (autoeda.mech.round). Everything else below works on it unchanged.
        self.round = round_board.is_round(d)
        # Generated antenna and cable notches are rebuilt below. An authored
        # edge recess belongs to the board and has no exempt component.
        for cut in b.get("cutouts", []):
            if cut.get("fixed") is not True:
                continue
            if self.round or b.get("outline"):
                raise ValueError("fixed cutouts require a rectangular base outline")
            x0, y0, x1, y1 = cut["rect_mm"]
            right, bottom = self.ox + self.w, self.oy + self.h
            if not (self.ox <= x0 < x1 <= right and self.oy <= y0 < y1 <= bottom
                    and (x0 == self.ox or y0 == self.oy or x1 == right or y1 == bottom)
                    and x1 - x0 < self.w and y1 - y0 < self.h):
                raise ValueError("fixed cutout must notch a board edge without spanning the board")
            self.cutouts.append(((x0, y0, x1, y1), -1, cut.get("why", "fixed edge recess")))
        self.round_lay = round_board.layout(d) if self.round else None
        if self.round:
            self.rcx, self.rcy = round_board.centre(d)
            self.rr = round_board.radius(d)
        anchors = product.anchor_hints(d)
        self.battery = product.battery_rect(d, self.ox, self.oy, self.w, self.h)
        self.cables: list[dict] = []      # cable plans from the product concept (notch, route, length)
        self.under: list[tuple] = []      # (what, owner item or -1, rect): room under the board that pins must leave free
        if self.battery:
            self.under.append(("the battery", -1, self.battery))
        self.heat = thermal.rules(d)

        idx = {}
        for p in d["parts"]:
            hint = p.get("place", {})
            if p["ref"] in anchors:  # the product concept decides the edge; the part's own hints the rest
                a = anchors[p["ref"]]
                hint = hint | {"edge": a["edge"]} | ({"antenna": a["antenna"]} if a["antenna"] else {}) \
                    | ({"reach_mm": a["reach_mm"]} if a.get("reach_mm") else {})
            # A part on the bottom ("side": "bottom") is its footprint mirrored, as seen from the top.
            below = p.get("side") == "bottom"
            it = Item(ref=p["ref"], fp=mirrored(load(p["footprint"])) if below else load(p["footprint"]),
                      pads=p.get("pads", {}))
            # leads that stick out under the board (not the 0.2-0.3 mm thermal vias in a module's pad)
            it.pierces = any(pd.kind == "thru_hole" and pd.drill >= 0.5 for pd in it.fp.pads)
            # Anything with a hole through the board (pins, pegs) takes its room on both faces.
            through = any(pd.drill > 0 for pd in it.fp.pads)
            it.sides = 3 if through else (2 if below else 1)
            if below:  # a face with room to spare can give the router more of it
                it.extra += prefs.get("bottom_extra_mm", 0.0)
            # "labels": "all" reserves a strip for every reference label; "not_passives" only for parts
            # other than resistors and capacitors (their labels go wherever there is room, else hidden);
            # "none" reserves nothing.
            mode = prefs.get("labels", "all")
            it.label = mode == "all" or (mode == "not_passives" and _kind(p) not in ("resistor", "capacitor"))
            it.heat_w = self.heat["sources"].get(p["ref"], {}).get("w", 0.0)
            if hint.get("fixed"):
                it.fixed = True
                it.x, it.y = p["at_mm"]
                it.rot = p.get("rot_deg", 0)
            if hint.get("rotations"):
                it.rotations = tuple(hint["rotations"])
            # Routing room grows with pin count: a 38-pad module needs escape channels a resistor
            # does not. `pin_room_mm` per pad, capped; plus any extra the backtracker asked for.
            n_pads = len({pd.number for pd in it.fp.pads if pd.number})
            pin_room = min(prefs.get("pin_room_cap_mm", 1.5), prefs.get("pin_room_mm", 0.04) * n_pads)
            it.extra += hint.get("extra_spacing_mm", 0.0) + (pin_room if n_pads > 3 else 0.0)
            # A footprint with its own "no tracks" area gets escape stubs that end outside its
            # courtyard; without room there, a neighbour sits on the stub ends and a pad goes unrouted.
            it.extra += it.fp.stub_room()
            if self.warm and "at_mm" in p and not it.fixed:
                it.start = (p["at_mm"][0], p["at_mm"][1], p.get("rot_deg", 0))
            mech = (load_model(p.get("mpn", "")) or {}).get("mechanical", {}).get("board_edge")
            if hint.get("edge") and not mech:
                # No mechanical data (e.g. a pin header): keep the part just inside that edge,
                # long axis parallel to it.
                it.soft_edge = hint["edge"]
                x0, y0, x1, y1 = it.fp.courtyard
                long_is_x = (x1 - x0) >= (y1 - y0)
                along_x = it.soft_edge in ("top", "bottom")
                if not hint.get("rotations"):
                    it.rotations = (0, 180) if long_is_x == along_x else (90, 270)
            elif hint.get("edge"):
                it.edge = hint["edge"]
                off, it.tab = edge_position(mech, hint)
                it.local_box = edge_box(it.fp, mech, off)
                it.rot = (_EDGE_ROT[it.edge] + _FACING_OFFSET[mech["facing"]]) % 360
                it.rotations = (it.rot,)
                if it.edge == "left":
                    it.x = self.ox + off
                elif it.edge == "right":
                    it.x = self.ox + self.w - off
                elif it.edge == "top":
                    it.y = self.oy + off
                else:
                    it.y = self.oy + self.h - off
                ant = (load_model(p.get("mpn", "")) or {}).get("mechanical", {}).get("antenna")
                if ant:
                    self._pin_antenna(len(self.items), it, ant, hint.get("antenna", "overhang"))
            idx[p["ref"]] = len(self.items)
            self.items.append(it)
        if self.round:
            self._pin_round(idx)
        else:
            self._pin_anchors(anchors)
            self._plan_tabs()
            self._plan_cables(idx)
            self._place_holes()

        # Nets for wirelength: (item index, pad number) members, pours skipped.
        nets: dict[str, list[tuple[int, str]]] = {}
        for i, it in enumerate(self.items):
            for pad, net in it.pads.items():
                if net not in pour_nets:
                    nets.setdefault(net, []).append((i, pad))
        self.nets = {n: m for n, m in nets.items() if len({i for i, _ in m}) > 1}
        self.part_nets = [set() for _ in self.items]
        for n, mem in self.nets.items():
            for i, _ in mem:
                self.part_nets[i].add(n)

        self.near: list[NearTerm] = []
        self._bind_requirements(idx, pour_nets)
        for p in d["parts"]:
            hint = p.get("place", {})
            if hint.get("near"):
                other = next(q for q in d["parts"] if q["ref"] == hint["near"])
                b_pad = hint.get("pin")
                a_pad = None
                if b_pad:  # measure pad to pad: this part's pad on the same net as the named pin
                    net = other.get("pads", {}).get(b_pad)
                    a_pad = next((k for k, v in p.get("pads", {}).items() if v == net), None)
                self.near.append(NearTerm(idx[p["ref"]], a_pad, idx[hint["near"]], b_pad,
                                          hint.get("max_mm", 5.0),
                                          f"{p['ref']} near {hint['near']}" + (f" pin {b_pad}" if b_pad else "")))
            away = hint.get("away")
            if away:  # {"from": ["U3", "U4"], "min_mm": 12}: keep clear of heat or noise sources
                for other in away["from"]:
                    self.near.append(NearTerm(idx[p["ref"]], None, idx[other], None, away["min_mm"],
                                              f"{p['ref']} away from {other}", away=True))
        # Heat: every sensitive part keeps its distance from every heat source (autoeda.checks.thermal).
        have = {(t.a, t.b) for t in self.near if t.away}
        for cold in self.heat["sensitive"]:
            for hot, src in self.heat["sources"].items():
                if cold != hot and cold in idx and hot in idx and (idx[cold], idx[hot]) not in have:
                    self.near.append(NearTerm(idx[cold], None, idx[hot], None, self.heat["keep_mm"],
                                              f"{cold} away from {hot} ({src['w']:.2f} W)", away=True))
        # Magnets: a fitted part with one (a speaker under the board) keeps inductors, and anything a
        # model marks `magnetic.sensitive`, off its axis by the distance its record gives.
        from autoeda.mech.product import magnets
        for mref, mx, my, keep in magnets(d):
            for p in d["parts"]:
                minds = (re.fullmatch(r"L\d+", p["ref"]) is not None
                         or ((load_model(p.get("mpn", "")) or {}).get("magnetic") or {}).get("sensitive"))
                if minds and p["ref"] in idx and not p.get("dnp"):
                    self.near.append(NearTerm(idx[p["ref"]], None, idx[p["ref"]], None, keep,
                                              f"{p['ref']} away from the magnet of {mref}", away=True, point=(mx, my)))
        self.part_near = [set() for _ in self.items]
        for k, t in enumerate(self.near):
            self.part_near[t.a].add(k)
            self.part_near[t.b].add(k)
        # Parts tied by a hard "within x mm" rule may use each other's label strip: the rule matters
        # more than where the label goes, and with a strip in the way a resistor often cannot reach a
        # pin on the top side of its IC at all. Each hard rule also has an owner, the part that moves
        # to satisfy it: the one with fewer pads (the capacitor, not the IC), or the hinted part.
        self._bound = [set() for _ in self.items]
        # A mounting hole and a part's label strip may share room too: the strip is only the first
        # place tried for the label, and a part pinned near a corner must not fail for it.
        for h, hole in enumerate(self.items):
            if hole.hole:
                for i in range(len(self.items)):
                    if i != h:
                        self._bound[i].add(h)
                        self._bound[h].add(i)
        self._owner = []
        for t in self.near:
            owner = -1
            if t.away:
                owner = t.b if self.items[t.a].fixed else t.a
            elif math.isfinite(t.max_mm):
                self._bound[t.a].add(t.b)
                self._bound[t.b].add(t.a)
                owner = t.b if len(self.items[t.b].fp.pads) < len(self.items[t.a].fp.pads) else t.a
                if self.items[owner].fixed:
                    owner = t.a + t.b - owner
            self._owner.append(owner)
        self._bound_of = [tuple(sorted(x)) for x in self._bound]
        # Per net: (item, {rotation: pad offset}) so wirelength needs no per-pad lookups.
        self._net_pts = {n: [(self.items[i], {}, i, pad) for i, pad in mem] for n, mem in self.nets.items()}
        self._grown: list[tuple] = []  # see _track(): boxes kept in step with the items while searching
        # Fixed order for sums: Python shuffles the order of string sets per process, and a sum taken
        # in another order differs in the last bit, which is enough to send a run down another path.
        self._nets_of = [tuple(sorted(x)) for x in self.part_nets]
        self._near_of = [tuple(sorted(x)) for x in self.part_near]
        # Differential-pair channels (design.routing.channels, autoeda.place.channels): a cost term,
        # a reserved corridor, and the channel's parts placed first. None when there are none, so a
        # design without channels is placed exactly as before.
        self.chan = None
        if channels.present(d):
            self.chan = channels.Planner(self)

    def _pin_antenna(self, i: int, it: Item, ant: dict, mode: str) -> None:
        """A module with a PCB antenna goes in the corner on its feed-point side (Espressif options
        3 and 4). In "cutout" mode the antenna stays inside the outline and the board is notched away
        under it and for `far_side_min_mm` past its far end."""
        if mode not in ("overhang", "cutout"):
            raise ValueError(f"{it.ref}: antenna mode must be 'overhang' or 'cutout', not {mode!r}")
        body = placed_box(it.fp, (0.0, 0.0), it.rot, local=it.local_box)
        area = placed_box(it.fp, (0.0, 0.0), it.rot, local=tuple(ant["area_local"]))
        fx, fy = rotate(*_LOCAL_DIR[ant["feed_side"]], it.rot)
        it.corner = _BOARD_DIR[(round(fx), round(fy))]
        gap = self.edge_clear  # courtyard to edge; the module itself ends up well inside the 2 mm limit
        if it.corner == "right":
            it.x = self.ox + self.w - gap - body[2]
        elif it.corner == "left":
            it.x = self.ox + gap - body[0]
        elif it.corner == "bottom":
            it.y = self.oy + self.h - gap - body[3]
        else:
            it.y = self.oy + gap - body[1]
        it.fixed = True

        def note_area():  # where the antenna ends up; mounting screws must keep their distance
            self.antennas.append((i, (it.x + area[0], it.y + area[1], it.x + area[2], it.y + area[3]),
                                  ant.get("metal_clear_mm", ant["cutout"]["far_side_min_mm"])))
        if mode == "overhang":
            note_area()
            return
        far = ant["cutout"]["far_side_min_mm"]
        tip = min(TIP_GAP_MM, ant["cutout"]["tip_max_mm"])
        e = it.edge
        if e == "top":
            it.y = self.oy + tip - area[1]
        elif e == "bottom":
            it.y = self.oy + self.h - tip - area[3]
        elif e == "left":
            it.x = self.ox + tip - area[0]
        else:
            it.x = self.ox + self.w - tip - area[2]
        ax0, ay0, ax1, ay1 = it.x + area[0], it.y + area[1], it.x + area[2], it.y + area[3]
        bx0, by0, bx1, by1 = it.x + body[0], it.y + body[1], it.x + body[2], it.y + body[3]
        if e in ("top", "bottom"):
            y0, y1 = (self.oy, by0) if e == "top" else (by1, self.oy + self.h)
            x0, x1 = (ax0 - far, self.ox + self.w) if it.corner == "right" else (self.ox, ax1 + far)
        else:
            x0, x1 = (self.ox, bx0) if e == "left" else (bx1, self.ox + self.w)
            y0, y1 = (ay0 - far, self.oy + self.h) if it.corner == "bottom" else (self.oy, ay1 + far)
        self.cutouts.append(((x0, y0, x1, y1), i, f"{it.ref} antenna"))
        note_area()

    def _pin_anchors(self, anchors: dict) -> None:
        """Fix the product concept's parts where it says: a fraction along one face, a given inset
        from that edge. Positions follow the outline, so they move with an automatic board size."""
        for i, it in enumerate(self.items):
            a = anchors.get(it.ref)
            if not a:
                continue
            it.anchor = a
            if it.fixed:  # an antenna module is already pinned to its corner; a hand-fixed part stays put
                continue
            edge = a["edge"]
            across = edge in ("top", "bottom")  # the edge runs along x
            if a["rot_deg"] is not None:
                it.rot = a["rot_deg"]
            elif not it.edge:
                it.rot = it.rotations[0]
            flush = it.edge is not None and a["inset_mm"] is None  # connector with a modelled edge position
            it.soft_edge = None
            it.x, it.y = (it.x, 0.0) if (flush and not across) else (0.0, it.y) if flush else (0.0, 0.0)
            self._box_cache.clear()
            rel = self.box(i) if not flush else placed_box(it.fp, (0.0, 0.0), it.rot, local=it.local_box)
            lo, hi = (rel[0], rel[2]) if across else (rel[1], rel[3])
            start, length = (self.ox, self.w) if across else (self.oy, self.h)
            if a.get("along_mm") is not None:  # a fixed distance from one end of the face
                centre = (start + a["along_mm"] if a["along_mm"] >= 0 else start + length + a["along_mm"]) + a["offset_mm"]
            else:
                centre = start + a["along"] * length + a["offset_mm"]
            centre = min(max(centre, start + self.edge_clear + (hi - lo) / 2), start + length - self.edge_clear - (hi - lo) / 2)
            pos = centre - (lo + hi) / 2
            if across:
                it.x = pos
            else:
                it.y = pos
            if not flush:
                # Never closer to the edge than this part's own clearance allows: backtracking may have
                # given it more, and a pinned part that breaks the edge rule would fail at every size.
                least = self.edge_clear + it.extra
                inset = max(a["inset_mm"], least) if a["inset_mm"] is not None else least + 1.0
                if edge == "top":
                    it.y = self.oy + inset - rel[1]
                elif edge == "bottom":
                    it.y = self.oy + self.h - inset - rel[3]
                elif edge == "left":
                    it.x = self.ox + inset - rel[0]
                else:
                    it.x = self.ox + self.w - inset - rel[2]
                it.edge = None
                it.local_box = None
            it.rotations = (it.rot,)
            it.fixed = True
        self._box_cache.clear()

    def _pin_round(self, idx: dict) -> None:
        """Round board: fix the concept's parts where autoeda.mech.round puts them, the screws on
        their circle, and keep everything out of the cable notches.

        A part may stand at any angle there. The search only knows upright boxes, so a part that is
        not at a right angle is covered by a patchwork of small upright boxes ("ghosts"), which keep
        the others off it; its own box shrinks to a point so the room in its corners stays usable."""
        lay = self.round_lay
        for ref, e in lay["parts"].items():
            i = idx[ref]
            it = self.items[i]
            it.x, it.y = e["at_mm"]
            it.rot = e["rot_deg"]
            it.rotations = (it.rot,)
            it.fixed = True
            it.edge = it.soft_edge = None
            it.anchor = {"face": e["face"], "why": e["why"], "clock": e["clock"]}
            it.group = ref
            if it.sides == 3:
                # A fixed part with pins or pegs through the board: on the far face only those take
                # room, so small parts may sit under its body. One box per hole stands in for them.
                it.sides = 1 if not any(p["ref"] == ref and p.get("side") == "bottom" for p in self.design["parts"]) else 2
                for k, pd in enumerate(pd for pd in it.fp.pads if pd.drill > 0):
                    px, py = place_point(pd.x, pd.y, (it.x, it.y), it.rot)
                    r = max(pd.w, pd.h, pd.drill) / 2 + 0.2
                    self.items.append(Item(ref=f"{ref}~pin{k}", fp=Footprint(name="ghost", pads=(), courtyard=(-r, -r, r, r)),
                                           pads={}, x=px, y=py, fixed=True, rotations=(0,), label=False, ghost=True,
                                           group=ref, sides=3 - it.sides))
            if abs(it.rot % 90) > 1e-6:
                it.local_box = (-0.01, -0.01, 0.01, 0.01)
                it.label = False
                for k, (x0, y0, x1, y1) in enumerate(round_board.cells(e["polygon"], 2.0)):
                    ghost_fp = Footprint(name="ghost", pads=(), courtyard=((x0 - x1) / 2, (y0 - y1) / 2, (x1 - x0) / 2, (y1 - y0) / 2))
                    self.items.append(Item(ref=f"{ref}~{k}", fp=ghost_fp, pads={}, x=(x0 + x1) / 2, y=(y0 + y1) / 2,
                                           fixed=True, rotations=(0,), label=False, ghost=True, group=ref,
                                           sides=it.sides))
        for n in lay["notches"]:
            owner = idx[n["to"]]
            for rect in round_board.cells(n["polygon"]):
                self.cutouts.append((rect, owner, f"{n['to']} cable notch"))
            self.cables.append({"name": n["cable"] or f"cable to {n['to']}", "to": n["to"], "notch_mm": None,
                                "path_mm": [], "lead_mm": None})
        if lay["holes"]:
            fp = load(mounting.SCREWS[lay["holes"][0]["screw"]]["footprint"])
            self.boss_mm = lay["holes"][0]["boss_mm"]
            self.holes_wanted = len(lay["holes"])
            for h in lay["holes"]:
                self.items.append(Item(ref=h["ref"], fp=fp, pads={}, x=h["at_mm"][0], y=h["at_mm"][1], fixed=True,
                                       hole=True, corner=f"{h['clock']:g} o'clock", pierces=True, sides=3))
        self._box_cache.clear()

    def _plan_tabs(self) -> None:
        """A tab on the outline under every edge connector that has to reach further out than it may
        overhang: as wide as the connector's courtyard, from the edge outwards."""
        for i, it in enumerate(self.items):
            if not (it.tab and it.edge):
                continue
            x0, y0, x1, y1 = placed_box(it.fp, (it.x, it.y), it.rot)
            rect = {"top": (x0, self.oy - it.tab, x1, self.oy), "bottom": (x0, self.oy + self.h, x1, self.oy + self.h + it.tab),
                    "left": (self.ox - it.tab, y0, self.ox, y1), "right": (self.ox + self.w, y0, self.ox + self.w + it.tab, y1)}[it.edge]
            self.tabs.append((rect, i, f"{it.ref} carried out to the outside of the enclosure"))

    def _plan_cables(self, idx: dict) -> None:
        """Cables of the product concept. One that passes under the board "through": "notch" gets a
        notch cut into the edge in front of its connector, as wide as the plug and as deep as the
        plug's tail plus the wires' bend, so the wires drop straight down and nothing lies on top
        of the board. From a battery under the board the route to the cell's lead end is planned
        too: along the edge, then in to the cell. Pins and screws are kept off that strip, and the
        lead length the cell needs is reported."""
        prod = self.design.get("product") or {}
        parts = {p["ref"]: p for p in self.design["parts"]}
        edge_of = product.faces(self.design) if prod else {}
        for c in prod.get("cables", []):
            i = idx.get(c.get("to"))
            if i is None:
                continue
            it = self.items[i]
            plan = {"name": c.get("name", f"cable to {it.ref}"), "to": it.ref, "notch_mm": None, "path_mm": [],
                    "lead_mm": None}
            self.cables.append(plan)
            if c.get("through") != "notch":
                continue
            mech = (load_model(parts[it.ref].get("mpn", "")) or {}).get("mechanical", {}).get("board_edge") or {}
            if not (it.edge and it.fixed and "origin_to_mouth_mm" in mech):
                raise ValueError(f"cable '{plan['name']}': {it.ref} needs a fixed edge position and a model with "
                                 "mechanical.board_edge.origin_to_mouth_mm to get a notch")
            pins = [pd for pd in it.fp.pads if pd.number]
            half = (mech.get("plug", {}).get("width_mm", 6.0) + 1.0) / 2
            mouth, off, facing = mech["origin_to_mouth_mm"], mech["origin_to_edge_mm"], mech["facing"]
            if facing[1] == "y":
                ax = sum(pd.x for pd in pins) / len(pins)
                local = (ax - half, mouth, ax + half, off) if facing[0] == "+" else (ax - half, -off, ax + half, -mouth)
            else:
                ay = sum(pd.y for pd in pins) / len(pins)
                local = (mouth, ay - half, off, ay + half) if facing[0] == "+" else (-off, ay - half, -mouth, ay + half)
            x0, y0, x1, y1 = placed_box(it.fp, (it.x, it.y), it.rot, local=local)
            # the notch is open to the edge: put its outer side exactly on the outline
            x0 = self.ox if abs(x0 - self.ox) < 1e-3 else x0
            y0 = self.oy if abs(y0 - self.oy) < 1e-3 else y0
            x1 = self.ox + self.w if abs(x1 - self.ox - self.w) < 1e-3 else x1
            y1 = self.oy + self.h if abs(y1 - self.oy - self.h) < 1e-3 else y1
            notch = (x0, y0, x1, y1)
            self.cutouts.append((notch, i, f"{it.ref} cable notch"))
            plan["notch_mm"] = notch
            if c.get("from") != "battery" or not self.battery:
                continue
            bx0, by0, bx1, by1 = self.battery
            sx, sy = (x0 + x1) / 2, (y0 + y1) / 2
            lead_edge = edge_of[(prod.get("battery") or {}).get("leads", "back")]
            if lead_edge in ("top", "bottom"):
                ex, ey = min(max(sx, bx0 + 3.0), bx1 - 3.0), (by0 if lead_edge == "top" else by1)
            else:
                ex, ey = (bx0 if lead_edge == "left" else bx1), min(max(sy, by0 + 3.0), by1 - 3.0)
            corner = (sx, ey) if it.edge in ("left", "right") else (ex, sy)  # along the edge first, then in
            path = [(sx, sy), corner, (ex, ey)]
            plan["path_mm"] = path
            run = sum(abs(a[0] - b[0]) + abs(a[1] - b[1]) for a, b in zip(path, path[1:]))
            # plus the way down through the notch and the plug's tail: board, half the cell, tail, a bend
            plan["lead_mm"] = round(run + self.design["board"].get("thickness_mm", 1.6)
                                    + mech.get("plug", {}).get("tail_mm", 2.0) + 6.0, 1)
            for a, b in zip(path, path[1:]):
                strip = (min(a[0], b[0]) - 2.0, min(a[1], b[1]) - 2.0, max(a[0], b[0]) + 2.0, max(a[1], b[1]) + 2.0)
                self.under.append((f"the {plan['name']}", i, strip))

    def _pins(self, i: int, margin: float = 1.0) -> list[tuple]:
        """What part i pushes through the board, as boxes: each through-hole pin with `margin`
        around it, or a mounting hole's whole keep-out. A connector's plastic body may overhang a
        cell in plan view; its pins may not."""
        it = self.items[i]
        if it.hole:  # the enclosure's post under the hole, with a little air around it
            r = self.boss_mm / 2 + 0.5
            return [(it.x - r, it.y - r, it.x + r, it.y + r)]
        out = []
        for pd in it.fp.pads:
            if pd.kind == "thru_hole" and pd.drill >= 0.5:
                x, y = place_point(pd.x, pd.y, (it.x, it.y), it.rot)
                r = max(pd.w, pd.h) / 2 + margin
                out.append((x - r, y - r, x + r, y + r))
        return out

    def _place_holes(self) -> None:
        """Mounting holes become fixed items in the free corners, so every part keeps clear of them."""
        m = self.design["board"].get("mounting")
        if not m:
            return
        sp = mounting.spec(m, self.edge_clear)
        fp = load(sp["footprint"])
        r, g, ec = sp["courtyard_r_mm"], self.spacing / 2, self.edge_clear
        self.boss_mm = sp["boss_mm"]
        taken = {it.ref for it in self.items}
        pts = mounting.corner_points((self.ox, self.oy), (self.w, self.h), sp["edge_mm"], sp["corners"])
        self.holes_wanted = m.get("min_holes", min(3, len(pts)))

        def hits(a, b, grow):
            return min(a[2] + grow, b[2]) > max(a[0] - grow, b[0]) and min(a[3] + grow, b[3]) > max(a[1] - grow, b[1])

        def blocked(x: float, y: float) -> str | None:
            box = (x - r, y - r, x + r, y + r)
            lim = min(ec, sp["edge_mm"] - r)   # as near the edge as the corner screws themselves
            if x - r < self.ox + lim - 1e-6 or x + r > self.ox + self.w - lim + 1e-6 or \
                    y - r < self.oy + lim - 1e-6 or y + r > self.oy + self.h - lim + 1e-6:
                return "too near the edge"
            for rect, _, reason in self.cutouts:
                if hits(box, rect, ec):
                    return f"the outline is cut away there ({reason})"
            for j, it in enumerate(self.items):
                if it.fixed and not it.hole and hits(box, self.box(j, g + it.extra, False), g - 1e-6):
                    return f"{it.ref} is fixed there"
                if it.hole and math.hypot(it.x - x, it.y - y) < 2 * r + self.spacing:
                    return f"screw {it.ref} is there"
            for j, (ax0, ay0, ax1, ay1), clear in self.antennas:
                gap = math.hypot(max(ax0 - x, 0.0, x - ax1), max(ay0 - y, 0.0, y - ay1)) - sp["keepout_mm"] / 2
                if gap < clear:
                    return f"a metal screw would sit {gap:.1f} mm from {self.items[j].ref}'s antenna (needs {clear:g})"
            return None

        slide = float(m.get("slide_mm", 0.0))
        for corner, (x, y) in pts.items():
            ref = mounting.ref_for(corner)
            if ref in taken:
                raise ValueError(f"{ref} is already a part; mounting holes are named H1..H4")
            why = blocked(x, y)
            moved = None
            if why and slide > 0:
                # opt-in (board.mounting.slide_mm): the nearest free spot along either of the corner's edges
                sx = 1.0 if "left" in corner else -1.0
                sy = 1.0 if "top" in corner else -1.0
                d = 0.5
                while moved is None and d <= slide + 1e-9:
                    for edge, (dx, dy) in ((("top" if sy > 0 else "bottom"), (sx * d, 0.0)), (("left" if sx > 0 else "right"), (0.0, sy * d))):
                        if blocked(x + dx, y + dy) is None:
                            moved = {"moved_mm": d, "along": edge, "why_moved": why}
                            x, y = x + dx, y + dy
                            break
                    d += 0.5
            if why and not moved:
                self.holes_skipped.append({"corner": corner, "why": why} | (
                    {"slide_mm": slide, "note": f"no free spot within {slide:g} mm along its edges"} if slide > 0 else {}))
                continue
            self.items.append(Item(ref=ref, fp=fp, pads={}, x=x, y=y, fixed=True, hole=True, corner=corner,
                                   pierces=True))
            if moved:
                self.holes_moved[ref] = moved
        # Further screws at fixed spots (board.mounting.extra), e.g. a support autoeda.mech.supports proposed.
        for k, e in enumerate(m.get("extra", [])):
            ref = e.get("ref", f"H{5 + k}")
            if ref in taken:
                raise ValueError(f"board.mounting.extra: {ref} is already a part")
            x, y = e["at_mm"]
            why = blocked(x, y)
            if why:
                self.holes_skipped.append({"corner": f"extra {ref}", "why": why, "at_mm": [x, y]})
                continue
            self.items.append(Item(ref=ref, fp=fp, pads={}, x=x, y=y, fixed=True, hole=True,
                                   corner=e.get("why", "extra"), pierces=True))

    # -- requirements from part models -----------------------------------------------------
    def _bind_requirements(self, idx: dict, pour_nets: set) -> None:
        parts = self.design["parts"]
        ground = {n for n, m in self.design.get("nets", {}).items() if m.get("voltage") == 0} | pour_nets
        used: set[str] = set()
        for p in parts:
            model = load_model(p.get("mpn", ""))
            for req in (model or {}).get("requires", []):
                net = p.get("pads", {}).get(req.get("pin"))
                if not net or req["kind"] not in ("cap_to_ground", "resistor_to_ground"):
                    continue
                want = "capacitor" if req["kind"] == "cap_to_ground" else "resistor"
                cands = [q for q in parts if _kind(q) == want and q["ref"] not in used
                         and net in q.get("pads", {}).values()
                         and any(v in ground for v in q["pads"].values())]
                if want == "capacitor":
                    # only capacitors big enough count; the smallest sufficient one is the local bypass
                    vals = {q["ref"]: parse(q.get("value", "").rstrip("F") + "F", "F") or 0.0 for q in cands}
                    cands = sorted((q for q in cands if vals[q["ref"]] >= req.get("min_f", 0) * 0.999),
                                   key=lambda q: vals[q["ref"]])
                if not cands:
                    continue
                # Explicit local bypass assignments take precedence over BOM
                # order. Don't consume another IC's dedicated capacitor first.
                def priority(q):
                    hint = q.get("place", {})
                    if hint.get("near") == p["ref"] and str(hint.get("pin")) == str(req["pin"]):
                        return 0
                    return 2 if hint.get("near") else 1
                q = min(cands, key=priority)
                used.add(q["ref"])
                q_pad = next(k for k, v in q["pads"].items() if v == net)
                # Only a distance the datasheet states is a hard limit; otherwise it is a soft pull
                # (e.g. USB-C CC pull-downs carry DC and can sit anywhere sensible).
                self.near.append(NearTerm(idx[p["ref"]], req["pin"], idx[q["ref"]], q_pad,
                                          req.get("max_dist_mm", float("inf")),
                                          f"{q['ref']} at {p['ref']} pin {req['pin']}"))

    # -- geometry --------------------------------------------------------------------------
    def pad_xy(self, i: int, pad: str) -> tuple[float, float]:
        it = self.items[i]
        key = (i, pad, it.rot)
        off = self._pad_cache.get(key)
        if off is None:
            pads = it.fp.pads_named(pad)
            px, py = (pads[0].x, pads[0].y) if pads else (0.0, 0.0)
            off = place_point(px, py, (0.0, 0.0), it.rot)
            self._pad_cache[key] = off
        return it.x + off[0], it.y + off[1]

    def box(self, i: int, grow: float = 0.0, label: bool = True):
        it = self.items[i]
        key = (i, it.rot, label)
        rel = self._box_cache.get(key)
        if rel is None:
            rel = placed_box(it.fp, (0.0, 0.0), it.rot, local=it.local_box)
            if label and self.label_h and not it.hole and it.label:
                # Strip above the part for its label; at least as wide as the text (a 1 mm KiCad label
                # is ~1.1 mm per character), which matters for rotated passives with narrow tops.
                half = max((rel[2] - rel[0]) / 2, (1.1 * len(it.ref) + 0.1) / 2)
                cx = (rel[0] + rel[2]) / 2
                rel = (min(rel[0], cx - half), rel[1] - self.label_h, max(rel[2], cx + half), rel[3])
            self._box_cache[key] = rel
        return (it.x + rel[0] - grow, it.y + rel[1] - grow, it.x + rel[2] + grow, it.y + rel[3] + grow)

    # -- cost terms ------------------------------------------------------------------------
    def net_cost(self, net: str) -> float:
        x0 = y0 = math.inf
        x1 = y1 = -math.inf
        for it, offs, i, pad in self._net_pts[net]:
            off = offs.get(it.rot)
            if off is None:
                self.pad_xy(i, pad)
                off = offs[it.rot] = self._pad_cache[(i, pad, it.rot)]
            x, y = it.x + off[0], it.y + off[1]
            if x < x0:
                x0 = x
            if x > x1:
                x1 = x
            if y < y0:
                y0 = y
            if y > y1:
                y1 = y
        return (x1 - x0) + (y1 - y0)

    def near_dist(self, t: NearTerm) -> float:
        if t.point is not None:
            # from a fixed spot (the axis of a speaker's magnet under the board) to the part's centre: the
            # rule is about the coil, which sits in the middle of an inductor. (Measured to the courtyard's
            # edge it asked 1 to 2 mm more of a crowded board, and the placement missed four rules by hairs.)
            return math.hypot(self.items[t.a].x - t.point[0], self.items[t.a].y - t.point[1])
        if t.away and not (t.a_pad or t.b_pad):
            # "keep away" means clearance between the parts, not between centres: a sensor 12 mm from
            # a 25 mm module's centre would still touch the module.
            pa, pb = self.box(t.a, label=False), self.box(t.b, label=False)
            gx = max(0.0, max(pa[0], pb[0]) - min(pa[2], pb[2]))
            gy = max(0.0, max(pa[1], pb[1]) - min(pa[3], pb[3]))
            return math.hypot(gx, gy)
        a = self.pad_xy(t.a, t.a_pad) if t.a_pad else (self.items[t.a].x, self.items[t.a].y)
        b = self.pad_xy(t.b, t.b_pad) if t.b_pad else (self.items[t.b].x, self.items[t.b].y)
        return math.hypot(a[0] - b[0], a[1] - b[1])

    def near_cost(self, k: int) -> float:
        t = self.near[k]
        d = self.near_dist(t)
        pull = 0.0 if t.away else W_PULL * d
        return pull + self.pen * W_NEAR * t.excess(d) ** 2

    def violation(self, parts: set[int]) -> float:
        """Raw size of every hard-rule breach touching these parts (0 = legal)."""
        nears = set().union(*(self.part_near[i] for i in parts)) if parts else set()
        v = sum(self.near[k].excess(self.near_dist(self.near[k])) for k in nears)
        pairs = {(min(i, j), max(i, j)) for i in parts for j in range(len(self.items)) if j != i}
        v += sum(self.overlap(i, j) for i, j in pairs)
        v += sum(self.outside(i) for i in parts)
        if self.chan:
            v += self.chan.breach(parts)
        return v

    def overlap(self, i: int, j: int) -> float:
        a, b = self.items[i], self.items[j]
        if not a.sides & b.sides:            # one on top, one underneath
            return 0.0
        if a.group and a.group == b.group:   # a part and the boxes that stand in for it
            return 0.0
        if self.round and a.fixed and b.fixed:
            return 0.0  # the concept's own parts were checked against each other in their true shapes
        g = self.spacing / 2
        label = j not in self._bound[i]
        a = self.box(i, g + self.items[i].extra, label)
        b = self.box(j, g + self.items[j].extra, label)
        dx = min(a[2], b[2]) - max(a[0], b[0])
        dy = min(a[3], b[3]) - max(a[1], b[1])
        return dx * dy if dx > 0 and dy > 0 else 0.0

    def outside(self, i: int) -> float:
        it = self.items[i]
        x0, y0, x1, y1 = self.box(i)
        ec = self.edge_clear + it.extra
        lo_x, lo_y = self.ox + ec, self.oy + ec
        hi_x, hi_y = self.ox + self.w - ec, self.oy + self.h - ec
        over = 0.0
        pinned = () if it.hole else (it.edge, it.corner)
        if self.round:
            if it.fixed:
                return 0.0  # placed by the concept, which answers for its own parts
            reach = self.rr - ec
            for px, py in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)):  # every corner inside the circle
                over += max(0.0, math.hypot(px - self.rcx, py - self.rcy) - reach)
        else:
            if "left" not in pinned:
                over += max(0.0, lo_x - x0)
            if "right" not in pinned:
                over += max(0.0, x1 - hi_x)
            if "top" not in pinned:
                over += max(0.0, lo_y - y0)
            if "bottom" not in pinned:
                over += max(0.0, y1 - hi_y)
        for (cx0, cy0, cx1, cy1), owner, _ in self.cutouts:  # notches in the outline are off-board too
            if owner == i:
                continue
            dx = min(x1 + ec, cx1) - max(x0 - ec, cx0)
            dy = min(y1 + ec, cy1) - max(y0 - ec, cy0)
            if dx > 0 and dy > 0:
                over += min(dx, dy)
        for (cx0, cy0, cx1, cy1), owner in self.copper_keepouts:
            if owner != it.ref:
                dx = min(x1 + ec, cx1) - max(x0 - ec, cx0)
                dy = min(y1 + ec, cy1) - max(y0 - ec, cy0)
                over += max(0, min(dx, dy))
        if self.under and it.pierces:  # pins and screws come through the board: not over the cell or its lead
            for _, owner, (bx0, by0, bx1, by1) in self.under:
                # a lead starts beside its own connector: there only the bare pins count
                for px0, py0, px1, py1 in self._pins(i, 0.0 if owner == i else 1.0):
                    dx, dy = min(px1, bx1) - max(px0, bx0), min(py1, by1) - max(py0, by0)
                    if dx > 0 and dy > 0:
                        over += min(dx, dy)
        if self.battery and it.heat_w >= self.heat["battery_w"]:  # a strong heat source: not on the cell
            g = self.heat["battery_margin_mm"]
            bx0, by0, bx1, by1 = self.battery
            px0, py0, px1, py1 = self.box(i, label=False)
            dx, dy = min(px1, bx1 + g) - max(px0, bx0 - g), min(py1, by1 + g) - max(py0, by0 - g)
            if dx > 0 and dy > 0:
                over += min(dx, dy)
        cost = over * max(1.0, (x1 - x0) + (y1 - y0))
        if it.soft_edge:
            # Aim for a 1 mm band between courtyard and edge: close enough to reach, but leaving room
            # for the ground pour to wrap the pads (otherwise thermal reliefs starve on the edge side).
            gap = {"left": x0 - lo_x, "right": hi_x - x1, "top": y0 - lo_y, "bottom": hi_y - y1}[it.soft_edge]
            cost += (W_NEAR / W_OUTSIDE) * (max(0.0, gap - 1.5) ** 2 + max(0.0, 0.8 - gap) ** 2)
        return cost

    def local_cost(self, parts: set[int]) -> float:
        nets = sorted(set().union(*(self.part_nets[i] for i in parts)))
        nears = sorted(set().union(*(self.part_near[i] for i in parts)))
        c = sum(self.net_cost(n) for n in nets) + sum(self.near_cost(k) for k in nears)
        pairs = sorted({(min(i, j), max(i, j)) for i in parts for j in range(len(self.items)) if j != i})
        c += self.pen * W_OVERLAP * sum(self.overlap(i, j) for i, j in pairs)
        c += self.pen * W_OUTSIDE * sum(self.outside(i) for i in sorted(parts))
        if self.w_compact:
            c += self.w_compact * self.spread()
        if self.chan:
            c += self.chan.cost(parts)
        return c

    # -- search kernel -----------------------------------------------------------------------
    # The annealer evaluates the cost of one part hundreds of thousands of times. Asking for every
    # other part's box again each time was 95% of the run, so while searching the boxes are kept in
    # lists and only the moved part's entry is refreshed (_sync). The plain methods above stay the
    # reference; tests check both give the same numbers.
    def _track(self) -> None:
        n = len(self.items)
        g = self.spacing / 2
        self._grown = [self.box(i, g + self.items[i].extra) for i in range(n)]
        self._bare = [self.box(i, g + self.items[i].extra, False) for i in range(n)]  # no label strip
        self._sides = [it.sides for it in self.items]
        self._two_faces = any(s != 1 for s in self._sides)
        self._slot = [-1] * n  # index into the spread lists, for parts that count towards spread
        self._sx0, self._sy0, self._sx1, self._sy1 = [], [], [], []
        for i, it in enumerate(self.items):
            if not it.edge and not it.hole:
                self._slot[i] = len(self._sx0)
                b = self.box(i)
                self._sx0.append(b[0])
                self._sy0.append(b[1])
                self._sx1.append(b[2])
                self._sy1.append(b[3])

    def _sync(self, i: int) -> None:
        """Refresh the tracked boxes of part i after it moved or turned."""
        it = self.items[i]
        rel = self._box_cache.get((i, it.rot, True))
        if rel is None:
            self.box(i)
            self.box(i, label=False)
            rel = self._box_cache[(i, it.rot, True)]
        x, y = it.x, it.y
        g = self.spacing / 2 + it.extra
        self._grown[i] = (x + rel[0] - g, y + rel[1] - g, x + rel[2] + g, y + rel[3] + g)
        raw = self._box_cache[(i, it.rot, False)]
        self._bare[i] = (x + raw[0] - g, y + raw[1] - g, x + raw[2] + g, y + raw[3] + g)
        k = self._slot[i]
        if k >= 0:
            self._sx0[k] = x + rel[0]
            self._sy0[k] = y + rel[1]
            self._sx1[k] = x + rel[2]
            self._sy1[k] = y + rel[3]

    def _overlap_row(self, i: int) -> float:
        """Summed overlap of part i with every other part (tracked boxes)."""
        ax0, ay0, ax1, ay1 = self._grown[i]
        s = 0.0
        if self._two_faces:  # parts on the other face do not count
            mine = self._sides[i]
            for (bx0, by0, bx1, by1), theirs in zip(self._grown, self._sides):
                if mine & theirs:
                    dx = (ax1 if ax1 < bx1 else bx1) - (ax0 if ax0 > bx0 else bx0)
                    if dx > 0.0:
                        dy = (ay1 if ay1 < by1 else by1) - (ay0 if ay0 > by0 else by0)
                        if dy > 0.0:
                            s += dx * dy
        else:
            for bx0, by0, bx1, by1 in self._grown:
                dx = (ax1 if ax1 < bx1 else bx1) - (ax0 if ax0 > bx0 else bx0)
                if dx > 0.0:
                    dy = (ay1 if ay1 < by1 else by1) - (ay0 if ay0 > by0 else by0)
                    if dy > 0.0:
                        s += dx * dy
        s -= (ax1 - ax0) * (ay1 - ay0)  # the loop counted the part against itself
        for j in self._bound_of[i]:  # bound pairs are measured without their label strips
            if self._sides[i] & self._sides[j]:
                s += _ov(self._bare[i], self._bare[j]) - _ov(self._grown[i], self._grown[j])
        return s

    def _cost(self, i: int, j: int = -1) -> float:
        """local_cost({i}) or local_cost({i, j}) from the tracked boxes."""
        if j < 0:
            nets, nears = self._nets_of[i], self._near_of[i]
            over = self._overlap_row(i)
            out = self.outside(i)
        else:
            nets = sorted(self.part_nets[i] | self.part_nets[j])
            nears = sorted(self.part_near[i] | self.part_near[j])
            over = self._overlap_row(i) + self._overlap_row(j) - self.overlap(i, j)
            out = self.outside(i) + self.outside(j)
        c = 0.0
        for n in nets:
            c += self.net_cost(n)
        for k in nears:
            c += self.near_cost(k)
        c += self.pen * (W_OVERLAP * over + W_OUTSIDE * out)
        if self.w_compact and self._sx0:
            c += self.w_compact * ((max(self._sx1) - min(self._sx0)) + (max(self._sy1) - min(self._sy0)))
        if self.chan:
            c += self.chan.cost((i,) if j < 0 else (i, j))
        return c

    def _breach(self, i: int) -> float:
        """violation({i}) from the tracked boxes."""
        v = self._overlap_row(i) + self.outside(i)
        for k in self._near_of[i]:
            t = self.near[k]
            v += t.excess(self.near_dist(t))
        if self.chan:
            v += self.chan.breach((i,))
        return v

    def spread(self) -> float:
        """Width + height of the box around all non-edge parts (edge connectors are pinned anyway)."""
        boxes = [self.box(i) for i, it in enumerate(self.items) if not it.edge and not it.hole]
        if not boxes:
            return 0.0
        return (max(b[2] for b in boxes) - min(b[0] for b in boxes)) + \
               (max(b[3] for b in boxes) - min(b[1] for b in boxes))

    def total(self) -> float:
        return self.local_cost(set(range(len(self.items))))

    # -- search ----------------------------------------------------------------------------
    def _initial(self) -> None:
        cx, cy = self.ox + self.w / 2, self.oy + self.h / 2
        for it in self.items:
            if it.fixed:
                continue
            if it.start is not None:  # warm start; edge connectors keep their edge coordinate
                sx, sy, srot = it.start
                if it.edge in ("left", "right"):
                    it.y = sy
                elif it.edge in ("top", "bottom"):
                    it.x = sx
                else:
                    it.x, it.y = sx, sy
                    it.rot = srot if srot in it.rotations else it.rotations[0]
                continue
            if it.edge in ("left", "right"):
                it.y = cy
            elif it.edge in ("top", "bottom"):
                it.x = cx
            else:
                it.x = cx + self.rng.uniform(-self.w / 4, self.w / 4)
                it.y = cy + self.rng.uniform(-self.h / 4, self.h / 4)
                it.rot = self.rng.choice(it.rotations)

    def _move(self, i: int, step: float) -> None:
        it = self.items[i]
        r = self.rng.random()
        if r < 0.2 and len(it.rotations) > 1:
            it.rot = self.rng.choice(it.rotations)
            return
        if self.chan and i in self.chan.parts:  # seeded channel parts are refined, not thrown about
            step = min(step, channels.REFINE_STEP_MM)
        dx, dy = self.rng.gauss(0, step), self.rng.gauss(0, step)
        if it.edge in ("left", "right"):
            dx = 0.0
        if it.edge in ("top", "bottom"):
            dy = 0.0
        it.x += dx
        it.y += dy

    def anneal(self, iterations: int = 40000, t0: float | None = None, t1: float = 0.005) -> None:
        self._initial()
        if self.chan:  # the channel's parts first (and held there with placement.channels.hold)
            self.chan.seed()
        movable = [i for i, it in enumerate(self.items) if not it.fixed]
        if not movable:
            return
        warm = any(it.start is not None for it in self.items)
        # A warm start refines an existing layout: cooler, with smaller moves, so it is not scrambled.
        t0 = t0 if t0 is not None else (1.5 if warm else 8.0)
        step_scale = 0.12 if warm else 0.35
        span = max(self.w, self.h)
        self._track()
        for k in range(iterations):
            frac = k / iterations
            temp = t0 * (t1 / t0) ** frac
            step = max(0.1, step_scale * span * (temp / t0) ** 0.5)
            # Rising penalties: early on the search may pass through overlaps; by the end it may not.
            self.pen = 1.0 + 29.0 * frac * frac
            if self.rng.random() < 0.08 and len(movable) > 1:
                i, j = self.rng.sample(movable, 2)
                a, b = self.items[i], self.items[j]
                if a.edge or b.edge or (self.chan and (i in self.chan.parts or j in self.chan.parts)):
                    continue
                before = self._cost(i, j)
                a.x, b.x, a.y, b.y = b.x, a.x, b.y, a.y
                self._sync(i)
                self._sync(j)
                after = self._cost(i, j)
                if after > before and self.rng.random() >= math.exp((before - after) / temp):
                    a.x, b.x, a.y, b.y = b.x, a.x, b.y, a.y
                    self._sync(i)
                    self._sync(j)
                continue
            i = self.rng.choice(movable)
            it = self.items[i]
            saved = (it.x, it.y, it.rot)
            before = self._cost(i)
            self._move(i, step)
            self._sync(i)
            after = self._cost(i)
            if after > before and self.rng.random() >= math.exp((before - after) / temp):
                it.x, it.y, it.rot = saved
                self._sync(i)
        self.legalize()
        if self.chan:
            self.chan.polish()
        self._snap()

    def _own_breach(self, i: int, firm_only: bool = False) -> float:
        """What part i itself has to fix: the outline, overlaps, and the distance rules it owns.

        With firm_only, overlaps with loose parts are left out: those can be moved out of the way."""
        v = self.outside(i)
        if self.chan:
            v += self.chan.reserve(i)  # its own place in a corridor; a channel part does not answer for others
        for k in self._owned[i]:
            t = self.near[k]
            v += t.excess(self.near_dist(t))
        if not firm_only:
            return v + self._overlap_row(i)
        for j in self._firm:
            if j != i and self._sides[i] & self._sides[j]:
                bare = j in self._bound[i]
                v += _ov((self._bare if bare else self._grown)[i], (self._bare if bare else self._grown)[j])
        return v

    def _relocate(self, i: int, budget: int, evict: bool) -> tuple[bool, int]:
        """Move part i to the nearest spot where it breaks no rule.

        A part with a broken "near" rule looks around the pin it must reach; any other part looks
        around where it is. With `evict`, if every legal spot is taken by loose parts it takes the
        nearest one anyway, and the parts it lands on are moved in their turn.
        Returns (moved, candidate spots looked at)."""
        it = self.items[i]
        home = (it.x, it.y, it.rot)
        b = self._bare[i]
        reach = math.hypot(b[2] - b[0], b[3] - b[1]) / 2 + 1.0
        searches = []
        for k in self._owned[i]:
            t = self.near[k]
            if not t.away and not it.edge and t.excess(self.near_dist(t)) > 1e-9:
                other, pad = (t.b, t.b_pad) if t.a == i else (t.a, t.a_pad)
                at = self.pad_xy(other, pad) if pad else (self.items[other].x, self.items[other].y)
                searches.append((at, t.max_mm + reach))
        searches = searches or [(home[:2], 1e9)]
        rots = [it.rot] + [r for r in it.rotations if r != it.rot]
        lo_x, lo_y, hi_x, hi_y = self.ox, self.oy, self.ox + self.w, self.oy + self.h
        used = 0
        for firm_only in ((False, True) if evict else (False,)):
            for (ax, ay), radius in searches:
                for dx, dy in SPIRAL:
                    if dx * dx + dy * dy > radius * radius or used >= budget:
                        break
                    if (dx and it.edge in ("left", "right")) or (dy and it.edge in ("top", "bottom")):
                        continue
                    x, y = ax + dx, ay + dy
                    if not (lo_x <= x <= hi_x and lo_y <= y <= hi_y):
                        continue
                    for rot in rots:
                        used += 1
                        it.x, it.y, it.rot = x, y, rot
                        self._sync(i)
                        if self._own_breach(i, firm_only) <= 1e-9:
                            return True, used
        it.x, it.y, it.rot = home
        self._sync(i)
        return False, used

    def repair(self, passes: int = 8) -> None:
        """Fix the few breaches annealing tends to leave (a resistor 0.3 mm too far from its pin, a
        button not quite at its edge) by moving each offending part to its nearest legal spot.

        Parts that lead others go first (a sensor before its bypass capacitor, which then follows),
        then parts bound by rules, then loose parts, which only ever move into free room."""
        n = len(self.items)
        movable = [i for i, it in enumerate(self.items) if not it.fixed]
        self._owned = [tuple(k for k in self._near_of[i] if self._owner[k] == i) for i in range(n)]
        leads = {j for k, t in enumerate(self.near) if self._owner[k] >= 0 and not t.away
                 for j in (t.a, t.b) if j != self._owner[k]}
        special = {i for i in movable if self._owned[i] or i in leads or self.items[i].edge
                   or self.items[i].soft_edge}
        self._firm = [j for j in range(n) if self.items[j].fixed or j in special]
        budget = REPAIR_BUDGET

        def size(i):
            g = self._grown[i]
            return (g[2] - g[0]) * (g[3] - g[1])

        for _ in range(passes):
            bad = [i for i in movable if self._own_breach(i) > 1e-9]
            if not bad or len(bad) > 12 or budget <= 0:  # more than a dozen: not a layout worth repairing
                return
            moved = False
            for i in sorted(bad, key=lambda i: (i not in special, i not in leads, -size(i), i)):
                if self._own_breach(i) <= 1e-9:
                    continue
                ok, used = self._relocate(i, budget, evict=i in special)
                budget -= used
                moved = moved or ok
            if not moved:
                return

    def legalize(self, rounds: int = 300) -> None:
        """Clear leftover breaches: small greedy nudges first, then repair() for what is left."""
        self._nudge(rounds)
        self.repair()

    def _nudge(self, rounds: int) -> None:
        """Small greedy moves, judged on violation alone."""
        movable = [i for i, it in enumerate(self.items) if not it.fixed]
        steps = (0.4, 0.2, 0.1, 0.05)
        dirs = [(1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)]
        self._track()
        for _ in range(rounds):
            bad = [i for i in movable if self._breach(i) > 1e-9]
            if not bad:
                return
            improved = False
            for i in bad:
                it = self.items[i]
                base = self._breach(i)
                home = (it.x, it.y)
                best = None
                for s in steps:
                    for dx, dy in dirs:
                        if it.edge in ("left", "right"):
                            dx = 0
                        if it.edge in ("top", "bottom"):
                            dy = 0
                        it.x, it.y = home[0] + dx * s, home[1] + dy * s
                        self._sync(i)
                        v = self._breach(i)
                        if v < base - 1e-9 and (best is None or v < best[0]):
                            best = (v, it.x, it.y)
                it.x, it.y = (best[1], best[2]) if best else home
                self._sync(i)
                improved = improved or best is not None
            if not improved:
                return

    def _snap(self, grid: float = 0.1) -> None:
        for i, it in enumerate(self.items):
            if it.fixed:
                continue
            before = self.violation({i})
            saved = (it.x, it.y)
            if it.edge not in ("left", "right"):
                it.x = round(it.x / grid) * grid
            if it.edge not in ("top", "bottom"):
                it.y = round(it.y / grid) * grid
            if self.violation({i}) > before + 1e-9:  # snapping must never create a breach
                it.x, it.y = saved

    # -- results ---------------------------------------------------------------------------
    def report(self) -> dict:
        n = len(self.items)
        overlaps = [(self.items[i].ref, self.items[j].ref, round(self.overlap(i, j), 3))
                    for i in range(n) for j in range(i + 1, n) if self.overlap(i, j) > 1e-6]
        outside = [self.items[i].ref for i in range(n) if self.outside(i) > 0.05]
        near = [{"what": t.label, "dist_mm": round(self.near_dist(t), 2),
                 "max_mm": t.max_mm if math.isfinite(t.max_mm) else None,
                 "ok": t.excess(self.near_dist(t)) <= 1e-9} for t in self.near]
        boxes = [self.box(i) for i in range(n) if not self.items[i].edge]
        used = None
        if boxes:
            used = [round(min(b[0] for b in boxes) - self.ox, 1), round(min(b[1] for b in boxes) - self.oy, 1),
                    round(max(b[2] for b in boxes) - self.ox, 1), round(max(b[3] for b in boxes) - self.oy, 1)]
        holes = [{"ref": it.ref, "corner": it.corner, "at_mm": [round(it.x, 3), round(it.y, 3)]}
                 | self.holes_moved.get(it.ref, {}) for it in self.items if it.hole]
        holes_ok = len(holes) >= self.holes_wanted
        concept = {}
        anchored = [it for it in self.items if it.anchor]
        if anchored or self.battery or self.cables:
            problems = []
            if self.battery:
                bx0, by0, bx1, by1 = self.battery
                for j, (ax0, ay0, ax1, ay1), clear in self.antennas:
                    gap = math.hypot(max(ax0 - bx1, 0.0, bx0 - ax1), max(ay0 - by1, 0.0, by0 - ay1))
                    if gap < clear:
                        problems.append(f"battery is {gap:.1f} mm from {self.items[j].ref}'s antenna (needs {clear:g})")
                for i, it in enumerate(self.items):
                    b = self.box(i, label=False)
                    for what, owner, (ux0, uy0, ux1, uy1) in self.under:
                        if it.pierces and any(min(q[2], ux1) > max(q[0], ux0) and min(q[3], uy1) > max(q[1], uy0)
                                              for q in self._pins(i, 0.0 if owner == i else 1.0)):
                            problems.append(f"{it.ref} comes through the board over {what}")
                    g = self.heat["battery_margin_mm"]
                    if it.heat_w >= self.heat["battery_w"] and min(b[2], bx1 + g) > max(b[0], bx0 - g) \
                            and min(b[3], by1 + g) > max(b[1], by0 - g):
                        problems.append(f"{it.ref} ({it.heat_w:.2f} W) sits on or beside the battery")
                if bx0 < self.ox or by0 < self.oy or bx1 > self.ox + self.w or by1 > self.oy + self.h:
                    problems.append("battery reaches past the board outline")
            if self.round:  # the concept's parts against each other, in their true (turned) shapes
                problems += round_board.problems(self.design, self.round_lay)
            concept = {"product": {
                "placed_first": [{"ref": it.ref, "face": it.anchor["face"], "at_mm": [round(it.x, 3), round(it.y, 3)],
                                  "rot_deg": it.rot} for it in anchored],
                "battery_rect_mm": [round(v, 3) for v in self.battery] if self.battery else None,
                "cables": [{"name": c["name"], "to": c["to"], "lead_mm": c["lead_mm"],
                            "notch_mm": [round(v, 3) for v in c["notch_mm"]] if c["notch_mm"] else None,
                            "path_mm": [[round(v, 3) for v in pt] for pt in c["path_mm"]]} for c in self.cables],
                "problems": problems, "ok": not problems}}
        concept_ok = not concept.get("product", {}).get("problems")
        mount = {"mounting": {"holes": holes, "skipped": self.holes_skipped, "ok": holes_ok}} if (
            holes or self.holes_skipped) else {}
        chan = {"channels": self.chan.report()} if self.chan else {}
        return mount | concept | chan | {
            "wire_mm": round(sum(self.net_cost(nn) for nn in self.nets), 1),
            "used_box_mm": used,  # x0, y0, x1, y1 of non-edge parts, relative to the board origin
            "board_mm": [self.w, self.h],
            "overlaps": overlaps,
            "outside": outside,
            "cutouts": self._cutout_records(),
            "tabs": [{"rect_mm": [round(v, 3) for v in r], "why": why} for r, _, why in self.tabs],
            "near": near,
            "ok": not overlaps and not outside and all(x["ok"] for x in near) and holes_ok and concept_ok,
        }

    def _cutout_records(self) -> list[dict]:
        return [{"rect_mm": list(r), "why": why, "fixed": True} if owner == -1 and not self.round
                else {"rect_mm": [round(v, 3) for v in r], "why": why}
                for r, owner, why in self.cutouts]

    def write_back(self) -> dict:
        out = copy.deepcopy(self.design)
        pos = {it.ref: it for it in self.items}
        for p in out["parts"]:
            it = pos[p["ref"]]
            p["at_mm"] = [round(it.x, 3), round(it.y, 3)]
            p["rot_deg"] = int(it.rot) % 360
        if self.round:
            # The outline (rim arcs, tab, notches) goes to build_board as drawing instructions.
            out["board"]["outline"] = round_board.outline(self.design, self.round_lay)
            out["board"]["features"] = {
                "tabs": [{k: v for k, v in t.items() if k != "polygon"} for t in self.round_lay["tabs"]],
                "notches": [{k: v for k, v in n.items() if k != "polygon"} for n in self.round_lay["notches"]]}
            sp = mounting.spec({k: v for k, v in out["board"]["mounting"].items() if k not in ("clock", "holes", "skipped")},
                               self.edge_clear)
            out["board"]["mounting"] = {k: v for k, v in out["board"]["mounting"].items() if k not in ("holes", "skipped")} | {
                "holes": [{"ref": it.ref, "corner": it.corner, "at_mm": [round(it.x, 3), round(it.y, 3)]}
                          for it in self.items if it.hole], "skipped": []}
            if self.round_lay.get("auto_clock"):   # what the search chose for "auto" (write it in to freeze it)
                out["board"]["mounting"]["auto_clock"] = self.round_lay["auto_clock"]
            return out
        # Outline notches follow the parts that need them (build_board cuts them into Edge.Cuts).
        if self.cutouts:
            out["board"]["cutouts"] = self._cutout_records()
        else:
            out["board"].pop("cutouts", None)
        if self.tabs:
            out["board"]["tabs"] = [{"rect_mm": [round(v, 3) for v in r], "why": why} for r, _, why in self.tabs]
        else:
            out["board"].pop("tabs", None)
        for c, plan in zip((out.get("product") or {}).get("cables", []), self.cables):
            c["plan"] = {"lead_mm": plan["lead_mm"],
                         "notch_mm": [round(v, 3) for v in plan["notch_mm"]] if plan["notch_mm"] else None,
                         "path_mm": [[round(v, 3) for v in pt] for pt in plan["path_mm"]]}
        if "mounting" in out["board"]:
            sp = mounting.spec(out["board"]["mounting"], self.edge_clear)
            out["board"]["mounting"] = {k: v for k, v in out["board"]["mounting"].items()
                                        if k not in ("holes", "skipped")} | {
                "screw": sp["screw"], "edge_mm": sp["edge_mm"],
                "holes": [{"ref": it.ref, "corner": it.corner, "at_mm": [round(it.x, 3), round(it.y, 3)]}
                          | self.holes_moved.get(it.ref, {}) for it in self.items if it.hole],
                "skipped": self.holes_skipped}
        return out


def pinned_parts_fit(design: dict) -> bool:
    """Can this outline hold what is fixed before any searching: the product concept's parts, the
    antenna module, mounting holes, battery and cable runs? A few milliseconds, no annealing; the
    size search uses it to skip outlines that cannot work whatever the other parts do."""
    pl = Placer(design)
    fixed = [i for i, it in enumerate(pl.items) if it.fixed]
    if any(pl.outside(i) > 0.05 for i in fixed):
        return False
    if any(pl.overlap(i, j) > 1e-6 for k, i in enumerate(fixed) for j in fixed[k + 1:]):
        return False
    rep = pl.report()
    return rep.get("mounting", {}).get("ok", True) and rep.get("product", {}).get("ok", True)


def _run_one(task: tuple) -> tuple:
    """One annealing run: (design, seed, iterations, warm) -> (score, placed design, report)."""
    design, seed, iterations, warm = task
    pl = Placer(copy.deepcopy(design), seed=seed, warm=warm)
    pl.anneal(iterations)
    rep = pl.report()
    pl.w_compact = 0.0  # compare runs on the real objective only
    return (not rep["ok"], pl.total()), pl.write_back(), rep | {"seed": seed}


def make_pool(workers: int | None = None) -> ProcessPoolExecutor | None:
    """Process pool for independent runs; None means run them one after another.

    Defaults to one worker per core, at most 8 (AUTOEDA_WORKERS overrides). Results do not depend on
    the worker count: every run is seeded and they are compared in a fixed order."""
    n = workers if workers is not None else int(os.environ.get("AUTOEDA_WORKERS", min(8, os.cpu_count() or 1)))
    return ProcessPoolExecutor(max_workers=n) if n > 1 else None


def run_many(tasks: list[tuple], pool: ProcessPoolExecutor | None = None) -> list[tuple]:
    if pool is None or len(tasks) < 2:
        return [_run_one(t) for t in tasks]
    return list(pool.map(_run_one, tasks))


def place(design: dict, seed: int = 1, iterations: int = 40000, restarts: int = 3,
          warm: bool = False, pool: ProcessPoolExecutor | None = None) -> tuple[dict, dict]:
    """Run several seeds and keep the best legal result (lowest total cost).

    With warm=True the first run starts from the design's current positions; the others are random,
    so a poor starting layout cannot trap the result.
    """
    runs = run_many([(design, s, iterations, warm and k == 0)
                     for k, s in enumerate(range(seed, seed + restarts))], pool)
    _, placed, rep = min(runs, key=lambda r: r[0])
    return placed, rep


def repair_only(design: dict) -> tuple[dict, dict]:
    """A routed layout with a new rule: every part stays where it is, and only those that now break a
    rule (and what stands in their way) move to their nearest legal spots. No annealing.

    A warm anneal is the wrong tool for this. On the reference board a new 15 mm rule for two
    inductors and a connector moved 5 mm outwards needed 12 parts to move; the warm anneal moved 141 of
    171 and crowded the DAC, and the two layouts it gave left 1 and 6 connections open where the
    original routed clean. Repaired this way the board routed at once. What repair cannot do is move a
    part that breaks no rule to make room for one that does (a converter beside its coil): move those
    by hand first, then run this."""
    pl = Placer(copy.deepcopy(design), seed=1, warm=True)
    pl._initial()
    pl._track()
    for _ in range(4):
        pl.legalize()
        if pl.report()["ok"]:
            break
    return pl.write_back(), pl.report()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("design", type=Path)
    ap.add_argument("--out", type=Path, help="write placed design here (default: overwrite input)")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--iterations", type=int, default=40000)
    ap.add_argument("--restarts", type=int, default=3)
    ap.add_argument("--repair", action="store_true",
                    help="keep the layout that is there and move only the parts that break a rule")
    a = ap.parse_args()
    design = json.loads(a.design.read_text(encoding="utf-8"))
    t = time.time()
    if a.repair:
        placed, rep = repair_only(design)
    else:
        placed, rep = place(design, a.seed, a.iterations, a.restarts)
    rep["seconds"] = round(time.time() - t, 1)
    (a.out or a.design).write_text(json.dumps(placed, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(rep, indent=2))
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
