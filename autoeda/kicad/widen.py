"""Widen the tracks of chosen nets after routing, wherever the copper around them leaves room.

    "<KiCad>/bin/python.exe" -m autoeda.kicad.widen board.kicad_pcb VBUS=0.8 VBAT=0.8 [--clearance 0.15]

The router lays a net at its class width, and that width is set by the pins the net has to leave:
0.3 mm for the reference board's supplies, because two wider tracks do not fit side by side at
0.5 mm pitch. For the run between the pins that is far too thin where real current flows: the
charger's 5 V feed (1.05 A) came out as 0.3 mm on 15 um inner copper, 109 milliohm and 230 A/mm2.
Rerouting at a wider class shuts pins in (the router narrows a track at a pin by a quarter, not to
the pad). So the route stays, and each track piece of a listed net is widened to the largest width
up to its target that keeps `clearance` from every other net's copper on its layer, from drilled
holes, rule areas and the board edge, and that shuts no pin in (autoeda.kicad.escape: a wide
track across the only way out of a neighbouring pin would cost a connection later). Pieces at the
pins stay as narrow as their neighbours make them; the long runs in open board get the width. DRC
afterwards is the judge.

`design.routing.widen_mm` = {"VBUS": 0.8, ...} makes the pipeline run this after routing.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

import pcbnew

from autoeda.kicad.escape import Field
from autoeda.kicad.stitch import _in_keepout, _keepouts, _on_board

MM = pcbnew.FromMM
STEP_MM = 0.05          # widths are tried in these steps, and points along a track are this far apart


def widen(pcb_path: Path, targets: dict[str, float], clearance_mm: float = 0.15, edge_mm: float = 0.3) -> dict:
    board = pcbnew.LoadBoard(str(pcb_path))
    clr = MM(clearance_mm)
    keepouts = _keepouts(board)
    outline = pcbnew.SHAPE_POLY_SET()
    if not board.GetBoardPolygonOutlines(outline, False):
        outline = None
    tracks = [t for t in board.GetTracks() if t.GetClass() == "PCB_TRACK"]
    vias = [t for t in board.GetTracks() if t.GetClass() == "PCB_VIA"]
    pads = list(board.GetPads())
    field = Field(board)
    to_mm = pcbnew.ToMM
    report = {}
    for net, target_mm in targets.items():
        info = board.FindNet(net)
        if info is None:
            report[net] = {"error": "no such net"}
            continue
        code = info.GetNetCode()
        target = MM(target_mm)
        mine = [t for t in tracks if t.GetNetCode() == code]
        before = sum(pcbnew.ToMM(t.GetLength()) * pcbnew.ToMM(t.GetWidth()) for t in mine)
        widened = full = 0.0
        for t in mine:
            w0 = t.GetWidth()
            if w0 >= target:
                continue
            layer = t.GetLayer()
            s, e = pcbnew.VECTOR2I(t.GetStart()), pcbnew.VECTOR2I(t.GetEnd())
            length = math.hypot(e.x - s.x, e.y - s.y)
            n = max(1, int(length / MM(STEP_MM)))
            pts = [pcbnew.VECTOR2I(int(s.x + (e.x - s.x) * k / n), int(s.y + (e.y - s.y) * k / n)) for k in range(n + 1)]
            reach = target // 2 + clr + MM(0.5)
            box = (min(s.x, e.x) - reach, min(s.y, e.y) - reach, max(s.x, e.x) + reach, max(s.y, e.y) + reach)

            def close(item) -> bool:
                b = item.GetBoundingBox()
                return not (b.GetRight() < box[0] or b.GetLeft() > box[2] or b.GetBottom() < box[1] or b.GetTop() > box[3])

            near_tracks = [o for o in tracks if o.GetNetCode() != code and o.GetLayer() == layer and close(o)]
            near_vias = [o for o in vias if o.GetNetCode() != code and close(o)]
            near_pads = [o for o in pads if o.GetNetCode() != code and close(o) and (o.IsOnLayer(layer) or o.HasHole())]

            def fits(w: int) -> bool:
                half = w // 2
                for p in pts:
                    if outline is not None and not _on_board(outline, p, half + MM(edge_mm)):
                        return False
                    if _in_keepout(keepouts, p, half, layer):
                        return False
                    if any(o.HitTest(p, half + clr) for o in near_tracks) or any(o.HitTest(p, half + clr) for o in near_vias):
                        return False
                    for o in near_pads:
                        # a hole wants more room than copper does (JLC: 0.2 mm; KiCad's rule file says so too)
                        if o.HitTest(p, half + (MM(0.25) if o.HasHole() else clr)):
                            return False
                return True

            def shuts(w: int) -> bool:
                item = field.add_track((to_mm(s.x), to_mm(s.y)), (to_mm(e.x), to_mm(e.y)), to_mm(w), layer, code)
                if field.fenced_by([item]):
                    field.remove(item)
                    return True
                return False            # it stays in the field: the next piece is judged with this one widened

            w = target
            while w > w0 and (not fits(w) or shuts(w)):
                w -= MM(STEP_MM)
            if w > w0:
                t.SetWidth(int(w))
                widened += pcbnew.ToMM(int(length))
                full += pcbnew.ToMM(int(length)) if w >= target else 0.0
        after = sum(pcbnew.ToMM(t.GetLength()) * pcbnew.ToMM(t.GetWidth()) for t in mine)
        total = sum(pcbnew.ToMM(t.GetLength()) for t in mine)
        report[net] = {"target_mm": target_mm, "track_mm": round(total, 1), "widened_mm": round(widened, 1),
                       "at_target_mm": round(full, 1), "mean_width_mm": round(after / total, 3) if total else None,
                       "was_mm": round(before / total, 3) if total else None}
    pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    pcbnew.SaveBoard(str(pcb_path), board)
    return {"clearance_mm": clearance_mm, "nets": report}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("board", type=Path)
    ap.add_argument("nets", nargs="+", help="NET=width in mm")
    ap.add_argument("--clearance", type=float, default=0.15)
    a = ap.parse_args()
    targets = {n.rsplit("=", 1)[0]: float(n.rsplit("=", 1)[1]) for n in a.nets}
    print(json.dumps(widen(a.board, targets, a.clearance), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
