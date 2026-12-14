"""KiCad subprocess for a disposable local routing trial."""

import json
import sys
from pathlib import Path

import pcbnew as k


def xy(p):
    return k.VECTOR2I(*(round(v * 1e6) for v in p))


def coords(p):
    return (p.x, p.y)


def apply(pcb, plan):
    board = k.LoadBoard(str(pcb))
    graphics = (
        {
            s.m_Uuid.AsString(): (fp, s)
            for fp in board.GetFootprints()
            for s in fp.GraphicalItems()
        }
        if plan["silk"]
        else {}
    )
    for edit in plan["silk"]:
        fp, line = graphics[edit["uuid"]]
        if line.IsLocked() or line.GetLayer() not in (k.F_SilkS, k.B_SilkS):
            raise ValueError("Invalid silk item")
        for a, b in edit["pieces"]:
            new = k.PCB_SHAPE(fp)
            new.SetShape(k.SHAPE_T_SEGMENT)
            new.SetLayer(line.GetLayer())
            new.SetWidth(line.GetWidth())
            new.SetStart(xy(a))
            new.SetEnd(xy(b))
            fp.Add(new)
        fp.Remove(line)
    items = {}
    for t in board.GetTracks():
        if t.GetClass() == "PCB_VIA":
            key = t.GetNetname(), coords(t.GetPosition()), t.GetWidth(k.F_Cu)
        else:
            key = (
                t.GetNetname(),
                board.GetLayerName(t.GetLayer()),
                coords(t.GetStart()),
                coords(t.GetEnd()),
                t.GetWidth(),
            )
        items.setdefault(key, []).append(t)
    reuse = {}
    # KiCad 10 returns ownership to Python on Remove. Keep detached wrappers
    # alive through the zone refill and save to avoid a native crash on rip-up.
    detached = []
    for t in plan["remove"]:
        if "at" in t:
            key = t["net"], coords(xy(t["at"])), round(t["d"] * 1e6)
        else:
            key = (
                t["net"],
                t["layer"],
                coords(xy(t["start"])),
                coords(xy(t["end"])),
                round(t["w"] * 1e6),
            )
        if len(items[key]) != 1 or items[key][0].IsLocked():
            raise ValueError("Ambiguous or locked copper")
        old = items.pop(key)[0]
        if plan.get("width_only"):
            reuse[t["id"]] = old
        else:
            detached.append(old)
            board.Remove(old)
    for t in plan["add"]:
        if "at" in t:
            item = k.PCB_VIA(board)
            item.SetPosition(xy(t["at"]))
            item.SetWidth(round(t["d"] * 1e6))
            item.SetDrill(round(t["drill"] * 1e6))
            item.SetLayerPair(k.F_Cu, k.B_Cu)
        else:
            if "reuse" in t:
                item = reuse.pop(t["reuse"])
                item.SetStart(xy(t["start"]))
                item.SetEnd(xy(t["end"]))
                item.SetWidth(round(t["w"] * 1e6))
                continue
            item = k.PCB_TRACK(board)
            item.SetLayer(board.GetLayerID(t["layer"]))
            item.SetStart(xy(t["start"]))
            item.SetEnd(xy(t["end"]))
            item.SetWidth(round(t["w"] * 1e6))
        item.SetNet(board.FindNet(t["net"]))
        board.Add(item)
    if reuse:
        raise ValueError("Unmatched segment")
    k.ZONE_FILLER(board).Fill(board.Zones())
    if not k.SaveBoard(str(pcb), board):
        raise OSError(pcb)
    return {"status": "saved"}


if __name__ == "__main__":
    print(
        json.dumps(apply(Path(sys.argv[1]), json.loads(Path(sys.argv[2]).read_bytes())))
    )
