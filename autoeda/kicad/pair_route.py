"""Lay differential pairs as coupled tracks before the autorouter sees the board.

    "<KiCad>/bin/python.exe" -m autoeda.kicad.pair_route board.kicad_pcb design.json [--done N1,N2]
        [--channel NAME] [--partial] [--dry-run]

Reads `design.routing.channels` (see `autoeda.kicad.pair_config`) and, for each channel to route,
searches a centre line for both tracks at once (`autoeda.kicad.pair_grid`): it reserves both track
widths, the pair's gap and the clearance on both sides. Coupled layer changes use two
side-by-side vias. An explicitly enabled crossover can take each trace onto an auxiliary
layer and back to accommodate mirrored pad order. Each launch connects to the exact pad
centres. Short tracks join flow-through lands and link alternate connector contacts.

Everything on the board stays where it is and is kept clear of: pads, tracks, vias (locked or not),
holes, rule areas, copper drawings and the board edge. The planned copper is checked again with
exact geometry before anything is written. Then, and only then, the staged board is changed: the
new tracks and vias are locked, the zones refilled and the board saved; the ground fill under every
new track is checked after the refill.

Prints JSON: {"status": "routed" | "unverified" | "blocked", "protected": [nets laid], "channels":
[...], "changed": bool}. "routed": every channel laid and its checks passed. "unverified": laid, but
a check (skew, link length, ground under the tracks, a via pair's return path) did not pass or
could not be made. "blocked": a channel could not be laid (or its definition is wrong); the board is
then left exactly as it was unless --partial asks to keep the channels that did route. A pair is
never routed as two independent nets.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path

import numpy as np
import pcbnew

from autoeda.kicad import pair_config as cfg
from autoeda.kicad.pair_grid import (Costs, Grid, Obstacle, gap_to, inside, normal, pair_tracks,
                                     polyline_len, search, seg_ring_edge, seg_seg, unit)

_mm = pcbnew.ToMM
MM = pcbnew.FromMM
H2H_MM = 0.5        # JLC hole to hole (autoeda/fab/jlc_rules.kicad_dru); the board's own setting if larger
EDGE_MM = 0.2       # JLC copper to board edge
FINE_MM = 0.025     # cell of the fan-out raster
TOL = 0.002         # exact check tolerance, mm
KEEP_STARTS = 300   # launch candidates handed to the search at each end


class Blocked(Exception):
    pass


def _ring(chain) -> list[tuple[float, float]]:
    return [(_mm(chain.CPoint(i).x), _mm(chain.CPoint(i).y)) for i in range(chain.PointCount())]


def _xy(v) -> tuple[float, float]:
    return _mm(v.x), _mm(v.y)


def _v(p) -> "pcbnew.VECTOR2I":
    # FromMM truncates in the binding. Round before conversion so that a pad
    # centre read back from KiCad survives the round trip to the nanometre.
    return pcbnew.VECTOR2I(round(p[0] * 1_000_000), round(p[1] * 1_000_000))


def _via_width(via) -> int:
    try:
        return via.GetWidth(pcbnew.F_Cu)
    except TypeError:
        return via.GetWidth()


def _flashes(pad, lid) -> bool:
    if not pad.IsOnLayer(lid):
        return False
    try:
        return bool(pad.FlashLayer(lid))
    except (AttributeError, TypeError):
        return True


def _long_axis(ring, centre) -> tuple[tuple[float, float], float]:
    """A pad's long axis (unit vector) and half its length along it, from its outline."""
    best = None
    for k in range(4):   # pads are drawn square to their footprint; try the four 45 degree axes
        a = math.radians(45 * k)
        u = (math.cos(a), math.sin(a))
        ext = max(abs((x - centre[0]) * u[0] + (y - centre[1]) * u[1]) for x, y in ring)
        if best is None or ext > best[1] + 1e-6:
            best = (u, ext)
    return best


def _reach(blocked: np.ndarray, grid: Grid, i: int, j: int, x: float, y: float) -> float:
    """How far (mm) from (x, y) the free cells joined to cell (i, j) reach."""
    if blocked[j, i]:
        return 0.0
    ny, nx = blocked.shape
    flat = blocked.ravel().tolist()
    seen = bytearray(nx * ny)
    todo = [j * nx + i]
    seen[todo[0]] = 1
    far = 0.0
    while todo:
        c = todo.pop()
        cj, ci = divmod(c, nx)
        far = max(far, math.hypot(grid.x0 + ci * grid.res - x, grid.y0 + cj * grid.res - y))
        for di, dj in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            ni, nj = ci + di, cj + dj
            if 0 <= ni < nx and 0 <= nj < ny:
                q = nj * nx + ni
                if not seen[q] and not flat[q]:
                    seen[q] = 1
                    todo.append(q)
    return far


# -- the board as obstacles ---------------------------------------------------------------------------

