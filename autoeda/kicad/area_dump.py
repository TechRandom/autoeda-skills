"""Dump the copper, pads and keep-outs around one part, for looking at a routing failure.

Runs under KiCad's Python:
    "<KiCad>/bin/python.exe" -m autoeda.kicad.area_dump board.kicad_pcb U6 4.5 area.json [--routing-copy]
    uv run python -m autoeda.kicad.area_draw area.json area.png "title"

With --routing-copy the board is first turned into the copy Freerouting gets (pours gone, pour-net
copper replaced by keep-outs, boxed-in pads replaced by their stand-ins): that is the router's view.
Use it on the board as it was just before routing (the pipeline's fan-out output). The radius may
be followed by a centre, `4.5@126.4,148`, to look at a spot that is not a part's origin."""
import json
import sys

import pcbnew
from pathlib import Path

pcb, ref, out = sys.argv[1], sys.argv[2], sys.argv[4]
radius, _, spot = sys.argv[3].partition("@")
radius = float(radius)
board = pcbnew.LoadBoard(pcb)
if "--routing-copy" in sys.argv:
    from autoeda.kicad.route import _routing_copy, escape_stubs
    escape_stubs(board)
    copy = _routing_copy(board, Path(pcb).with_name("dump_tmp.kicad_pcb"))
    board = pcbnew.LoadBoard(str(copy))
mm = pcbnew.ToMM
fp0 = next(f for f in board.GetFootprints() if f.GetReference() == ref)
cx, cy = mm(fp0.GetPosition().x), mm(fp0.GetPosition().y)
if spot:
    cx, cy = (float(v) for v in spot.split(","))


def near(x, y):
    return abs(x - cx) <= radius and abs(y - cy) <= radius


def poly(shape):
    res = []
    for k in range(shape.OutlineCount()):
        o = shape.Outline(k)
        res.append([[mm(o.CPoint(i).x), mm(o.CPoint(i).y)] for i in range(o.PointCount())])
    return res


data = {"centre": [cx, cy], "radius": radius, "pads": [], "tracks": [], "vias": [], "keepouts": [], "courtyards": []}
for fp in board.GetFootprints():
    for pad in fp.Pads():
        p = pad.GetPosition()
        if near(mm(p.x), mm(p.y)):
            bb = pad.GetBoundingBox()
            data["pads"].append({"ref": fp.GetReference(), "num": pad.GetNumber(), "net": pad.GetNetname(),
                                 "box": [mm(bb.GetLeft()), mm(bb.GetTop()), mm(bb.GetRight()), mm(bb.GetBottom())],
                                 "layer": "F" if pad.IsOnLayer(pcbnew.F_Cu) else "B",
                                 "copper": bool(pad.IsOnCopperLayer()), "th": bool(pad.HasHole())})
    c = fp.GetPosition()
    if near(mm(c.x), mm(c.y)):
        cyd = fp.GetCourtyard(pcbnew.F_CrtYd)
        data["courtyards"].append({"ref": fp.GetReference(), "poly": poly(cyd)})
    for z in fp.Zones():
        if z.GetIsRuleArea():
            pts = poly(z.Outline())
            if any(near(x, y) for ring in pts for x, y in ring):
                data["keepouts"].append({"owner": fp.GetReference(), "poly": pts,
                                         "layers": [board.GetLayerName(l) for l in z.GetLayerSet().Seq()],
                                         "tracks": not z.GetDoNotAllowTracks(), "vias": not z.GetDoNotAllowVias()})
for z in board.Zones():
    if z.GetIsRuleArea():
        pts = poly(z.Outline())
        if any(near(x, y) for ring in pts for x, y in ring):
            data["keepouts"].append({"owner": "board", "poly": pts,
                                     "layers": [board.GetLayerName(l) for l in z.GetLayerSet().Seq()],
                                     "tracks": not z.GetDoNotAllowTracks(), "vias": not z.GetDoNotAllowVias()})
for t in board.GetTracks():
    if t.GetClass() == "PCB_VIA":
        p = t.GetPosition()
        if near(mm(p.x), mm(p.y)):
            data["vias"].append({"net": t.GetNetname(), "at": [mm(p.x), mm(p.y)], "d": mm(t.GetWidth(pcbnew.F_Cu))})
    else:
        s, e = t.GetStart(), t.GetEnd()
        if near(mm(s.x), mm(s.y)) or near(mm(e.x), mm(e.y)):
            data["tracks"].append({"net": t.GetNetname(), "a": [mm(s.x), mm(s.y)], "b": [mm(e.x), mm(e.y)],
                                   "w": mm(t.GetWidth()), "layer": board.GetLayerName(t.GetLayer()),
                                   "locked": bool(t.IsLocked())})
json.dump(data, open(out, "w"), indent=1)
print(len(data["pads"]), "pads", len(data["tracks"]), "tracks", len(data["vias"]), "vias", len(data["keepouts"]), "keepouts")
