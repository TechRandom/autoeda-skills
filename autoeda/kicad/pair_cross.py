"""Balanced local crossover candidates. All coordinates and lengths are in mm.

Both conductors change layer twice. One crosses on the auxiliary layer while
the other stays on the original layer, then they exchange layers. The second
excursion is longer in projection to match the first one's diagonal length.
The caller checks the complete candidate, including both launches, before use.
"""

from __future__ import annotations

import math

from autoeda.kicad.pair_grid import normal, pair_tracks, unit


def _sites(path, grid, span, layers, aux):
    """Prefer the centre of the longest straight, leaving room for the mitres."""
    choices = []
    start = 0
    for stop in range(1, len(path) + 1):
        if stop < len(path) and path[start][2:] == path[stop][2:]:
            continue
        layer, direction = path[start][2:]
        dx, dy = unit(direction)
        step = grid.res * (math.sqrt(2) if dx and dy else 1)
        count = math.ceil(span / step)
        lower, upper = start + 1, stop - 2 - count
        if layers[layer] != aux:
            for i in range(lower, upper + 1):
                choices.append((-min(i - lower, upper - i) * step, i, i + count))
        start = stop
    for _, i, j in sorted(choices):
        yield i, j


def candidates(
    grid, path, half_pitch, sign, via_half, layers, aux, nets, width, diameter, drill, *, reverse=False
):
    spread = max(half_pitch + 0.1, via_half + 0.05)
    taper = spread - half_pitch
    guard = max(0.20, diameter / 2)
    first = 2 * (spread + guard)
    second = first + 2 * spread * (math.sqrt(2) - 1)
    span = 2 * taper + first + second
    for i, j in _sites(path, grid, span, layers, aux):
        x, y = grid.xy(*path[i][:2])
        layer, direction = path[i][2:]
        u, v = unit(direction), normal(direction)
        length = math.dist((x, y), grid.xy(*path[j][:2]))
        a = taper + (length - span) / 2
        b, c = a + first, a + first + second

        def at(along, offset):
            return (x + u[0] * along + v[0] * offset, y + u[1] * along + v[1] * offset)

        left = pair_tracks(grid, path[: i + 1], half_pitch, sign, via_half)
        right = pair_tracks(grid, path[j:], half_pitch, -sign, via_half)
        route = {k: left[k] + right[k] for k in left}
        for first_net in (nets[::-1] if reverse else nets):
            items = []
            for net, polarity in zip(nets, (sign, -sign)):
                s, h = spread * polarity, half_pitch * polarity
                front = layers[layer]
                crossing, balance = (aux, front) if net == first_net else (front, aux)
                points = [
                    at(0, h),
                    at(taper, s),
                    at(a, s),
                    at(a + guard, s),
                    at(b - guard, -s),
                    at(b, -s),
                    at(c, -s),
                    at(length - taper, -s),
                    at(length, -h),
                ]
                stack = [
                    front,
                    front,
                    crossing,
                    crossing,
                    crossing,
                    balance,
                    front,
                    front,
                ]
                for p, q, copper in zip(points, points[1:], stack):
                    if math.dist(p, q) > 1e-6:
                        items.append(
                            {
                                "kind": "seg",
                                "net": net,
                                "a": p,
                                "b": q,
                                "w": width,
                                "layer": copper,
                            }
                        )
                for k in (2, 5) if net == first_net else (5, 6):
                    items.append(
                        {
                            "kind": "via",
                            "net": net,
                            "c": points[k],
                            "d": diameter,
                            "drill": drill,
                        }
                    )
            yield (
                route,
                items,
                {
                    "start_mm": (x, y),
                    "end_mm": at(length, 0),
                    "layer": layers[layer],
                    "auxiliary": aux,
                    "crossing_net": first_net,
                    "vias_per_net": 2,
                    "auxiliary_mm_per_net": round(second, 4),
                },
            )
