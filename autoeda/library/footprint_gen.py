"""Our own footprints, for parts KiCad's library does not have.

    uv run python -m autoeda.library.footprint_gen            # write every spec to AutoEDA.pretty
    uv run python -m autoeda.library.footprint_gen PJ-342     # only the ones whose name contains this

A footprint is described in `autoeda/library/footprints/specs/<name>.json` with numbers taken from
the manufacturer's land pattern, the page cited in `source`:

    {"name": "...", "descr": "...", "source": "datasheet, page", "attr": "smd" | "through_hole",
     "body": [x0, y0, x1, y1],                  outline of the part, drawn on F.Fab and F.SilkS
     "courtyard": [x0, y0, x1, y1],             optional; default: body and pads plus 0.25 mm
     "pin1": [x, y],                            optional silkscreen dot
     "pads": [{"n": "1", "at": [x, y], "size": [w, h]},                      surface pad
              {"n": "A", "at": [x, y], "size": [d, d], "drill": 1.0},        plated hole
              {"n": "MP", "at": [x, y], "size": [w, h], "slot": [dw, dh]},   plated slot
              {"n": "", "at": [x, y], "drill": 1.5, "npth": true}]}          locating hole

Coordinates are KiCad's: millimetres, y down, seen from the top. The files land in
`autoeda/library/footprints/AutoEDA.pretty/`, which `autoeda.kicad.paths.footprint_lib` puts before
KiCad's own libraries, so a design names them "AutoEDA:<name>".
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent / "footprints"
SPECS = ROOT / "specs"
OUT = ROOT / "AutoEDA.pretty"
MARGIN = 0.25


def _f(v: float) -> str:
    return f"{v:.4f}".rstrip("0").rstrip(".") or "0"


def _line(a, b, layer: str, width: float) -> str:
    return (f'\t(fp_line (start {_f(a[0])} {_f(a[1])}) (end {_f(b[0])} {_f(b[1])}) '
            f'(stroke (width {_f(width)}) (type solid)) (layer "{layer}"))')


def _rect(box, layer: str, width: float) -> list[str]:
    x0, y0, x1, y1 = box
    c = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    return [_line(c[k], c[(k + 1) % 4], layer, width) for k in range(4)]


def _text(kind: str, value: str, at, layer: str, hide: bool = False) -> str:
    return (f'\t(property "{kind}" "{value}" (at {_f(at[0])} {_f(at[1])} 0) (layer "{layer}")'
            + (" (hide yes)" if hide else "") + " (effects (font (size 1 1) (thickness 0.15))))")


def _pad(p: dict) -> str:
    x, y = p["at"]
    if p.get("npth"):
        d = p["drill"]
        return (f'\t(pad "" np_thru_hole circle (at {_f(x)} {_f(y)}) (size {_f(d)} {_f(d)}) (drill {_f(d)}) '
                f'(layers "*.Cu" "*.Mask"))')
    w, h = p["size"]
    if p.get("paste_only"):
        return (f'\t(pad "" smd rect (at {_f(x)} {_f(y)}) (size {_f(w)} {_f(h)}) '
                f'(layers "F.Paste"))')
    if p.get("circle"):
        return (f'\t(pad "{p["n"]}" smd circle (at {_f(x)} {_f(y)}) (size {_f(w)} {_f(h)}) '
                f'(layers "F.Cu" "F.Paste" "F.Mask") (solder_mask_margin {_f(p.get("mask_mm", 0))}))')
    if "slot" in p:
        dw, dh = p["slot"]
        return (f'\t(pad "{p["n"]}" thru_hole oval (at {_f(x)} {_f(y)}) (size {_f(w)} {_f(h)}) '
                f'(drill oval {_f(dw)} {_f(dh)}) (layers "*.Cu" "*.Mask"))')
    if "drill" in p:
        shape = "rect" if p.get("square") else ("circle" if abs(w - h) < 1e-9 else "oval")
        return (f'\t(pad "{p["n"]}" thru_hole {shape} (at {_f(x)} {_f(y)}) (size {_f(w)} {_f(h)}) '
                f'(drill {_f(p["drill"])}) (layers "*.Cu" "*.Mask"))')
    paste = "" if p.get("no_paste") else ' "F.Paste"'
    return (f'\t(pad "{p["n"]}" smd roundrect (at {_f(x)} {_f(y)}) (size {_f(w)} {_f(h)}) '
            f'(layers "F.Cu"{paste} "F.Mask") (roundrect_rratio 0.2))')


def extents(spec: dict) -> tuple[float, float, float, float]:
    xs, ys = [spec["body"][0], spec["body"][2]], [spec["body"][1], spec["body"][3]]
    for p in spec["pads"]:
        w, h = p.get("size", [p.get("drill", 0)] * 2)
        xs += [p["at"][0] - w / 2, p["at"][0] + w / 2]
        ys += [p["at"][1] - h / 2, p["at"][1] + h / 2]
    return min(xs), min(ys), max(xs), max(ys)


def render(spec: dict) -> str:
    x0, y0, x1, y1 = extents(spec)
    yard = spec.get("courtyard") or [round(x0 - MARGIN, 2), round(y0 - MARGIN, 2),
                                     round(x1 + MARGIN, 2), round(y1 + MARGIN, 2)]
    out = [f'(footprint "{spec["name"]}"', "\t(version 20260206)", '\t(generator "autoeda_footprint_gen")',
           '\t(layer "F.Cu")', f'\t(descr "{spec.get("descr", "")} ({spec["source"]})")',
           _text("Reference", "REF**", (0, yard[1] - 1.0), "F.SilkS"),
           _text("Value", spec["name"], (0, yard[3] + 1.0), "F.Fab"),
           f'\t(attr {spec.get("attr", "smd")})']
    out += _rect(spec["body"], "F.Fab", 0.1)
    out += _rect(yard, "F.CrtYd", 0.05)
    if spec.get("silk", True):  # only the corners, so no silkscreen crosses a pad
        bx0, by0, bx1, by1 = (spec["body"][0] - 0.11, spec["body"][1] - 0.11, spec["body"][2] + 0.11, spec["body"][3] + 0.11)
        t = min(0.6, (bx1 - bx0) / 4, (by1 - by0) / 4)
        for cx, cy, sx, sy in ((bx0, by0, 1, 1), (bx1, by0, -1, 1), (bx1, by1, -1, -1), (bx0, by1, 1, -1)):
            out.append(_line((cx, cy), (cx + sx * t, cy), "F.SilkS", 0.12))
            out.append(_line((cx, cy), (cx, cy + sy * t), "F.SilkS", 0.12))
    if spec.get("pin1"):
        px, py = spec["pin1"]
        out.append(f'\t(fp_circle (center {_f(px)} {_f(py)}) (end {_f(px + 0.1)} {_f(py)}) '
                   f'(stroke (width 0.2) (type solid)) (fill yes) (layer "F.SilkS"))')
    out += [_pad(p) for p in spec["pads"]]
    out.append(")")
    return "\n".join(out) + "\n"


def main(argv: list[str]) -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    done = []
    for f in sorted(SPECS.glob("*.json")):
        spec = json.loads(f.read_text(encoding="utf-8"))
        if len(argv) > 1 and argv[1] not in spec["name"]:
            continue
        (OUT / f"{spec['name']}.kicad_mod").write_text(render(spec), encoding="utf-8")
        done.append(spec["name"])
    print(json.dumps({"written": done, "library": str(OUT)}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
