"""The search behind the differential pair router: obstacles, a raster of where a centre line may
go, an A* over that raster, and the exact geometry that turns a centre line into two tracks.

No pcbnew here: `autoeda.kicad.pair_route` reads the board into plain obstacle records and lays the
copper this module plans, so the search can be tested on synthetic fixtures without KiCad.

The pair is searched as one fat track. Its centre line may only stand on a cell from which every
obstacle is at least (clearance + half the pair's copper width) away, where the pair's copper width
is two tracks and the gap. The two tracks are the centre line offset by half the pitch (track width
plus gap) to either side, with mitred corners, so they bend together and keep their gap. A layer
change is a jump along the current direction over a pair of vias placed side by side, far enough
apart for the hole-to-hole and copper rules; both tracks spread to the vias and close again.

Units are millimetres throughout. Directions are the eight compass steps on the grid (index 0 = +x,
counting towards +y, which is down on a KiCad board).
"""

from __future__ import annotations

import heapq
import math
from dataclasses import dataclass, field

import numpy as np
from PIL import Image, ImageDraw

DIRS = [(1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1), (0, -1), (1, -1)]
EPS = 1e-6


# -- obstacles --------------------------------------------------------------------------------------

@dataclass
class Obstacle:
    """Something new copper keeps clear of.

    kind: "poly" (pts, a closed ring), "seg" (a, b, w: a track as a capsule), "circle" (c, r).
    layer: a copper layer name, or "*" for every copper layer (a hole, a through via).
    net: net name, "" for none. clr: the clearance this item's own net class asks (mm); the larger
    of that and the new copper's is kept. role: "copper", "hole" (hole clearance and hole to hole
    apply), "keepout_tracks", "keepout_vias" (rule areas: nothing may enter), "keepout_both".
    """
    kind: str
    layer: str
    net: str = ""
    clr: float = 0.0
    pts: list = field(default_factory=list)
    a: tuple = (0.0, 0.0)
    b: tuple = (0.0, 0.0)
    w: float = 0.0
    c: tuple = (0.0, 0.0)
    r: float = 0.0
    role: str = "copper"
    oid: str = ""
    what: str = ""          # for a person: "via GND at (134.708, 103.888)", "pad R2.2"

    def box(self) -> tuple[float, float, float, float]:
        if self.kind == "poly":
            xs = [p[0] for p in self.pts]
            ys = [p[1] for p in self.pts]
            return min(xs), min(ys), max(xs), max(ys)
        if self.kind == "seg":
            h = self.w / 2
            return (min(self.a[0], self.b[0]) - h, min(self.a[1], self.b[1]) - h,
                    max(self.a[0], self.b[0]) + h, max(self.a[1], self.b[1]) + h)
        return self.c[0] - self.r, self.c[1] - self.r, self.c[0] + self.r, self.c[1] + self.r

    def on(self, layer: str) -> bool:
        return self.layer == "*" or self.layer == layer


# -- exact geometry ---------------------------------------------------------------------------------

def _pt_seg(p, a, b) -> float:
    ax, ay = a
    dx, dy = b[0] - ax, b[1] - ay
    n = dx * dx + dy * dy
    t = 0.0 if n < EPS * EPS else max(0.0, min(1.0, ((p[0] - ax) * dx + (p[1] - ay) * dy) / n))
    return math.hypot(p[0] - ax - t * dx, p[1] - ay - t * dy)


def _cross(o, a, b) -> float:
    return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])


def _segs_cross(a, b, c, d) -> bool:
    d1, d2, d3, d4 = _cross(c, d, a), _cross(c, d, b), _cross(a, b, c), _cross(a, b, d)
    return ((d1 > 0) != (d2 > 0)) and ((d3 > 0) != (d4 > 0)) and abs(d1) > EPS and abs(d2) > EPS


def seg_seg(a, b, c, d) -> float:
    if _segs_cross(a, b, c, d):
        return 0.0
    return min(_pt_seg(a, c, d), _pt_seg(b, c, d), _pt_seg(c, a, b), _pt_seg(d, a, b))


