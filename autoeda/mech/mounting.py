"""Mounting holes: where the screws go, so an enclosure can be modelled around the board.

Turned on by design["board"]["mounting"]:
    {}                                M2 (example hardware: countersunk M2 screws, M2 heat-set inserts)
    {"screw": "M3"}                   one hole in every corner that is free
    {"screw": "M2.5", "edge_mm": 4}   hole centre to board edge (default: keep-out plus edge clearance,
                                      rounded up to 0.5 mm)
    {"corners": ["top-left", "bottom-left", "bottom-right"]}   only these corners
    {"slide_mm": 12}                  a blocked corner's screw moves along its edges, up to 12 mm
    {"extra": [{"at_mm": [x, y], "why": "..."}]}   more screws at fixed spots (H5, H6, ...)

The placer decides which corners are free (autoeda.place.placer) and writes the result back as
`holes` and `skipped`. Where else a screw could go, and how hole sets compare, is
autoeda.mech.supports. A corner is skipped when a pinned part or an outline notch is there, or
when a metal screw would sit inside an antenna's clearance. Holes are unplated, with the copper
kept out from under the screw head on both sides (autoeda.kicad.build_board).
"""

from __future__ import annotations

import math

from autoeda.kicad.footprints import load

# KiCad's own mounting-hole footprints: unplated hole, courtyard 0.25 mm outside a keep-out twice the
# hole diameter. That keep-out covers a pan head, a washer-less cap screw and a hex standoff.
# boss_mm: outside diameter of the enclosure's posts at the hole: one under the board that the screw
# passes through, one above it in the lid that takes a heat-set insert, about twice the insert's own
# diameter (rule of thumb). A cell under the board has to clear that, not just the screw.
# insert_mm: [outside diameter, length] assumed for the insert; brands differ.
SCREWS = {
    "M2": {"footprint": "MountingHole:MountingHole_2.2mm_M2", "hole_mm": 2.2, "boss_mm": 6.0, "insert_mm": [3.2, 3.0]},
    "M2.5": {"footprint": "MountingHole:MountingHole_2.7mm_M2.5", "hole_mm": 2.7, "boss_mm": 7.0, "insert_mm": [3.8, 4.0]},
    "M3": {"footprint": "MountingHole:MountingHole_3.2mm_M3", "hole_mm": 3.2, "boss_mm": 8.0, "insert_mm": [4.6, 4.0]},
}
DEFAULT_SCREW = "M2"
CORNERS = ("top-left", "top-right", "bottom-left", "bottom-right")
COURTYARD_MARGIN_MM = 0.25


def spec(mounting: dict, edge_clearance_mm: float = 0.5) -> dict:
    """Validated settings with the numbers every stage needs."""
    screw = mounting.get("screw", DEFAULT_SCREW)
    if screw not in SCREWS:
        raise ValueError(f"board.mounting.screw is {screw!r}; known sizes: {', '.join(SCREWS)}")
    corners = tuple(mounting.get("corners", CORNERS))
    bad = [c for c in corners if c not in CORNERS]
    if bad:
        raise ValueError(f"board.mounting.corners: unknown {bad}; use {', '.join(CORNERS)}")
    s = SCREWS[screw]
    x0, _, x1, _ = load(s["footprint"]).courtyard
    yard_r = (x1 - x0) / 2
    edge = mounting.get("edge_mm")
    if edge is None:
        edge = math.ceil((yard_r + edge_clearance_mm) / 0.5 - 1e-9) * 0.5
    if edge < yard_r:
        raise ValueError(f"board.mounting.edge_mm {edge} puts the {screw} keep-out past the board edge "
                         f"(needs at least {yard_r:g})")
    return {"screw": screw, "footprint": s["footprint"], "hole_mm": s["hole_mm"],
            "boss_mm": mounting.get("boss_mm", s["boss_mm"]), "insert_mm": mounting.get("insert_mm", s["insert_mm"]),
            "keepout_mm": round(2 * (yard_r - COURTYARD_MARGIN_MM), 3), "courtyard_r_mm": yard_r,
            "edge_mm": edge, "corners": corners}


def corner_points(origin: tuple[float, float], size: tuple[float, float], edge_mm: float,
                  corners: tuple[str, ...] = CORNERS) -> dict[str, tuple[float, float]]:
    """Hole centre for each wanted corner (board coordinates, y down)."""
    ox, oy = origin
    w, h = size
    pts = {"top-left": (ox + edge_mm, oy + edge_mm), "top-right": (ox + w - edge_mm, oy + edge_mm),
           "bottom-left": (ox + edge_mm, oy + h - edge_mm), "bottom-right": (ox + w - edge_mm, oy + h - edge_mm)}
    return {c: pts[c] for c in CORNERS if c in corners}


def ref_for(corner: str) -> str:
    """H1..H4 by corner, so a hole keeps its name whichever others are skipped."""
    return f"H{CORNERS.index(corner) + 1}"
