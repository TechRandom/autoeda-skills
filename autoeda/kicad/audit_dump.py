"""Dump a routed board's copper to JSON for the routing audit (autoeda.kicad.audit).

Runs under KiCad's Python, on a copy of the board (audit.run makes it):
    "<KiCad>/bin/python.exe" -m autoeda.kicad.audit_dump board.kicad_pcb out.json

Nothing is measured here: it writes the raw geometry (tracks, arcs, vias, pads with their copper
outline, filled zones, rule areas, the board outline) in millimetres, and the project Python does
the rest, so the analysis can be tested without KiCad. The board is never saved.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pcbnew

MM = pcbnew.ToMM
MAX_ERR = pcbnew.FromMM(0.005)


def _pt(v) -> list[float]:
    return [round(MM(int(v.x)), 6), round(MM(int(v.y)), 6)]


def _rings(polyset) -> list[dict]:
    """A SHAPE_POLY_SET as [{"outline": [[x, y], ...], "holes": [[[x, y], ...], ...]}]."""
    out = []
    for k in range(polyset.OutlineCount()):
        o = polyset.Outline(k)
        ring = [_pt(o.CPoint(i)) for i in range(o.PointCount())]
        holes = []
        for h in range(polyset.HoleCount(k)):
            hole = polyset.Hole(k, h)
            holes.append([_pt(hole.CPoint(i)) for i in range(hole.PointCount())])
        out.append({"outline": ring, "holes": holes})
    return out


def dump(pcb: Path) -> dict:
    board = pcbnew.LoadBoard(str(pcb))
    name = board.GetLayerName
    copper = [name(l) for l in board.GetEnabledLayers().CuStack()]
    cu_ids = list(board.GetEnabledLayers().CuStack())
    data: dict = {"file": str(pcb), "kicad": pcbnew.Version() if hasattr(pcbnew, "Version") else pcbnew.GetBuildVersion(),
                  "copper_layers": copper, "nets": {}, "tracks": [], "vias": [], "pads": [], "zones": [],
                  "outline": []}
    for net_name, info in board.GetNetsByName().items():
        n = str(net_name)
        if n:
            try:
                cls = info.GetNetClassName()
            except Exception:  # noqa: BLE001 - older bindings
                cls = None
            data["nets"][n] = {"code": info.GetNetCode(), "class": str(cls) if cls is not None else None}
    for t in board.GetTracks():
        kind = t.GetClass()
        if kind == "PCB_VIA":
            data["vias"].append({
                "id": f"v{len(data['vias'])}", "net": t.GetNetname(), "at": _pt(t.GetPosition()),
                "d": round(MM(t.GetWidth(pcbnew.F_Cu)), 6), "drill": round(MM(t.GetDrillValue()), 6),
                "top": name(t.TopLayer()), "bottom": name(t.BottomLayer()), "type": int(t.GetViaType()),
                "locked": bool(t.IsLocked())})
            continue
        item = {"id": f"t{len(data['tracks'])}", "net": t.GetNetname(), "layer": name(t.GetLayer()),
                "start": _pt(t.GetStart()), "end": _pt(t.GetEnd()), "w": round(MM(t.GetWidth()), 6),
                "locked": bool(t.IsLocked())}
        if kind == "PCB_ARC":
            item["mid"] = _pt(t.GetMid())
        data["tracks"].append(item)
    for fp in board.GetFootprints():
        ref = fp.GetReference()
        bottom = fp.IsFlipped()
        for pad in fp.Pads():
            layers = [name(l) for l in pad.GetLayerSet().CuStack() if l in cu_ids]
            if not layers:
                continue           # paste-only or mask-only pads: no copper
            shape = pcbnew.SHAPE_POLY_SET()
            first = pcbnew.F_Cu if pad.IsOnLayer(pcbnew.F_Cu) else (pcbnew.B_Cu if pad.IsOnLayer(pcbnew.B_Cu) else cu_ids[0])
            try:
                pad.TransformShapeToPolygon(shape, first, 0, MAX_ERR, pcbnew.ERROR_INSIDE)
                poly = _rings(shape)
            except Exception:  # noqa: BLE001
                poly = []
            data["pads"].append({
                "ref": ref, "num": pad.GetNumber(), "net": pad.GetNetname(), "at": _pt(pad.GetPosition()),
                "layers": layers, "hole": bool(pad.HasHole()),
                "drill": round(MM(min(pad.GetDrillSize().x, pad.GetDrillSize().y)), 6) if pad.HasHole() else 0.0,
                "plated": int(pad.GetAttribute()) != int(pcbnew.PAD_ATTRIB_NPTH),
                "side": "bottom" if bottom else "top", "poly": poly})
    data["silk_lines"] = [
        {"uuid": str(s.m_Uuid.AsString()), "start": _pt(s.GetStart()), "end": _pt(s.GetEnd()),
         "width": round(MM(s.GetWidth()), 6), "front": s.GetLayer() == pcbnew.F_SilkS}
        for fp in board.GetFootprints() for s in fp.GraphicalItems()
        if s.GetClass() == "PCB_SHAPE" and s.GetShape() == pcbnew.SHAPE_T_SEGMENT
        and s.GetLayer() in (pcbnew.F_SilkS, pcbnew.B_SilkS) and not s.IsLocked()
    ]
    for z in board.Zones():
        layers = [name(l) for l in z.GetLayerSet().Seq() if l in cu_ids]
        entry = {"net": z.GetNetname(), "name": z.GetZoneName(), "layers": layers,
                 "rule_area": bool(z.GetIsRuleArea()), "filled": bool(z.IsFilled()), "fills": {}}
        if z.GetIsRuleArea():
            entry["outline"] = _rings(z.Outline())
            entry["no_tracks"] = bool(z.GetDoNotAllowTracks())
            entry["no_vias"] = bool(z.GetDoNotAllowVias())
        else:
            for l in z.GetLayerSet().Seq():
                if l in cu_ids:
                    entry["fills"][name(l)] = _rings(z.GetFilledPolysList(l))
        data["zones"].append(entry)
    outline = pcbnew.SHAPE_POLY_SET()
    if board.GetBoardPolygonOutlines(outline, False):
        data["outline"] = _rings(outline)
    return data


def main() -> int:
    pcb, out = Path(sys.argv[1]), Path(sys.argv[2])
    data = dump(pcb)
    out.write_bytes(json.dumps(data).encode("utf-8"))
    print(json.dumps({"ok": True, "tracks": len(data["tracks"]), "vias": len(data["vias"]), "pads": len(data["pads"]),
                      "zones": len(data["zones"])}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