class BoardModel:
    def __init__(self, board, design: dict):
        self.board = board
        self.design = design
        self.cu = list(board.GetEnabledLayers().CuStack())
        self.name = {lid: board.GetLayerName(lid) for lid in self.cu}
        self.lid = {v: k for k, v in self.name.items()}
        planes = set(design.get("board", {}).get("planes") or [])
        self.planes = {self.name[l] for l in self.cu
                       if board.GetLayerType(l) == pcbnew.LT_POWER or self.name[l] in planes}
        self.signal = [self.name[l] for l in self.cu if self.name[l] not in self.planes]
        ds = board.GetDesignSettings()
        self.min_clr = max(0.0, _mm(ds.m_MinClearance))
        self.hole_clr = max(_mm(ds.m_HoleClearance), self.min_clr, 0.0)
        self.h2h = max(_mm(ds.m_HoleToHoleMin), H2H_MM)
        self.edge = max(_mm(ds.m_CopperEdgeClearance), EDGE_MM)
        self.ground = (design.get("board", {}).get("stack") or {}).get("ground", "GND")
        self.rules, self.default_rule = self._net_rules(board)
        self.thickness = _mm(ds.GetBoardThickness())
        self.obstacles: list[Obstacle] = []
        self.pads: dict[str, list[dict]] = {}
        self.vias_and_holes: list[tuple[tuple[float, float], float]] = []
        self.pour_nets = {z.GetNetname() for z in board.Zones() if not z.GetIsRuleArea() and z.GetNetCode()}
        self._read()

    @staticmethod
    def _net_rules(board):
        default = {"clr": 0.2, "w": 0.25, "via": 0.6, "drill": 0.3}
        try:
            s = json.loads(Path(board.GetFileName()).with_suffix(".kicad_pro").read_text(encoding="utf-8"))["net_settings"]
        except (OSError, KeyError, ValueError):
            default["clr"] = _mm(board.GetDesignSettings().m_NetSettings.GetDefaultNetclass().GetClearance())
            return {}, default
        cls = {c["name"]: {"clr": c.get("clearance", 0.2), "w": c.get("track_width", 0.25),
                           "via": c.get("via_diameter", 0.6), "drill": c.get("via_drill", 0.3)}
               for c in s.get("classes", [])}
        default = cls.get("Default", default)
        rules = {p["pattern"]: cls[p["netclass"]] for p in s.get("netclass_patterns") or [] if p["netclass"] in cls}
        return rules, default

    def clr(self, net: str) -> float:
        return max(self.rules.get(net, self.default_rule)["clr"], self.min_clr) if net else self.min_clr

    def _read(self) -> None:
        b = self.board
        err = MM(0.005)
        add = self.obstacles.append
        for fp in b.GetFootprints():
            ref = fp.GetReference()
            for pad in fp.Pads():
                net = pad.GetNetname()
                th = bool(pad.HasHole())
                p = _xy(pad.GetPosition())
                rec = {"ref": ref, "num": pad.GetNumber(), "net": net, "x": p[0], "y": p[1], "th": th,
                       "part_xy": _xy(fp.GetPosition()),
                       "layers": [], "oids": [], "rings": {}}
                c = self.clr(net)
                try:
                    lc = pad.GetLocalClearance()
                    if lc is not None and not isinstance(lc, bool):
                        c = max(c, _mm(int(lc)))
                except (AttributeError, TypeError, ValueError):
                    pass
                for lid in self.cu:
                    if not _flashes(pad, lid):
                        continue
                    poly = pcbnew.SHAPE_POLY_SET()
                    pad.TransformShapeToPolygon(poly, lid, 0, err, pcbnew.ERROR_INSIDE)
                    for k in range(poly.OutlineCount()):
                        ring = _ring(poly.Outline(k))
                        if len(ring) < 3:
                            continue
                        oid = f"pad:{ref}.{pad.GetNumber()}:{self.name[lid]}:{k}:{len(self.obstacles)}"
                        add(Obstacle("poly", self.name[lid], net, c, pts=ring, oid=oid, what=f"pad {ref}.{pad.GetNumber()} ({net or 'no net'})"))
                        rec["oids"].append(oid)
                        rec["rings"].setdefault(self.name[lid], []).append(ring)
                    if poly.OutlineCount():
                        rec["layers"].append(self.name[lid])
                        if "axis" not in rec:
                            rec["axis"], rec["half_len"] = _long_axis(rec["rings"][self.name[lid]][0], p)
                if th:
                    d = pad.GetDrillSize()
                    r = _mm(min(d.x, d.y)) / 2
                    add(Obstacle("circle", "*", net, c, c=p, r=r, role="hole", oid=f"hole:{ref}.{pad.GetNumber()}",
                                     what=f"hole of {ref}.{pad.GetNumber()}"))
                    try:
                        size = pad.GetSize(self.cu[0])
                    except TypeError:
                        size = pad.GetSize()
                    self.vias_and_holes.append((p, max(r, _mm(max(size.x, size.y)) / 2)))
                self.pads.setdefault(f"{ref}.{pad.GetNumber()}", []).append(rec)
            for item in fp.GraphicalItems():
                self._graphic(item, err)
            for z in fp.Zones():
                self._rule_area(z)
        for item in b.GetDrawings():
            self._graphic(item, err)
        for z in b.Zones():
            self._rule_area(z)
        for t in b.GetTracks():
            net = t.GetNetname()
            c = self.clr(net)
            kind = t.GetClass()
            if kind == "PCB_VIA":
                p = _xy(t.GetPosition())
                r = _mm(_via_width(t)) / 2
                for lid in self.cu:
                    if t.IsOnLayer(lid):
                        add(Obstacle("circle", self.name[lid], net, c, c=p, r=r, oid=f"via:{len(self.obstacles)}",
                                             what=f"via {net} at ({p[0]:.3f}, {p[1]:.3f})"))
                add(Obstacle("circle", "*", net, c, c=p, r=_mm(t.GetDrillValue()) / 2, role="hole",
                             oid=f"viahole:{len(self.obstacles)}",
                             what=f"via hole {net} at ({p[0]:.3f}, {p[1]:.3f})"))
                self.vias_and_holes.append((p, r))
            elif kind == "PCB_TRACK":
                add(Obstacle("seg", self.name.get(t.GetLayer(), "?"), net, c, a=_xy(t.GetStart()), b=_xy(t.GetEnd()),
                             w=_mm(t.GetWidth()), oid=f"track:{len(self.obstacles)}",
                             what=f"track {net} on {self.name.get(t.GetLayer(), '?')} from "
                                  f"({_mm(t.GetStart().x):.3f}, {_mm(t.GetStart().y):.3f})"))
            else:  # an arc: its outline
                poly = pcbnew.SHAPE_POLY_SET()
                t.TransformShapeToPolygon(poly, t.GetLayer(), 0, err, pcbnew.ERROR_INSIDE)
                for k in range(poly.OutlineCount()):
                    add(Obstacle("poly", self.name.get(t.GetLayer(), "?"), net, c, pts=_ring(poly.Outline(k)),
                                 oid=f"arc:{len(self.obstacles)}"))
        outline = pcbnew.SHAPE_POLY_SET()
        self.outline, self.holes = [], []
        try:
            ok = b.GetBoardPolygonOutlines(outline, False)
        except TypeError:
            ok = b.GetBoardPolygonOutlines(outline)
        if ok:
            for k in range(outline.OutlineCount()):
                self.outline.append(_ring(outline.Outline(k)))
                self.holes += [_ring(outline.Hole(k, h)) for h in range(outline.HoleCount(k))]
        pts = [p for r in self.outline for p in r]
        if pts:
            self.bbox = (min(p[0] for p in pts), min(p[1] for p in pts), max(p[0] for p in pts), max(p[1] for p in pts))
        else:
            bb = b.GetBoardEdgesBoundingBox()
            self.bbox = (_mm(bb.GetLeft()), _mm(bb.GetTop()), _mm(bb.GetRight()), _mm(bb.GetBottom()))

    def _graphic(self, item, err) -> None:
        try:
            layer = item.GetLayer()
        except AttributeError:
            return
        if layer not in self.name:
            return
        poly = pcbnew.SHAPE_POLY_SET()
        try:
            item.TransformShapeToPolygon(poly, layer, 0, err, pcbnew.ERROR_INSIDE)
        except (AttributeError, TypeError):
            return
        net = item.GetNetname() if hasattr(item, "GetNetname") else ""
        for k in range(poly.OutlineCount()):
            ring = _ring(poly.Outline(k))
            if len(ring) >= 3:
                self.obstacles.append(Obstacle("poly", self.name[layer], net, self.clr(net), pts=ring,
                                               oid=f"gfx:{len(self.obstacles)}"))

    def _rule_area(self, z) -> None:
        if not z.GetIsRuleArea():
            return
        tracks, vias = bool(z.GetDoNotAllowTracks()), bool(z.GetDoNotAllowVias())
        if not (tracks or vias):
            return
        role = "keepout_both" if tracks and vias else ("keepout_tracks" if tracks else "keepout_vias")
        o = z.Outline()
        for lid in z.GetLayerSet().Seq():
            if lid not in self.name:
                continue
            for k in range(o.OutlineCount()):
                ring = _ring(o.Outline(k))
                if len(ring) >= 3:
                    self.obstacles.append(Obstacle("poly", self.name[lid], "", 0.0, pts=ring, role=role,
                                                   oid=f"rule:{len(self.obstacles)}",
                                                   what=f"rule area {z.GetZoneName()} on {self.name[lid]}"))

    # -- what a layer lies on ----------------------------------------------------------------------
    def reference(self, layer: str) -> dict:
        """The plane nets next to a signal layer: {"neighbours": [...], "nets": [...]}."""
        k = [self.name[l] for l in self.cu].index(layer)
        names = [self.name[l] for l in self.cu]
        nbs = [names[i] for i in (k - 1, k + 1) if 0 <= i < len(names)]
        nets = set()
        planes = []
        for nb in nbs:
            zn = {z.GetNetname() for z in self.board.Zones() if not z.GetIsRuleArea() and z.GetNetCode()
                  and z.IsOnLayer(self.lid[nb])}
            if nb in self.planes or (zn and self.ground in zn and nb not in self.signal) or (zn == {self.ground}):
                nets |= zn
                planes.append(nb)
        return {"neighbours": nbs, "planes": planes, "nets": sorted(nets)}

    def pad(self, name: str) -> dict:
        recs = self.pads.get(name)
        if not recs:
            raise Blocked(f"no pad {name} on the board")
        if len(recs) > 1:
            raise Blocked(f"pad {name} is ambiguous: {len(recs)} pads have that name")
        return recs[0]


# -- the router ---------------------------------------------------------------------------------------

class _Mask:
    """A blocked raster read cell by cell from plain Python (numpy per call is slower here)."""

    def __init__(self, blocked: np.ndarray, grid: Grid):
        self.flat = blocked.ravel().tolist()
        self.g = grid

    def free(self, a, b) -> bool:
        g = self.g
        res = g.res
        n = max(2, int(math.hypot(b[0] - a[0], b[1] - a[1]) / res) + 2)
        ax, ay = (a[0] - g.x0) / res, (a[1] - g.y0) / res
        dx, dy = (b[0] - a[0]) / res / (n - 1), (b[1] - a[1]) / res / (n - 1)
        nx, ny, flat = g.nx, g.ny, self.flat
        for k in range(n):
            i = int(ax + dx * k + 0.5)
            j = int(ay + dy * k + 0.5)
            if i < 0 or j < 0 or i >= nx or j >= ny or flat[j * nx + i]:
                return False
        return True


def _segs(line):
    return list(zip(line, line[1:]))


def _bends(line) -> int:
    return max(0, len(line) - 2)


