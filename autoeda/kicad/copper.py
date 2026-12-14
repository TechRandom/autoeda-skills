"""Copper geometry shared by local routing and post-route improvements (mm)."""

import math
from collections import defaultdict

from shapely import STRtree, get_parts, union_all
from shapely.geometry import LineString, Point, Polygon

from autoeda.kicad.via_rules import standard_drill


def polygon(p):
    return Polygon(p["outline"], p.get("holes", [])).buffer(0)


def protected(design):
    cfg = design.get("routing", {})
    channels = {
        n for ch in cfg.get("channels", []) for leg in ch["legs"] for n in leg["nets"]
    }
    fast = {
        n
        for c in design.get("netclasses", {}).values()
        if c.get("pair_ohm")
        for n in c.get("nets", [])
    }
    return channels | fast | set(cfg.get("audit", {}).get("fast", []))


class Field:
    """Index unfilled copper and keepouts. Refill and run KiCad after every trial."""

    def __init__(self, design, dump):
        self.dump = dump
        self.via_drill = 0.30 if standard_drill(design) else 0.20
        self.layers = dump["copper_layers"]
        self.pairs = protected(design)
        self.classes = design.get("netclasses", {})
        self.board = union_all([polygon(o) for o in dump["outline"]])
        if self.board.is_empty:
            raise ValueError("Missing board outline")
        self.items = []
        self.radii = {}
        self.extra = []

        def put(t, g, r, ls):
            self.items.append((t, g, r, set(ls)))

        for t in dump["tracks"]:
            if "mid" in t:
                raise ValueError("Local edits require straight tracks")
            put(t, LineString([t["start"], t["end"]]), t["w"] / 2, [t["layer"]])
        for t in dump["vias"]:
            if {t["top"], t["bottom"]} != {self.layers[0], self.layers[-1]}:
                raise ValueError("Through vias required")
            put(t, Point(t["at"]), t["d"] / 2, self.layers)
        for t in dump["pads"]:
            if not t["poly"]:
                raise ValueError("Missing pad outline")
            for p in t["poly"]:
                put(t, polygon(p), 0.006, t["layers"])
        for t in dump["zones"]:
            if t["rule_area"] and (t["no_tracks"] or t["no_vias"]):
                for p in t["outline"]:
                    put(t, polygon(p), 0.006, t["layers"])
        self.tree = STRtree([x[1] for x in self.items])
        self.radius = max((x[2] for x in self.items), default=0)

    def nearby(self, g, reach):
        for i in self.tree.query(g, predicate="dwithin", distance=reach + self.radius):
            yield self.items[i]
        yield from self.extra

    def clearance(self, n):
        cls = self.dump["nets"].get(n, {}).get("class", "Default")
        return self.classes.get(cls, {}).get("clearance_mm", 0.1)

    def obstacles(self, g, n, reach, preferred=0.1, via=False):
        for t, h, r, ls in self.nearby(g, reach + 0.5):
            if t.get("rule_area"):
                if t["no_vias" if via else "no_tracks"]:
                    yield h, ls, r
                continue
            other = t["net"]
            if via and "ref" in t:
                yield h, ls, r + 0.03
            if other == n:
                if via and t.get("drill"):
                    yield h, ls, r + 0.05
                continue
            space = max(
                preferred,
                self.via_drill / 2 + 0.2 - 0.225 if via else 0,
                self.clearance(n),
                self.clearance(other),
                0.24 if other in self.pairs else 0,
            )
            radius = self.radii.get(t.get("id"), r)
            yield (
                h,
                ls,
                max(
                    radius + space, t.get("drill", 0) / 2 + 0.2 if t.get("drill") else 0
                ),
            )


def silk_plan(field, raw):
    """Clip only DRC-identified straight footprint graphics. Leave text and arcs alone."""
    ids = {
        i["uuid"]
        for row in raw["violations"]
        if row["type"] in ("silk_edge_clearance", "silk_over_copper")
        for i in row["items"]
    }
    edits = []
    for t in field.dump.get("silk_lines", []):
        if t["uuid"] not in ids:
            continue
        line = LineString([t["start"], t["end"]])
        layer = field.layers[0 if t["front"] else -1]
        gap = t["width"] / 2 + 0.18
        kept = line.intersection(field.board.buffer(-gap))
        for pad, g, r, ls in field.nearby(line, gap + 0.1):
            if "ref" in pad and layer in ls:
                kept = kept.difference(g.buffer(gap + r))
        if kept.equals(line):
            continue
        pieces = [
            [list(s.coords[0]), list(s.coords[-1])]
            for s in get_parts(kept)
            if s.length >= 0.18
        ]
        edits.append({"uuid": t["uuid"], "pieces": pieces})
    return edits


