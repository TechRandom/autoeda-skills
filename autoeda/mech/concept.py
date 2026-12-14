"""Sketch of the product concept: the board as the user meets it.

    uv run python -m autoeda.mech.concept boards/x/design.json [out.png]

Top view with the user's front at the bottom of the picture when product.front is "bottom". Shows
the outline (notches and mounting holes), the parts placed first with their reasons, the battery
under the board, and antenna keep-clear zones; all other parts in grey once they are placed. Before
layout (no positions yet, or an automatic size) the outline is provisional: a first guess big
enough to show where things go. Nothing here needs KiCad.
"""

from __future__ import annotations

import copy
import json
import math
import sys
from pathlib import Path

import pymupdf

from autoeda.kicad.footprints import load, placed_box
from autoeda.mech import product
from autoeda.place.placer import Placer

ROLE_COLOUR = {"Connector": (0.15, 0.45, 0.85), "Button_Switch": (0.85, 0.45, 0.1), "LED": (0.8, 0.15, 0.15),
               "RF_Module": (0.45, 0.25, 0.65), "Sensor": (0.1, 0.6, 0.4)}


def _colour(part: dict) -> tuple:
    lib = part["footprint"].split(":", 1)[0]
    return next((c for k, c in ROLE_COLOUR.items() if lib.startswith(k)), (0.35, 0.35, 0.35))