class ChannelRouter:
    def __init__(self, model: BoardModel, ch: dict):
        self.m = model
        self.ch = ch
        self.w = ch["width_mm"]
        self.gap = ch["gap_mm"]
        self.h = (self.w + self.gap) / 2          # centre line to each track
        self.half = self.h + self.w / 2           # centre line to the pair's outer copper edge
        layers = ch["layers"] or [l for l in model.signal if model.reference(l)["nets"] == [model.ground]]
        bad = [l for l in layers if l not in model.name.values()]
        if bad:
            raise Blocked(f"channel {ch['name']}: no copper layer {bad} on this board")
        planes = [l for l in layers if l in model.planes]
        if planes:
            raise Blocked(f"channel {ch['name']}: {planes} is a plane layer, not a routing layer")
        if not layers:
            raise Blocked(f"channel {ch['name']}: no signal layer lies next to a {model.ground} plane; name the layers")
        self.layers = layers
        # Orientation links: on a reversible connector the two links interleave (B6 A7 A6 B7) and
        # cross unless one of them changes layer, so by default they may use every signal layer
        # that lies on ground, the channel's own first.
        grounded = [l for l in model.signal if model.reference(l)["nets"] == [model.ground]]
        self.link_layers = ch["link_layers"] or (layers + [l for l in grounded if l not in layers])
        invalid = [l for l in self.link_layers if l not in model.signal]
        if invalid:
            raise Blocked(f"channel {ch['name']}: link_layers must be signal layers on the board, got {invalid}")
        auxiliary = ch["crossover_layer"]
        if auxiliary and (auxiliary not in model.signal or model.reference(auxiliary)["nets"] != [model.ground]):
            raise Blocked(f"channel {ch['name']}: crossover_layer must be a ground-referenced signal layer")
        self.via_d = ch["via_mm"]
        self.drill = ch["via_drill_mm"]
        self.costs = Costs()
        if ch.get("reverse_crossing"):
            self.costs = Costs(via=8.0, bend45=0.6, bend90=2.0, layer={
                i: 0.5 for i, layer in enumerate(layers)
                if model.reference(layer)["nets"] != [model.ground]
            })
        self.problems: list[str] = []

    # -- rasters -------------------------------------------------------------------------------------
    def _corridor_masks(self, grid: Grid, layers, clr: float, half: float):
        margin = grid.res

        def grow(ob):
            if ob.role == "copper":
                return max(clr, ob.clr) + half + margin
            if ob.role == "hole":
                return self.m.hole_clr + half + margin
            if ob.role in ("keepout_tracks", "keepout_both"):
                return half + margin
            return None
        return [~grid.blocked(self.m.obstacles, l, grow, self.m.outline, self.m.holes, self.m.edge + half + margin)
                for l in layers]

    def _via_mask(self, grid: Grid, clr: float, reach: float, via_r: float, skip_net: str | None = None):
        """Cells a via group fits on: `reach` from the cell to the farthest via centre."""
        margin = grid.res
        drill_r = self.drill / 2

        def grow(ob):
            if ob.role == "copper":
                if skip_net is not None and ob.net == skip_net:
                    return None
                # The DSN exporter encloses rounded pads in a rectangle.
                if skip_net is not None and ob.oid.startswith("pad:") and self.m.design["routing"].get("return_vias_mm"):
                    return max(clr, ob.clr) + via_r + reach + margin + 0.055
                return max(clr, ob.clr) + via_r + reach + margin
            if ob.role == "hole":
                return max(self.m.hole_clr + via_r, self.m.h2h + drill_r) + reach + margin
            if ob.role in ("keepout_vias", "keepout_both", "keepout_tracks"):
                return via_r + reach + margin
            return None
        free = None
        for l in self.m.name.values():
            f = ~grid.blocked(self.m.obstacles, l, grow, self.m.outline, self.m.holes, self.m.edge + via_r + reach + margin)
            free = f if free is None else (free & f)
        return free

    def _single_mask(self, grid: Grid, layer: str, net: str, clr: float, half: float) -> np.ndarray:
        """Blocked cells for one track of `net` (its own copper is no obstacle)."""
        margin = grid.res

        def grow(ob):
            if ob.role == "copper":
                if ob.net == net:
                    return None
                extra = 0.0
                if ob.oid.startswith("via:") and ob.net in self.m.pour_nets:
                    # Freerouting imports a pour via as a padded octagonal keep-out.
                    extra = (ob.r + 0.05) / math.cos(math.pi / 8) - ob.r
                return max(clr, ob.clr) + half + margin + extra
            if ob.role == "hole":
                return None if ob.net == net else self.m.hole_clr + half + margin
            if ob.role in ("keepout_tracks", "keepout_both"):
                return half + margin
            return None
        return grid.blocked(self.m.obstacles, layer, grow, self.m.outline, self.m.holes, self.m.edge + half + margin)

    # -- exact check -----------------------------------------------------------------------------------
    def verify(self, items: list[dict]) -> list[str]:
        """Exact clearance of planned copper against the board and against itself."""
        bad = []
        m = self.m
        for it in items:
            net = it["net"]
            c_own = m.clr(net)
            if it["kind"] == "seg":
                a, b, hw, layers = it["a"], it["b"], it["w"] / 2, [it["layer"]]
            else:
                a = b = it["c"]
                hw, layers = it["d"] / 2, list(m.name.values())
            x0, y0 = min(a[0], b[0]) - hw - 1.0, min(a[1], b[1]) - hw - 1.0
            x1, y1 = max(a[0], b[0]) + hw + 1.0, max(a[1], b[1]) + hw + 1.0
            for ob in m.obstacles:
                if not any(ob.on(l) for l in layers):
                    continue
                bx = ob.box()
                if bx[2] < x0 or bx[0] > x1 or bx[3] < y0 or bx[1] > y1:
                    continue
                if ob.role == "copper":
                    if ob.net == net:
                        continue
                    need = max(c_own, ob.clr)
                elif ob.role == "hole":
                    if it["kind"] == "via":
                        need = max(m.hole_clr, m.h2h + it["drill"] / 2 - hw)
                    elif ob.net == net:
                        continue
                    else:
                        need = m.hole_clr
                elif ob.role == "keepout_vias" and it["kind"] == "seg":
                    continue
                elif ob.role == "keepout_tracks" and it["kind"] == "via":
                    continue
                else:
                    need = 0.0
                g = gap_to(ob, a, b, hw)
                if g < need - TOL:
                    bad.append(f"{net} {it['kind']} at ({a[0]:.3f}, {a[1]:.3f}) is {g:.3f} mm from "
                               f"{ob.what or ob.oid or ob.role}, needs {need:.3f}")
            if m.outline:
                if not any(inside(a, r) for r in m.outline) or any(inside(a, r) for r in m.holes):
                    bad.append(f"{net} {it['kind']} at ({a[0]:.3f}, {a[1]:.3f}) is off the board")
                else:
                    e = min(seg_ring_edge(a, b, r) for r in m.outline + m.holes) - hw
                    if e < m.edge - TOL:
                        bad.append(f"{net} {it['kind']} at ({a[0]:.3f}, {a[1]:.3f}) is {e:.3f} mm from the board edge")
        for k, p in enumerate(items):
            for q in items[k + 1:]:
                if p["net"] == q["net"] and not (p["kind"] == q["kind"] == "via"):
                    continue
                if p["kind"] == "seg" and q["kind"] == "seg" and p["layer"] != q["layer"]:
                    continue
                pa, pb = (p["a"], p["b"]) if p["kind"] == "seg" else (p["c"], p["c"])
                qa, qb = (q["a"], q["b"]) if q["kind"] == "seg" else (q["c"], q["c"])
                hw = (p["w"] if p["kind"] == "seg" else p["d"]) / 2 + (q["w"] if q["kind"] == "seg" else q["d"]) / 2
                g = seg_seg(pa, pb, qa, qb) - hw
                need = max(m.clr(p["net"]), m.clr(q["net"]))
                if p["kind"] == "via" and q["kind"] == "via":
                    need = max(need, m.h2h + (p["drill"] + q["drill"]) / 2 - hw)
                if g < need - TOL:
                    bad.append(f"new {p['net']} and {q['net']} copper at ({pa[0]:.3f}, {pa[1]:.3f}) are {g:.3f} mm apart")
        return bad

    def commit(self, items: list[dict]) -> None:
        """Planned copper becomes an obstacle for what is planned after it."""
        for it in items:
            c = self.m.clr(it["net"])
            if it["kind"] == "seg":
                self.m.obstacles.append(Obstacle("seg", it["layer"], it["net"], c, a=it["a"], b=it["b"], w=it["w"],
                                                 oid=f"new:{len(self.m.obstacles)}"))
            else:
                for l in self.m.name.values():
                    self.m.obstacles.append(Obstacle("circle", l, it["net"], c, c=it["c"], r=it["d"] / 2,
                                                     oid=f"new:{len(self.m.obstacles)}"))
                self.m.obstacles.append(Obstacle("circle", "*", it["net"], c, c=it["c"], r=it["drill"] / 2, role="hole",
                                                 oid=f"newhole:{len(self.m.obstacles)}"))

    # -- pads ------------------------------------------------------------------------------------------
    def _end(self, pads: tuple[str, str], nets: tuple[str, str], layers) -> dict:
        recs = [self.m.pad(p) for p in pads]
        for name, rec, net in zip(pads, recs, nets):
            if rec["net"] != net:
                raise Blocked(f"pad {name} is on net {rec['net'] or '(none)'}, not {net}: the pair is defined wrongly")
        common = [l for l in layers if all(l in r["layers"] for r in recs)]
        if not common:
            raise Blocked(f"pads {pads[0]} and {pads[1]} are on {recs[0]['layers']} and {recs[1]['layers']}; "
                          f"the channel may route on {list(layers)}")
        if not all(r["th"] for r in recs):
            smd = [l for l in common if not any(r["th"] for r in recs)]
            common = smd[:1] if smd else common[:1]
        return {"names": pads, "recs": recs, "layers": common,
                "mid": ((recs[0]["x"] + recs[1]["x"]) / 2, (recs[0]["y"] + recs[1]["y"]) / 2)}

    # -- fan-out ---------------------------------------------------------------------------------------
    def _launches(self, grid: Grid, free, end: dict, nets, side: str, sign: int) -> list[tuple]:
        """Places the pair's centre line may start (side "start") or end ("end") with the fan-out
        from each pad to its track: [(i, j, L, d, cost, fan P, fan N)], fan lines from pad to track.

        Every free cell near the pads and each of the eight directions is a candidate; a fan-out is
        a straight line or one straight and one 45 degree piece from the pad centre to the track's
        first point, clear of everything but its own net (checked on a fine raster, all candidates
        at once), meeting the track at no sharper than a right angle."""
        recs = end["recs"]
        mx, my = end["mid"]
        spread = math.hypot(recs[0]["x"] - recs[1]["x"], recs[0]["y"] - recs[1]["y"])
        R = max(2.0, spread / 2 + 1.5)
        clr = max(self.m.clr(nets[0]), self.m.clr(nets[1]))
        # Leave room for Freerouting's octilinear approximation of oblique
        # track ends. Never ask for more than the actual coupled gap.
        launch_gap = clr
        if self.m.design.get("routing", {}).get("return_vias_mm"):
            launch_gap = min(self.gap, clr + 0.025)
        out = []
        dirs = np.array([unit(d) for d in range(8)])
        norms = np.array([normal(d) for d in range(8)])
        for lname in end["layers"]:
            L = self.layers.index(lname)
            if ("fine", lname) not in end:   # the fan-out raster, kept for both polarities
                fg = Grid(mx - R - 1.0, my - R - 1.0, mx + R + 1.0, my + R + 1.0, FINE_MM)
                end[("fine", lname)] = (fg, [self._single_mask(fg, lname, n, clr, self.w / 2) for n in nets])
            fg, fm = end[("fine", lname)]
            ci, cj = grid.cell(mx, my)
            rc = int(math.ceil(R / grid.res))
            j0, j1 = max(0, cj - rc), min(grid.ny, cj + rc + 1)
            i0, i1 = max(0, ci - rc), min(grid.nx, ci + rc + 1)
            jj, ii = np.nonzero(free[L][j0:j1, i0:i1])
            ii, jj = ii + i0, jj + j0
            cx, cy = grid.x0 + ii * grid.res, grid.y0 + jj * grid.res
            near = np.hypot(cx - mx, cy - my) <= R
            ii, jj, cx, cy = ii[near], jj[near], cx[near], cy[near]
            if not len(ii):
                continue
            # every (cell, direction)
            ci_ = np.repeat(ii, 8)
            cj_ = np.repeat(jj, 8)
            cx_, cy_ = np.repeat(cx, 8), np.repeat(cy, 8)
            dd = np.tile(np.arange(8), len(ii))
            ux, uy = dirs[dd, 0], dirs[dd, 1]
            ahead = (mx - cx_) * ux + (my - cy_) * uy
            keep = ahead < -0.05 if side == "start" else ahead > 0.05
            ci_, cj_, cx_, cy_, dd, ux, uy = ci_[keep], cj_[keep], cx_[keep], cy_[keep], dd[keep], ux[keep], uy[keep]
            nx_, ny_ = norms[dd, 0], norms[dd, 1]
            fans, costs = [], []
            for k, s in ((0, sign), (1, -sign)):
                qx, qy = cx_ + s * self.h * nx_, cy_ + s * self.h * ny_
                line, cost = self._fan_batch(fg, fm[k], recs[k], qx, qy, ux, uy, side)
                fans.append(line)
                costs.append(cost)
            ok = np.isfinite(costs[0]) & np.isfinite(costs[1])
            lp, ln = costs[0], costs[1]
            total = np.where(ok, lp + ln + 2.0 * np.abs(fans[0][4] - fans[1][4]), np.inf)
            order = np.argsort(total)
            lead = 1.0 if side == "start" else -1.0
            for n in order[: 4 * KEEP_STARTS]:
                if not np.isfinite(total[n]):
                    break
                fp, fn_ = self._fan_line(fans[0], n), self._fan_line(fans[1], n)
                good = True
                for kk, (mine, other) in enumerate(((fp, fn_), (fn_, fp))):
                    q = other[-1]
                    tail = (q, (q[0] + lead * ux[n], q[1] + lead * uy[n]))
                    for a, b in _segs(mine):
                        if seg_seg(a, b, *tail) - self.w < launch_gap - TOL:
                            good = False
                    if kk == 0:
                        for a, b in _segs(mine):
                            for c2, d2 in _segs(other):
                                if seg_seg(a, b, c2, d2) - self.w < launch_gap - TOL:
                                    good = False
                if good:
                    out.append((int(ci_[n]), int(cj_[n]), L, int(dd[n]), float(total[n]), fp, fn_))
                if len(out) >= KEEP_STARTS * (end["layers"].index(lname) + 1):
                    break
        out.sort(key=lambda t: t[4])
        return out[:KEEP_STARTS]

    @staticmethod
    def _fan_batch(fg: Grid, blocked: np.ndarray, rec: dict, qx, qy, ux, uy, side):
        """For each target point q: the cheapest clear fan-out from the pad. A fan-out leaves the pad
        centre either directly or first straight off the end of the pad along its long axis, then
        goes straight, diagonal first or straight first to q. Returns (lines, cost): lines as
        (start index, variant, corner x, corner y, length, starts, qx, qy); cost inf where none."""
        px, py = rec["x"], rec["y"]
        starts = [(px, py)]
        ax_, ay_ = rec.get("axis", (1.0, 0.0))
        # off the outer end of the pad, away from its part's centre (not back across the body)
        cx, cy = rec.get("part_xy", (px, py))
        out_sgn = 1.0 if (px - cx) * ax_ + (py - cy) * ay_ >= 0 else -1.0
        reach = rec.get("half_len", 0.0) + 0.05
        if math.hypot(px - cx, py - cy) > 1e-6:
            starts.append((px + out_sgn * ax_ * reach, py + out_sgn * ay_ * reach))
        nq = len(qx)
        best = np.full(nq, np.inf)
        pick_s = np.zeros(nq, dtype=int)
        pick_v = np.zeros(nq, dtype=int)
        kx_best, ky_best = np.zeros(nq), np.zeros(nq)
        length = np.zeros(nq)
        res = fg.res

        def clear_of(ax, ay, bx, by):
            ax = np.broadcast_to(np.asarray(ax, dtype=float), (nq,))
            ay = np.broadcast_to(np.asarray(ay, dtype=float), (nq,))
            seg = np.hypot(bx - ax, by - ay)
            n = int(np.ceil(seg.max() / res)) + 2 if nq else 2
            t = np.linspace(0.0, 1.0, n)[None, :]
            si = np.rint((ax[:, None] + (bx - ax)[:, None] * t - fg.x0) / res).astype(int)
            sj = np.rint((ay[:, None] + (by - ay)[:, None] * t - fg.y0) / res).astype(int)
            inb = (si >= 0) & (sj >= 0) & (si < fg.nx) & (sj < fg.ny)
            hit = ~inb.all(axis=1)
            si, sj = np.clip(si, 0, fg.nx - 1), np.clip(sj, 0, fg.ny - 1)
            hit |= blocked[sj, si].any(axis=1)
            return ~hit, seg

        for si_, (sx, sy) in enumerate(starts):
            lead_ok, lead = (np.ones(nq, dtype=bool), np.zeros(nq)) if si_ == 0 else \
                clear_of(px, py, np.full(nq, sx), np.full(nq, sy))
            dx, dy = qx - sx, qy - sy
            m = np.minimum(np.abs(dx), np.abs(dy))
            gx, gy = np.sign(dx) * m, np.sign(dy) * m
            for v, (kx, ky) in enumerate(((None, None), (sx + gx, sy + gy), (qx - gx, qy - gy))):
                ok = lead_ok.copy()
                tot = lead.copy()
                if kx is None:
                    c1, l1 = clear_of(sx, sy, qx, qy)
                    ok &= c1
                    tot += l1
                    lx, ly = qx - sx, qy - sy
                else:
                    c1, l1 = clear_of(sx, sy, kx, ky)
                    c2, l2 = clear_of(kx, ky, qx, qy)
                    ok &= c1 & c2
                    tot += l1 + l2
                    lx, ly = qx - kx, qy - ky
                    # a zero-length leg leaves the last direction to the other piece
                    short = np.hypot(lx, ly) < 1e-6
                    lx, ly = np.where(short, kx - sx, lx), np.where(short, ky - sy, ly)
                ln = np.hypot(lx, ly)
                dot = np.where(ln > 1e-6, (lx * ux + ly * uy) / np.maximum(ln, 1e-9), 1.0 if side == "start" else -1.0)
                ok &= (dot >= -0.01) if side == "start" else (dot <= 0.01)
                bends = (0 if kx is None else 1) + (0 if si_ == 0 else 1)
                cost = np.where(ok, tot + 0.05 * bends + 0.4 * (1.0 - np.abs(dot)), np.inf)
                better = cost < best
                best = np.where(better, cost, best)
                pick_s = np.where(better, si_, pick_s)
                pick_v = np.where(better, v, pick_v)
                if kx is not None:
                    kx_best = np.where(better, kx, kx_best)
                    ky_best = np.where(better, ky, ky_best)
                length = np.where(better, tot, length)
        return (pick_s, pick_v, kx_best, ky_best, length, starts, qx, qy), best

    @staticmethod
    def _fan_line(batch, n) -> list[tuple[float, float]]:
        ps, pv, kx, ky, _, starts, qx, qy = batch
        line = [starts[0]]
        if ps[n]:
            line.append(starts[int(ps[n])])
        if pv[n]:
            line.append((float(kx[n]), float(ky[n])))
        line.append((float(qx[n]), float(qy[n])))
        out = [line[0]]
        for p in line[1:]:
            if math.hypot(p[0] - out[-1][0], p[1] - out[-1][1]) > 1e-6:
                out.append(p)
        return out

    # -- one coupled stretch ---------------------------------------------------------------------------
    def coupled(self, a_pads, b_pads, nets) -> dict:
        A = self._end(a_pads, nets, self.layers)
        B = self._end(b_pads, nets, self.layers)
        clr = max(self.m.clr(nets[0]), self.m.clr(nets[1]))
        if self.gap < clr - TOL:
            raise Blocked(f"gap {self.gap} mm is below the {clr} mm clearance of {nets[0]}/{nets[1]}")
        via_half = max(self.via_d + clr, self.drill + self.m.h2h) / 2
        xs = [r["x"] for r in A["recs"] + B["recs"]]
        ys = [r["y"] for r in A["recs"] + B["recs"]]
        bx0, by0, bx1, by1 = self.m.bbox
        res = self.ch["grid_mm"]
        tries = []
        for margin in (8.0, 1000.0):
            w = (max(bx0, min(xs) - margin), max(by0, min(ys) - margin), min(bx1, max(xs) + margin), min(by1, max(ys) + margin))
            if not tries or w != tries[-1][0]:
                tries.append((w, res))
        tries.append((tries[0][0], res / 2))
        why = []
        for window, r in tries:
            grid = Grid(*window, r)
            free = self._corridor_masks(grid, self.layers, clr, self.half)
            vfree = self._via_mask(grid, clr, via_half, self.via_d / 2) if len(self.layers) > 1 else None
            jump = 2 * int(math.ceil((max(0.0, via_half - self.h) + r) / r))
            best = None
            have = {sign: (self._launches(grid, free, A, nets, "start", sign),
                           self._launches(grid, free, B, nets, "end", sign)) for sign in (1, -1)}
            crossed = not any(st and en for st, en in have.values())
            if crossed and not (self.ch["crossover_layer"] and
                                any(have[s][0] and have[-s][1] for s in have)):
                why.append(self._diagnose(A, B, nets, have, r))
                break   # a pad boxed in or a polarity clash: a finer grid or wider window will not help
            for sign in (1, -1):
                starts, ends = have[sign][0], have[-sign if crossed else sign][1]
                if not starts or not ends:
                    continue
                goals = {}
                endfan = {}
                for i, j, L, d, c, fp, fn in ends:
                    if c < goals.get((i, j, L, d), math.inf):
                        goals[(i, j, L, d)] = c
                        endfan[(i, j, L, d)] = (fp, fn)
                startfan = {(i, j, L, d): (fp, fn) for i, j, L, d, c, fp, fn in starts}
                found = search(grid, free, vfree, [s[:5] for s in starts], goals, self.costs, jump)
                if found and (best is None or found[0] < best[0]):
                    best = (found[0], found[1], sign, startfan[found[1][0]], endfan[found[1][-1]])
            if best is None:
                why.append(f"no coupled path found (grid {r} mm, window {[round(v, 1) for v in window]})")
                continue
            cost, path, sign, sf, ef = best
            crossover = None
            if crossed:
                from autoeda.kicad.pair_cross import candidates
                for tr, patch, detail in candidates(grid, path, self.h, sign, via_half, self.layers,
                                                    self.ch["crossover_layer"], nets, self.w, self.via_d, self.drill,
                                                    reverse=self.ch.get("reverse_crossing", False)):
                    if self.verify(patch):
                        continue
                    items, lengths = self._copper(tr, sf, ef, nets)
                    items.extend(patch)
                    if self.verify(items):
                        continue
                    for net in nets:
                        extra = sum(math.dist(t["a"], t["b"]) for t in patch
                                    if t["kind"] == "seg" and t["net"] == net)
                        lengths[net] = round(lengths[net] + extra, 3)
                    crossover = detail
                    break
                if not crossover:
                    why.append(f"polarity clash: no clear straight for a balanced crossover on grid {r} mm")
                    continue
                bad = []
            else:
                tr = pair_tracks(grid, path, self.h, sign, via_half)
                items, lengths = self._copper(tr, sf, ef, nets)
                bad = self.verify(items)
            if bad:
                why.append(f"exact check failed (grid {r} mm): {bad[0]}" + (f" and {len(bad) - 1} more" if len(bad) > 1 else ""))
                continue
            self.commit(items)
            coupled_len = sum(polyline_len(c) for _, c in tr["centre"])
            return {"kind": "coupled", "from": list(a_pads), "to": list(b_pads), "items": items,
                    "length": lengths, "coupled_mm": round(coupled_len, 3),
                    "fanout_mm": {nets[0]: round(polyline_len(sf[0]) + polyline_len(ef[0]), 3),
                                  nets[1]: round(polyline_len(sf[1]) + polyline_len(ef[1]), 3)},
                    "layers": list(dict.fromkeys([self.layers[L] for L, _ in tr["P"]] +
                                                ([crossover["auxiliary"]] if crossover else []))),
                    "crossover": crossover,
                    "via_pairs": len(tr["vias"]), "grid_mm": r,
                    "via_sites": [{"at": [round(v[0][0], 3), round(v[0][1], 3)]} for v in tr["vias"]]}
        raise Blocked(f"{nets[0]}/{nets[1]} from {'/'.join(a_pads)} to {'/'.join(b_pads)}: " + "; ".join(why))

    def _diagnose(self, A: dict, B: dict, nets, have: dict, res: float) -> str:
        """Why neither polarity has a way out at both ends: a pad boxed in, or the positive pad on
        the other side of the pair at one end than at the other."""
        a_ok = {s for s, (st, en) in have.items() if st}
        b_ok = {s for s, (st, en) in have.items() if en}
        msgs = []
        for end, ok in ((A, a_ok), (B, b_ok)):
            if ok:
                continue
            found = [m for m in (self._boxed(end, k) for k in (0, 1)) if m]
            msgs += found or [f"no room for the pair to leave {'/'.join(end['names'])} (grid {res} mm)"]
        if a_ok and b_ok and not (a_ok & b_ok):
            side = {1: "left", -1: "right"}
            tight = [self._closest(e) for e in (A, B) if len(a_ok if e is A else b_ok) == 1]
            msgs.append(f"polarity: the pair can leave {'/'.join(A['names'])} only with {nets[0]} on its "
                        f"{side[next(iter(a_ok))]} and reach {'/'.join(B['names'])} only with it on its "
                        f"{side[next(iter(b_ok))]}, so the tracks would have to cross. Free the other way out, "
                        "rotate or mirror a part, or use another connector orientation"
                        + ("" if not any(tight) else ". Closest copper: " + "; ".join(t for t in tight if t)))
        return "; ".join(msgs)

    def _closest(self, end: dict, n: int = 3) -> str:
        """The foreign copper nearest an end's two pads (what limits its way out)."""
        near = {}
        for rec in end["recs"]:
            for lname in end["layers"]:
                ring = rec["rings"].get(lname, [[(rec["x"], rec["y"])]])[0]
                for ob in self.m.obstacles:
                    if not ob.on(lname) or ob.net in (end["recs"][0]["net"], end["recs"][1]["net"])                             or ob.role not in ("copper", "hole", "keepout_tracks", "keepout_both"):
                        continue
                    bx = ob.box()
                    if bx[2] < rec["x"] - 2 or bx[0] > rec["x"] + 2 or bx[3] < rec["y"] - 2 or bx[1] > rec["y"] + 2:
                        continue
                    g = min(gap_to(ob, p, q, 0.0) for p, q in zip(ring, ring[1:] + ring[:1]))
                    w = ob.what or ob.oid
                    key = f"{w} {g:.2f} mm from {rec['ref']}.{rec['num']}"
                    if g < 0.6 and not w.startswith("pad " + rec["ref"] + "."):
                        near[key] = g
        return ", ".join(k for k, _ in sorted(near.items(), key=lambda t: t[1])[:n])

    def _boxed(self, end: dict, k: int) -> str | None:
        """A pad its own track cannot leave on its layer, and what fences it in."""
        rec = end["recs"][k]
        for lname in end["layers"]:
            if ("fine", lname) not in end:
                continue
            fg, fm = end[("fine", lname)]
            i, j = fg.cell(rec["x"], rec["y"])
            if not fg.inside(i, j):
                continue
            reach = _reach(fm[k], fg, i, j, rec["x"], rec["y"])
            if reach >= rec.get("half_len", 0.0) + 1.0:
                continue
            near = {}
            ring = rec["rings"].get(lname, [[(rec["x"], rec["y"])]])[0]
            for ob in self.m.obstacles:
                if not ob.on(lname) or ob.net == rec["net"] or ob.role not in ("copper", "hole", "keepout_tracks", "keepout_both"):
                    continue
                g = min(gap_to(ob, p, q, 0.0) for p, q in zip(ring, ring[1:] + ring[:1]))
                if g < self.w + self.m.clr(rec["net"]) + 0.15:
                    w = ob.what or ob.oid
                    near[w] = min(g, near.get(w, math.inf))
            fence = sorted(near.items(), key=lambda t: t[1])[:6]
            return (f"{rec['ref']}.{rec['num']} ({rec['net']}) has no way out on {lname}: a {self.w} mm track gets "
                    f"no farther than {reach:.2f} mm from the pad centre, fenced by "
                    + ", ".join(f"{w} {g:.2f} mm away" for w, g in fence))
        return None

    def _copper(self, tr: dict, sf, ef, nets) -> tuple[list[dict], dict]:
        items = []
        lengths = {}
        for key, net, k in (("P", nets[0], 0), ("N", nets[1], 1)):
            runs = [(L, list(line)) for L, line in tr[key]]
            # fan-outs: pad to the first track point, last track point to pad
            runs[0] = (runs[0][0], list(sf[k][:-1]) + runs[0][1])
            runs[-1] = (runs[-1][0], runs[-1][1] + list(ef[k][::-1][1:]))
            total = 0.0
            for L, line in runs:
                for a, b in _segs(line):
                    if math.hypot(b[0] - a[0], b[1] - a[1]) < 1e-4:
                        continue
                    items.append({"kind": "seg", "net": net, "layer": self.layers[L], "a": a, "b": b, "w": self.w})
                    total += math.hypot(b[0] - a[0], b[1] - a[1])
            lengths[net] = total
        for c, d, vp, vn in tr["vias"]:
            for net, p in ((nets[0], vp), (nets[1], vn)):
                items.append({"kind": "via", "net": net, "c": p, "d": self.via_d, "drill": self.drill})
        return items, {n: round(v, 3) for n, v in lengths.items()}

    # -- one track: a hop through a part's lands, or an orientation link -------------------------------
    def single(self, net: str, a: str, b: str, layers, why: str) -> dict:
        ra, rb = self.m.pad(a), self.m.pad(b)
        for name, rec in ((a, ra), (b, rb)):
            if rec["net"] != net:
                raise Blocked(f"pad {name} is on net {rec['net'] or '(none)'}, not {net}")
        la = [l for l in layers if l in ra["layers"]]
        lb = [l for l in layers if l in rb["layers"]]
        if not la or not lb:
            raise Blocked(f"{why} {a} to {b}: the pads are not on {list(layers)}")
        clr = self.m.clr(net)
        pa, pb = (ra["x"], ra["y"]), (rb["x"], rb["y"])
        dx, dy = abs(pa[0] - pb[0]), abs(pa[1] - pb[1])
        if why == "through hop" and max(dx, dy) > 0 and min(dx, dy, abs(dx - dy)) < 1e-7:
            for layer in la:
                if layer not in lb:
                    continue
                items = [{"kind": "seg", "net": net, "layer": layer, "a": pa, "b": pb, "w": self.w}]
                if not self.verify(items):
                    self.commit(items)
                    return {"kind": why, "net": net, "from": a, "to": b, "items": items,
                            "length_mm": round(math.dist(pa, pb), 3), "vias": 0, "layers": [layer]}
        bx0, by0, bx1, by1 = self.m.bbox
        problems = []
        for margin, res in ((2.5, 0.05), (2.5, 0.025), (6.0, 0.05)):
            win = (max(bx0, min(pa[0], pb[0]) - margin), max(by0, min(pa[1], pb[1]) - margin),
                   min(bx1, max(pa[0], pb[0]) + margin), min(by1, max(pa[1], pb[1]) + margin))
            grid = Grid(*win, res)
            free = [~self._single_mask(grid, l, net, clr, self.w / 2) for l in layers]
            vfree = self._via_mask(grid, clr, 0.0, self.via_d / 2, skip_net=net) if len(layers) > 1 else None
            starts, goals = [], {}
            si, sj = grid.cell(*pa)
            gi, gj = grid.cell(*pb)
            for l in la:
                starts += [(si, sj, layers.index(l), d, 0.0) for d in range(8)]
            for l in lb:
                for d in range(8):
                    goals[(gi, gj, layers.index(l), d)] = 0.0
            found = search(grid, free, vfree, starts, goals, Costs(bend45=0.05, bend90=0.3, via=2.0), 2)
            if not found:
                problems.append(f"no path (grid {res} mm)")
                continue
            tr = pair_tracks(grid, found[1], 0.0, 1, 0.0)
            runs = [(L, list(line)) for L, line in tr["P"]]
            runs[0] = (runs[0][0], [pa] + runs[0][1])
            runs[-1] = (runs[-1][0], runs[-1][1] + [pb])
            items, total = [], 0.0
            for L, line in runs:
                for p, q in _segs(line):
                    if math.hypot(q[0] - p[0], q[1] - p[1]) < 1e-4:
                        continue
                    items.append({"kind": "seg", "net": net, "layer": layers[L], "a": p, "b": q, "w": self.w})
                    total += math.hypot(q[0] - p[0], q[1] - p[1])
            for c, d, vp, vn in tr["vias"]:
                items.append({"kind": "via", "net": net, "c": c, "d": self.via_d, "drill": self.drill})
            bad = self.verify(items)
            if bad:
                problems.append(f"exact check failed (grid {res} mm): {bad[0]}")
                continue
            self.commit(items)
            return {"kind": why, "net": net, "from": a, "to": b, "items": items, "length_mm": round(total, 3),
                    "vias": len(tr["vias"]), "layers": sorted({layers[L] for L, _ in runs}, key=layers.index)}
        raise Blocked(f"{why} of {net} from {a} to {b}: " + "; ".join(problems))

    # -- a leg -----------------------------------------------------------------------------------------
    def leg(self, task: dict) -> dict:
        leg = task["leg"]
        nets = leg["nets"]
        for net in nets:
            if any(ob.net == net and ob.oid.startswith(("track:", "via:", "arc:")) for ob in self.m.obstacles):
                raise Blocked(f"{net} already has tracks or vias on the board: clear them or pass it as --done")
        orients = task["orientations"] or {"": leg["from"]}
        plans, why = [], []
        mark = len(self.m.obstacles)
        orders = ("pair first", "links first") if len(orients) > 1 else ("pair first",)
        for primary, ppads in orients.items():
            for order in orders:
                del self.m.obstacles[mark:]
                try:
                    plan = self._plan_leg(leg, nets, primary, ppads, orients, order)
                except Blocked as e:
                    why.append(f"{'orientation ' + primary + ', ' if primary else ''}{order}: {e}")
                    continue
                plans.append(plan)
                if all(x["length_mm"] <= self.ch["max_link_mm"] for x in plan["links"]):
                    break   # the other order only matters when this one's links fail or run long
        del self.m.obstacles[mark:]
        if not plans:
            raise Blocked("; ".join(why))

        def score(p):
            links = [x["length_mm"] for x in p["links"]]
            over = sum(max(0.0, l - self.ch["max_link_mm"]) for l in links)
            skew = max((abs(s["skew_mm"]) for s in p["orientations"].values()), default=0.0)
            return (over, round(skew, 2), p["total_mm"])
        plans.sort(key=score)
        best = plans[0]
        self.commit([it for part in best["parts"] for it in part["items"]])
        best["alternatives"] = len(plans) - 1
        return best

    def _plan_leg(self, leg, nets, primary, ppads, orients, order) -> dict:
        parts, links = [], []

        def do_links():
            for o, pads in orients.items():
                if o == primary:
                    continue
                for k in (0, 1):
                    links.append(self.single(nets[k], pads[k], ppads[k], self.link_layers, "orientation link")
                                 | {"orientation": o})

        if order == "links first":
            do_links()
        wp = cfg.waypoints(leg, ppads)
        for a, b in zip(wp, wp[1:]):
            if a == b:
                continue
            refs = {cfg.ref_of(p) for p in (*a, *b)}
            if len(refs) == 1:   # two land pairs of one part: pad to pad, through the part
                for k in (0, 1):
                    parts.append(self.single(nets[k], a[k], b[k], self.layers, "through hop"))
            else:
                parts.append(self.coupled(a, b, nets))
        if order == "pair first":
            do_links()
        if len(orients) == 2 and parts and parts[0]["kind"] == "coupled":
            from autoeda.kicad.pair_join import join_at_via
            for link in links:
                join_at_via(parts[0], link, self.verify)
            if sum("junction_mm" in link for link in links) > 1:
                if self.verify([it for it in parts[0]["items"] if it["kind"] == "seg"]):
                    raise Blocked("joining both connector escapes at vias would violate clearance")
        parts_all = parts + links
        length = {n: 0.0 for n in nets}
        for p in parts:
            if p["kind"] == "coupled":
                for n in nets:
                    length[n] += p["length"][n]
            else:
                length[p["net"]] += p["length_mm"]
        per = {}
        for o in orients:
            lo = dict(length)
            for l in links:
                if l["orientation"] == o:
                    lo[l["net"]] += l["length_mm"] - 2 * l.get("shared_mm", 0)
            per[o or "-"] = {"length_mm": {n: round(v, 3) for n, v in lo.items()},
                             "skew_mm": round(lo[nets[0]] - lo[nets[1]], 3)}
        return {"nets": list(nets), "primary": primary or None, "order": order, "parts": parts_all,
                "orientations": per, "links": links, "total_mm": round(sum(length.values()), 3)}


