"""Plane geometry for the routing audit: distances, polygons, arcs. Millimetres throughout.

Pure Python on purpose (no numpy, shapely or pcbnew), so the audit's measurements can be tested
without KiCad and run in the project venv."""

from __future__ import annotations

import math

Point = tuple[float, float]


def dist(a, b) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def project(p, a, b) -> tuple[float, Point]:
    """(t in [0, 1], closest point) of p on segment a-b."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    L2 = dx * dx + dy * dy
    if L2 == 0:
        return 0.0, (a[0], a[1])
    t = max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / L2))
    return t, (a[0] + t * dx, a[1] + t * dy)


def seg_dist(p, a, b) -> float:
    return dist(p, project(p, a, b)[1])


def seg_seg_dist(a, b, c, d) -> float:
    """Shortest distance between segments a-b and c-d (0 when they cross)."""
    if _crosses(a, b, c, d):
        return 0.0
    return min(seg_dist(a, c, d), seg_dist(b, c, d), seg_dist(c, a, b), seg_dist(d, a, b))


def _orient(a, b, c) -> float:
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _crosses(a, b, c, d) -> bool:
    d1, d2, d3, d4 = _orient(c, d, a), _orient(c, d, b), _orient(a, b, c), _orient(a, b, d)
    return ((d1 > 0) != (d2 > 0)) and ((d3 > 0) != (d4 > 0)) and 0 not in (d1, d2, d3, d4)


def arc_points(start, mid, end, n: int = 12) -> list[Point]:
    """A KiCad arc (three points) as a polyline of n pieces. A straight 'arc' comes back as its chord."""
    c = _circle(start, mid, end)
    if c is None:
        return [tuple(start), tuple(end)]
    cx, cy, r = c
    a0 = math.atan2(start[1] - cy, start[0] - cx)
    am = math.atan2(mid[1] - cy, mid[0] - cx)
    a1 = math.atan2(end[1] - cy, end[0] - cx)
    sweep = (a1 - a0) % (2 * math.pi)
    if (am - a0) % (2 * math.pi) > sweep:     # the arc goes the other way round
        sweep -= 2 * math.pi
    return [(cx + r * math.cos(a0 + sweep * k / n), cy + r * math.sin(a0 + sweep * k / n)) for k in range(n + 1)]


def _circle(a, b, c):
    ax, ay, bx, by, cx, cy = *a, *b, *c
    d = 2 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < 1e-12:
        return None
    ux = ((ax * ax + ay * ay) * (by - cy) + (bx * bx + by * by) * (cy - ay) + (cx * cx + cy * cy) * (ay - by)) / d
    uy = ((ax * ax + ay * ay) * (cx - bx) + (bx * bx + by * by) * (ax - cx) + (cx * cx + cy * cy) * (bx - ax)) / d
    return ux, uy, math.hypot(ax - ux, ay - uy)


def polyline_length(pts) -> float:
    return sum(dist(pts[i], pts[i + 1]) for i in range(len(pts) - 1))


def bbox(pts) -> tuple[float, float, float, float]:
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return min(xs), min(ys), max(xs), max(ys)


def in_ring(p, ring) -> bool:
    """Even-odd point in polygon (ring without the closing point repeated, or with it)."""
    x, y = p
    inside = False
    n = len(ring)
    j = n - 1
    for i in range(n):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def ring_dist(p, ring) -> float:
    """Distance from p to the boundary of a ring."""
    n = len(ring)
    return min(seg_dist(p, ring[i], ring[(i + 1) % n]) for i in range(n))


ROW_MM = 0.5     # height of the bands a ring's edges are sorted into


class Ring:
    """A closed polygon with its edges sorted into horizontal bands, so a point test looks at the
    few edges in its band instead of every edge (a pour's outline has thousands)."""

    def __init__(self, pts):
        self.pts = [tuple(q) for q in pts]
        self.bb = bbox(self.pts)
        self.rows: dict[int, list] = {}
        self.cells: dict[tuple[int, int], list] = {}
        n = len(self.pts)
        for i in range(n):
            a, b = self.pts[i], self.pts[(i + 1) % n]
            for r in range(int(math.floor(min(a[1], b[1]) / ROW_MM)), int(math.floor(max(a[1], b[1]) / ROW_MM)) + 1):
                self.rows.setdefault(r, []).append((a, b))
            self.cells.setdefault((int(math.floor(a[0] / ROW_MM)), int(math.floor(a[1] / ROW_MM))), []).append(a)

    def contains(self, p) -> bool:
        x, y = p
        if not (self.bb[0] <= x <= self.bb[2] and self.bb[1] <= y <= self.bb[3]):
            return False
        inside = False
        for (xi, yi), (xj, yj) in self.rows.get(int(math.floor(y / ROW_MM)), ()):
            if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
                inside = not inside
        return inside

    def edge_dist(self, p, limit: float = math.inf) -> float:
        """Distance from p to the ring's boundary, looking only within `limit` when it is finite."""
        if limit == math.inf:
            n = len(self.pts)
            return min(seg_dist(p, self.pts[i], self.pts[(i + 1) % n]) for i in range(n))
        best = math.inf
        for r in range(int(math.floor((p[1] - limit) / ROW_MM)), int(math.floor((p[1] + limit) / ROW_MM)) + 1):
            for a, b in self.rows.get(r, ()):
                best = min(best, seg_dist(p, a, b))
        return best

    def vertices_in(self, box) -> list:
        out = []
        for cx in range(int(math.floor(box[0] / ROW_MM)), int(math.floor(box[2] / ROW_MM)) + 1):
            for cy in range(int(math.floor(box[1] / ROW_MM)), int(math.floor(box[3] / ROW_MM)) + 1):
                out += [q for q in self.cells.get((cx, cy), ()) if box[0] <= q[0] <= box[2] and box[1] <= q[1] <= box[3]]
        return out


class Region:
    """A filled area: outlines with holes (KiCad's SHAPE_POLY_SET as the dump writes it)."""

    def __init__(self, polys: list[dict]):
        self.polys = []
        for p in polys:
            if len(p.get("outline", [])) < 3:
                continue
            outline = Ring(p["outline"])
            holes = [Ring(h) for h in p.get("holes", []) if len(h) >= 3]
            self.polys.append((outline.bb, outline, holes))

    def __bool__(self) -> bool:
        return bool(self.polys)

    def piece_at(self, p) -> int | None:
        """Index of the outline that contains p (in it and in none of its holes), else None."""
        for k, (bb, outline, holes) in enumerate(self.polys):
            if outline.contains(p) and not any(h.contains(p) for h in holes):
                return k
        return None

    def contains(self, p) -> bool:
        return self.piece_at(p) is not None

    def distance(self, p, limit: float = math.inf) -> float:
        """0 inside, else the distance to the nearest piece (inf when none is within `limit`)."""
        if self.contains(p):
            return 0.0
        best = math.inf
        for bb, outline, holes in self.polys:
            reach = min(best, limit)
            if bb[0] - reach <= p[0] <= bb[2] + reach and bb[1] - reach <= p[1] <= bb[3] + reach:
                best = min(best, outline.edge_dist(p, limit), *(h.edge_dist(p, limit) for h in holes))
        return best

    def pieces_touching(self, shape: "Region", margin: float = 0.0) -> set[int]:
        """Outlines of self that overlap the (small) region `shape`: a vertex of one inside the other."""
        hit = set()
        for sbb, souter, _ in shape.polys:
            box = (sbb[0] - margin, sbb[1] - margin, sbb[2] + margin, sbb[3] + margin)
            for k, (bb, outline, holes) in enumerate(self.polys):
                if bb[2] < box[0] or bb[0] > box[2] or bb[3] < box[1] or bb[1] > box[3]:
                    continue
                if any(outline.contains(q) and not any(h.contains(q) for h in holes) for q in souter.pts):
                    hit.add(k)
                    continue
                if any(souter.contains(q) or (margin and souter.edge_dist(q) <= margin) for q in outline.vertices_in(box)):
                    hit.add(k)
        return hit