def widen(field, targets):
    """Split long runs into independently clearance-limited sections."""
    edits = []
    order = sorted(
        field.dump["tracks"],
        key=lambda t: (-targets.get(t["net"], 0), t["net"], t["start"], t["end"]),
    )
    for t in order:
        net = t["net"]
        target = targets.get(net, 0.127)
        if t["locked"] or net in field.pairs or t["w"] >= target:
            continue
        line = LineString([t["start"], t["end"]])
        if line.length < 0.00001:
            continue
        n = max(1, int(line.length / 0.34)) if net in targets else 1
        bounds = [
            list(line.interpolate(j / n, normalized=True).coords[0])
            for j in range(n + 1)
        ]
        obs = []
        for h, ls, r in field.obstacles(line, net, target / 2, 0.102):
            if t["layer"] not in ls:
                continue
            # Preserve preferred gaps. At an already tight escape, allow a
            # narrow segment to reach 0.127 without creating a new advisory pair.
            if t["w"] >= 0.127 or h.distance(line) - r - t["w"] / 2 >= 0.025:
                r += 0.027
            obs.append((h, r))
        steps = sorted(
            set(
                [target]
                + [
                    w
                    for w in (
                        0.127,
                        0.15,
                        0.2,
                        0.25,
                        0.3,
                        0.4,
                        0.5,
                        0.6,
                        0.8,
                        1.0,
                        1.2,
                        1.5,
                        2.0,
                    )
                    if t["w"] < w < target
                ]
            )
        )
        parts = []
        for a, b in zip(bounds, bounds[1:]):
            seg = LineString([a, b])
            maxw = (
                min(
                    [field.board.boundary.distance(seg) - 0.306]
                    + [h.distance(seg) - r for h, r in obs]
                )
                * 2
            )
            width = max([t["w"]] + [w for w in steps if w <= maxw])
            if parts and parts[-1]["w"] == width:
                parts[-1]["end"] = b
            else:
                parts.append(dict(net=net, start=a, end=b, w=width, layer=t["layer"]))
        if any(p["w"] > t["w"] for p in parts):
            edits.append({"old": t, "new": parts})
            field.radii[t["id"]] = max(p["w"] for p in parts) / 2
            field.radius = max(field.radius, field.radii[t["id"]])
    return edits


def stitches(field, design, goal):
    """Find closer ground stitches with copper on two layers, including a reference plane."""
    from autoeda.kicad.pair_returns import sites

    ground = design["board"].get("stack", {}).get("ground", "GND")
    planes = set(design["board"].get("planes", []))
    copper = defaultdict(list)
    for z in field.dump["zones"]:
        if z["net"] == ground:
            for layer, polys in z["fills"].items():
                copper[layer].extend(polygon(p) for p in polys)
    areas = {l: union_all(ps) for l, ps in copper.items()}
    vias = [v["at"] for v in field.dump["vias"] if v["net"] == ground]
    changes = []
    for v in sorted(field.dump["vias"], key=lambda x: x["at"]):
        if v["net"] not in field.pairs:
            continue
        p = v["at"]
        old = min((math.dist(a, p) for a in vias), default=math.inf)
        if old <= goal:
            continue
        obstacles = list(field.obstacles(Point(p), ground, goal + 0.5, 0.129, True))
        for at in sites(p, (v["d"] + 0.45) / 2 + 0.242, min(old - 0.08, goal)):
            pt = Point(at)
            if not field.board.contains(pt) or pt.distance(field.board.boundary) < 0.54:
                continue
            if any(pt.distance(h) < r + 0.226 for h, _, r in obstacles):
                continue
            hits = {l for l, area in areas.items() if area.contains(pt)}
            if len(hits) < 2 or not hits & planes:
                continue
            new = dict(net=ground, at=list(at), d=0.45, drill=field.via_drill)
            field.extra.append((new, pt, 0.225, set(field.layers)))
            vias.append(at)
            changes.append(new)
            break
    return changes