# -- checks after laying ------------------------------------------------------------------------------

def _filled(board, layer_id, net: str):
    polys = []
    for z in board.Zones():
        if z.GetIsRuleArea() or z.GetNetname() != net or not z.IsOnLayer(layer_id):
            continue
        try:
            polys.append(z.GetFilledPolysList(layer_id))
        except (AttributeError, TypeError):
            return None
    return polys


def reference_gaps(board, model: BoardModel, items: list[dict], ref_layers: dict, clearance: float = 0.3) -> dict:
    """Sample every new track every 0.1 mm and ask whether the ground fill of its reference plane
    lies under it. Samples near a via or a plated hole (the fill's own clearance round it) are
    counted apart: a via clearance is not a split, but is listed."""
    out = {"samples": 0, "covered": 0, "near_holes": 0, "gaps": [], "unknown": False}
    fills = {}
    for it in items:
        if it["kind"] != "seg":
            continue
        refs = ref_layers.get(it["layer"]) or []
        if not refs:
            out["unknown"] = True
            continue
        for lname in refs:
            if lname not in fills:
                fills[lname] = _filled(board, model.lid[lname], model.ground)
            if fills[lname] is None:
                out["unknown"] = True
        a, b = it["a"], it["b"]
        n = max(1, int(math.hypot(b[0] - a[0], b[1] - a[1]) / 0.1))
        for k in range(n + 1):
            p = (a[0] + (b[0] - a[0]) * k / n, a[1] + (b[1] - a[1]) * k / n)
            out["samples"] += 1
            ok = False
            for lname in refs:
                for poly in fills.get(lname) or []:
                    try:
                        if poly.Contains(_v(p)):
                            ok = True
                            break
                    except (AttributeError, TypeError):
                        out["unknown"] = True
                if ok:
                    break
            if ok:
                out["covered"] += 1
            elif any(math.hypot(p[0] - c[0], p[1] - c[1]) <= r + clearance + it["w"] / 2 + 0.05
                     for c, r in model.vias_and_holes):
                out["near_holes"] += 1
            else:
                out["gaps"].append([round(p[0], 3), round(p[1], 3), it["layer"], it["net"]])
    return out


