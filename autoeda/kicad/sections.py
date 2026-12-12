"""Extract local pair cross sections from the routed board, including inner layers."""

from __future__ import annotations

import math
from collections import Counter, defaultdict

from autoeda.checks.field import cross_section
from autoeda.checks.impedance import STACKS
from autoeda.kicad.audit_geom import project, seg_dist
from autoeda.kicad.audit_pairs import _fills


def _samples(t):
    a, b = t["start"], t["end"]
    size = math.dist(a, b)
    n = max(1, math.ceil(size / 0.2))
    for i in range(n):
        yield tuple(x + (y - x) * (i + 0.5) / n for x, y in zip(a, b)), size / n


def _mate(point, t, others):
    """Only parallel runs with a common perpendicular qualify."""
    a, b = t["start"], t["end"]
    dx, dy = b[0] - a[0], b[1] - a[1]
    best = None
    for m in others:
        if m["layer"] != t["layer"] or "mid" in m:
            continue
        c, d = m["start"], m["end"]
        pos, q = project(point, c, d)
        if not 0 < pos < 1:
            continue
        if abs(dx * (d[1] - c[1]) - dy * (d[0] - c[0])) > 0.01 * math.dist(
            a, b
        ) * math.dist(c, d):
            continue
        gap = math.dist(point, q) - (m["w"] + t["w"]) / 2
        if 0 < gap <= 2.0 and (not best or gap < best[0]):
            best = gap, q, m
    return best


def _geometry(stack, planes, layer):
    if not stack.depth or layer not in stack.depth:
        return None
    i = stack.layers.index(layer)
    prev = next((l for l in reversed(stack.layers[:i]) if l in planes), None)
    nxt = next((l for l in stack.layers[i + 1 :] if l in planes), None)
    if i and not prev or i < len(stack.layers) - 1 and not nxt:
        return None
    refs = [v for v in (prev, nxt) if v]
    if not refs:
        return None
    t = stack.thickness[layer]
    z = stack.depth[layer]
    heights = [
        round(abs(stack.depth[l] - z) - (stack.thickness[l] + t) / 2, 6) for l in refs
    ]
    return refs, t, heights[0], heights[1] if len(heights) > 1 else None


def sensitivity(geometry, target, tolerance, settings):
    """Sweep independent etch and stack height extremes at fixed trace centres."""
    from itertools import product

    w1, w2, gap, cu, h1, h2, er = geometry
    etch = settings.get("width_mm", 0)
    height = settings.get("height_fraction", 0)
    if not 0 <= etch < min(w1, w2, gap) or not 0 <= height < 1:
        return {"status": "unsupported", "reason": "Nonphysical process corner"}
    try:
        values = [
            cross_section(
                w1 + dw,
                w2 + dw,
                gap - dw,
                cu,
                h1 * (1 + dh),
                h2 * (1 + dh) if h2 else None,
                er,
                resolution=12,
            )[0]
            for dw, dh in product({-etch, etch}, {-height, height})
        ]
    except (ImportError, ValueError, ArithmeticError):
        return {"status": "unsupported", "reason": "Field solver unavailable"}
    if not all(math.isfinite(x) for x in values):
        return {"status": "unsupported", "reason": "Nonfinite field estimate"}
    return {
        "min_ohm": round(min(values), 2),
        "max_ohm": round(max(values), 2),
        "status": "outside"
        if any(abs(x - target) > target * tolerance for x in values)
        else "inside",
    }


