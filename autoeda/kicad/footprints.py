"""Footprint geometry straight from KiCad .kicad_mod files (no pcbnew needed).

Gives pad positions and the courtyard box in footprint-local millimetres, plus helpers that
apply a placement (x, y, rotation) the way KiCad does. KiCad rotation is counter-clockwise on
screen with y pointing down, so a local point (x, y) at rotation t maps to
    (x cos t + y sin t,  -x sin t + y cos t)
This was checked against pad positions reported by KiCad's DRC for the spike board.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

from autoeda.kicad.paths import footprint_lib

# A pad boxed in by a footprint's own "no tracks" rule area (e.g. Sensirion SHT4x) gets a stub this far
# past the rule area, so the router has something to land on (autoeda.kicad.route.escape_stubs).
ESCAPE_STUB_MM = 1.0   # how far past the rule area the room for a stub reaches (placer, stand-in pad)
STUB_LAND_MM = 0.6     # where the stub itself ends, and the router's stand-in pad is centred

_TOKEN = re.compile(r'\(|\)|"(?:[^"\\]|\\.)*"|[^\s()]+')


def parse_sexpr(text: str) -> list:
    stack: list[list] = [[]]
    for tok in _TOKEN.findall(text):
        if tok == "(":
            stack.append([])
        elif tok == ")":
            done = stack.pop()
            stack[-1].append(done)
        else:
            stack[-1].append(tok[1:-1] if tok.startswith('"') else tok)
    return stack[0][0]


def _child(node: list, name: str) -> list | None:
    for c in node[1:]:
        if isinstance(c, list) and c and c[0] == name:
            return c
    return None


def _children(node: list, name: str) -> list[list]:
    return [c for c in node[1:] if isinstance(c, list) and c and c[0] == name]


@dataclass(frozen=True)
class Pad:
    number: str
    x: float
    y: float
    w: float
    h: float
    kind: str  # smd | thru_hole | np_thru_hole | connect
    drill: float = 0.0  # smallest drill dimension, mm (0 for surface pads)


@dataclass(frozen=True)
class Footprint:
    name: str
    pads: tuple[Pad, ...]
    courtyard: tuple[float, float, float, float]  # xmin, ymin, xmax, ymax (local)
    segments: tuple = ()  # courtyard outline as ((x1, y1), (x2, y2)) pieces, local
    track_keepout: tuple | None = None  # box around the footprint's own "no tracks" rule areas, local

    def stub_room(self) -> float:
        """Extra clearance this footprint needs around it for its escape stubs.

        The stubs end ESCAPE_STUB_MM past the keep-out, which is usually outside the courtyard, right
        where the next part would sit; a track still has to join each stub there and get away."""
        if self.track_keepout is None:
            return 0.0
        kx0, ky0, kx1, ky1 = self.track_keepout
        cx0, cy0, cx1, cy1 = self.courtyard
        over = None
        for p in self.pads:
            reach = max(p.w, p.h) / 2 + 0.05
            if not p.number or not (kx0 - reach <= p.x <= kx1 + reach and ky0 - reach <= p.y <= ky1 + reach):
                continue  # only a pad against the keep-out gets a stub (not a module's far-off antenna zone)
            if abs(p.x) >= abs(p.y):  # the stub leaves along the axis the pad sits on
                o = kx1 + ESCAPE_STUB_MM - cx1 if p.x > 0 else cx0 - (kx0 - ESCAPE_STUB_MM)
            else:
                o = ky1 + ESCAPE_STUB_MM - cy1 if p.y > 0 else cy0 - (ky0 - ESCAPE_STUB_MM)
            over = max(over or 0.0, o)
        return 0.0 if over is None else round(max(over, 0.0) + 0.2, 3)  # 0.2: the stub's own round end

    def pads_named(self, number: str) -> list[Pad]:
        return [p for p in self.pads if p.number == number]

    def courtyard_inside(self, facing: str, offset: float) -> tuple[float, float, float, float]:
        """Courtyard box of the part of the outline on the board side of an edge.

        `facing` is the local direction that points out through the edge ('+y', '-y', '+x', '-x');
        the edge sits `offset` mm from the origin in that direction. A module whose antenna keep-out
        hangs past the edge then only claims the board area it really uses.
        """
        axis = 1 if facing[1] == "y" else 0
        sign = 1.0 if facing[0] == "+" else -1.0
        eps = 1e-6
        pts = []
        for a, b in self.segments:
            ua, ub = sign * a[axis], sign * b[axis]
            if ua >= offset - eps and ub >= offset - eps:
                continue  # entirely past the edge, or lying exactly on it (a keep-out boundary)
            # keep the piece on the board side, including where it meets the edge
            for p, u in ((a, ua), (b, ub)):
                if u <= offset:
                    pts.append(p)
            if (ua - offset) * (ub - offset) < 0:
                t = (offset - ua) / (ub - ua)
                pts.append((a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])))
        if not pts:
            return self.courtyard
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        return min(xs), min(ys), max(xs), max(ys)


def mirrored(fp: Footprint) -> Footprint:
    """The footprint as it lies on the bottom of the board, seen from the top: left and right swapped
    (what KiCad's left-right flip does to it). Rotations then mean the same on both sides."""
    x0, y0, x1, y1 = fp.courtyard
    keep = fp.track_keepout
    return Footprint(name=fp.name, pads=tuple(replace(p, x=-p.x) for p in fp.pads), courtyard=(-x1, y0, -x0, y1),
                     segments=tuple(((-a[0], a[1]), (-b[0], b[1])) for a, b in fp.segments),
                     track_keepout=(-keep[2], keep[1], -keep[0], keep[3]) if keep else None)


def rotate(x: float, y: float, rot_deg: float) -> tuple[float, float]:
    t = math.radians(rot_deg)
    c, s = round(math.cos(t), 12), round(math.sin(t), 12)
    return x * c + y * s, -x * s + y * c


def place_point(x: float, y: float, at: tuple[float, float], rot_deg: float) -> tuple[float, float]:
    rx, ry = rotate(x, y, rot_deg)
    return at[0] + rx, at[1] + ry


def placed_box(fp: Footprint, at: tuple[float, float], rot_deg: float, grow: float = 0.0,
               local: tuple[float, float, float, float] | None = None):
    """Axis-aligned courtyard box on the board (exact for 0/90/180/270 rotations).

    `local` overrides the footprint's own courtyard box (e.g. one clipped at a board edge)."""
    x0, y0, x1, y1 = local or fp.courtyard
    pts = [place_point(px, py, at, rot_deg) for px, py in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))]
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return min(xs) - grow, min(ys) - grow, max(xs) + grow, max(ys) + grow


