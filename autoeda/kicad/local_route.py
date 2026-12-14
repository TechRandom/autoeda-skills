"""Bounded local routing on actual pad polygons, tracks and via barrels."""

from __future__ import annotations

import heapq
import math
from itertools import combinations

import numpy as np
from shapely import contains_xy, intersects_xy
from shapely.geometry import box

from autoeda.kicad.copper import Field, protected


def islands(field, net):
    groups = []
    for t, g, r, ls in field.items:
        if t.get("net") != net:
            continue
        # Pad outlines include a safety margin for obstacles only.
        r = 0 if "ref" in t else r
        merged = [(t, g, r, ls)]
        for group in groups[:]:
            if any(
                ls & other and g.distance(h) <= r + s + 1e-6 for _, h, s, other in group
            ):
                groups.remove(group)
                merged.extend(group)
        groups.append(merged)
    return groups


def seeds(group, layers):
    for t, g, _, ls in group:
        for l in sorted(ls.intersection(layers)):
            z = layers.index(l)
            if "at" in t:
                yield (*t["at"], z)
            else:
                n = math.ceil(g.length / 0.2)
                for i in range(n + 1):
                    yield (*g.interpolate(i / max(1, n), normalized=True).coords[0], z)


def search(ok, vias, start, end, step):
    """Eight-way grid A* with a bend cost and paired entry/exit for through holes."""
    layers, h, w = ok.shape
    if not start or not end:
        return []
    xmin, xmax = min(i[0] for i in end), max(i[0] for i in end)
    ymin, ymax = min(i[1] for i in end), max(i[1] for i in end)

    def estimate(x, y):
        u = max(0, xmin - x, x - xmax)
        v = max(0, ymin - y, y - ymax)
        return max(u, v) + 0.4142 * min(u, v)

    queue = [(estimate(i[0], i[1]), 0, i) for i in start]
    heapq.heapify(queue)
    cost = dict.fromkeys(start, 0)
    prev = dict.fromkeys(start, None)
    directions = [(i, j) for i in (-1, 0, 1) for j in (-1, 0, 1) if i or j]
    while queue:
        _, g, at = heapq.heappop(queue)
        if cost[at] < g:
            continue
        if at in end:
            path = []
            while at is not None:
                path.append(at)
                at = prev[at]
            return path[::-1]
        x, y, z = at
        moves = [
            (x + dx, y + dy, z, 1.414214 if dx * dy else 1.0) for dx, dy in directions
        ]
        if vias[y, x]:
            moves.extend((x, y, k, 2.0 / step) for k in range(layers) if k != z)
        for i, j, k, d in moves:
            if not (0 <= i < w and 0 <= j < h and ok[k, j, i]):
                continue
            nxt = i, j, k
            bend = prev[at] and prev[at] != (2 * x - i, 2 * y - j, z)
            new = g + d + (0.15 / step if bend else 0)
            if new >= cost.get(nxt, math.inf):
                continue
            prev[nxt] = at
            cost[nxt] = new
            heapq.heappush(queue, (new + estimate(i, j), new, nxt))
    return []


