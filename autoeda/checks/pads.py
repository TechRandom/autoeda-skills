"""Where a part's pads are on the board, from the design alone (no pcbnew, no built board).

The same geometry the placer works with (`autoeda.place.placer.Placer.pad_xy`): footprint pads from
the `.kicad_mod`, mirrored left-right for a part on the bottom (`footprints.mirrored`, so a
rotation means the same on both faces), turned by `rot_deg` the way KiCad turns them, moved to
`at_mm`. Distance rules in part models are about pads ("a capacitor within 6 mm of VIN"), so the
design check measures pad to pad, not footprint origin to origin: on the ESP32 board the origins of
U1 and C5 are 14.2 mm apart while U1 pad 2 and C5 pad 1 are 3.9 mm apart.

`pcb_pads` reads the same from a built `.kicad_pcb`, so the two can be compared.
"""

from __future__ import annotations

import math
from functools import lru_cache
from pathlib import Path

from autoeda.kicad import footprints as fps


@lru_cache(maxsize=None)
def _footprint(name: str, bottom: bool):
    try:
        fp = fps.load(name)
    except (OSError, ValueError, IndexError, KeyError, FileNotFoundError):
        return None
    return fps.mirrored(fp) if bottom else fp


def footprint_pads(name: str) -> set[str] | None:
    """Pad numbers of a footprint (mechanical pads without a number left out); None if it cannot be read."""
    fp = _footprint(name, False)
    if fp is None:
        return None
    return {p.number for p in fp.pads if p.number}


def is_bottom(part: dict) -> bool:
    return part.get("side") == "bottom"


def pad_points(part: dict, pad: str) -> list[tuple[float, float]] | None:
    """Board positions (mm) of every copy of pad `pad` (a footprint may repeat a number, e.g. a
    shield). None when the part is not placed or its footprint cannot be read; [] when the
    footprint has no such pad."""
    if "at_mm" not in part or not part.get("footprint"):
        return None
    fp = _footprint(part["footprint"], is_bottom(part))
    if fp is None:
        return None
    at = (float(part["at_mm"][0]), float(part["at_mm"][1]))
    rot = float(part.get("rot_deg", 0) or 0)
    return [fps.place_point(p.x, p.y, at, rot) for p in fp.pads_named(str(pad))]


def centre(part: dict) -> tuple[float, float] | None:
    return (float(part["at_mm"][0]), float(part["at_mm"][1])) if "at_mm" in part else None


def pad_distance(a: dict, a_pad: str | None, b: dict, b_pad: str | None) -> tuple[float | None, str]:
    """Shortest distance between pad `a_pad` of part `a` and pad `b_pad` of part `b`, and how it
    was measured: "pads", "centres" (a footprint could not be read, or no pad was named), or
    "unplaced" (distance None)."""
    if "at_mm" not in a or "at_mm" not in b:
        return None, "unplaced"
    pa = pad_points(a, a_pad) if a_pad else None
    pb = pad_points(b, b_pad) if b_pad else None
    if pa and pb:
        return min(math.hypot(x1 - x2, y1 - y2) for x1, y1 in pa for x2, y2 in pb), "pads"
    (x1, y1), (x2, y2) = centre(a), centre(b)
    return math.hypot(x1 - x2, y1 - y2), "centres"


# ---- a built board ------------------------------------------------------------------------

def _child(node, name):
    for c in node[1:]:
        if isinstance(c, list) and c and c[0] == name:
            return c
    return None


def _children(node, name):
    return [c for c in node[1:] if isinstance(c, list) and c and c[0] == name]


def pcb_footprints(pcb: Path) -> list[dict]:
    """Every footprint on a `.kicad_pcb`: reference, library id, side, position, rotation, and its
    pads with board position and net ("" for no net). Read as text, no pcbnew."""
    tree = fps.parse_sexpr(Path(pcb).read_text(encoding="utf-8"))
    out = []
    for fp in _children(tree, "footprint"):
        at = _child(fp, "at") or ["at", "0", "0"]
        x, y = float(at[1]), float(at[2])
        rot = float(at[3]) if len(at) > 3 else 0.0
        layer = (_child(fp, "layer") or ["layer", "F.Cu"])[1]
        ref = ""
        for prop in _children(fp, "property"):
            if len(prop) > 2 and prop[1] == "Reference":
                ref = prop[2]
        if not ref:
            fpt = _child(fp, "fp_text")
            if fpt and len(fpt) > 2 and fpt[1] == "reference":
                ref = fpt[2]
        pads = []
        for p in _children(fp, "pad"):
            pat = _child(p, "at") or ["at", "0", "0"]
            px, py = fps.place_point(float(pat[1]), float(pat[2]), (x, y), rot)
            net = _child(p, "net")
            name = ""
            if net:
                name = net[2] if len(net) > 2 else (net[1] if not str(net[1]).lstrip("-").isdigit() else "")
            pads.append({"number": str(p[1]), "kind": str(p[2]), "xy": (px, py), "net": name})
        out.append({"ref": ref, "lib_id": str(fp[1]), "side": "bottom" if layer == "B.Cu" else "top",
                    "at": (x, y), "rot": rot, "pads": pads})
    return out
