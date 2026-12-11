"""The copper of one net as a resistor network, for the routing audit (autoeda.kicad.audit).

Built from autoeda.kicad.audit_dump's JSON. Nodes are the places copper joins: a pad (one node
per copper layer for a plated hole), a via (one per layer it spans) and every track end or
junction. Tracks are resistors rho L / (w t); a via or plated hole is a barrel between each pair of
neighbouring layers, rho dz / (pi (drill - p) p) with plating p. Pours are joined for connectivity
only (`zone` links): their resistance is a two-dimensional problem this module does not solve, so
callers report a path that needs a pour as unmodelled.

Two pieces of copper of the same net join where they overlap: a track end within a pad, a via, or
another track's width (a T junction splits that track there). Crossings in the middle of two
tracks are not found (the router does not make them on one net).
"""

from __future__ import annotations

import heapq
import itertools
import math
from dataclasses import dataclass, field

from autoeda.kicad.audit_geom import Region, arc_points, dist, polyline_length, project

RHO_OHM_MM = 1.72e-5          # annealed copper at 20 C, ohm mm (IEC 60028: 1/58 ohm mm2/m)
TEMP_COEFF = 0.00393          # per kelvin
EPS = 1e-4                    # mm: overlaps smaller than this are not counted


@dataclass
class Stack:
    """Copper layer names top to bottom, each one's thickness and the depth of its middle (mm)."""
    layers: list[str]
    thickness: dict[str, float]
    depth: dict[str, float] | None = None   # None: the dielectric thicknesses are not known
    plating_mm: float = 0.018
    name: str | None = None
    source: str = ""

    def barrel_mm(self, a: str, b: str) -> float | None:
        if self.depth is None:
            return None
        return abs(self.depth[a] - self.depth[b])

    def span(self, top: str, bottom: str) -> list[str]:
        i, j = self.layers.index(top), self.layers.index(bottom)
        return self.layers[min(i, j):max(i, j) + 1]


@dataclass
class Edge:
    u: int
    v: int
    kind: str                 # "track", "barrel", "zone"
    ohms: float | None        # None: connectivity only
    length_mm: float = 0.0
    width_mm: float | None = None
    layer: str | None = None
    track: str | None = None  # track id from the dump
    a: tuple | None = None    # end points of this piece of track
    b: tuple | None = None
    via: str | None = None


@dataclass
class NetCopper:
    net: str
    stack: Stack
    nodes: dict = field(default_factory=dict)        # key -> node id
    labels: dict = field(default_factory=dict)       # node id -> description
    edges: list = field(default_factory=list)
    pad_nodes: dict = field(default_factory=dict)    # (ref, num, index) -> [node ids, one per layer]
    pad_info: dict = field(default_factory=dict)     # (ref, num, index) -> pad dict (a part may repeat a number)
    via_nodes: dict = field(default_factory=dict)    # via id -> {layer: node}
    zone_nodes: dict = field(default_factory=dict)   # (zone index, layer, piece) -> node
    dangling: list = field(default_factory=list)     # track ends joined to nothing: (track id, layer, point)
    tracks: list = field(default_factory=list)
    vias: list = field(default_factory=list)

    def node(self, key, label: str) -> int:
        if key not in self.nodes:
            self.nodes[key] = len(self.nodes)
            self.labels[self.nodes[key]] = label
        return self.nodes[key]

    # ---- views -------------------------------------------------------------------------------
    def components(self, with_zones: bool = True) -> list[set[int]]:
        uf = _UnionFind(len(self.nodes))
        for e in self.edges:
            if e.kind != "zone" or with_zones:
                uf.union(e.u, e.v)
        groups: dict[int, set[int]] = {}
        for n in range(len(self.nodes)):
            groups.setdefault(uf.find(n), set()).add(n)
        return list(groups.values())

    def part_nodes(self, ref: str) -> list[int]:
        return [n for (r, *_), ns in self.pad_nodes.items() if r == ref for n in ns]

    def pad_names(self) -> dict[int, str]:
        return {n: f"{r}.{num}" for (r, num, _), ns in self.pad_nodes.items() for n in ns}

    def zone_touched(self, nodes: set[int]) -> bool:
        zn = set(self.zone_nodes.values())
        return any(e.kind == "zone" and ((e.u in nodes and e.v in zn) or (e.v in nodes and e.u in zn)) for e in self.edges)


class _UnionFind:
    def __init__(self, n: int):
        self.p = list(range(n))

    def find(self, a: int) -> int:
        while self.p[a] != a:
            self.p[a] = self.p[self.p[a]]
            a = self.p[a]
        return a

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[ra] = rb