def inside(p, ring) -> bool:
    x, y = p
    hit = False
    n = len(ring)
    for k in range(n):
        x0, y0 = ring[k]
        x1, y1 = ring[(k + 1) % n]
        if (y0 > y) != (y1 > y) and x < (x1 - x0) * (y - y0) / (y1 - y0) + x0:
            hit = not hit
    return hit


def seg_ring(a, b, ring) -> float:
    """Distance from a segment to a filled polygon (0 when they touch or overlap)."""
    if inside(a, ring) or inside(b, ring):
        return 0.0
    n = len(ring)
    return min(seg_seg(a, b, ring[k], ring[(k + 1) % n]) for k in range(n))


def seg_ring_edge(a, b, ring) -> float:
    """Distance from a segment to a polygon's boundary only (for the board outline)."""
    n = len(ring)
    return min(seg_seg(a, b, ring[k], ring[(k + 1) % n]) for k in range(n))


def gap_to(ob: Obstacle, a, b, half_w: float) -> float:
    """Edge-to-edge distance from new copper (segment a-b of width 2*half_w; a == b for a disc) to an
    obstacle. Negative or zero when they touch."""
    if ob.kind == "poly":
        return seg_ring(a, b, ob.pts) - half_w
    if ob.kind == "seg":
        return seg_seg(a, b, ob.a, ob.b) - half_w - ob.w / 2
    return _pt_seg(ob.c, a, b) - half_w - ob.r


# -- the raster -------------------------------------------------------------------------------------

class Grid:
    """A window of the board cut into square cells of `res` mm; cell (i, j) is centred on
    (x0 + i * res, y0 + j * res)."""

    def __init__(self, x0: float, y0: float, x1: float, y1: float, res: float):
        self.res = res
        self.x0, self.y0 = x0, y0
        self.nx = max(2, int(math.ceil((x1 - x0) / res)) + 1)
        self.ny = max(2, int(math.ceil((y1 - y0) / res)) + 1)

    def cell(self, x: float, y: float) -> tuple[int, int]:
        return int(round((x - self.x0) / self.res)), int(round((y - self.y0) / self.res))

    def xy(self, i: int, j: int) -> tuple[float, float]:
        return self.x0 + i * self.res, self.y0 + j * self.res

    def inside(self, i: int, j: int) -> bool:
        return 0 <= i < self.nx and 0 <= j < self.ny

    def _uv(self, p):
        return ((p[0] - self.x0) / self.res, (p[1] - self.y0) / self.res)

    def blocked(self, obstacles, layer: str, grow, outline=None, holes=(), edge: float = 0.0,
                skip=frozenset()) -> np.ndarray:
        """Boolean array [j, i]: cells a centre line may not stand on. `grow(ob)` is how far (mm)
        beyond the obstacle a centre line must stay (None: ignore it). `outline`/`holes` rings of
        the board, and `edge` the distance a centre line keeps from them."""
        img = Image.new("L", (self.nx, self.ny), 0)
        dr = ImageDraw.Draw(img)
        res = self.res
        bx0, by0 = self.x0 - 2.0, self.y0 - 2.0
        bx1, by1 = self.x0 + self.nx * res + 2.0, self.y0 + self.ny * res + 2.0

        def disc(p, r):
            u, v = self._uv(p)
            rr = r / res
            dr.ellipse([u - rr, v - rr, u + rr, v + rr], fill=1)

        def thick(pts, r, closed):
            uv = [self._uv(p) for p in pts]
            if closed:
                uv = uv + [uv[0]]
            if len(uv) >= 2 and r > 0:
                dr.line(uv, fill=1, width=max(1, int(math.ceil(2 * r / res)) + 1), joint="curve")
            for p in pts:
                disc(p, r)

        for ob in obstacles:
            if not ob.on(layer) or ob.oid in skip:
                continue
            r = grow(ob)
            if r is None:
                continue
            x0, y0, x1, y1 = ob.box()
            if x1 + r < bx0 or x0 - r > bx1 or y1 + r < by0 or y0 - r > by1:
                continue
            if ob.kind == "poly":
                dr.polygon([self._uv(p) for p in ob.pts], fill=1)
                thick(ob.pts, r, True)
            elif ob.kind == "seg":
                thick([ob.a, ob.b], r + ob.w / 2, False)
            else:
                disc(ob.c, ob.r + r)
        if outline:
            out = Image.new("L", (self.nx, self.ny), 1)
            do = ImageDraw.Draw(out)
            for ring in outline:
                do.polygon([self._uv(p) for p in ring], fill=0)
            for ring in holes:
                do.polygon([self._uv(p) for p in ring], fill=1)
            dr2 = ImageDraw.Draw(out)
            for ring in list(outline) + list(holes):
                uv = [self._uv(p) for p in ring] + [self._uv(ring[0])]
                dr2.line(uv, fill=1, width=max(1, int(math.ceil(2 * edge / res)) + 1), joint="curve")
            arr = np.asarray(img, dtype=bool) | np.asarray(out, dtype=bool)
        else:
            arr = np.asarray(img, dtype=bool)
        return arr