def _ground_stitches(board, model, router, items, limit):
    from autoeda.kicad.pair_returns import plan
    ground = model.ground
    rule = model.rules.get(ground, model.default_rule)
    fills = {layer: _filled(board, model.lid[layer], ground) or [] for layer in sorted(model.planes)}
    existing = [_xy(t.GetPosition()) for t in board.GetTracks()
                if t.GetClass() == "PCB_VIA" and t.GetNetname() == ground
                and t.GetViaType() == pcbnew.VIATYPE_THROUGH]
    pads = [ob for ob in model.obstacles if ob.net == ground and ob.oid.startswith("pad:")]

    def planes(p):
        return [l for l, polys in fills.items() if any(poly.Contains(_v(p)) for poly in polys)]

    def legal(v):
        # Same-net copper is normally exempt. Keep these vias out of ground pads too.
        if any(gap_to(ob, v["c"], v["c"], v["d"] / 2) < model.min_clr for ob in pads):
            return False
        # DSN represents a pour via with a padded circumscribed octagon.
        # Reserve its envelope before adding the real, smaller annulus.
        envelope = v | {"d": (v["d"] + 0.1) / math.cos(math.pi / 8) + 0.006}
        # Freerouting approximates both sides of via-to-via gaps. Add room
        # there without unnecessarily excluding sites near other features.
        if any(math.dist(v["c"], sig["c"]) < (envelope["d"] + sig["d"]) / 2
               + max(model.clr(ground), model.clr(sig["net"])) + 0.1
               for sig in items if sig["kind"] == "via"):
            return False
        if router.verify([envelope]):
            return False
        router.commit([v])
        return True

    added, result = plan(items, existing, ground, rule["via"], rule["drill"], limit,
                         lambda n: max(model.clr(n), model.clr(ground)), planes, legal)
    if added:
        _lay(board, added)
        model.vias_and_holes.extend((it["c"], it["d"] / 2) for it in added)
        pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    return result