def track_points(t: dict) -> list[tuple]:
    if "mid" in t:
        return arc_points(t["start"], t["mid"], t["end"])
    return [tuple(t["start"]), tuple(t["end"])]


def track_length(t: dict) -> float:
    return polyline_length(track_points(t))


def resistance(length_mm: float, width_mm: float, thickness_mm: float) -> float:
    return RHO_OHM_MM * length_mm / (width_mm * thickness_mm) if width_mm > 0 and thickness_mm > 0 else math.inf


def build(dump: dict, net: str, stack: Stack, zones: bool = True) -> NetCopper:
    nc = NetCopper(net=net, stack=stack)
    pads = [dict(p, _i=i) for i, p in enumerate(dump["pads"]) if p["net"] == net]
    vias = [v for v in dump["vias"] if v["net"] == net]
    tracks = [t for t in dump["tracks"] if t["net"] == net]
    nc.tracks, nc.vias = tracks, vias
    pad_regions = {}
    for p in pads:
        key = (p["ref"], p["num"], p["_i"])
        nc.pad_info[key] = p
        layers = [l for l in stack.layers if l in p["layers"]] or p["layers"]
        ids = [nc.node(("pad", key, l), f"{p['ref']}.{p['num']} {l}") for l in layers]
        nc.pad_nodes[key] = ids
        pad_regions[key] = Region(p.get("poly") or [])
        if p.get("hole") and p.get("plated", True) and len(layers) > 1:
            _barrels(nc, ids, layers, p.get("drill") or 0.0, via=None)
    for v in vias:
        layers = stack.span(v["top"], v["bottom"]) if v["top"] in stack.layers and v["bottom"] in stack.layers else [v["top"], v["bottom"]]
        ids = {l: nc.node(("via", v["id"], l), f"via {v['id']} {l} ({v['at'][0]:.3f}, {v['at'][1]:.3f})") for l in layers}
        nc.via_nodes[v["id"]] = ids
        _barrels(nc, [ids[l] for l in layers], layers, v["drill"], via=v["id"])

    uf_extra: list[tuple[int, int]] = []     # node pairs that are the same copper (merged below)
    for v in vias:                           # a via in or touching a pad (plane vias of a six-layer board)
        for key, pad in nc.pad_info.items():
            if dist(v["at"], pad["at"]) > 10:
                continue
            reg = pad_regions[key]
            if not reg or not (reg.contains(tuple(v["at"])) or reg.distance(tuple(v["at"])) < v["d"] / 2 - EPS):
                continue
            for L, node in nc.via_nodes[v["id"]].items():
                if ("pad", key, L) in nc.nodes:
                    uf_extra.append((node, nc.nodes[("pad", key, L)]))
    attach: dict[str, list[tuple[float, int]]] = {t["id"]: [] for t in tracks}
    ends: dict[tuple[str, int], int] = {}
    for t in tracks:
        for k, p in ((0, t["start"]), (1, t["end"])):
            ends[(t["id"], k)] = nc.node(("end", t["id"], k), f"{t['layer']} ({p[0]:.3f}, {p[1]:.3f})")
        attach[t["id"]] += [(0.0, ends[(t["id"], 0)]), (1.0, ends[(t["id"], 1)])]

    by_layer: dict[str, list[dict]] = {}
    for t in tracks:
        by_layer.setdefault(t["layer"], []).append(t)
    for t in tracks:
        L, hw = t["layer"], t["w"] / 2
        for k, p in ((0, t["start"]), (1, t["end"])):
            me = ends[(t["id"], k)]
            joined = False
            for key, pad in nc.pad_info.items():
                if L not in pad["layers"]:
                    continue
                if dist(p, pad["at"]) > 10:
                    continue
                reg = pad_regions[key]
                if reg and (reg.contains(p) or reg.distance(p) < hw - EPS):
                    uf_extra.append((me, nc.nodes[("pad", key, L)] if ("pad", key, L) in nc.nodes else nc.pad_nodes[key][0]))
                    joined = True
            for v in vias:
                ids = nc.via_nodes[v["id"]]
                if L in ids and dist(p, v["at"]) < v["d"] / 2 + hw - EPS:
                    uf_extra.append((me, ids[L]))
                    joined = True
            for o in by_layer.get(L, []):
                if o is t:
                    continue
                pts = track_points(o)
                for i in range(len(pts) - 1):
                    s, q = project(p, pts[i], pts[i + 1])
                    if dist(p, q) < o["w"] / 2 + hw - EPS:
                        # where along o (0..1 of its whole length) this end lands
                        frac = (polyline_length(pts[:i + 1]) + s * dist(pts[i], pts[i + 1])) / max(polyline_length(pts), 1e-9)
                        if frac < 1e-6 or dist(q, pts[0]) < o["w"] / 2:
                            uf_extra.append((me, ends[(o["id"], 0)]))
                        elif frac > 1 - 1e-6 or dist(q, pts[-1]) < o["w"] / 2:
                            uf_extra.append((me, ends[(o["id"], 1)]))
                        else:
                            attach[o["id"]].append((frac, me))
                        joined = True
                        break
            if not joined:
                nc.dangling.append((t["id"], L, tuple(p)))

    # tracks: a resistor between consecutive attachment points
    for t in tracks:
        pts = track_points(t)
        total = polyline_length(pts)
        th = stack.thickness.get(t["layer"], 0.035)
        marks = sorted(attach[t["id"]])
        for (f0, n0), (f1, n1) in zip(marks, marks[1:]):
            L = (f1 - f0) * total
            if n0 == n1:
                continue
            nc.edges.append(Edge(n0, n1, "track", resistance(L, t["w"], th) if L > 0 else 0.0, L, t["w"], t["layer"],
                                 t["id"], _at(pts, total, f0), _at(pts, total, f1)))
    for a, b in uf_extra:
        nc.edges.append(Edge(a, b, "track", 0.0))     # same copper: no resistance

    if zones:
        _zones(nc, dump, pads, pad_regions, vias, tracks, ends)
    return nc


