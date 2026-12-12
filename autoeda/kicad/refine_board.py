"""Short pad escapes after session import. Geometry is in integer KiCad units (nm).

Run on a disposable PCB via autoeda.kicad.refine. No pcbnew dependency for the
path search. Keep both endpoints, including the pad centre and any junction.
"""

from __future__ import annotations

import json
import math
import sys
from collections import defaultdict
from pathlib import Path

from autoeda.kicad.audit_geom import seg_dist, seg_seg_dist

MM = 1_000_000
MAX_LENGTH = 5 * MM
MAX_CHANGE = 300_000  # cap both shortening and centreline movement


def length(points):
    return sum(math.dist(a, b) for a, b in zip(points, points[1:]))


def options(points, widths, target):
    """Try a straight trace or one 45-degree bend, then just remove neckdowns.

    Rank a tiny offset inside the source pad ahead of a visible kink at
    the far end. Never thin a wider trace, move an anchor or add length.
    """
    original = length(points)
    if not 0 < original <= MAX_LENGTH or not target or max(widths) > target:
        return
    thin = min(widths) < target
    a, b = points[0], points[-1]
    dx, dy = b[0] - a[0], b[1] - a[1]
    diag = min(abs(dx), abs(dy))
    if diag == 0 or abs(dx) == abs(dy):
        paths = [(a, b)]
    else:
        u, v = diag if dx > 0 else -diag, diag if dy > 0 else -diag
        paths = [(a, (a[0] + u, a[1] + v), b), (a, (b[0] - u, b[1] - v), b)]
        paths.sort(key=lambda path: math.dist(a, path[1]))
    for path in paths:
        if len(path) >= len(points) or not -1 <= original - length(path) <= MAX_CHANGE:
            continue
        if any(min(seg_dist(p, i, j) for i, j in zip(path, path[1:])) > MAX_CHANGE for p in points):
            continue
        # Don't trade a smooth pair of bends for a tiny exposed elbow.
        if len(path) == 3 and math.dist(path[1], b) < target:
            continue
        yield path
    if thin:
        yield tuple(points)


def _xy(p):
    return int(p.x), int(p.y)


def _box(pad):
    box = pad.GetBoundingBox()
    return box.GetLeft(), box.GetTop(), box.GetRight(), box.GetBottom()


def _pad_distance(a, b, box):
    x, y, u, v = box
    if any(x <= i <= u and y <= j <= v for i, j in (a, b)):
        return 0
    corners = [(x, y), (x, v), (u, v), (u, y)]
    return min(seg_seg_dist(a, b, p, q) for p, q in zip(corners, corners[1:] + corners[:1]))


def _clear(old, path, width, obstacles):
    """Check whole segments, including same-net contacts in segment interiors.

    Obstacles are (segment or pad box, radius, clearance). None for clearance
    denotes our net. Only shared endpoints may touch on the same net.
    """
    for shape, radius, clearance in obstacles:
        pad = len(shape) == 4

        def distance(a, b):
            return _pad_distance(a, b, shape) if pad else seg_seg_dist(a, b, *shape)

        if clearance is not None:
            if any(distance(a, b) < width / 2 + radius + clearance for a, b in zip(path, path[1:])):
                return False
            continue
        # No new or lost intermediate contacts (e.g. an unsplit T or a via
        # lying on the middle of a track). DRC alone can miss redundant ones.
        anchors = (path[0], path[-1])
        shared = [p for p in anchors if (_pad_distance(p, p, shape) == 0 if pad else p in shape)]
        if len(path) == len(old) + 1:
            # Width-only fallback. Preserve existing contacts and don't bridge a gap.
            if any(radius + w/2 < distance(a, b) <= radius + width/2 for a, b, w in old if w < width):
                return False
            continue
        if not shared:
            if any(distance(a, b) <= radius + w / 2 for a, b, w in old):
                return False
            if any(distance(a, b) <= radius + width / 2 for a, b in zip(path, path[1:])):
                return False
        elif not pad and shape[0] != shape[1]:
            for p in shared:
                q = path[1] if p == path[0] else path[-2]
                other = shape[1] if p == shape[0] else shape[0]
                # Don't fold back alongside another branch or make an acute junction.
                if (q[0]-p[0])*(other[0]-p[0]) + (q[1]-p[1])*(other[1]-p[1]) > 0:
                    return False
    return True


def _chains(tracks, pads, vias, ref):
    incident = defaultdict(list)
    for i, (a, b, _) in tracks.items():
        incident[a].append(i)
        incident[b].append(i)
    anchors = {p for p, *_ in pads} | {p for p, *_ in vias}
    seen = set()
    for start, owner, pin, net, _ in sorted(pads):
        if ref and ref != owner:
            continue
        for i in incident[start]:
            p, ids = start, []
            while i not in seen:
                seen.add(i)
                ids.append(i)
                a, b, _ = tracks[i]
                p = b if p == a else a
                if p in anchors or len(incident[p]) != 2:
                    if p != start and len(ids) <= 8:
                        yield owner, pin, net, start, ids
                    break
                i = next(j for j in incident[p] if j != i)