def _lay(board, items: list[dict]) -> int:
    n = 0
    for it in items:
        net = board.FindNet(it["net"])
        if it["kind"] == "seg":
            t = pcbnew.PCB_TRACK(board)
            t.SetStart(_v(it["a"]))
            t.SetEnd(_v(it["b"]))
            t.SetWidth(MM(it["w"]))
            t.SetLayer(board.GetLayerID(it["layer"]))
        else:
            t = pcbnew.PCB_VIA(board)
            t.SetPosition(_v(it["c"]))
            t.SetViaType(pcbnew.VIATYPE_THROUGH)
            t.SetWidth(MM(it["d"]))
            t.SetDrill(MM(it["drill"]))
        t.SetNet(net)
        t.SetLocked(True)
        board.Add(t)
        n += 1
    return n


# -- the whole run --------------------------------------------------------------------------------------

def route_pairs(pcb: Path, design: dict, done: set[str] = frozenset(), only: set[str] | None = None,
                partial: bool = False, dry_run: bool = False, variant: int = 0) -> dict:
    t0 = time.time()
    try:
        chs = cfg.channels(design)
    except cfg.ChannelError as e:
        return {"status": "blocked", "protected": [], "changed": False, "error": str(e), "channels": []}
    if only:
        unknown = sorted(set(only) - {c["name"] for c in chs})
        if unknown:
            return {"status": "blocked", "protected": [], "changed": False,
                    "error": f"no channel {unknown}", "channels": []}
        chs = [c for c in chs if c["name"] in only]
    board = pcbnew.LoadBoard(str(pcb))
    model = BoardModel(board, design)
    todo, problems = cfg.tasks(chs, set(done))
    report = {"board": str(pcb), "channels": [], "warnings": list(problems)}
    leg_results: dict[tuple, dict] = {}
    channel_items: dict[str, list[dict]] = {}
    stack = (design.get("board", {}).get("stack") or {}).get("name")
    for ch in chs:
        if variant & 1:
            ch["reverse_crossing"] = True
        if variant & 2:
            ch["grid_mm"] *= 0.8
        rep = {"name": ch["name"], "speed_mbps": ch["speed_mbps"], "status": None, "legs": [], "problems": []}
        report["channels"].append(rep)
        if not ch["route"]:
            rep["status"] = "skipped"
            rep["problems"].append("route: false")
            continue
        mark = len(model.obstacles)
        try:
            router = ChannelRouter(model, ch)
        except Blocked as e:
            rep["status"], rep["problems"] = "blocked", [str(e)]
            continue
        rep.update({"layers": router.layers, "link_layers": router.link_layers,
                    "width_mm": router.w, "gap_mm": router.gap,
                    "reference": {l: model.reference(l) for l in router.layers + router.link_layers}})
        bad_ref = [l for l, r in rep["reference"].items() if r["nets"] != [model.ground]]
        if bad_ref and ch["reference"] == "ground":
            rep["status"] = "blocked"
            rep["problems"].append(f"{bad_ref} do not lie next to a {model.ground} plane alone "
                                   f"({ {l: rep['reference'][l]['nets'] for l in bad_ref} }); "
                                   "name other layers or set reference: any")
            continue
        rep["impedance"] = _impedance(stack, router, model)
        items: list[dict] = []
        legs_here = []
        try:
            for n, leg in enumerate(ch["legs"]):
                key = cfg.leg_key(leg, ch["orientations"] if n == 0 else None)
                if frozenset(leg["nets"]) <= set(done):
                    legs_here.append({"nets": list(leg["nets"]), "status": "protected already"})
                    continue
                if key in leg_results:
                    r = leg_results[key]
                    if r.get("blocked"):
                        raise Blocked(f"shared leg {'/'.join(leg['nets'])}: {r['blocked']}")
                    legs_here.append({**r["summary"], "shared": True})
                    continue
                task = next((t for t in todo if t["key"] == key), None)
                if task is None:
                    raise Blocked(f"leg {'/'.join(leg['nets'])} is defined differently in another channel")
                try:
                    res = router.leg(task)
                except Blocked as e:
                    leg_results[key] = {"blocked": str(e)}
                    raise
                its = [it for part in res["parts"] for it in part["items"]]
                items += its
                summary = _summary(res)
                leg_results[key] = {"summary": summary, "result": res, "channel": ch["name"]}
                legs_here.append(summary)
        except Blocked as e:
            del model.obstacles[mark:]
            # legs this channel laid are gone with it: a later channel sharing one lays it again
            for k in [k for k, v in leg_results.items() if v.get("channel") == ch["name"]]:
                del leg_results[k]
            rep["status"] = "blocked"
            rep["problems"].append(str(e))
            rep["legs"] = legs_here
            continue
        rep["legs"] = legs_here
        rep["skew"] = _channel_skew(ch, legs_here)
        rep["skew_basis"] = "planned planar tracks only, before pad contacts and via travel"
        over = {o: s for o, s in rep["skew"].items() if abs(s["skew_mm"]) > ch["max_skew_mm"]}
        if over:
            rep["problems"].append(f"planned planar skew over {ch['max_skew_mm']} mm: " +
                                   ", ".join(f"{o} {s['skew_mm']} mm" for o, s in over.items()))
        long_links = [l for leg in legs_here for l in leg.get("links", []) if l["length_mm"] > ch["max_link_mm"]]
        if long_links:
            rep["problems"].append("orientation links over " f"{ch['max_link_mm']} mm: " +
                                   ", ".join(f"{l['net']} {l['length_mm']} mm" for l in long_links))
        vias = [v for leg in legs_here for v in leg.get("via_sites", [])]
        if vias:
            rep["via_pairs"] = vias
            rep["problems"].append(f"{len(vias)} via pair(s): the return path at each layer change is not "
                                   "checked; place ground vias beside them or keep to one layer")
        single_vias = sum(part.get("vias", 0) for leg in legs_here
                          for part in leg.get("links", []) + leg.get("parts", []))
        if single_vias:
            rep["problems"].append(f"{single_vias} connector or through-hop via(s) have unverified return paths")
        crossings = [part["crossover"] for leg in legs_here for part in leg.get("parts", [])
                     if part.get("crossover")]
        if crossings:
            rep["crossovers"] = crossings
            rep["problems"].append(f"{len(crossings)} balanced crossover(s) require return-path and coupling review")
        channel_items[ch["name"]] = items
        rep["status"] = "unverified" if rep["problems"] else "routed"
    routed_names = [c["name"] for c in report["channels"] if c["status"] in ("routed", "unverified")]
    blocked = [c["name"] for c in report["channels"] if c["status"] == "blocked"]
    keep = bool(routed_names) and (partial or not blocked) and not dry_run
    report["changed"] = False
    report["protected"] = []
    if keep:
        all_items = [it for n in routed_names for it in channel_items[n]]
        report["laid"] = _lay(board, all_items)
        model.vias_and_holes.extend((it["c"], it["d"] / 2) for it in all_items if it["kind"] == "via")
        pcbnew.ZONE_FILLER(board).Fill(board.Zones())
        if "return_vias_mm" in design["routing"]:
            report["returns"] = _ground_stitches(board, model, router, all_items,
                                                 design["routing"]["return_vias_mm"])
        for rep in report["channels"]:
            if rep["status"] not in ("routed", "unverified"):
                continue
            refs = {l: rep["reference"][l]["planes"] for l in rep["layers"]}
            for cross in rep.get("crossovers", []):
                layer = cross["auxiliary"]
                refs[layer] = model.reference(layer)["planes"]
            if any(lk.get("layers") for leg in rep["legs"] for lk in leg.get("links", [])):
                for leg in rep["legs"]:
                    for lk in leg.get("links", []):
                        for l in lk["layers"]:
                            refs.setdefault(l, model.reference(l)["planes"])
            ref = reference_gaps(board, model, channel_items[rep["name"]], refs)
            rep["reference_fill"] = {"samples": ref["samples"], "covered": ref["covered"],
                                     "near_holes": ref["near_holes"], "gaps": len(ref["gaps"]),
                                     "first_gaps": ref["gaps"][:8], "unknown": ref["unknown"]}
            if ref["gaps"] or ref["unknown"]:
                rep["problems"].append(f"{len(ref['gaps'])} track samples have no {model.ground} fill under them"
                                       + (" (fill could not be read)" if ref["unknown"] else ""))
                rep["status"] = "unverified"
        if not pcbnew.SaveBoard(str(pcb), board, True):
            raise RuntimeError("KiCad could not save the paired route")
        report["changed"] = True
        nets = []
        for n in routed_names:
            for it in channel_items[n]:
                if it["net"] not in nets:
                    nets.append(it["net"])
        report["protected"] = nets
    statuses = [c["status"] for c in report["channels"] if c["status"] != "skipped"]
    if not statuses:
        report["status"] = "blocked"
        report["warnings"].append("no channel to route")
    elif "blocked" in statuses:
        report["status"] = "blocked"
    elif "unverified" in statuses:
        report["status"] = "unverified"
    else:
        report["status"] = "routed"
    if dry_run:
        report["dry_run"] = True
        report["warnings"].append("dry run: nothing written, so the ground fill under the tracks was not checked")
        report["would_protect"] = sorted({it["net"] for n in routed_names for it in channel_items[n]})
    report["seconds"] = round(time.time() - t0, 1)
    return report