# -- the search -------------------------------------------------------------------------------------

@dataclass
class Costs:
    bend45: float = 0.25      # mm of extra length a 45 degree bend is worth
    bend90: float = 1.5
    via: float = 4.0          # a pair of vias
    layer: dict = field(default_factory=dict)  # extra cost per mm on a layer, by layer index


def search(grid: Grid, free: list[np.ndarray], via_free: np.ndarray | None, starts, goals: dict,
           costs: Costs, via_jump: int = 0, max_expand: int = 3_000_000):
    """A* over (i, j, layer, direction).

    free[L][j, i]: the centre line may stand there on layer L. via_free[j, i]: a pair of vias fits
    there (None: no layer changes). starts: [(i, j, L, d, cost)], the pair leaving in direction d.
    goals: {(i, j, L, d): cost}, arriving in direction d. via_jump: cells jumped over a via, an even
    number. Returns (cost, [(i, j, L, d), ...]) or None.
    """
    nl = len(free)
    nx, ny = grid.nx, grid.ny
    flat = [f.ravel().tolist() for f in free]   # True = free; list indexing beats numpy per cell
    vflat = via_free.ravel().tolist() if via_free is not None else None
    res = grid.res
    step = [res * (math.sqrt(2) if dx and dy else 1.0) for dx, dy in DIRS]
    gcells = {}
    for (i, j, L, d), c in goals.items():
        gcells.setdefault((i, j), c)
    gx = sum(k[0] for k in gcells) / len(gcells)
    gy = sum(k[1] for k in gcells) / len(gcells)
    grad = max(math.hypot(k[0] - gx, k[1] - gy) for k in gcells)
    s2 = math.sqrt(2) - 1

    def h(i, j):
        dx, dy = abs(i - gx), abs(j - gy)
        return max(0.0, (max(dx, dy) + s2 * min(dx, dy) - grad)) * res

    best = {}
    came = {}
    heap = []
    for i, j, L, d, c in starts:
        if not (0 <= i < nx and 0 <= j < ny) or not flat[L][j * nx + i]:
            continue
        key = (i, j, L, d)
        if c < best.get(key, math.inf):
            best[key] = c
            came[key] = None
            heapq.heappush(heap, (c + h(i, j), c, key))
    lay_cost = [costs.layer.get(L, 0.0) for L in range(nl)]
    TURNS = ((0, 0.0), (1, costs.bend45), (-1, costs.bend45), (2, costs.bend90), (-2, costs.bend90))
    expanded = 0
    while heap:
        f, g, key = heapq.heappop(heap)
        if g > best.get(key, math.inf) + EPS:
            continue
        if key in goals:
            total = g + goals[key]
            # a goal is final once nothing cheaper is left in the heap
            if not heap or total <= heap[0][0] + EPS:
                path = []
                k = key
                while k is not None:
                    path.append(k)
                    k = came[k]
                return total, path[::-1]
            heapq.heappush(heap, (total, total, ("goal",) + key))
            best[("goal",) + key] = total
            came[("goal",) + key] = key
            continue
        if key[0] == "goal":
            path = []
            k = key[1:]
            while k is not None:
                path.append(k)
                k = came[k]
            return g, path[::-1]
        expanded += 1
        if expanded > max_expand:
            return None
        i, j, L, d = key
        fl = flat[L]
        # a pair leaves its launch (and a via) straight: the fan-out and the jog were drawn for it
        turns = ((0, 0.0),) if came[key] is None or came[key][2] != L else TURNS
        for turn, pen in turns:
            nd = (d + turn) % 8
            dx, dy = DIRS[nd]
            ni, nj = i + dx, j + dy
            if not (0 <= ni < nx and 0 <= nj < ny) or not fl[nj * nx + ni]:
                continue
            if dx and dy and not (fl[j * nx + ni] or fl[nj * nx + i]):
                continue  # do not slip diagonally between two blocked cells
            ng = g + step[nd] * (1.0 + lay_cost[L]) + pen
            nk = (ni, nj, L, nd)
            if turn and nk in goals:
                continue  # a pair arrives straight: its fan-out was drawn for that direction
            if ng < best.get(nk, math.inf) - EPS:
                best[nk] = ng
                came[nk] = key
                heapq.heappush(heap, (ng + h(ni, nj), ng, nk))
        if vflat is not None and via_jump:
            dx, dy = DIRS[d]
            half = via_jump // 2
            ci, cj = i + dx * half, j + dy * half
            ei, ej = i + dx * via_jump, j + dy * via_jump
            if not (0 <= ei < nx and 0 <= ej < ny) or not vflat[cj * nx + ci]:
                continue
            if not all(fl[(j + dy * k) * nx + i + dx * k] for k in range(1, half + 1)):
                continue
            for L2 in range(nl):
                if L2 == L:
                    continue
                f2 = flat[L2]
                if not all(f2[(j + dy * k) * nx + i + dx * k] for k in range(half, via_jump + 1)):
                    continue
                ng = g + step[d] * via_jump + costs.via
                nk = (ei, ej, L2, d)
                if ng < best.get(nk, math.inf) - EPS:
                    best[nk] = ng
                    came[nk] = key
                    heapq.heappush(heap, (ng + h(ei, ej), ng, nk))
    return None