def _nearby(old, ids, net, tracks, nets, vias, pads, rules, width):
    # Conservative pad boxes. DRC on the refilled trial is authoritative
    # for custom outlines, rule areas, drills, zones and class clearances.
    xs, ys = zip(*(p for a, b, _ in old for p in (a, b)))
    x, y, u, v = min(xs), min(ys), max(xs), max(ys)

    def gap(n):
        return None if n == net else max(rules[net][1], rules[n][1])

    def near(box, margin):
        return (box[0] <= u+margin and box[1] <= v+margin and
                box[2] >= x-margin and box[3] >= y-margin)

    for i, (a, b, w) in tracks.items():
        if i in ids:
            continue
        clr = gap(nets[i])
        margin = (width+w)/2 + (clr or 0)
        if near((min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1])), margin):
            yield (a, b), w/2, clr
    for p, n, diameter in vias:
        clr = gap(n)
        if near(p+p, (diameter+width)/2 + (clr or 0)):
            yield (p, p), diameter/2, clr
    for _, _, _, n, box in pads:
        clr = gap(n)
        if near(box, width/2 + (clr or 0)):
            yield box, 0, clr


def refine(pcb, include, exclude, ref):
    import pcbnew as k

    project = json.loads(pcb.with_suffix(".kicad_pro").read_bytes())
    classes = {c["name"]: c for c in project["net_settings"]["classes"]}
    minimum = project["board"]["design_settings"]["rules"].get("min_clearance", 0)
    board = k.LoadBoard(str(pcb))
    rules = {}
    for name, net in board.GetNetsByName().items():
        cls = classes.get(net.GetNetClassName(), {})
        rules[str(name)] = (k.FromMM(cls.get("track_width", 0)),
                            k.FromMM(max(minimum, cls.get("clearance", 0))))
    rules.setdefault("", (0, k.FromMM(minimum)))
    items = list(board.GetTracks())
    skip = set(exclude) | {z.GetNetname() for z in board.Zones() if not z.GetIsRuleArea()}
    # Arcs may be part of tuning patterns. Don't model them as chords.
    skip.update(t.GetNetname() for t in items if t.GetClass() not in ("PCB_TRACK", "PCB_VIA"))
    changes = []
    remove = []
    for layer in (k.F_Cu, k.B_Cu):
        lines = {i: t for i, t in enumerate(items) if t.GetClass() == "PCB_TRACK" and t.GetLayer() == layer}
        tracks = {i: (_xy(t.GetStart()), _xy(t.GetEnd()), t.GetWidth()) for i, t in lines.items()}
        nets = {i: t.GetNetname() for i, t in lines.items()}
        vias = [(_xy(t.GetPosition()), t.GetNetname(), t.GetWidth(layer))
                for t in items if t.GetClass() == "PCB_VIA" and t.IsOnLayer(layer)]
        pads = [(_xy(p.GetPosition()), f.GetReference(), p.GetNumber(), p.GetNetname(), _box(p))
                for f in board.GetFootprints() for p in f.Pads() if p.IsOnLayer(layer) or p.HasHole()]
        for owner, pin, net, start, ids in _chains(tracks, pads, vias, ref):
            if not net or net in skip or (include and net not in include):
                continue
            if any(nets[i] != net or lines[i].IsLocked() or lines[i].GetParentGroup() for i in ids):
                continue
            old = [tracks[i] for i in ids]
            points = [start]
            for a, b, _ in old:
                points.append(b if a == points[-1] else a)
            target = rules[net][0]
            widths = [w for _, _, w in old]
            for path in options(points, widths, target):
                if not _clear(old, path, target, _nearby(old, ids, net, tracks, nets, vias, pads, rules, target)):
                    continue
                for i in ids:
                    del tracks[i]
                for i, a, b in zip(ids, path, path[1:]):
                    t = lines[i]
                    if len(path) == len(points):  # Preserve original track direction when only widening.
                        a, b = _xy(t.GetStart()), _xy(t.GetEnd())
                    tracks[i] = (a, b, target)
                    t.SetStart(k.VECTOR2I(*a))
                    t.SetEnd(k.VECTOR2I(*b))
                    t.SetWidth(target)
                for i in ids[len(path)-1:]:
                    remove.append(lines[i])
                changes.append({"pad": f"{owner}.{pin}", "net": net, "layer": board.GetLayerName(layer),
                                "segments_before": len(old), "segments_after": len(path)-1,
                                "min_before_mm": min(widths)/MM, "width_mm": target/MM,
                                "saved_mm": round((length(points)-length(path))/MM, 6)})
                break
    if changes:
        for item in remove:
            board.Delete(item)
        k.ZONE_FILLER(board).Fill(board.Zones())
        if not k.SaveBoard(str(pcb), board, True):  # keep project settings byte-for-byte
            raise RuntimeError("Could not save refined board")
    return changes


if __name__ == "__main__":
    print(json.dumps({"changes": refine(Path(sys.argv[1]), **json.loads(sys.argv[2]))}))