def library_dir(lib: str, name: str) -> Path:
    from autoeda.project_library import local_file
    override = local_file("footprints", lib + ".pretty", name + ".kicad_mod")
    return override.parent if override else footprint_lib(lib)


@lru_cache(maxsize=None)
def load(footprint: str) -> Footprint:
    """Load 'Library:Name' from the active project, AutoEDA or KiCad."""
    lib, name = footprint.split(":", 1)
    tree = parse_sexpr((library_dir(lib, name) / f"{name}.kicad_mod").read_text(encoding="utf-8"))

    pads = []
    for p in _children(tree, "pad"):
        at = _child(p, "at")
        size = _child(p, "size") or ["size", "0", "0"]
        drill = [float(v) for v in (_child(p, "drill") or [])[1:] if isinstance(v, str) and v.replace(".", "", 1).isdigit()]
        pads.append(Pad(number=str(p[1]), kind=str(p[2]), x=float(at[1]), y=float(at[2]),
                        w=float(size[1]), h=float(size[2]), drill=min(drill) if drill else 0.0))

    segs: list[tuple] = []

    def box_segs(x0, y0, x1, y1):
        return [((x0, y0), (x1, y0)), ((x1, y0), (x1, y1)), ((x1, y1), (x0, y1)), ((x0, y1), (x0, y0))]

    for kind in ("fp_line", "fp_rect", "fp_poly", "fp_circle", "fp_arc"):
        for shape in _children(tree, kind):
            layer = _child(shape, "layer")
            if not layer or layer[1] != "F.CrtYd":
                continue
            pt = lambda key: (float(_child(shape, key)[1]), float(_child(shape, key)[2]))
            if kind == "fp_circle":
                (cx, cy), (ex, ey) = pt("center"), pt("end")
                r = math.hypot(ex - cx, ey - cy)
                segs += box_segs(cx - r, cy - r, cx + r, cy + r)
            elif kind == "fp_rect":
                (x0, y0), (x1, y1) = pt("start"), pt("end")
                segs += box_segs(x0, y0, x1, y1)
            elif kind == "fp_poly":
                p = [(float(xy[1]), float(xy[2])) for xy in _children(_child(shape, "pts"), "xy")]
                segs += [(p[k], p[(k + 1) % len(p)]) for k in range(len(p))]
            elif kind == "fp_arc":
                s, m, e = pt("start"), pt("mid"), pt("end")
                segs += [(s, m), (m, e)]
            else:
                segs.append((pt("start"), pt("end")))
    if not segs:  # no courtyard: fall back to pad extents plus 0.25 mm
        segs = box_segs(min(p.x - p.w / 2 for p in pads) - 0.25, min(p.y - p.h / 2 for p in pads) - 0.25,
                        max(p.x + p.w / 2 for p in pads) + 0.25, max(p.y + p.h / 2 for p in pads) + 0.25)
    xs = [c[0] for s in segs for c in s]
    ys = [c[1] for s in segs for c in s]
    keep = []
    for zone in _children(tree, "zone"):
        rule = _child(zone, "keepout")
        if rule and (_child(rule, "tracks") or ["", ""])[1] == "not_allowed":
            poly = _child(zone, "polygon")
            keep += [(float(xy[1]), float(xy[2])) for xy in _children(_child(poly, "pts"), "xy")]
    keepout = (min(k[0] for k in keep), min(k[1] for k in keep),
               max(k[0] for k in keep), max(k[1] for k in keep)) if keep else None
    return Footprint(name=footprint, pads=tuple(pads), courtyard=(min(xs), min(ys), max(xs), max(ys)),
                     segments=tuple(segs), track_keepout=keepout)