# -- from a cell path to copper ---------------------------------------------------------------------

def normal(d: int) -> tuple[float, float]:
    """Unit left normal of direction d (left as seen walking along d on a y-down board is -y for +x)."""
    dx, dy = DIRS[d]
    n = math.hypot(dx, dy)
    return dy / n, -dx / n


def unit(d: int) -> tuple[float, float]:
    dx, dy = DIRS[d]
    n = math.hypot(dx, dy)
    return dx / n, dy / n


def runs(grid: Grid, path) -> list[dict]:
    """Split a state path into straight-line runs per layer: [{layer, pts: [centre points], dirs}],
    with a "via" between consecutive runs (the centre point of the via pair and the direction)."""
    out = []
    cur = None
    prev = None
    for st in path:
        i, j, L, d = st
        p = grid.xy(i, j)
        if cur is None:
            cur = {"layer": L, "pts": [p], "dirs": [d]}
        elif L != cur["layer"]:
            pi, pj = prev[0], prev[1]
            c = grid.xy((pi + i) / 2, (pj + j) / 2)
            cur["via_after"] = {"c": c, "d": d}
            out.append(cur)
            cur = {"layer": L, "pts": [p], "dirs": [d], "via_before": {"c": c, "d": d}}
        else:
            if d != cur["dirs"][-1]:
                cur["pts"].append(grid.xy(prev[0], prev[1]))
                cur["dirs"].append(d)
            cur["last"] = p
        prev = st
    if cur is not None:
        out.append(cur)
    for r in out:
        end = r.pop("last", None)
        if end is not None and end != r["pts"][-1]:
            r["pts"].append(end)
        # the corner list: a vertex where the direction changes is kept, collinear ones merged
        pts = [r["pts"][0]]
        for q in r["pts"][1:]:
            if math.hypot(q[0] - pts[-1][0], q[1] - pts[-1][1]) > EPS:
                pts.append(q)
        r["pts"] = pts
    return out


