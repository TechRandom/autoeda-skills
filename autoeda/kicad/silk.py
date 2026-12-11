"""Place reference designators on silkscreen so they are readable and clear of copper.

Runs under KiCad's Python inside build_board. For each footprint it tries the label above,
below, left and right of the courtyard, and keeps the first spot that is clear of every pad,
every other footprint's courtyard, every label already placed, and the board edge. If no spot
is clear, the label is hidden on silkscreen (it stays on the fab drawing) and reported.
"""

from __future__ import annotations

import pcbnew

MM = pcbnew.FromMM


def _box(b) -> tuple[int, int, int, int]:
    return b.GetLeft(), b.GetTop(), b.GetRight(), b.GetBottom()


def _hits(a, b, gap: int) -> bool:
    return not (a[2] + gap <= b[0] or b[2] + gap <= a[0] or a[3] + gap <= b[1] or b[3] + gap <= a[1])


def place_labels(board: "pcbnew.BOARD", gap_mm: float = 0.15, edge_mm: float = 0.3) -> dict:
    gap = MM(gap_mm)
    edge = _box(board.GetBoardEdgesBoundingBox())
    inner = (edge[0] + MM(edge_mm), edge[1] + MM(edge_mm), edge[2] - MM(edge_mm), edge[3] - MM(edge_mm))
    fps = list(board.GetFootprints())
    pads = [(_box(p.GetBoundingBox()), p.GetParentFootprint().GetReference()) for p in board.GetPads()]
    outline = pcbnew.SHAPE_POLY_SET()
    have_outline = board.GetBoardPolygonOutlines(outline, False)  # KiCad 10: (outline, infer_if_needed)
    yards = {}   # main courtyard box per part (labels are placed around it)
    blocks = {}  # every on-board piece of each courtyard (labels must stay off all of them)
    for fp in fps:
        cy = fp.GetCourtyard(pcbnew.F_CrtYd)
        pieces = []
        if cy.OutlineCount() and have_outline:
            # Only the part of the courtyard on the board counts: an ESP32 antenna keep-out or a
            # USB-C mouth past the edge must not block labels across the whole board. Each piece is
            # kept separately: next to an antenna notch the keep-out leaves a sliver on the board,
            # and one box around sliver and body would cover half the board.
            clipped = pcbnew.SHAPE_POLY_SET(cy)
            clipped.BooleanIntersection(outline)
            for k in range(clipped.OutlineCount()):
                piece = pcbnew.SHAPE_POLY_SET()
                piece.AddOutline(clipped.Outline(k))
                pieces.append(_box(piece.BBox()))
            if not pieces:
                pieces = [_box(cy.BBox())]
        elif cy.OutlineCount():
            pieces = [_box(cy.BBox())]
        else:
            pieces = [_box(fp.GetBoundingBox(False))]
        pieces = [(max(b[0], edge[0]), max(b[1], edge[1]), min(b[2], edge[2]), min(b[3], edge[3])) for b in pieces]
        blocks[fp.GetReference()] = pieces
        yards[fp.GetReference()] = max(pieces, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]))

    def candidates(fp, first_only: bool):
        ref = fp.Reference()
        x0, y0, x1, y1 = yards[fp.GetReference()]
        cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
        ref.SetTextAngleDegrees(0)
        ref.SetPosition(pcbnew.VECTOR2I(cx, cy))
        tb = _box(ref.GetBoundingBox())
        tw, th = tb[2] - tb[0], tb[3] - tb[1]
        if first_only:  # the strip the placer reserved above each part
            return [(cx, y0 - gap - th // 2, 0)]
        out = []
        for extra in (0, MM(0.6), MM(1.2)):  # hug the part first, then step outwards
            g = gap + extra
            out += [
                (cx, y0 - g - th // 2, 0), (cx, y1 + g + th // 2, 0),
                (x0 - g - th // 2, cy, 90), (x1 + g + th // 2, cy, 90),
                (x0 - g - tw // 2, cy, 0), (x1 + g + tw // 2, cy, 0),
            ]
        return out

    placed: list[tuple[int, int, int, int]] = []
    todo = [fp for fp in fps if fp.Reference().IsVisible()]
    moved = 0
    # Pass 1: every part takes its reserved strip if it is clear. Pass 2: the rest try alternatives,
    # so no label can steal another part's reserved spot.
    for first_only in (True, False):
        left = []
        for fp in sorted(todo, key=lambda f: -(yards[f.GetReference()][2] - yards[f.GetReference()][0])):
            ref = fp.Reference()
            ok = False
            for x, y, ang in candidates(fp, first_only):
                ref.SetTextAngleDegrees(ang)
                ref.SetPosition(pcbnew.VECTOR2I(int(x), int(y)))
                b = _box(ref.GetBoundingBox())
                if b[0] < inner[0] or b[1] < inner[1] or b[2] > inner[2] or b[3] > inner[3]:
                    continue
                if any(_hits(b, pb, gap) for pb, _ in pads):
                    continue
                if any(_hits(b, yb, 0) for r, pcs in blocks.items() if r != fp.GetReference() for yb in pcs):
                    continue
                if any(_hits(b, q, gap) for q in placed):
                    continue
                placed.append(b)
                ok = True
                moved += 1
                break
            if not ok:
                left.append(fp)
        todo = left
    for fp in todo:
        fp.Reference().SetVisible(False)
    return {"labels_placed": moved, "labels_hidden": [fp.GetReference() for fp in todo]}