def _summary(res: dict) -> dict:
    parts = []
    for p in res["parts"]:
        if p["kind"] == "coupled":
            parts.append({k: p[k] for k in ("kind", "from", "to", "length", "coupled_mm", "fanout_mm", "layers",
                                             "via_pairs", "grid_mm", "crossover")})
        else:
            parts.append({k: p[k] for k in ("kind", "net", "from", "to", "length_mm", "vias", "layers")}
                         | {k: p[k] for k in ("orientation", "shared_mm", "junction_mm") if k in p})
    return {"nets": res["nets"], "status": "laid", "primary_orientation": res["primary"], "order": res["order"],
            "parts": [p for p in parts if p["kind"] != "orientation link"],
            "links": [p for p in parts if p["kind"] == "orientation link"],
            "orientations": res["orientations"], "total_mm": res["total_mm"],
            "via_sites": [v for p in res["parts"] if p["kind"] == "coupled" for v in p.get("via_sites", [])],
            "alternatives_tried": res.get("alternatives", 0)}


def _channel_skew(ch: dict, legs: list[dict]) -> dict:
    """Signed length of the positive minus the negative conductor from the connector to the far end,
    for each orientation: the legs' differences add up, they are not taken one by one."""
    names = list(ch["orientations"]) or ["-"]
    out = {}
    for o in names:
        total = {"P": 0.0, "N": 0.0}
        known = True
        for leg in legs:
            per = leg.get("orientations")
            if not per:
                known = False
                continue
            entry = per.get(o) or per.get("-") or next(iter(per.values()))
            ln = entry["length_mm"]
            p, n = leg["nets"]
            total["P"] += ln[p]
            total["N"] += ln[n]
        out[o] = {"P_mm": round(total["P"], 3), "N_mm": round(total["N"], 3),
                  "skew_mm": round(total["P"] - total["N"], 3), "complete": known}
    return out