def draw_round(design: dict, png: Path) -> dict:
    """The same sketch for a round board: clock positions, no placer needed."""
    from autoeda.mech import round as rb
    lay = rb.layout(design)
    problems = rb.problems(design, lay)
    R = rb.radius(design)
    cx, cy = rb.centre(design)
    parts = {p["ref"]: p for p in design["parts"]}
    prod = design.get("product") or {}
    try:
        outside = R + rb._outside_mm(design)
    except Exception:
        outside = R
    margin, legend_w = 14.0, 250.0
    span = 2 * outside + 2 * margin
    s = 1000 / span
    legend_h = (240 + 86 * len(prod.get("anchors", [])) + 72 * (len(prod.get("cables", [])) + bool(prod.get("battery")))
                + 30 + 22 * len(problems))
    W, H = span * s + legend_w * 2.2, max(span * s + 110, legend_h)
    doc = pymupdf.open()
    page = doc.new_page(width=W, height=H)
    sh = page.new_shape()

    def X(x):
        return (x - cx + outside + margin) * s

    def Y(y):
        return (y - cy + outside + margin) * s + 60

    def poly(points, **style):
        sh.draw_polyline([(X(x), Y(y)) for x, y in points] + [(X(points[0][0]), Y(points[0][1]))])
        sh.finish(**style)

    green, board = (0.1, 0.35, 0.15), (0.82, 0.9, 0.8)
    if outside > R:  # the outside of the case
        sh.draw_circle((X(cx), Y(cy)), outside * s)
        sh.finish(color=(0.45, 0.45, 0.45), fill=(0.96, 0.94, 0.9), width=1.5, dashes="[10 6] 0")
    for t in lay["tabs"]:
        poly(t["polygon"], color=green, fill=board, width=2)
    sh.draw_circle((X(cx), Y(cy)), R * s)
    sh.finish(color=green, fill=board, width=2.5)
    for t in lay["tabs"]:  # the tab is one piece with the board: paint over the rim where they join
        inner = rb._strip(design, t["clock"], t["width_mm"] / 2 - 0.15, R - 2.0, R + 0.4)
        poly(inner, color=board, fill=board, width=0)
    for n in lay["notches"]:
        poly(n["polygon"], color=green, fill=(1, 1, 1), width=1.5)
    for h in lay["holes"]:
        c = (X(h["at_mm"][0]), Y(h["at_mm"][1]))
        sh.draw_circle(c, h["boss_mm"] / 2 * s)
        sh.finish(color=(0.5, 0.5, 0.5), width=1, dashes="[4 4] 0")
        sh.draw_circle(c, h["courtyard_r_mm"] * s)
        sh.finish(color=(0.2, 0.2, 0.2), fill=(1, 1, 1), width=1.5)
        sh.draw_circle(c, h["hole_mm"] / 2 * s)
        sh.finish(color=(0.2, 0.2, 0.2), fill=(0.3, 0.3, 0.3), width=1)
    for p in design["parts"]:  # other parts, once placed
        if p["ref"] not in lay["parts"] and "at_mm" in p:
            fp = load(p["footprint"])
            poly(rb._polygon(fp, tuple(p["at_mm"]), p.get("rot_deg", 0)),
                 color=(0.55, 0.55, 0.55), fill=(0.75, 0.75, 0.75), fill_opacity=0.6, width=0.8)
    for ref, e in lay["parts"].items():
        poly(e["polygon"], color=_colour(parts[ref]), fill=_colour(parts[ref]), fill_opacity=0.55, width=2)
        if e.get("cap_mm"):
            sh.draw_circle((X(e["datum_at_mm"][0]), Y(e["datum_at_mm"][1])), e["cap_mm"] / 2 * s)
            sh.finish(color=(0.6, 0.45, 0.1), width=2, dashes="[8 5] 0")
    sh.commit()

    def text(x, y, t, size=15, colour=(0, 0, 0)):
        page.insert_text((x, y), t, fontsize=size, color=colour)

    placed = any("at_mm" in p for p in design["parts"] if p["ref"] not in lay["parts"])
    text(10, 28, f"{design['name']}: product concept, top view   round, {2 * R:g} mm"
         + (f" in a {2 * outside:g} mm case" if outside > R else "") + ("" if placed else "  (before layout)"), 22)
    blue = (0.1, 0.1, 0.5)
    text(X(cx) - 70, Y(cy - outside) - 10, "BACK  (12 o'clock)", 19, blue)
    text(X(cx) - 150, Y(cy + outside) + 28, "FRONT  (6 o'clock) - the user is here", 19, blue)
    text(4, Y(cy) - 8, "9", 19, blue)
    text(X(cx + outside) + 8, Y(cy) - 8, "3", 19, blue)
    for ref, e in lay["parts"].items():
        xs, ys = [p[0] for p in e["polygon"]], [p[1] for p in e["polygon"]]
        text(X(sum(xs) / 4) - 5 * len(ref), Y(sum(ys) / 4) + 6, ref, 16)
    for h in lay["holes"]:
        text(X(h["at_mm"][0]) - 10, Y(h["at_mm"][1]) - h["boss_mm"] / 2 * s - 4, h["ref"], 12, (0.3, 0.3, 0.3))

    lx, ly = span * s + 10, 70
    page.insert_textbox(pymupdf.Rect(lx, ly, W - 10, ly + 130), prod.get("use", ""), fontsize=14)
    ly += 140
    for a in prod.get("anchors", []):
        names = ", ".join(f"{r} {parts[r].get('value', '')}".strip() for r in a["refs"])
        where = f"{a['clock']:g} o'clock, " + ("rim" if a["face"] == "rim" else
                                               (f"{a.get('r_mm', 0):g} mm from the centre" if a.get("r_mm") else "centre"))
        text(lx, ly, f"{names}  -  {where}", 15, _colour(parts[a['refs'][0]]))
        page.insert_textbox(pymupdf.Rect(lx + 10, ly + 4, W - 10, ly + 78), a.get("why", ""), fontsize=13)
        ly += 86
    bat = prod.get("battery")
    if bat:
        text(lx, ly, f"Battery: {bat.get('name', '')} {' x '.join(f'{v:g}' for v in bat['size_mm'])} mm", 15, (0.35, 0.3, 0.0))
        page.insert_textbox(pymupdf.Rect(lx + 10, ly + 4, W - 10, ly + 64), bat.get("why", ""), fontsize=13)
        ly += 72
    for c in prod.get("cables", []):
        text(lx, ly, f"Cable: {c.get('name', '')} to {c.get('to', '')}", 15, (0.75, 0.2, 0.1))
        page.insert_textbox(pymupdf.Rect(lx + 10, ly + 4, W - 10, ly + 64), c.get("why", ""), fontsize=13)
        ly += 72
    if lay["holes"]:
        text(lx, ly, f"Screws: {len(lay['holes'])} x {lay['holes'][0]['screw']} at "
             + ", ".join(f"{h['clock']:g}" for h in lay["holes"]) + " o'clock (dashed: the case's post)", 15)
        ly += 30
    for pr in problems:
        text(lx, ly, "PROBLEM: " + pr, 14, (0.8, 0, 0))
        ly += 22
    page.get_pixmap(alpha=False).save(str(png))
    return {"file": str(png), "provisional_outline": False, "board_mm": [2 * R, 2 * R], "round": True,
            "case_outside_mm": round(2 * outside, 2), "problems": problems, "placed_first": sorted(lay["parts"]),
            "tabs": [{k: v for k, v in t.items() if k != "polygon"} for t in lay["tabs"]],
            "notches": [{k: v for k, v in n.items() if k != "polygon"} for n in lay["notches"]],
            "screws": [{"ref": h["ref"], "clock": h["clock"], "at_mm": h["at_mm"]} for h in lay["holes"]]}


