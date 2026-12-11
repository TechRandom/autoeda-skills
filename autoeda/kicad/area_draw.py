"""Draw an area_dump JSON as a PNG.

    uv run python -m autoeda.kicad.area_draw area.json area.png ["title"] [--layer In2.Cu]

Pads and tracks are coloured by net (grey: GND or no net), B.Cu is faint, keep-outs are yellow
(F.Cu) or blue (B.Cu only), courtyards are dashed. With --layer only what stands on that copper
layer is drawn (its pads, tracks and keep-outs, and every drilled pin and via): one layer as the
router sees it, which is what a board with parts on both sides and inner layers needs."""
import json
import sys

import pymupdf

ONLY = sys.argv[sys.argv.index("--layer") + 1] if "--layer" in sys.argv else None
if ONLY:
    del sys.argv[sys.argv.index("--layer"):sys.argv.index("--layer") + 2]
d = json.load(open(sys.argv[1]))
if ONLY:
    face = {"F.Cu": "F", "B.Cu": "B"}.get(ONLY)
    d["pads"] = [p for p in d["pads"] if p.get("copper", True) and (p["th"] or p["layer"] == face)]
    d["tracks"] = [t for t in d["tracks"] if t["layer"] == ONLY]
    d["keepouts"] = [k for k in d["keepouts"] if ONLY in k["layers"]]
    d["courtyards"] = []
cx, cy = d["centre"]
R = max([max(abs(p["box"][0] - cx), abs(p["box"][2] - cx), abs(p["box"][1] - cy), abs(p["box"][3] - cy))
         for p in d["pads"]] + [d.get("radius", 1.0)]) + 0.5
S = 1400 / (2 * R)
doc = pymupdf.open()
page = doc.new_page(width=1400, height=1450)
sh = page.new_shape()


def X(x):
    return (x - cx + R) * S


def Y(y):
    return (y - cy + R) * S + 50


NET = {}
PAL = [(0.85, 0.1, 0.1), (0.1, 0.4, 0.9), (0.1, 0.65, 0.2), (0.8, 0.5, 0.0), (0.6, 0.1, 0.7), (0.0, 0.6, 0.6),
       (0.5, 0.3, 0.1), (0.9, 0.2, 0.6)]


def col(net):
    if net in ("GND", ""):
        return (0.45, 0.45, 0.45)
    if net not in NET:
        NET[net] = PAL[len(NET) % len(PAL)]
    return NET[net]


for c in d["courtyards"]:
    for ring in c["poly"]:
        sh.draw_polyline([(X(x), Y(y)) for x, y in ring + ring[:1]])
        sh.finish(color=(0.8, 0.5, 0.8), width=1, dashes="[4 4] 0")
for k in d["keepouts"]:
    for ring in k["poly"]:
        sh.draw_polyline([(X(x), Y(y)) for x, y in ring + ring[:1]])
        on_f = ONLY is not None or any("F.Cu" in l for l in k["layers"])
        sh.finish(color=(0.9, 0.6, 0.0) if on_f else (0.3, 0.6, 0.9), fill=(1.0, 0.85, 0.3) if on_f else (0.6, 0.8, 1.0),
                  fill_opacity=0.35, width=1.5)
for p in d["pads"]:
    x0, y0, x1, y1 = p["box"]
    sh.draw_rect(pymupdf.Rect(X(x0), Y(y0), X(x1), Y(y1)))
    sh.finish(color=col(p["net"]), fill=col(p["net"]), fill_opacity=0.55, width=1)
for t in d["tracks"]:
    sh.draw_line((X(t["a"][0]), Y(t["a"][1])), (X(t["b"][0]), Y(t["b"][1])))
    sh.finish(color=col(t["net"]), width=t["w"] * S, lineCap=1,
              stroke_opacity=0.8 if ONLY or t["layer"] == "F.Cu" else 0.35)
for v in d["vias"]:
    sh.draw_circle((X(v["at"][0]), Y(v["at"][1])), v["d"] / 2 * S)
    sh.finish(color=(0, 0, 0), fill=col(v["net"]), fill_opacity=0.7, width=1.5)
sh.commit()
for p in d["pads"]:
    x0, y0, x1, y1 = p["box"]
    page.insert_text((X(x0), Y(y0) - 3), f"{p['ref']}.{p['num']} {p['net']}", fontsize=13, color=(0, 0, 0))
page.insert_text((10, 30), (sys.argv[3] if len(sys.argv) > 3 else "") + f"   span {2 * R:.1f} mm; "
                 + (f"{ONLY} only; yellow = keep-out" if ONLY else "faint = B.Cu; yellow = keep-out on F.Cu, blue = B.Cu only"),
                 fontsize=18)
page.get_pixmap(alpha=False).save(sys.argv[2])
print("ok", round(2 * R, 1))