def _at(pts, total, frac):
    """The point at a fraction of a polyline's length."""
    want = frac * total
    run = 0.0
    for a, b in zip(pts, pts[1:]):
        d = dist(a, b)
        if run + d >= want - 1e-12:
            s = 0 if d == 0 else (want - run) / d
            return (a[0] + (b[0] - a[0]) * s, a[1] + (b[1] - a[1]) * s)
        run += d
    return tuple(pts[-1])


def _barrels(nc: NetCopper, ids: list[int], layers: list[str], drill: float, via: str | None) -> None:
    p = nc.stack.plating_mm
    for (n0, l0), (n1, l1) in zip(zip(ids, layers), zip(ids[1:], layers[1:])):
        dz = nc.stack.barrel_mm(l0, l1)
        area = math.pi * max(drill - p, p) * p
        ohms = RHO_OHM_MM * dz / area if dz is not None else None
        nc.edges.append(Edge(n0, n1, "barrel", ohms if ohms is not None else 0.0, dz or 0.0, None, None, via=via))


def _zones(nc, dump, pads, pad_regions, vias, tracks, ends) -> None:
    for zi, z in enumerate(dump["zones"]):
        if z.get("rule_area") or z["net"] != nc.net:
            continue
        for layer, polys in z.get("fills", {}).items():
            reg = Region(polys)
            if not reg:
                continue
            for k in range(len(reg.polys)):
                nc.zone_nodes[(zi, layer, k)] = nc.node(("zone", zi, layer, k), f"pour {layer} piece {k}")

            def link(node, piece):
                nc.edges.append(Edge(node, nc.zone_nodes[(zi, layer, piece)], "zone", None, layer=layer))

            for p in pads:
                if layer not in p["layers"]:
                    continue
                key = (p["ref"], p["num"], p["_i"])
                target = nc.nodes.get(("pad", key, layer), nc.pad_nodes[key][0])
                piece = reg.piece_at(tuple(p["at"]))
                hits = {piece} if piece is not None else reg.pieces_touching(pad_regions[key], margin=0.0)
                for h in hits:
                    link(target, h)
            for v in vias:
                ids = nc.via_nodes[v["id"]]
                if layer in ids:
                    piece = reg.piece_at(tuple(v["at"]))
                    if piece is None:
                        ring = Region([{"outline": [(v["at"][0] + v["d"] / 2 * math.cos(a * math.pi / 8),
                                                     v["at"][1] + v["d"] / 2 * math.sin(a * math.pi / 8)) for a in range(16)]}])
                        hits = reg.pieces_touching(ring)
                    else:
                        hits = {piece}
                    for h in hits:
                        link(ids[layer], h)
            for t in tracks:
                if t["layer"] != layer:
                    continue
                for k, p in ((0, t["start"]), (1, t["end"])):
                    piece = reg.piece_at(tuple(p))
                    if piece is not None:
                        link(ends[(t["id"], k)], piece)


# ---- solving ----------------------------------------------------------------------------------

@dataclass
class Solution:
    ohms: float
    volts: dict              # node -> volts (source at 0, sink at I x R)
    currents: list           # (Edge, amps) for every track and barrel that carries current


