"""Tie ground pours together with vias: one beside every SMD pad on the plane net, plus a grid.

Freerouting leaves pour nets to the pours, so without vias the top pour gets cut into islands
by routed tracks. This step is deterministic: every candidate via is checked against all
other-net pads, tracks and vias, existing same-net vias, and the board edge before it is placed.

Before routing (phase "pads") a via must also leave the neighbours a way out. A via straight out
from pin 6 and one from pin 8 of a 0.5 mm pitch package shut pin 7 in, and the router then cannot
reach it on any number of layers (reference board, 2026-11-16). So, in this order:
1. in the pad, where the stack fills and caps vias and the pad covers one;
2. for a pin of a package, a short track inwards onto a pad of the same part and net that has
   its own via (a ground pin beside the exposed pad of a QFN): no via at all;
3. else a via under the body, inwards along the pin: the room there is no use to the router;
4. else beside the pad, nearest first, as before;
and every spot is put to `autoeda.kicad.escape` first: if it would shut a routed pin in, it is not
used. A pad that finds no spot is listed and tried again after routing (phase "grid").

Runs under KiCad's bundled Python (pcbnew):
    "<KiCad>/bin/python.exe" -m autoeda.kicad.stitch board.kicad_pcb --net GND
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

import pcbnew

MM = pcbnew.FromMM


def _keepouts(board) -> list:
    """Rule areas (keep-outs) on the board and inside footprints, e.g. under a humidity sensor."""
    zones = [z for z in board.Zones() if z.GetIsRuleArea()]
    for fp in board.GetFootprints():
        zones += [z for z in fp.Zones() if z.GetIsRuleArea()]
    return zones


def _in_keepout(keepouts, pos, radius_nm, layer=None) -> bool:
    """A via (`layer` None) stands in every layer, so any rule area counts. A track only minds the
    rule areas on its own layer that forbid tracks: a test point on top of a card socket's
    bottom-side keep-out got no via at all, because the short top-layer track to a via beside the
    keep-out was refused too."""
    for z in keepouts:
        if layer is not None and not (z.IsOnLayer(layer) and z.GetDoNotAllowTracks()):
            continue
        o = z.Outline()
        if o.Contains(pos) or o.Collide(pos, int(radius_nm)):
            return True
    return False


def _on_board(outline, pos, margin_nm) -> bool:
    """Inside the real outline (notches included), at least margin_nm from every edge."""
    d = int(margin_nm)
    q = int(margin_nm * 0.7071)
    return all(outline.Contains(pcbnew.VECTOR2I(pos.x + dx, pos.y + dy))
               for dx, dy in ((0, 0), (d, 0), (-d, 0), (0, d), (0, -d), (q, q), (q, -q), (-q, q), (-q, -q)))


def _clear(board, pos, radius_nm, net_code, clearance_nm, edge_box, edge_margin_nm, same_net_gap_nm,
           keepouts=(), outline=None, own_pad=None):
    if not (edge_box.GetLeft() + edge_margin_nm <= pos.x <= edge_box.GetRight() - edge_margin_nm
            and edge_box.GetTop() + edge_margin_nm <= pos.y <= edge_box.GetBottom() - edge_margin_nm):
        return False
    if outline is not None and not _on_board(outline, pos, edge_margin_nm):
        return False
    if keepouts and _in_keepout(keepouts, pos, radius_nm):
        return False
    for pad in board.GetPads():
        if own_pad is not None and pad.m_Uuid == own_pad.m_Uuid:
            continue  # a via placed in this pad on purpose
        # keep clear of drilled holes regardless of net. Before the copper question: an unplated hole
        # (a connector's locating peg) has no copper layer, and a ground via once landed 0.1 mm from one.
        if pad.HasHole() and pad.HitTest(pos, radius_nm + MM(0.5)):
            return False
        if not pad.IsOnCopperLayer():
            continue  # a paste-only aperture (the windows in a QFN's exposed pad) is not copper
        if pad.GetNetCode() != net_code and pad.HitTest(pos, radius_nm + clearance_nm):
            return False
        # stay off same-net SMD pads too (no via-in-pad on a JLC economic board)
        if pad.GetNetCode() == net_code and pad.HitTest(pos, radius_nm + MM(0.1)):
            return False
    for t in board.GetTracks():
        if t.GetClass() == "PCB_VIA":
            gap = same_net_gap_nm if t.GetNetCode() == net_code else clearance_nm
            if t.HitTest(pos, radius_nm + gap):
                return False
        elif t.GetNetCode() != net_code and t.HitTest(pos, radius_nm + clearance_nm):
            return False
    return True


def stitch(pcb_path: Path, net: str = "GND", grid_mm: float = 4.0, via_mm: float = 0.7,
           drill_mm: float = 0.3, clearance_mm: float = 0.25, phase: str = "all", in_pad_mm: float = 0.0,
           in_pad_first: bool = False, pair_design: dict | None = None) -> dict:
    """phase "pads": fan out a via beside every pad (run before routing, so the router works around
    them); "grid": stitching grid, island vias and any pad still without a via (after routing)."""
    board = pcbnew.LoadBoard(str(pcb_path))
    netinfo = board.FindNet(net)
    if netinfo is None:
        raise KeyError(f"net {net} not on board")
    code = netinfo.GetNetCode()
    edge = board.GetBoardEdgesBoundingBox()
    r = MM(via_mm / 2)
    clr = MM(clearance_mm)
    margin = MM(0.6)
    added_pad, added_grid, unplaced = 0, 0, []
    in_pad: list[str] = []
    keepouts = _keepouts(board)
    if phase in ("pads", "all"):
        # Pads in a keep-out notch get their escape stub now, so the via at its far end goes in
        # before routing too (route.escape_stubs skips pads that already have one).
        from autoeda.kicad.route import escape_stubs
        escape_stubs(board)
    outline = pcbnew.SHAPE_POLY_SET()
    if not board.GetBoardPolygonOutlines(outline, False):
        outline = None

    via_at: set = set()      # same-net vias, filled below and kept up to date here
    ends_from: dict = {}     # same-net tracks: start point -> end points

    def add_via(pos):
        via = pcbnew.PCB_VIA(board)
        via.SetPosition(pos)
        via.SetWidth(MM(via_mm))
        via.SetDrill(MM(drill_mm))
        via.SetNet(netinfo)
        via.SetViaType(pcbnew.VIATYPE_THROUGH)
        board.Add(via)
        via_at.add((pos.x, pos.y))
        return via

    def add_track(a, b, width, layer):
        trk = pcbnew.PCB_TRACK(board)
        trk.SetStart(a)
        trk.SetEnd(b)
        trk.SetWidth(width)
        trk.SetLayer(layer)
        trk.SetNet(netinfo)
        board.Add(trk)
        ends_from.setdefault((a.x, a.y), []).append(pcbnew.VECTOR2I(b))
        return trk

    # Before routing, no spot may shut a routed pin in (autoeda.kicad.escape). After routing the
    # tracks are there and the question is settled.
    field = None
    if phase != "grid":
        from autoeda.kicad.escape import Field
        field = Field(board)
        # Our own copper is asked to leave 0.1 mm more than the check needs: the router gave up on
        # a pin (U11.7 of the reference board) whose way out the check still called just open.
        field.slack = 0.1
    refused: set[str] = set()   # pins that a refused spot would have shut in
    to_mm = pcbnew.ToMM
    reservations = []
    if pair_design and phase == "pads":
        from autoeda.kicad.pair_space import from_board
        reservations = from_board(board, pair_design, clearance_mm)
    decisions = []
    fallback = None

    def xy(p):
        return to_mm(p.x), to_mm(p.y)

    def fences(track=None, via=None, *, restore=False) -> bool:
        """Would this copper shut a routed pin in? If not, it stays in the field: it is about to be
        added to the board."""
        nonlocal fallback
        if field is None:
            return False
        items = []
        if track is not None:
            a, b, width, layer = track
            items.append(field.add_track((to_mm(a.x), to_mm(a.y)), (to_mm(b.x), to_mm(b.y)), to_mm(width), layer, code))
        if via is not None:
            items.append(field.add_via(to_mm(via.x), to_mm(via.y), via_mm, code))
        shut = field.fenced_by(items)
        conflict = None
        if reservations and not shut and not restore:
            location = xy(via) if via is not None else None
            join = (xy(a), xy(b), to_mm(width), board.GetLayerName(layer)) if track else None
            conflict = next((ln for ln in reservations if ln.conflicts(location, via_mm / 2, join)), None)
            if conflict and fallback is None:
                fallback = (track, via, conflict.channel)
        if shut or conflict:
            for it in items:
                field.remove(it)
            refused.update(shut)
        return bool(shut or conflict)

    def pad_layer(pad):
        """The copper layer an SMD pad is on. (GetPrincipalLayer answers F.Cu for a pad of a flipped
        footprint here, which put the joining tracks of bottom parts on the top layer.)"""
        return pcbnew.B_Cu if pad.IsOnLayer(pcbnew.B_Cu) and not pad.IsOnLayer(pcbnew.F_Cu) else pcbnew.F_Cu

    def segment_clear(a, b, half_width, layer):
        """The joining track a->b must keep clear of other-net copper on its layer and of keep-outs,
        along its whole length (a point every 0.1 mm or closer)."""
        n = max(8, int(math.hypot(b.x - a.x, b.y - a.y) / MM(0.1)))
        others = [o for o in board.GetPads() if o.GetNetCode() != code and o.IsOnLayer(layer)
                  and o.IsOnCopperLayer()]
        # Acoustic ports and locating holes may have no copper layer. Include
        # the starting cap of the track, including inside custom annular pads.
        drills = [o for o in board.GetPads() if o.HasHole() and not o.IsOnCopperLayer()]
        hole_gap = board.GetDesignSettings().m_HoleClearance
        tracks = [t for t in board.GetTracks() if t.GetNetCode() != code
                  and (t.GetClass() == "PCB_VIA" or t.GetLayer() == layer)]
        for k in range(n + 1):
            q = pcbnew.VECTOR2I(int(a.x + (b.x - a.x) * k / n), int(a.y + (b.y - a.y) * k / n))
            if any(h.HitTest(q, half_width + hole_gap) for h in drills):
                return False
            if _in_keepout(keepouts, q, half_width, layer):
                return False
            if any(o.HitTest(q, half_width + clr) for o in others):
                return False
            if any(t.HitTest(q, half_width + clr) for t in tracks):
                return False
        return True

    # 1. A via beside each SMD pad on the net, joined by a short track. A pad that already has an
    #    escape stub (keep-out notch) is joined from the stub's far end instead of its centre.
    stub_end = {}
    via_at.update((t.GetPosition().x, t.GetPosition().y) for t in board.GetTracks()
                  if t.GetClass() == "PCB_VIA" and t.GetNetCode() == code)
    for t in board.GetTracks():
        if t.GetClass() == "PCB_TRACK" and t.GetNetCode() == code:
            ends_from.setdefault((t.GetStart().x, t.GetStart().y), []).append(pcbnew.VECTOR2I(t.GetEnd()))
    net_pads = [p for p in board.GetPads() if p.GetNetCode() == code and p.IsOnCopperLayer()]
    for pad in board.GetPads():
        if pad.GetNetCode() != code:
            continue
        pp = pad.GetPosition()
        for e in ends_from.get((pp.x, pp.y), []):
            # A stub may be drawn in two pieces (thin through the notch, wide outside): go to its far
            # end, but not on along a fan-out track to its via.
            for _ in range(3):
                nxt = ends_from.get((e.x, e.y))
                if not nxt or (e.x, e.y) in via_at:
                    break
                if (nxt[0].x, nxt[0].y) in via_at:
                    break
                e = nxt[0]
            stub_end[pad.m_Uuid.AsString()] = e

    def has_via(pad) -> bool:
        return any(pad.HitTest(pcbnew.VECTOR2I(x, y), 0) for x, y in via_at)

    def fanned_out(pad) -> bool:
        """A via sits in the pad, or a track from the pad (or from its stub's end) ends on a via or in
        another pad of the net that has one (a pin joined to its part's exposed pad)."""
        if has_via(pad):
            return True
        # Tracks that start anywhere in the pad, not only exactly at its centre: a pad of a turned
        # footprint comes back from a saved board a nanometre off (126.075 for 126.074999), and its
        # via was then not recognised after routing and a second one asked for.
        starts = [st for st in ends_from if pad.HitTest(pcbnew.VECTOR2I(st[0], st[1]), 0)]
        se = stub_end.get(pad.m_Uuid.AsString())
        if se is not None:
            starts.append((se.x, se.y))
        for st in starts:
            for e in ends_from.get(st, []):
                if (e.x, e.y) in via_at:
                    return True
                if any(q.m_Uuid != pad.m_Uuid and q.HitTest(e, 0) and has_via(q) for q in net_pads):
                    return True
        return False

    centres: dict = {}

    def inward(pad):
        """(unit vector along the pad towards the middle of its part, distance to the middle) for a pin
        of a package: three pads or more, the pad clearly longer than wide and at a right angle.
        Else (None, 0)."""
        fp = pad.GetParentFootprint()
        if fp is None:
            return None, 0
        key = fp.m_Uuid.AsString()
        if key not in centres:
            ps = [q.GetPosition() for q in fp.Pads() if q.IsOnCopperLayer()]
            centres[key] = (len(ps), (min(q.x for q in ps) + max(q.x for q in ps)) // 2,
                            (min(q.y for q in ps) + max(q.y for q in ps)) // 2) if ps else (0, 0, 0)
        count, mx, my = centres[key]
        bb = pad.GetBoundingBox()
        if count < 3 or max(bb.GetWidth(), bb.GetHeight()) < 1.4 * min(bb.GetWidth(), bb.GetHeight()):
            return None, 0
        p = pad.GetPosition()
        d = (mx - p.x, 0) if bb.GetWidth() > bb.GetHeight() else (0, my - p.y)
        far = abs(d[0]) + abs(d[1])
        if far < MM(0.3):
            return None, 0
        return (d[0] / far, d[1] / far), far

    def join_point(pad, c, u, half_len):
        """Where a track along `u` from the pin lands in a pad of the same part and net that has its
        via: 0.15 mm inside it (or as far in as it goes)."""
        fp = pad.GetParentFootprint()
        mates = [q for q in net_pads if q.m_Uuid != pad.m_Uuid and q.GetParentFootprint() is not None
                 and q.GetParentFootprint().m_Uuid == fp.m_Uuid and not q.HasHole()
                 and pad_layer(q) == pad_layer(pad) and has_via(q)]
        if not mates:
            return None
        k = 0
        while k * MM(0.05) <= MM(1.5):
            d = half_len + k * MM(0.05)
            pt = pcbnew.VECTOR2I(int(c.x + u[0] * d), int(c.y + u[1] * d))
            for q in mates:
                if q.HitTest(pt, 0):
                    deeper = pcbnew.VECTOR2I(int(pt.x + u[0] * MM(0.15)), int(pt.y + u[1] * MM(0.15)))
                    return deeper if q.HitTest(deeper, 0) else pt
            k += 1
        return None

    joined: list[str] = []
    under: list[str] = []
    # Big pads first: a pin can then join its part's exposed pad, which has its via by then.
    todo = [p for p in board.GetPads() if p.GetNetCode() == code and not p.HasHole()]
    todo.sort(key=lambda p: -(p.GetBoundingBox().GetWidth() * p.GetBoundingBox().GetHeight()))
    for pad in todo:
        if fanned_out(pad):
            continue
        fallback = None
        before_vias = via_at.copy() if reservations else None
        fp = pad.GetParentFootprint()
        name = f"{fp.GetReference() if fp else '?'}.{pad.GetNumber()}"
        c = stub_end.get(pad.m_Uuid.AsString(), pad.GetPosition())
        bb = pad.GetBoundingBox()
        reach = max(bb.GetWidth(), bb.GetHeight()) / 2 + r + MM(0.25)
        layer = pad_layer(pad)
        # The joining track is no wider than the pad: a 0.4 mm track on a 0.3 mm pin of a 0.5 mm
        # pitch package would break clearance to both neighbours, and the pin would get no via.
        join_w = int(min(MM(0.4), max(MM(0.15), min(bb.GetWidth(), bb.GetHeight()))))

        def width_for(a, b):
            # Where the pad-wide track does not fit (past the via of the next pin of a 0.5 mm pitch
            # package), a 0.15 mm one may. It must not cross other-net copper or enter a keep-out.
            return next((w for w in dict.fromkeys((join_w, int(MM(0.15)))) if segment_clear(a, b, w // 2, layer)), None)

        placed = False
        if in_pad_first and min(bb.GetWidth(), bb.GetHeight()) >= MM(via_mm) and pad.HitTest(c, 0):
            # Filled and capped vias (JLC's default from six layers): the via goes in the middle of
            # any pad that covers it, and takes no room beside the part on either face. Under a big
            # pad a part on the other face may be in the way of the middle: then off-centre.
            for fx, fy in ((0.0, 0.0), (-0.25, -0.25), (0.25, 0.25), (-0.25, 0.25), (0.25, -0.25),
                           (0.0, -0.3), (0.0, 0.3), (-0.3, 0.0), (0.3, 0.0)):
                p = pcbnew.VECTOR2I(int(c.x + fx * bb.GetWidth()), int(c.y + fy * bb.GetHeight()))
                if (fx or fy) and not all(pad.HitTest(pcbnew.VECTOR2I(p.x + dx, p.y + dy), 0)
                                          for dx, dy in ((r, 0), (-r, 0), (0, r), (0, -r))):
                    continue
                if _clear(board, p, r, code, clr, edge, margin, MM(0.25), keepouts, outline, own_pad=pad) \
                        and not fences(via=p):
                    add_via(p)
                    added_pad += 1
                    in_pad.append(name)
                    placed = True
                    break
        u, far = inward(pad) if not placed and c == pad.GetPosition() else (None, 0)
        if u is not None:
            half_len = max(bb.GetWidth(), bb.GetHeight()) // 2
            e = join_point(pad, c, u, half_len)
            if e is not None:
                width = width_for(c, e)
                if width is not None and not fences(track=(c, e, width, layer)):
                    add_track(c, e, width, layer)
                    joined.append(name)
                    placed = True
            k = 0
            while not placed and half_len + r + MM(0.12) + k * MM(0.15) <= far:
                d = half_len + r + MM(0.12) + k * MM(0.15)
                k += 1
                p = pcbnew.VECTOR2I(int(c.x + u[0] * d), int(c.y + u[1] * d))
                if not _clear(board, p, r, code, clr, edge, margin, MM(0.3), keepouts, outline):
                    continue
                width = width_for(c, p)
                if width is None or fences(track=(c, p, width, layer), via=p):
                    continue
                add_track(c, p, width, layer)
                add_via(p)
                added_pad += 1
                under.append(name)
                placed = True
        # Nearest first: hard against the pad, then further out in 0.3 mm steps (to 2.4 mm), every
        # 15 degrees. On a full board the first ring is often taken by the part's own capacitors.
        # Before routing, the most open side of each ring first (furthest from the pins the router
        # still has to reach): a corner pin's via then goes round the corner, not in front of the row.
        for step in range(0 if placed else 9):
            if fallback is not None and step > 3:
                break  # Keep a short plane connection over a long detour.
            dist = reach + MM(0.3) * step
            ring = [pcbnew.VECTOR2I(int(c.x + dist * math.cos(math.radians(ang))),
                                    int(c.y + dist * math.sin(math.radians(ang))))
                    for ang in range(0, 360, 15 if step else 30)]
            if field is not None:
                ring.sort(key=lambda q: -round(field.openness(to_mm(q.x), to_mm(q.y), layer), 2))
            for p in ring:
                if not _clear(board, p, r, code, clr, edge, margin, MM(0.3), keepouts, outline):
                    continue
                width = width_for(c, p)
                if width is None or fences(track=(c, p, width, layer), via=p):
                    continue
                add_track(c, p, width, layer)
                add_via(p)
                added_pad += 1
                placed = True
                break
            if placed:
                break
        if not placed and in_pad_mm and min(bb.GetWidth(), bb.GetHeight()) >= MM(in_pad_mm):
            # A big pad on the plane net with no room beside it (the exposed pad under a QFN): vias go
            # in the pad itself, the usual way to tie such a pad to its plane and carry its heat.
            # Up to two, on a grid, each checked like any other via except for its own pad.
            n = 0
            for fx, fy in ((0.0, 0.0), (-0.25, -0.25), (0.25, 0.25), (-0.25, 0.25), (0.25, -0.25)):
                p = pcbnew.VECTOR2I(int(c.x + fx * bb.GetWidth()), int(c.y + fy * bb.GetHeight()))
                if n >= 2 or not pad.HitTest(p, 0):
                    continue
                if _clear(board, p, r, code, clr, edge, margin, MM(0.25), keepouts, outline, own_pad=pad) \
                        and not fences(via=p):
                    add_via(p)
                    added_pad += 1
                    in_pad.append(name)
                    n += 1
            placed = n > 0
        if fallback is not None:
            track, via, channel = fallback
            decision = {"pad": name, "channel": channel, "preferred": "alternate" if placed else "original",
                        "original_via_mm": xy(via) if via is not None else None}
            if not placed:
                # No alternative passed all ordinary checks. Nothing was added
                # for this pad, so the first legal choice is still available.
                if fences(track, via, restore=True):
                    raise RuntimeError(f"Could not restore plane fan-out for {name}")
                if track is not None:
                    add_track(*track)
                if via is not None:
                    add_via(via)
                    added_pad += 1
                    if track is None:
                        in_pad.append(name)
                else:
                    joined.append(name)
                placed = True
            decision["vias_mm"] = [[to_mm(x), to_mm(y)] for x, y in sorted(via_at - before_vias)]
            decisions.append(decision)
        if not placed:
            unplaced.append(name)

    if phase == "pads":
        pcbnew.SaveBoard(str(pcb_path), board)
        return {"net": net, "phase": phase, "pad_vias": added_pad, "vias_in_pad": in_pad,
                "joined_to_own_pad": joined, "vias_under_body": under, "pads_without_via": unplaced,
                "spots_refused_for": sorted(refused),
                **({"pair_space": decisions} if reservations else {})}

    # 2. A stitching grid across the board.
    g = MM(grid_mm)
    y = edge.GetTop() + g // 2
    while y < edge.GetBottom():
        x = edge.GetLeft() + g // 2
        while x < edge.GetRight():
            p = pcbnew.VECTOR2I(int(x), int(y))
            if _clear(board, p, r, code, clr, edge, margin, MM(1.5), keepouts, outline):
                add_via(p)
                added_grid += 1
            x += g
        y += g

    pcbnew.ZONE_FILLER(board).Fill(board.Zones())

    # 3. Any piece of a pour that holds no via is joined to the other layer with one.
    #    Routed tracks can cut off a region the grid happened to miss.
    added_island = 0
    for _ in range(3):
        new = 0
        vias = [pcbnew.VECTOR2I(t.GetPosition()) for t in board.GetTracks() if t.GetClass() == "PCB_VIA" and t.GetNetCode() == code]
        for zone in board.Zones():
            if zone.GetIsRuleArea() or zone.GetNetCode() != code:
                continue
            filled = zone.GetFilledPolysList(zone.GetLayer())
            for k in range(filled.OutlineCount()):
                piece = pcbnew.SHAPE_POLY_SET()
                piece.AddOutline(filled.Outline(k))
                if any(piece.Contains(v) for v in vias):
                    continue
                bb = piece.BBox()
                step = MM(0.5)
                done = False
                y = bb.GetTop() + step
                while y < bb.GetBottom() and not done:
                    x = bb.GetLeft() + step
                    while x < bb.GetRight():
                        p = pcbnew.VECTOR2I(int(x), int(y))
                        # the whole via must sit inside this piece of copper
                        inside = all(piece.Contains(pcbnew.VECTOR2I(int(p.x + dx), int(p.y + dy)))
                                     for dx, dy in ((0, 0), (r, 0), (-r, 0), (0, r), (0, -r)))
                        if inside and _clear(board, p, r, code, clr, edge, margin, MM(0.3), keepouts, outline):
                            add_via(p)
                            vias.append(p)
                            new += 1
                            done = True
                            break
                        x += step
                    y += step
        added_island += new
        if not new:
            break
        pcbnew.ZONE_FILLER(board).Fill(board.Zones())

    pcbnew.SaveBoard(str(pcb_path), board)
    return {"net": net, "pad_vias": added_pad, "grid_vias": added_grid, "island_vias": added_island,
            "pads_without_via": unplaced}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("board", type=Path)
    ap.add_argument("--net", default="GND")
    ap.add_argument("--pair-design", type=Path, help="prefer fan-out clear of declared differential channels")
    ap.add_argument("--grid", type=float, default=4.0)
    ap.add_argument("--phase", choices=["pads", "grid", "all"], default="all")
    ap.add_argument("--via", type=float, default=0.7, help="via diameter, mm")
    ap.add_argument("--drill", type=float, default=0.3)
    ap.add_argument("--clearance", type=float, default=0.25, help="to other nets' copper, mm")
    ap.add_argument("--in-pad-first", action="store_true",
                    help="put the via in the pad wherever the pad covers it (filled and capped vias)")
    ap.add_argument("--in-pad", type=float, default=0.0,
                    help="allow vias inside plane-net pads at least this big (mm) when none fits beside; 0 = never")
    a = ap.parse_args()
    print(json.dumps(stitch(a.board, a.net, a.grid, a.via, a.drill, a.clearance, phase=a.phase, in_pad_mm=a.in_pad,
                            in_pad_first=a.in_pad_first,
                            pair_design=json.loads(a.pair_design.read_bytes()) if a.pair_design else None), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