def analyze(design, dump, stack, find):
    """Report both legs independently. Retain unknown lengths and return risks."""
    cfg = design["routing"].get("audit", {})
    planes = design["board"].get("planes", [])
    er = cfg.get("er", STACKS.get(stack.name, {}).get("er"))
    fills = _fills(dump)
    tracks = defaultdict(list)
    for t in dump["tracks"]:
        tracks[t["net"]].append(t)
    results = {}
    for channel in design["routing"]["channels"]:
        for leg in channel["legs"]:
            p, n = leg["nets"]
            if p in results:
                continue
            goal = channel.get("target_ohm", 90)
            tolerance = cfg.get("pair_tolerance", 0.15)
            pair = {
                "nets": [p, n],
                "target_ohm": goal,
                "er": er,
                "traces": {},
                "status": "unverified",
            }
            results[p] = pair
            for net, other in ((p, n), (n, p)):
                bins = Counter()
                problems = Counter()
                ids = {}
                total = outside = 0.0
                for t in tracks[net]:
                    layer = t["layer"]
                    geom = _geometry(stack, planes, layer)
                    sections = []
                    for pt, size in _samples(t):
                        total += size
                        mate = _mate(pt, t, tracks[other])
                        if not geom or not er or not mate or "mid" in t:
                            reason = (
                                "missing stack or planes"
                                if not geom or not er
                                else "no parallel mate or curved"
                            )
                            problems[reason] += size
                            sections.append((size, None))
                            continue
                        gap, q, m = mate
                        refs, cu, h1, h2 = geom
                        mid = tuple((x + y) / 2 for x, y in zip(pt, q))
                        grounds = []
                        for layer_ref in refs:
                            grounds.append(
                                {
                                    g
                                    for (g, l), reg in fills.items()
                                    if l == layer_ref
                                    and g
                                    and all(reg.contains(x) for x in (pt, mid, q))
                                }
                            )
                        if not all(grounds):
                            problems["reference void"] += size
                            sections.append((size, None))
                            continue
                        if not set.intersection(*grounds):
                            problems["different reference nets"] += size
                        # A nearby third conductor invalidates the two-conductor
                        # approximation. Include the signal layer facing an inner pair.
                        nearby = any(
                            seg_dist(mid, x["start"], x["end"])
                            < (gap + t["w"] + m["w"] + x["w"]) / 2 + 0.1
                            for x in dump["tracks"]
                            if x["net"] not in (p, n)
                            and abs(stack.depth[x["layer"]] - stack.depth[layer])
                            < min(h1, h2 or h1)
                        )
                        if nearby:
                            problems["nearby copper"] += size
                            sections.append((size, None))
                            continue
                        w1, w2 = sorted([t["w"], m["w"]])
                        # Quantize only the solver cache, not the measured gap report.
                        spacing = max(0.01, round(gap, 2))
                        try:
                            ohm, ps = cross_section(
                                w1, w2, spacing, cu, h1, h2, er, resolution=12
                            )
                        except (ImportError, ValueError, ArithmeticError):
                            problems["solver unavailable or unsupported geometry"] += (
                                size
                            )
                            sections.append((size, None))
                            continue
                        key = (
                            layer,
                            w1,
                            w2,
                            spacing,
                            round(ohm, 2),
                            round(ps, 4),
                            tuple(refs),
                        )
                        bins[key] += size
                        sections.append((size, key))
                        if abs(ohm - goal) > goal * tolerance:
                            outside += size
                    # Mean local section for the longitudinal line model.
                    known = sum(sz for sz, k in sections if k)
                    if known:
                        ids[t["id"]] = {
                            "ohm": round(
                                sum(sz * k[4] for sz, k in sections if k) / known, 3
                            ),
                            "ps_mm": round(
                                sum(sz * k[5] for sz, k in sections if k) / known, 4
                            ),
                            "coverage": round(known / sum(sz for sz, k in sections), 4),
                        }
                pair["traces"][net] = {
                    "length_mm": round(total, 3),
                    "estimated_mm": round(sum(bins.values()), 3),
                    "outside_mm": round(outside, 3),
                    "cautions_mm": {k: round(v, 3) for k, v in problems.items()},
                    "profiles": [
                        dict(
                            layer=k[0],
                            widths_mm=k[1:3],
                            gap_mm=k[3],
                            ohm=k[4],
                            ps_mm=k[5],
                            references=k[6],
                            length_mm=round(v, 3),
                        )
                        for k, v in bins.most_common()
                    ],
                    "tracks": ids,
                }
                sweep = cfg.get("impedance_sweep")
                if sweep:
                    trace = pair["traces"][net]
                    trace["sweep"] = sweep
                    totals = Counter()
                    for profile in trace["profiles"]:
                        _, cu, h1, h2 = _geometry(stack, planes, profile["layer"])
                        geometry = (
                            *profile["widths_mm"],
                            profile["gap_mm"],
                            cu,
                            h1,
                            h2,
                            er,
                        )
                        result = sensitivity(geometry, goal, tolerance, sweep)
                        profile["corners"] = result
                        totals[result["status"]] += profile["length_mm"]
                    trace["corner_lengths_mm"] = {
                        key: round(value, 3) for key, value in totals.items()
                    }
                    if totals["outside"] or totals["unsupported"]:
                        find(
                            "warning",
                            "field",
                            f"{net}: {totals['outside']:.2f} mm outside the impedance band at a process corner, "
                            f"{totals['unsupported']:.2f} mm unsupported",
                            net=net,
                            action="Confirm etch and dielectric tolerances with the fabricator.",
                        )
                if outside:
                    find(
                        "warning",
                        "field",
                        f"{net}: {outside:.2f} mm estimated outside {goal:g} ohm +/- {tolerance:.0%}",
                        net=net,
                        action="inspect the actual width, separation and return layers",
                    )
            find(
                "unverified",
                "field",
                f"{p}/{n}: quasi-static estimates only, no qualified fabrication profile",
                net=p,
                action="confirm dielectric, mask, etch and local reference geometry with the fabricator",
            )
    return list(results.values())