def offset_line(pts, off: float) -> list[tuple[float, float]]:
    """A polyline moved sideways by `off` (left positive) with mitred corners."""
    if len(pts) < 2:
        return list(pts)
    normals = []
    for a, b in zip(pts, pts[1:]):
        dx, dy = b[0] - a[0], b[1] - a[1]
        n = math.hypot(dx, dy) or 1.0
        normals.append((dy / n, -dx / n))
    out = [(pts[0][0] + off * normals[0][0], pts[0][1] + off * normals[0][1])]
    for k in range(1, len(pts) - 1):
        n0, n1 = normals[k - 1], normals[k]
        mx, my = n0[0] + n1[0], n0[1] + n1[1]
        dot = 1.0 + n0[0] * n1[0] + n0[1] * n1[1]
        if dot < 0.2:  # a hairpin: no sane mitre
            out.append((pts[k][0] + off * n0[0], pts[k][1] + off * n0[1]))
            out.append((pts[k][0] + off * n1[0], pts[k][1] + off * n1[1]))
            continue
        out.append((pts[k][0] + off * mx / dot, pts[k][1] + off * my / dot))
    out.append((pts[-1][0] + off * normals[-1][0], pts[-1][1] + off * normals[-1][1]))
    return out


def polyline_len(pts) -> float:
    return sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pts, pts[1:]))


def pair_tracks(grid: Grid, path, half_pitch: float, sign: int = 1, via_half: float = 0.0) -> dict:
    """Turn a searched state path into the copper of both tracks.

    half_pitch: centre line to each track's centre. sign +1: the first net (P) is on the left of
    the direction of travel. via_half: centre line to each via of a pair.
    Returns {"P": [(layer index, polyline)], "N": [...], "vias": [(centre, d, P xy, N xy)],
             "centre": [(layer, polyline)]}.
    """
    out = {"P": [], "N": [], "vias": [], "centre": []}
    jog = max(0.0, via_half - half_pitch)
    for r in runs(grid, path):
        d0 = r["dirs"][0]
        c = list(r["pts"])
        vb, va = r.get("via_before"), r.get("via_after")
        if vb:
            ux, uy = unit(vb["d"])
            c.insert(0, (vb["c"][0] + jog * ux, vb["c"][1] + jog * uy))
        if va:
            ux, uy = unit(va["d"])
            c.append((va["c"][0] - jog * ux, va["c"][1] - jog * uy))
        c = [p for k, p in enumerate(c) if k == 0 or math.hypot(p[0] - c[k - 1][0], p[1] - c[k - 1][1]) > EPS]
        for net, s in (("P", sign), ("N", -sign)):
            if len(c) == 1:
                nx_, ny_ = normal(d0)
                line = [(c[0][0] + s * half_pitch * nx_, c[0][1] + s * half_pitch * ny_)]
            else:
                line = offset_line(c, s * half_pitch)
            if vb:
                nx_, ny_ = normal(vb["d"])
                line.insert(0, (vb["c"][0] + s * via_half * nx_, vb["c"][1] + s * via_half * ny_))
            if va:
                nx_, ny_ = normal(va["d"])
                line.append((va["c"][0] + s * via_half * nx_, va["c"][1] + s * via_half * ny_))
            out[net].append((r["layer"], line))
        out["centre"].append((r["layer"], c))
        if va:
            nx_, ny_ = normal(va["d"])
            cc = va["c"]
            out["vias"].append((cc, va["d"], (cc[0] + sign * via_half * nx_, cc[1] + sign * via_half * ny_),
                                (cc[0] - sign * via_half * nx_, cc[1] - sign * via_half * ny_)))
    return out