def draw(design: dict, png: Path) -> dict:
    if design.get("board", {}).get("shape") == "round":
        return draw_round(design, png)
    d = copy.deepcopy(design)
    provisional = not isinstance(d["board"].get("size_mm"), list)
    if provisional:
        from autoeda.place.fit import _part_area, settings
        side = math.ceil(math.sqrt(_part_area(d, settings(d))[0] * 1.6))
        d["board"]["size_mm"] = [side, side]
    pl = Placer(d)
    rep = pl.report()
    ox, oy, w, h = pl.ox, pl.oy, pl.w, pl.h
    parts = {p["ref"]: p for p in d["parts"]}
    anchors = product.anchor_hints(d)
    prod = d.get("product") or {}
    edge_face = {e: f for f, e in product.faces(d).items()}

    margin, legend_w = 17.0, 250.0
    s = 1000 / max(w + 2 * margin, h + 2 * margin)
    W, H = (w + 2 * margin) * s + legend_w * 2.2, (h + 2 * margin) * s + 70
    doc = pymupdf.open()
    page = doc.new_page(width=W, height=H)
    sh = page.new_shape()

    def X(x):
        return (x - ox + margin) * s

    def Y(y):
        return (y - oy + margin) * s + 60

    def rect(b):
        return pymupdf.Rect(X(b[0]), Y(b[1]), X(b[2]), Y(b[3]))

    # board, notches, holes
    sh.draw_rect(rect((ox, oy, ox + w, oy + h)))
    sh.finish(color=(0.1, 0.35, 0.15), fill=(0.82, 0.9, 0.8), width=2.5)
    for (c, _, why) in pl.tabs:
        sh.draw_rect(rect(c))
        sh.finish(color=(0.1, 0.35, 0.15), fill=(0.82, 0.9, 0.8), width=1.5)
    for (c, _, why) in pl.cutouts:
        sh.draw_rect(rect((max(c[0], ox), max(c[1], oy), min(c[2], ox + w), min(c[3], oy + h))))
        sh.finish(color=(0.1, 0.35, 0.15), fill=(1, 1, 1), width=1.5)
    for (_, a, clear) in pl.antennas:
        sh.draw_rect(rect((a[0] - clear, a[1] - clear, a[2] + clear, a[3] + clear)))
        sh.finish(color=(0.45, 0.25, 0.65), width=1.2, dashes="[3 5] 0")
        sh.draw_rect(rect(a))
        sh.finish(color=(0.45, 0.25, 0.65), fill=(0.45, 0.25, 0.65), fill_opacity=0.25, width=1.2)
    if pl.battery:
        sh.draw_rect(rect(pl.battery))
        sh.finish(color=(0.1, 0.1, 0.1), fill=(0.95, 0.85, 0.3), fill_opacity=0.35, width=2, dashes="[10 6] 0")
    for it in pl.items:
        if it.hole:
            r = (it.fp.courtyard[2] - it.fp.courtyard[0]) / 2
            sh.draw_circle((X(it.x), Y(it.y)), r * s)
            sh.finish(color=(0.2, 0.2, 0.2), fill=(1, 1, 1), width=1.5)
            sh.draw_circle((X(it.x), Y(it.y)), r * s * 0.45)
            sh.finish(color=(0.2, 0.2, 0.2), fill=(0.3, 0.3, 0.3), width=1)
    # other parts, once placed
    for p in design["parts"]:
        if p["ref"] not in anchors and "at_mm" in p:
            sh.draw_rect(rect(placed_box(load(p["footprint"]), tuple(p["at_mm"]), p.get("rot_deg", 0))))
            sh.finish(color=(0.55, 0.55, 0.55), fill=(0.75, 0.75, 0.75), fill_opacity=0.6, width=0.8)
    # anchored parts, numbered
    order = [r for a in prod.get("anchors", []) for r in a["refs"]]
    boxes = {}
    for i, it in enumerate(pl.items):
        if it.anchor:
            b = pl.box(i, label=False)  # the part on the board (a module's antenna keep-out is drawn separately)
            boxes[it.ref] = b
            sh.draw_rect(rect(b))
            sh.finish(color=_colour(parts[it.ref]), fill=_colour(parts[it.ref]), fill_opacity=0.55, width=2)
    for c in pl.cables:  # the notch each cable drops through, and where it runs under the board
        if c["notch_mm"]:
            sh.draw_rect(rect(c["notch_mm"]))
            sh.finish(color=(0.1, 0.35, 0.15), fill=(1, 1, 1), width=1.5)
        if len(c["path_mm"]) > 1:
            sh.draw_polyline([(X(x), Y(y)) for x, y in c["path_mm"]])
            sh.finish(color=(0.75, 0.2, 0.1), width=4, dashes="[8 5] 0", closePath=False)
    sh.commit()

    def text(x, y, t, size=15, colour=(0, 0, 0)):
        page.insert_text((x, y), t, fontsize=size, color=colour)

    title = f"{d['name']}: product concept, top view   {w:g} x {h:g} mm" + ("  (provisional outline)" if provisional else "")
    text(10, 28, title, 22)
    mids = {"top": (X(ox + w / 2) - 60, Y(oy) - 34), "bottom": (X(ox + w / 2) - 90, Y(oy + h) + 44),
            "left": (4, Y(oy + h / 2)), "right": (X(ox + w) + 12, Y(oy + h / 2))}
    for edge, (tx, ty) in mids.items():
        face = edge_face[edge]
        text(tx, ty, face.upper() + (" - the user sits here" if face == "front" else ""), 19, (0.1, 0.1, 0.5))
    for ref, b in boxes.items():
        text(X((b[0] + b[2]) / 2) - 5 * len(ref), Y((b[1] + b[3]) / 2) + 6, ref, 16)
    if pl.battery:
        bx, by, ex, ey = pl.battery
        in_recess = any(x0 <= bx and y0 <= by and x1 >= ex and y1 >= ey
                        for (x0, y0, x1, y1), _, _ in pl.cutouts)
        text(X(bx) + 6, Y(by) + 20, "battery in recess" if in_recess else "battery, under the board",
             15, (0.35, 0.3, 0.0))
    for (_, a, clear) in pl.antennas:
        text(X(a[0] - clear) + 4, Y(a[3] + clear) - 6, f"antenna: no metal within {clear:g} mm", 13, (0.45, 0.25, 0.65))
        text(X(a[0]) + 2, Y((a[1] + a[3]) / 2), "ant.", 13, (0.45, 0.25, 0.65))

    # legend
    lx, ly = (w + 2 * margin) * s + 10, 70
    page.insert_textbox(pymupdf.Rect(lx, ly, W - 10, ly + 110), prod.get("use", ""), fontsize=14)
    ly += 120
    for a in prod.get("anchors", []):
        names = ", ".join(f"{r} {parts[r].get('value', '')}".strip() for r in a["refs"])
        text(lx, ly, f"{names}  -  {a['face']}", 15, _colour(parts[a['refs'][0]]))
        used = page.insert_textbox(pymupdf.Rect(lx + 10, ly + 4, W - 10, ly + 64), a.get("why", ""), fontsize=13)
        ly += 74
    bat = prod.get("battery")
    if bat:
        text(lx, ly, f"Battery: {bat.get('name', '')} {' x '.join(f'{v:g}' for v in bat['size_mm'])} mm", 15, (0.35, 0.3, 0.0))
        page.insert_textbox(pymupdf.Rect(lx + 10, ly + 4, W - 10, ly + 64), bat.get("why", ""), fontsize=13)
        ly += 74
    for c, spec in zip(pl.cables, prod.get("cables", [])):
        text(lx, ly, f"Cable: {c['name']} to {c['to']}" + (f", about {c['lead_mm']:g} mm of lead" if c["lead_mm"] else ""),
             15, (0.75, 0.2, 0.1))
        page.insert_textbox(pymupdf.Rect(lx + 10, ly + 4, W - 10, ly + 64), spec.get("why", ""), fontsize=13)
        ly += 74
    skipped = rep.get("mounting", {}).get("skipped", [])
    holes = [x["ref"] for x in rep.get("mounting", {}).get("holes", [])]
    if holes or skipped:
        text(lx, ly, f"Screws: {len(holes)} x {d['board'].get('mounting', {}).get('screw', '')}"
             + (f"; none at {', '.join(edge_face_corner(x['corner'], edge_face) for x in skipped)}" if skipped else ""), 15)
        ly += 30
    problems = rep.get("product", {}).get("problems", []) + [
        f"{a} and {b} overlap" for a, b, _ in rep["overlaps"] if a in boxes and b in boxes]
    for ref in rep["outside"]:
        if ref in boxes:
            problems.append(f"{ref} violates board edge clearance")
    for pr in problems:
        text(lx, ly, "PROBLEM: " + pr, 14, (0.8, 0, 0))
        ly += 22
    page.get_pixmap(alpha=False).save(str(png))
    return {"file": str(png), "provisional_outline": provisional, "board_mm": [w, h], "problems": problems,
            "placed_first": sorted(boxes)}


def edge_face_corner(corner: str, edge_face: dict) -> str:
    """'top-left' in board terms -> 'back-left' in the user's."""
    if corner.startswith("extra "):
        return corner
    a, b = corner.split("-")
    return f"{edge_face[a]}-{edge_face[b]}"


def main(argv: list[str]) -> int:
    path = Path(argv[1])
    out = Path(argv[2]) if len(argv) > 2 else path.parent / "concept.png"
    print(json.dumps(draw(json.loads(path.read_text(encoding="utf-8")), out), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