def join(field, net, groups, layers, width, step, margin):
    seeds_by_group = [list(seeds(group, layers)) for group in groups]
    closest = min(
        (
            (math.dist(i[:2], j[:2]), i, j, left, right)
            for left, right in combinations(range(len(groups)), 2)
            for i in seeds_by_group[left]
            for j in seeds_by_group[right]
        ),
        default=None,
    )
    if not closest:
        return []
    _, a, b, left, right = closest
    x0, y0 = [min(a[i], b[i]) - margin for i in [0, 1]]
    w, h = [math.ceil((abs(a[i] - b[i]) + 2 * margin) / step) + 1 for i in [0, 1]]
    if w * h * len(layers) > 1500000:
        return []
    xs = x0 + np.arange(w) * step
    ys = y0 + np.arange(h) * step
    area = box(xs[0], ys[0], xs[-1], ys[-1])

    def mask(radius):
        return contains_xy(field.board.buffer(-0.31 - radius), xs, ys[:, None])

    ok = np.stack([mask(width / 2)] * len(layers))
    vias = mask(0.225)
    for drilling in [True, False]:
        radius = 0.225 if drilling else width / 2
        for g, ls, r in field.obstacles(area, net, radius, via=drilling):
            shape = g.buffer(r + radius + 0.005)
            a1, b1, a2, b2 = shape.bounds
            u = slice(*xs.searchsorted([a1, a2 + 1e-7]))
            v = slice(*ys.searchsorted([b1, b2 + 1e-7]))
            if u.start >= u.stop or v.start >= v.stop:
                continue
            legal = ~intersects_xy(shape, xs[u], ys[v, None])
            if drilling:
                vias[v, u] &= legal
            else:
                for k, l in enumerate(layers):
                    if l in ls:
                        ok[k, v, u] &= legal

    def points(group):
        for x, y, z in group:
            i, j = round((x - x0) / step), round((y - y0) / step)
            if 0 <= i < w and 0 <= j < h and ok[z, j, i]:
                yield i, j, z

    path = search(
        ok,
        vias,
        set(points(seeds_by_group[left])),
        set(points(seeds_by_group[right])),
        step,
    )
    if len(path) < 2:
        return []
    turns = (
        [path[0]]
        + [
            j
            for i, j, k in zip(path, path[1:], path[2:])
            if any(u + w != 2 * v for u, v, w in zip(i, j, k))
        ]
        + [path[-1]]
    )

    def point(node):
        return [round(float(xs[node[0]]), 6), round(float(ys[node[1]]), 6)]

    items = []
    for i, j in zip(turns, turns[1:]):
        if i[2] != j[2]:
            items.append(
                dict(
                    net=net,
                    at=point(i),
                    d=0.45,
                    drill=field.via_drill,
                    top=field.layers[0],
                    bottom=field.layers[-1],
                )
            )
        else:
            items.append(
                dict(net=net, start=point(i), end=point(j), w=width, layer=layers[i[2]])
            )
    return items


def plan_repair(design, dump):
    cfg = design.get("routing", {}).get("local_repair", {})
    names = cfg.get("nets")
    rip = cfg.get("ripup", [])
    blocked = protected(design) | {z["net"] for z in dump["zones"]}
    if (
        not isinstance(names, list)
        or not names
        or not isinstance(rip, list)
        or any(
            not isinstance(n, str) or n not in dump["nets"] or n in blocked
            for n in names + rip
        )
    ):
        raise ValueError("local_repair requires known non-plane, non-channel nets")
    if len(set(names + rip)) > 24:
        raise ValueError("Limit local repair to 24 nets")
    if set(cfg) - {"nets", "ripup", "min_mm", "grid_mm", "margin_mm"} or set(
        cfg.get("min_mm", {})
    ) - set(names + rip):
        raise ValueError("Unknown local repair option or width override")
    step = cfg.get("grid_mm", 0.04)
    margin = cfg.get("margin_mm", 3.0)
    if not 0.02 <= step <= 0.06 or not 0.5 <= margin <= 10:
        raise ValueError("Invalid local grid or margin")
    work = dump.copy()
    removed = []
    added = []
    for kind in ("tracks", "vias"):
        removed.extend(t for t in dump[kind] if t["net"] in rip and not t["locked"])
        work[kind] = [t for t in dump[kind] if t["net"] not in rip or t["locked"]]
    details = {}
    for net in dict.fromkeys(names + rip):
        field = Field(design, work)
        cls = field.classes.get(dump["nets"][net].get("class"), {})
        layers = [l for l in field.layers if l not in design["board"].get("planes", [])]
        if cls.get("layers") == "outer":
            layers = [l for l in layers if l in (field.layers[0], field.layers[-1])]
        width = cls.get("track_mm", 0.15)
        low = cfg.get("min_mm", {}).get(net, width)
        if not 0.09 <= low <= width:
            raise ValueError("Invalid minimum width for " + net)
        groups = islands(field, net)
        initial = len(groups)
        details[net] = {"islands": initial}
        while len(groups) > 1:
            tracks = []
            for size in dict.fromkeys((width, low)):
                tracks = join(field, net, groups, layers, size, step, margin)
                if tracks:
                    break
            if not tracks:
                break
            for t in tracks:
                t.update(id="local" + str(len(added)), locked=False)
                added.append(t)
                work["vias" if "at" in t else "tracks"].append(t)
            field = Field(design, work)
            merged = islands(field, net)
            if len(merged) >= len(groups):
                raise ValueError("Grid failed to join copper on " + net)
            groups = merged
        details[net]["remaining"] = len(groups)
        if net in rip and len(groups) != 1:
            return dict(add=[], remove=[], silk=[], details=details)
    return dict(add=added, remove=removed, silk=[], details=details)
