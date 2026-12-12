"""Slide straight runs between two bends to clear nearby copper, preserving directions."""

from collections import defaultdict
from math import dist, hypot

from shapely.geometry import LineString


def shift(points, offset):
    """Intersect a parallel offset of BC with AB and CD."""
    a, b, c, d = points
    dx, dy = c[0] - b[0], c[1] - b[1]
    length = hypot(dx, dy)
    if not length:
        return
    nx, ny = -dy / length, dx / length

    def intersect(p, q):
        u, v = q[0] - p[0], q[1] - p[1]
        scale = nx * u + ny * v
        if abs(scale) < 0.00001:
            return
        t = offset / scale
        if t >= 1:
            return
        return [round(p[0] + t * u, 6), round(p[1] + t * v, 6)]

    left, right = intersect(b, a), intersect(c, d)
    if not left or not right:
        return
    if (right[0] - left[0]) * dx + (right[1] - left[1]) * dy <= 0:
        return
    trial = [a, left, right, d]
    if min(dist(p, q) for p, q in zip(trial, trial[1:])) < 0.07:
        return
    if sum(map(dist, trial, trial[1:])) > sum(map(dist, points, points[1:])) + 0.18:
        return
    return trial


def spread(field, skip):
    """Move only isolated, unbranched bends. Keep each affected chain independent."""
    by_end = defaultdict(list)

    def key(t, p):
        return t["layer"], t["net"], tuple(p)

    for t in field.dump["tracks"]:
        for pt in (t["start"], t["end"]):
            by_end[key(t, pt)].append(t)
    replacements = {}
    reserved = []
    for mid in sorted(
        field.dump["tracks"], key=lambda t: (t["net"], t["start"], t["end"])
    ):
        layer, net = mid["layer"], mid["net"]
        if net in skip or net in field.pairs or not net:
            continue
        b, c = mid["start"], mid["end"]
        ends = [by_end[key(mid, x)] for x in (b, c)]
        if any(len(g) != 2 for g in ends):
            continue
        side = [next((t for t in g if t != mid), None) for g in ends]
        if not all(side) or side[0] == side[1]:
            continue
        chain = [side[0], mid, side[1]]
        if any(t["locked"] or t["id"] in replacements for t in chain):
            continue
        a, d = [
            t["end"] if t["start"] == p else t["start"] for t, p in zip(side, (b, c))
        ]
        points = [a, b, c, d]
        run = LineString(points)
        if run.length > 15 or any(run.distance(g) < 1 for g in reserved):
            continue
        if field.board.boundary.distance(run) < 0.85:
            continue
        obstacles = []
        for t, h, r, ls in field.nearby(run, 0.6):
            if layer not in ls or t in chain:
                continue
            if t.get("rule_area") or t["net"] in field.pairs:
                if run.distance(h) < r + 0.5:
                    break
            if t["net"] == net:
                if LineString([b, c]).distance(h) < r + 0.3:
                    break
                continue
            obstacles.append(
                (h, r, max(field.clearance(net), field.clearance(t["net"]), 0.1))
            )
        else:

            def score(pts):
                cost = 0
                for i, t in enumerate(chain):
                    line = LineString(pts[i : i + 2])
                    for h, r, limit in obstacles:
                        gap = h.distance(line) - r - t["w"] / 2
                        if gap < limit + 0.0001:
                            return 10000
                        if gap < 0.128:
                            cost += 1
                return cost

            original = score(points)
            if original in (0, 10000):
                continue
            best = original
            for offset in (0.032, -0.032, 0.05, -0.05, 0.08, -0.08, 0.12, -0.12):
                trial = shift(points, offset)
                if not trial:
                    continue
                cost = score(trial)
                if cost < best:
                    best, chosen = cost, trial
                    if cost == 0:
                        break
            if best >= original:
                continue
            for i, t in enumerate(chain):
                replacements[t["id"]] = dict(t, start=chosen[i], end=chosen[i + 1])
            reserved.append(run)
    return replacements
