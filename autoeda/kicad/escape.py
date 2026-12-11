"""Which pins can the router not leave? A check of the board as the router gets it, in seconds.

    "<KiCad>/bin/python.exe" -m autoeda.kicad.escape board.kicad_pcb [--png fenced.png]

A board can look half empty and still not route: a ground via put straight out from pin 6 and
another from pin 8 of a 0.5 mm pitch package leave pin 7 a gap of 0.45 mm to leave through, and a
track needs its own width plus clearance on both sides. No number of layers or passes cures that
(reference board, 2026-11-16: 44 to 60 connections left open on six layers with the inner layers
nearly unused; the router's log said "no connection was found" for pins 3 mm apart). An hour of
routing is a dear way to find out, so this asks every routed pin before routing starts:

    from the pad, on the pad's own layer, can a track of this net reach open board (2.5 mm away),
    there or, through a via where one fits, on another signal layer?

What stands in the way is what the router will be given (see route._routing_copy): pads of other
nets and of no net, copper of the pour nets (fan-out tracks and vias, which become keep-outs with a
0.05 mm margin), rule areas, the board edge, each with the clearance. The track is as wide as its
net class asks, narrowed to the pad's width near the pin the way Freerouting does it (out to twice
the pad's half length plus clearance from the pin's centre).

It is a picture, not geometry: each pad gets a window of 5 x 5 mm drawn at 0.025 mm a pixel with
everything in the way grown by clearance + half the track, and a flood fill from the pad. A lane
with no margin at all counts as shut, and that is what the router does too: a 0.25 mm supply track
at a 0.25 mm pad with 0.15 mm to the next pad and 0.15 mm clearance has 0.000 mm to spare, and
Freerouting reported exactly those pins of the reference board's DAC as unreachable.

`Field` is also what `autoeda.kicad.stitch` asks before it places a plane via: `fenced_by()` says
which pins a new via and its joining track would shut in, and such a spot is not used.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

import numpy as np
import pcbnew
from PIL import Image, ImageDraw

from autoeda.kicad.pours import pour_net_codes

PX_MM = 0.025           # one pixel
WINDOW_MM = 2.5         # the window reaches this far from the pad's centre each way
POUR_MARGIN_MM = 0.05   # route._routing_copy draws pour-net copper this much bigger as a keep-out
EDGE_MM = 0.25          # copper to board edge
REACH_MM = 1.2          # new copper this near a pad can change whether that pad gets out

_mm = pcbnew.ToMM


def _ring(chain) -> list[tuple[float, float]]:
    return [(_mm(chain.CPoint(i).x), _mm(chain.CPoint(i).y)) for i in range(chain.PointCount())]


def _rings(poly) -> list[list[tuple[float, float]]]:
    return [_ring(poly.Outline(k)) for k in range(poly.OutlineCount())]


def _box(pts) -> tuple[float, float, float, float]:
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return min(xs), min(ys), max(xs), max(ys)


def smd_layer(pad) -> int:
    """The copper layer of an SMD pad. (GetPrincipalLayer answers F.Cu for a flipped footprint's pad.)"""
    return pcbnew.B_Cu if pad.IsOnLayer(pcbnew.B_Cu) and not pad.IsOnLayer(pcbnew.F_Cu) else pcbnew.F_Cu


def _via_width(via) -> int:
    try:
        return via.GetWidth(pcbnew.F_Cu)
    except TypeError:
        return via.GetWidth()


class Field:
    """Everything a track must keep clear of, and the question whether a pad can be left."""

    def __init__(self, board):
        self.board = board
        self.copper_layers = list(board.GetEnabledLayers().CuStack())
        self.signal_layers = [l for l in self.copper_layers if board.GetLayerType(l) != pcbnew.LT_POWER]
        self.pour_nets = pour_net_codes(board)
        self.clr = _mm(board.GetDesignSettings().m_NetSettings.GetDefaultNetclass().GetClearance())
        self.track_w, self.via_d = self._net_classes(board)
        self._cache: dict[str, dict] = {}
        self.slack = 0.0   # extra room asked of pour-net copper (the fan-out sets it for its own vias)
        self.pads: list[dict] = []
        count: dict[int, int] = {}
        for fp in board.GetFootprints():
            for pad in fp.Pads():
                if not pad.IsOnCopperLayer() and not pad.HasHole():
                    continue  # a paste-only aperture
                th = bool(pad.HasHole())
                layer = pcbnew.F_Cu if th else smd_layer(pad)
                poly = pcbnew.SHAPE_POLY_SET()
                pad.TransformShapeToPolygon(poly, layer, 0, pcbnew.FromMM(0.02), pcbnew.ERROR_INSIDE)
                if not poly.OutlineCount():
                    continue
                ring = _ring(poly.Outline(0))
                try:
                    size = pad.GetSize(layer)
                except TypeError:
                    size = pad.GetSize()
                p = pad.GetPosition()
                code = pad.GetNetCode() if pad.IsOnCopperLayer() else 0
                self.pads.append({
                    "id": pad.m_Uuid.AsString(), "ref": fp.GetReference(), "num": pad.GetNumber(), "net": code,
                    "netname": pad.GetNetname(), "th": th, "layer": None if th else layer, "ring": ring,
                    "box": _box(ring), "x": _mm(p.x), "y": _mm(p.y),
                    "min": _mm(min(size.x, size.y)), "max": _mm(max(size.x, size.y))})
                count[code] = count.get(code, 0) + 1
        self.by_id = {p["id"]: p for p in self.pads}
        # the pads the router has to leave: on a net it routes (not a pour), with somewhere to go
        self.routed = [p for p in self.pads if p["net"] and p["net"] not in self.pour_nets and count[p["net"]] > 1]
        self.copper: list[dict] = []   # tracks and vias: everything drawn before routing
        for t in board.GetTracks():
            if t.GetClass() == "PCB_VIA":
                p = t.GetPosition()
                self.add_via(_mm(p.x), _mm(p.y), _mm(_via_width(t)), t.GetNetCode())
            else:
                s, e = t.GetStart(), t.GetEnd()
                self.add_track((_mm(s.x), _mm(s.y)), (_mm(e.x), _mm(e.y)), _mm(t.GetWidth()), t.GetLayer(), t.GetNetCode())
        self.rules: list[dict] = []
        zones = [(z, None) for z in board.Zones()] + [(z, fp.GetReference()) for fp in board.GetFootprints() for z in fp.Zones()]
        for z, owner in zones:
            if not z.GetIsRuleArea() or not (z.GetDoNotAllowTracks() or z.GetDoNotAllowVias()):
                continue
            for ring in _rings(z.Outline()):
                self.rules.append({"ring": ring, "box": _box(ring), "layers": set(z.GetLayerSet().Seq()), "owner": owner,
                                   "tracks": bool(z.GetDoNotAllowTracks()), "vias": bool(z.GetDoNotAllowVias())})
        outline = pcbnew.SHAPE_POLY_SET()
        self.outline, self.holes = [], []
        if board.GetBoardPolygonOutlines(outline, False):
            for k in range(outline.OutlineCount()):
                self.outline.append(_ring(outline.Outline(k)))
                self.holes += [_ring(outline.Hole(k, h)) for h in range(outline.HoleCount(k))]

    @staticmethod
    def _net_classes(board) -> tuple[dict[str, float], dict[str, float]]:
        """({net: track width}, {net: via diameter}) in mm, "" for the default class; from the project
        file build_board wrote (pcbnew's own net class objects come back untyped in KiCad 10)."""
        tracks, vias = {"": 0.25}, {"": 0.6}
        try:
            s = json.loads(Path(board.GetFileName()).with_suffix(".kicad_pro").read_text(encoding="utf-8"))["net_settings"]
        except (OSError, KeyError, ValueError):
            return tracks, vias
        cls = {c["name"]: c for c in s.get("classes", [])}
        if "Default" in cls:
            tracks[""], vias[""] = cls["Default"]["track_width"], cls["Default"].get("via_diameter", 0.6)
        for p in s.get("netclass_patterns") or []:
            c = cls.get(p["netclass"])
            if c:
                tracks[p["pattern"]] = c["track_width"]
                vias[p["pattern"]] = c.get("via_diameter", vias[""])
        return tracks, vias

    # -- copper that is added while fanning out ---------------------------------------------------
    def add_track(self, a, b, w, layer, net) -> dict:
        item = {"kind": "track", "a": a, "b": b, "w": w, "layer": layer, "net": net,
                "box": (min(a[0], b[0]) - w / 2, min(a[1], b[1]) - w / 2, max(a[0], b[0]) + w / 2, max(a[1], b[1]) + w / 2)}
        self.copper.append(item)
        self._touched(item)
        return item

    def add_via(self, x, y, d, net) -> dict:
        item = {"kind": "via", "x": x, "y": y, "d": d, "net": net, "box": (x - d / 2, y - d / 2, x + d / 2, y + d / 2)}
        self.copper.append(item)
        self._touched(item)
        return item

    def remove(self, item: dict) -> None:
        self.copper.remove(item)
        self._touched(item)

    def _near(self, item: dict, reach: float) -> list[dict]:
        x0, y0, x1, y1 = item["box"]
        return [p for p in self.routed if p["box"][0] - reach <= x1 and p["box"][2] + reach >= x0
                and p["box"][1] - reach <= y1 and p["box"][3] + reach >= y0]

    def _touched(self, item: dict) -> None:
        for p in self._near(item, WINDOW_MM + 1.0):
            self._cache.pop(p["id"], None)

    def openness(self, x: float, y: float, layer) -> float:
        """Distance (mm, at most 9) from a point to the nearest pad the router still has to reach on
        that layer: where a plane via is least in anybody's way."""
        best = 9.0
        for q in self.routed:
            if q["layer"] is not None and q["layer"] != layer:
                continue
            x0, y0, x1, y1 = q["box"]
            d = math.hypot(max(x0 - x, 0.0, x - x1), max(y0 - y, 0.0, y - y1))
            if d < best:
                best = d
        return best

    def fenced_by(self, items: list[dict]) -> list[str]:
        """The pins that can be left without `items` (already added) and cannot with them."""
        near = {p["id"]: p for it in items for p in self._near(it, REACH_MM) if p["net"] != it["net"]}
        shut = [p for p in near.values() if not self.escape(p)["ok"]]
        if not shut:
            return []
        for it in items:
            self.copper.remove(it)
            self._touched(it)
        was_free = [p for p in shut if self.escape(p)["ok"]]
        for it in items:
            self.copper.append(it)
            self._touched(it)
        return [f"{p['ref']}.{p['num']}" for p in was_free]

    # -- the question -------------------------------------------------------------------------
    def escape(self, pad: dict) -> dict:
        """{"ok": bool, "how": "open" | "via" | None}: can a track of the pad's net leave the pad?"""
        hit = self._cache.get(pad["id"])
        if hit is None:
            hit = self._escape(pad)
            self._cache[pad["id"]] = hit
        return hit

    def _escape(self, pad: dict) -> dict:
        full = self.track_w.get(pad["netname"], self.track_w[""])
        neck = min(full, max(pad["min"], 0.1))                    # the track narrows to the pad near the pin
        neck_reach = 2 * (pad["max"] / 2 + self.clr)              # Freerouting's neck-down distance
        via_r = self.via_d.get(pad["netname"], self.via_d[""]) / 2
        n = int(round(2 * WINDOW_MM / PX_MM))
        x0, y0 = pad["x"] - WINDOW_MM, pad["y"] - WINDOW_MM
        win = (x0, y0, x0 + 2 * WINDOW_MM, y0 + 2 * WINDOW_MM)
        own = Image.new("L", (n, n), 0)
        ImageDraw.Draw(own).polygon([((x - x0) / PX_MM, (y - y0) / PX_MM) for x, y in pad["ring"]], fill=1)
        own = np.asarray(own) > 0

        def free_on(layer, at_pin: bool) -> np.ndarray:
            wide = self._mask(pad, win, n, layer, self.clr + full / 2)
            if not at_pin or full <= neck + 1e-6:
                return ~wide
            yy, xx = np.ogrid[:n, :n]
            c = (n - 1) / 2
            near_pin = (xx - c) ** 2 + (yy - c) ** 2 <= (neck_reach / PX_MM) ** 2
            return ~np.where(near_pin, self._mask(pad, win, n, layer, self.clr + neck / 2), wide)

        def grow(reach: np.ndarray, free: np.ndarray) -> tuple[np.ndarray, bool]:
            """Flood out a pixel ring at a time; (what was reached, did it get to the window's edge)."""
            step = 0
            while True:
                grown = reach.copy()
                grown[1:, :] |= reach[:-1, :]
                grown[:-1, :] |= reach[1:, :]
                grown[:, 1:] |= reach[:, :-1]
                grown[:, :-1] |= reach[:, 1:]
                grown &= free
                step += 1
                if step % 8:
                    reach = grown
                    continue
                if grown[0, :].any() or grown[-1, :].any() or grown[:, 0].any() or grown[:, -1].any():
                    return grown, True
                if np.array_equal(grown, reach):
                    return grown, False
                reach = grown

        # From the pad on its own layer; where that ends in a pocket, through a via to the other
        # signal layers and on from there. A via counts only if the track gets away beyond it: a
        # through via inside a ring of through vias leads into the same ring one layer down.
        free = {l: free_on(l, True) for l in (self.signal_layers if pad["th"] else [pad["layer"]])}
        reach = {l: own & f for l, f in free.items()}
        fresh = {l for l, r in reach.items() if r.any()}
        site = None
        how = "open"
        while fresh:
            for l in sorted(fresh):
                reach[l], out = grow(reach[l], free[l])
                if out:
                    return {"ok": True, "how": how}
            fresh = set()
            if site is None:
                site = ~self._mask(pad, win, n, None, self.clr + via_r)
            landing = np.zeros((n, n), bool)
            for r in reach.values():
                landing |= r
            landing &= site
            if not landing.any():
                break
            how = "via"
            for l in self.signal_layers:
                if l not in free:
                    free[l] = free_on(l, False)
                    reach[l] = np.zeros((n, n), bool)
                more = landing & free[l] & ~reach[l]
                if more.any():
                    reach[l] |= more
                    fresh.add(l)
        return {"ok": False, "how": None}

    def _mask(self, pad: dict, win, n: int, layer, grow: float) -> np.ndarray:
        """True where the centre of a track (on `layer`) or of a via (layer None: through every layer)
        may not be, in the window `win`, for copper of the pad's net grown by `grow` to the others."""
        x0, y0, x1, y1 = win
        img = Image.new("L", (n, n), 255)
        d = ImageDraw.Draw(img)

        def P(pt):
            return ((pt[0] - x0) / PX_MM, (pt[1] - y0) / PX_MM)

        def px(mm):
            return max(mm / PX_MM + 0.6, 0.0)   # over half a pixel against the track: no margin is no way

        def area(ring, g, fill=255):
            pts = [P(p) for p in ring]
            d.polygon(pts, fill=fill)
            if g > 0:   # grown by g: a round-jointed line of that half width along the edge
                d.line(pts + pts[:2], fill=fill, width=max(1, int(round(2 * px(g)))), joint="curve")

        def seen(box, g):
            return box[0] - g <= x1 and box[2] + g >= x0 and box[1] - g <= y1 and box[3] + g >= y0

        for ring in self.outline:               # inside the board is free, less the edge band
            d.polygon([P(p) for p in ring], fill=0)
        for ring in self.outline + self.holes:
            pts = [P(p) for p in ring]
            d.line(pts + pts[:2], fill=255, width=max(1, int(round(2 * px(EDGE_MM + grow - self.clr)))), joint="curve")
        for ring in self.holes:
            d.polygon([P(p) for p in ring], fill=255)
        net = pad["net"]
        for o in self.pads:
            if o["net"] == net and net:
                continue
            if layer is not None and not (o["th"] or o["layer"] == layer):
                continue
            if seen(o["box"], grow):
                area(o["ring"], grow)
        for r in self.rules:
            if not (r["vias"] if layer is None else r["tracks"] and layer in r["layers"]):
                continue
            if r["owner"] == pad["ref"] and layer is not None:
                continue  # a pad in its own part's keep-out is given a stand-in pad outside it (route.py)
            if seen(r["box"], grow):
                area(r["ring"], grow - self.clr if layer is None else grow)
        for c in self.copper:
            if c["net"] == net:
                continue
            g = grow + (POUR_MARGIN_MM + self.slack if c["net"] in self.pour_nets else 0.0)
            if not seen(c["box"], g):
                continue
            if c["kind"] == "via":
                x, y = P((c["x"], c["y"]))
                w = px(c["d"] / 2 + g)
                d.ellipse([x - w, y - w, x + w, y + w], fill=255)
            elif layer is None or c["layer"] == layer:
                a, b = P(c["a"]), P(c["b"])
                w = px(c["w"] / 2 + g)
                d.line([a, b], fill=255, width=max(1, int(round(2 * w))))
                for x, y in (a, b):
                    d.ellipse([x - w, y - w, x + w, y + w], fill=255)
        return np.asarray(img) > 0

    # -- the whole board -----------------------------------------------------------------------
    def fenced(self) -> list[dict]:
        out = []
        for p in self.routed:
            if not self.escape(p)["ok"]:
                near = sorted({f"{o['ref']}.{o['num']}" for o in self.pads
                               if o["net"] in self.pour_nets and o["ref"] == p["ref"]
                               and math.hypot(o["x"] - p["x"], o["y"] - p["y"]) <= 1.2})
                full = self.track_w.get(p["netname"], self.track_w[""])
                out.append({"pin": f"{p['ref']}.{p['num']}", "net": p["netname"], "at": [round(p["x"], 3), round(p["y"], 3)],
                            "layer": "any" if p["th"] else self.board.GetLayerName(p["layer"]),
                            "track_mm": full, "pad_mm": [round(p["min"], 3), round(p["max"], 3)],
                            "plane_pins_beside": near})
        return out

    def side_by_side(self) -> list[dict]:
        """Neighbouring pins of one part whose tracks cannot leave next to each other at full width:
        pitch less the two half widths leaves no more than the clearance. Each can get out alone
        (so neither is fenced), but one of them has to turn away inside the short stretch where the
        router narrows a track to its pad, and it often fails to: the charger's VSYS and VBAT pins,
        0.4 mm apart with 0.4 mm tracks, stayed open in every run of the reference board. A
        warning, not a stop: narrow one of the two net classes."""
        out = []
        by_ref: dict[str, list[dict]] = {}
        for p in self.routed:
            if not p["th"]:
                by_ref.setdefault(p["ref"], []).append(p)
        for ref, pads in by_ref.items():
            for i, a in enumerate(pads):
                wa = self.track_w.get(a["netname"], self.track_w[""])
                for b in pads[i + 1:]:
                    if a["net"] == b["net"] or a["layer"] != b["layer"]:
                        continue
                    dx, dy = abs(a["x"] - b["x"]), abs(a["y"] - b["y"])
                    pitch = max(dx, dy)
                    if min(dx, dy) > 0.01 or pitch > 1.0:
                        continue  # not side by side in one row
                    wb = self.track_w.get(b["netname"], self.track_w[""])
                    if wa <= a["min"] + 1e-6 and wb <= b["min"] + 1e-6:
                        continue  # no wider than their pads: the pads' own gap decides, and escape() asks that
                    gap = pitch - (wa + wb) / 2
                    if gap < self.clr + 0.03:
                        out.append({"pins": [f"{ref}.{a['num']}", f"{ref}.{b['num']}"], "nets": [a["netname"], b["netname"]],
                                    "pitch_mm": round(pitch, 3), "tracks_mm": [wa, wb], "gap_mm": round(gap, 3)})
        return out

    def draw(self, path: Path, fenced: list[dict]) -> None:
        """The board with the fenced pins marked: a quick look at where the trouble is."""
        xs = [x for r in self.outline for x, _ in r] or [0, 100]
        ys = [y for r in self.outline for _, y in r] or [0, 100]
        s = 16
        ox, oy = min(xs) - 1, min(ys) - 1
        img = Image.new("RGB", (int((max(xs) - ox + 1) * s), int((max(ys) - oy + 1) * s)), "white")
        d = ImageDraw.Draw(img)

        def P(pt):
            return ((pt[0] - ox) * s, (pt[1] - oy) * s)

        for r in self.outline:
            d.line([P(p) for p in r + r[:1]], fill=(60, 90, 60), width=2)
        for p in self.pads:
            d.polygon([P(q) for q in p["ring"]], fill=(170, 170, 170) if p["net"] in self.pour_nets or not p["net"] else (120, 150, 210))
        for c in self.copper:
            if c["kind"] == "via":
                x, y = P((c["x"], c["y"]))
                r = c["d"] / 2 * s
                d.ellipse([x - r, y - r, x + r, y + r], outline=(200, 140, 0))
        for f in fenced:
            x, y = P(f["at"])
            d.ellipse([x - 14, y - 14, x + 14, y + 14], outline=(220, 0, 0), width=3)
            d.text((x + 16, y - 6), f["pin"], fill=(200, 0, 0))
        img.save(path)


def check(pcb_path: Path, png: Path | None = None) -> dict:
    field = Field(pcbnew.LoadBoard(str(pcb_path)))
    fenced = field.fenced()
    if png:
        field.draw(png, fenced)
    return {"routed_pins": len(field.routed), "clearance_mm": field.clr, "fenced": fenced,
            "side_by_side": field.side_by_side(), "ok": not fenced}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("board", type=Path)
    ap.add_argument("--png", type=Path, help="draw the board with the fenced pins marked")
    a = ap.parse_args()
    res = check(a.board, a.png)
    print(json.dumps(res, indent=2))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