def solve(nc: NetCopper, source: list[int], sink: list[int], amps: float = 1.0) -> Solution | None:
    """Effective resistance between two groups of nodes (each group joined, as the pins of one part
    are inside it), node voltages and branch currents with `amps` flowing from sink to source.
    None when the two groups are not joined by tracks, vias and pads (pours are not resistors)."""
    S, T = set(source), set(sink)
    if not S or not T:
        return None
    if S & T:
        return Solution(0.0, {}, [])
    # merge zero-ohm links and the two groups
    uf = _UnionFind(len(nc.nodes))
    for e in nc.edges:
        if e.kind != "zone" and e.ohms == 0.0:
            uf.union(e.u, e.v)
    s0 = uf.find(next(iter(S)))
    for n in S:
        uf.union(n, s0)
    t0 = uf.find(next(iter(T)))
    for n in T:
        uf.union(n, t0)
    s, t = uf.find(s0), uf.find(t0)
    if s == t:
        return Solution(0.0, {n: 0.0 for n in range(len(nc.nodes))}, [])
    adj: dict[int, dict[int, float]] = {}
    for e in nc.edges:
        if e.kind == "zone" or not e.ohms:
            continue
        a, b = uf.find(e.u), uf.find(e.v)
        if a == b:
            continue
        g = 1.0 / e.ohms
        adj.setdefault(a, {})[b] = adj.get(a, {}).get(b, 0.0) + g
        adj.setdefault(b, {})[a] = adj.get(b, {}).get(a, 0.0) + g
    # only the part of the network joined to the source
    seen, stack = {s}, [s]
    while stack:
        u = stack.pop()
        for v in adj.get(u, {}):
            if v not in seen:
                seen.add(v)
                stack.append(v)
    if t not in seen:
        return None
    adj = {u: {v: g for v, g in nb.items() if v in seen} for u, nb in adj.items() if u in seen}
    order: list[tuple[int, dict[int, float], float]] = []
    counter = itertools.count()
    heap = [(len(nb), next(counter), u) for u, nb in adj.items() if u not in (s, t)]
    heapq.heapify(heap)
    gone = set()
    while heap:
        deg, _, k = heapq.heappop(heap)
        if k in gone or deg != len(adj[k]):
            if k not in gone:
                heapq.heappush(heap, (len(adj[k]), next(counter), k))
            continue
        nb = adj.pop(k)
        gone.add(k)
        G = sum(nb.values())
        order.append((k, dict(nb), G))
        items = list(nb.items())
        for j, gj in items:
            del adj[j][k]
        for (i, gi), (j, gj) in itertools.combinations(items, 2):
            add = gi * gj / G
            adj[i][j] = adj[i].get(j, 0.0) + add
            adj[j][i] = adj[j].get(i, 0.0) + add
        for j, _ in items:
            if j not in (s, t):
                heapq.heappush(heap, (len(adj[j]), next(counter), j))
    g_eff = adj.get(s, {}).get(t, 0.0)
    if g_eff <= 0:
        return None
    R = 1.0 / g_eff
    V = {s: 0.0, t: amps * R}
    for k, nb, G in reversed(order):
        V[k] = sum(g * V[j] for j, g in nb.items()) / G
    volts = {n: V.get(uf.find(n), 0.0) for n in range(len(nc.nodes)) if uf.find(n) in V}
    currents = []
    for e in nc.edges:
        if e.kind == "zone" or not e.ohms:
            continue
        a, b = uf.find(e.u), uf.find(e.v)
        if a in V and b in V:
            currents.append((e, (V[a] - V[b]) / e.ohms))
    return Solution(R, volts, currents)


def shortest(nc: NetCopper, source: list[int], sink: list[int]) -> tuple[float, list[Edge]] | None:
    """Shortest copper path by length from any source node to any sink node (pours not used)."""
    adj: dict[int, list[tuple[int, Edge]]] = {}
    for e in nc.edges:
        if e.kind == "zone":
            continue
        adj.setdefault(e.u, []).append((e.v, e))
        adj.setdefault(e.v, []).append((e.u, e))
    best = {n: 0.0 for n in source}
    back: dict[int, tuple[int, Edge]] = {}
    heap = [(0.0, n) for n in source]
    heapq.heapify(heap)
    targets = set(sink)
    while heap:
        d, u = heapq.heappop(heap)
        if d > best.get(u, math.inf):
            continue
        if u in targets:
            path = []
            while u in back:
                u, e = back[u]
                path.append(e)
            return d, path[::-1]
        for v, e in adj.get(u, []):
            nd = d + (e.length_mm if e.kind == "track" else 0.0)
            if nd < best.get(v, math.inf) - 1e-12:
                best[v] = nd
                back[v] = (u, e)
                heapq.heappush(heap, (nd, v))
    return None