def _impedance(stack: str | None, router: ChannelRouter, model: BoardModel) -> dict:
    """The outer-layer estimate where the stack is known; inner layers are not modelled."""
    from autoeda.checks import impedance as imp
    out = {}
    outer = {model.name[model.cu[0]], model.name[model.cu[-1]]}
    for l in router.layers:
        if l in outer and stack in imp.STACKS:
            out[l] = {"zdiff_ohm": round(imp.pair(router.w, router.gap, stack), 1), "model": "surface microstrip "
                      "estimate (autoeda.checks.impedance)", "stack": stack}
        else:
            out[l] = {"zdiff_ohm": None, "model": "not modelled: inner layer or unknown stack"}
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("board", type=Path)
    ap.add_argument("design", type=Path)
    ap.add_argument("--done", default="", help="nets already laid and protected (comma separated): legs on them are skipped")
    ap.add_argument("--channel", action="append", help="route this channel only (repeatable)")
    ap.add_argument("--partial", action="store_true", help="keep the channels that routed when another is blocked")
    ap.add_argument("--variant", type=int, choices=range(4), default=0)
    ap.add_argument("--dry-run", action="store_true", help="plan and check, write nothing")
    a = ap.parse_args()
    design = json.loads(a.design.read_text(encoding="utf-8"))
    done = {n for n in a.done.split(",") if n}
    try:
        res = route_pairs(a.board, design, done, set(a.channel) if a.channel else None, a.partial, a.dry_run, a.variant)
    except Exception as e:  # report, never a half-written board: nothing is saved before the end
        res = {"status": "blocked", "protected": [], "changed": False, "error": f"{type(e).__name__}: {e}"}
    print(json.dumps(res, indent=2))
    return 1 if res["status"] == "blocked" else 0


if __name__ == "__main__":
    sys.exit(main())
