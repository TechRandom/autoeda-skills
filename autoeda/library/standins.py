"""Stand-in 3D models for parts KiCad's library has no model for.

    uv run --group cad python -m autoeda.library.standins            # every part model with a body
    uv run --group cad python -m autoeda.library.standins TS-1187A-B-A-B

A part model describes its body under `mechanical.body`: a `shape` and the dimensions read off the
datasheet's outline drawing (cite the page in `source`). This writes
`autoeda/library/models3d/<MPN>.step`, a few coloured solids per part: recognisable, not exact.
`mechanical.model3d` then names the file, and `build_board` attaches it to the footprint, so it shows
up in renders and in the board's STEP export. The STEP files are committed; build123d (dependency
group `cad`) is only needed to regenerate them.

Models are drawn in KiCad's footprint frame: x as in the footprint, y up (the footprint's y is
down), z up from the board surface, origin at the footprint origin.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

MODELS = Path(__file__).with_name("models")
OUT = Path(__file__).with_name("models3d")

METAL = (0.62, 0.63, 0.66)
PLASTIC = (0.10, 0.10, 0.11)
MOLD = (0.16, 0.16, 0.17)
GOLD = (0.85, 0.68, 0.25)
BRASS = (0.80, 0.63, 0.30)
MEMBRANE = (0.86, 0.84, 0.74)
MARK = (0.92, 0.92, 0.92)
IVORY = (0.93, 0.91, 0.84)


def step_name(mpn: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", mpn) + ".step"


def _usb_c_receptacle(b: dict) -> list:
    """Mid-mount style USB-C receptacle lying on the board: metal shell, tongue with contacts,
    four shell legs through the board, signal tails at the rear. Drawn along +z from the rear
    (z = 0) to the mouth, then laid down so the mouth faces footprint +y."""
    from build123d import Align, Box, Cylinder, Pos, Rectangle, RectangleRounded, Rot, extrude

    w, h, length = b["width"], b["height"], b["length"]
    mw, mh = b["mouth_width"], b["mouth_height"]
    tw, tt = b["tongue_width"], b["tongue_thickness"]
    low = (Align.CENTER, Align.CENTER, Align.MIN)
    opening = Pos(0, h / 2) * RectangleRounded(mw, mh, mh / 2 - 0.05)
    shell = extrude(Pos(0, h / 2) * RectangleRounded(w, h, h / 2 - 0.05) - opening, length)
    block = extrude(opening, b["rear_block"])                      # plastic housing behind the tongue
    tongue_len = length - b["tongue_setback"]
    tongue = Pos(0, h / 2) * extrude(Rectangle(tw, tt), tongue_len)
    pieces = [(shell, METAL, "shell"), (block + tongue, PLASTIC, "housing")]
    contacts = None
    for k in range(12):                                            # 12 contacts a side, 0.5 mm pitch
        x = (k - 5.5) * 0.5
        for side in (1, -1):
            c = Pos(x, h / 2 + side * (tt / 2 + 0.02), tongue_len - 3.6) * Box(0.25, 0.04, 3.2, align=low)
            contacts = c if contacts is None else contacts + c
    pieces.append((contacts, GOLD, "contacts"))
    legs = None
    y_rear = length - b["mouth_at_y"]                              # model y of the rear face
    for fy, leg_w in b["legs_at_y"]:                               # footprint y of each leg pair, leg width
        z = y_rear + fy                                            # model y = -fy; build z = y_rear - model y
        for sx in (1, -1):
            leg = Pos(sx * b["legs_span"] / 2, -b["leg_below"], z) * Box(
                0.25, b["leg_below"] + 1.2, leg_w, align=(Align.CENTER, Align.MIN, Align.CENTER))
            legs = leg if legs is None else legs + leg
    tails = None
    for x, tail_w in b["tails"]:
        t = Pos(x, 0, -b["tail_length"] + 0.1) * Box(tail_w, 0.15, b["tail_length"],
                                                     align=(Align.CENTER, Align.MIN, Align.MIN))
        tails = t if tails is None else tails + t
    pieces += [(legs, METAL, "legs"), (tails, GOLD, "tails")]
    pegs = None
    for sx in (1, -1):
        peg = Pos(sx * b["pegs_span"] / 2, 0, y_rear + b["pegs_at_y"]) * (
            Rot(90, 0, 0) * Cylinder(b["peg_diameter"] / 2, 0.8, align=low))
        pegs = peg if pegs is None else pegs + peg
    pieces.append((pegs, PLASTIC, "pegs"))
    lay = Pos(0, y_rear, 0) * Rot(90, 0, 0)                        # +z (towards the mouth) becomes -y
    return [(lay * shape, colour, name) for shape, colour, name in pieces]


def _tact_switch(b: dict) -> list:
    """Low-profile SMD tact switch: plastic base, metal cover with a raised ring, round key, and
    four flat terminals along x."""
    from build123d import Align, Box, Cylinder, Pos, Rectangle, chamfer, extrude

    low = (Align.CENTER, Align.CENTER, Align.MIN)
    side, cover_t = b["body"], 0.15
    base_h = b["cover_height"] - cover_t
    plate = Rectangle(side, side)
    base = extrude(chamfer(plate.vertices(), side * 0.12), base_h)
    lid = Rectangle(side - 0.3, side - 0.3)
    cover = Pos(0, 0, base_h) * extrude(chamfer(lid.vertices(), side * 0.22), cover_t)
    ring = Pos(0, 0, b["cover_height"]) * Cylinder(b["key_diameter"] / 2 + 0.45,
                                                   b["ring_height"] - b["cover_height"], align=low)
    key = Pos(0, 0, b["cover_height"]) * Cylinder(b["key_diameter"] / 2, b["height"] - b["cover_height"],
                                                  align=low)
    leads = None
    reach = (b["span_over_terminals"] - side) / 2 + 0.25
    for sx in (1, -1):
        for sy in (1, -1):
            lead = Pos(sx * (b["span_over_terminals"] / 2 - reach / 2), sy * b["terminal_pitch"] / 2, 0) * Box(
                reach, b["terminal_width"], b["terminal_thickness"], align=low)
            leads = lead if leads is None else leads + lead
    return [(base, PLASTIC, "base"), (cover + ring, METAL, "cover"),
            (key, BRASS if b.get("key") == "brass" else PLASTIC, "key"), (leads, METAL, "terminals")]


def _dfn_sensor(b: dict) -> list:
    """Open-cavity DFN: moulded body with a round sensor opening on top, a pin-1 dot and side
    terminals."""
    from build123d import Align, Box, Cylinder, Pos

    low = (Align.CENTER, Align.CENTER, Align.MIN)
    w, h, r = b["body"], b["height"], b["opening_diameter"] / 2
    depth = min(0.2, h / 2)
    pads = None
    for sx in (1, -1):
        for sy in (1, -1):
            p = Pos(sx * (w / 2 - b["pad_length"] / 2 + 0.01), sy * b["pad_pitch"] / 2, 0) * Box(
                b["pad_length"], b["pad_width"], b["pad_height"], align=low)
            pads = p if pads is None else pads + p
    body = Box(w, w, h, align=low) - Pos(0, 0, h - depth) * Cylinder(r, depth, align=low)
    body -= Pos(0, 0, h - 0.06) * Cylinder(r + 0.12, 0.06, align=low)     # the step around the opening
    body -= pads
    membrane = Pos(0, 0, h - depth) * Cylinder(r, 0.03, align=low)
    px, py = b["pin1_dot"]                                                 # footprint x, y of the dot
    dot = Pos(px, -py, h) * Cylinder(0.09, 0.01, align=low)
    return [(body, MOLD, "body"), (membrane, MEMBRANE, "membrane"), (dot, MARK, "pin 1"), (pads, METAL, "pads")]


def _wire_header_side_smt(b: dict) -> list:
    """Side-entry SMT wire-to-board header (JST PH S..B-PH-SM4-TB): a housing open towards the plug,
    square posts inside it, signal leads out of the back and a solder tab at each side.
    `back_y` is the footprint y (down) of the housing's back face; `tab_x`, `tab_y` the centre of a tab's pad."""
    from build123d import Align, Box, Pos

    low = (Align.CENTER, Align.CENTER, Align.MIN)
    w, d, h, n, pitch = b["width"], b["depth"], b["height"], b["circuits"], b["pitch"]
    back = -b["back_y"]                 # model y of the back face; the mouth is d further towards -y
    mid = back - d / 2
    wall, floor = b.get("wall", 0.8), b.get("floor", 1.0)
    housing = Pos(0, mid, 0) * Box(w, d, h, align=low)
    housing -= Pos(0, mid - wall, floor) * Box(w - 2 * wall, d, h - floor - wall, align=low)   # open at the mouth
    posts = leads = None
    for k in range(n):
        x = (k - (n - 1) / 2) * pitch
        post = Pos(x, mid, b["post_height"] - b["post"] / 2) * Box(b["post"], d - 2 * wall, b["post"], align=low)
        lead = Pos(x, back + b["lead_length"] / 2, 0) * Box(b["lead_width"], b["lead_length"], 0.25, align=low)
        posts = post if posts is None else posts + post
        leads = lead if leads is None else leads + lead
    tabs = None
    for s in (1, -1):
        foot = Pos(s * b["tab_x"], -b["tab_y"], 0) * Box(b["tab_width"], b["tab_length"], 0.25, align=low)
        plate = Pos(s * (w / 2 + 0.1), -b["tab_y"], 0) * Box(0.2, b["tab_length"], h * 0.45, align=low)
        tabs = foot + plate if tabs is None else tabs + foot + plate
    return [(housing, IVORY, "housing"), (posts, METAL, "posts"), (leads, METAL, "leads"), (tabs, METAL, "solder tabs")]


def _rotary_encoder(b: dict) -> list:
    """Upright rotary encoder with a threaded bushing (Bourns PEC11R): plastic base, metal frame,
    bushing, a shaft with a flat, terminals and two frame lugs through the board. The shaft's axis
    is the footprint origin. `pins` and `lugs` are footprint positions (y down)."""
    from build123d import Align, Box, Cylinder, Pos

    low = (Align.CENTER, Align.CENTER, Align.MIN)
    w, d, h, base_h = b["width"], b["depth"], b["body_height"], b.get("base_height", 2.5)
    base = Box(w - 0.4, d - 0.4, base_h, align=low)
    frame = Pos(0, 0, base_h) * Box(w, d, h - base_h, align=low)
    top = h + b["bushing_length"]
    bushing = Pos(0, 0, h) * Cylinder(b["bushing_diameter"] / 2, b["bushing_length"], align=low)
    r = b["shaft_diameter"] / 2
    shaft = Pos(0, 0, top) * Cylinder(r, b["shaft_top"] - top, align=low)
    flat_from = max(top, b["shaft_top"] - b["flat_length"])
    # the flat leaves `flat_across` of the diameter: cut away the rest on the +y side
    shaft -= Pos(0, b["flat_across"] - r, flat_from) * Box(2 * r, 2 * r, b["shaft_top"] - flat_from + 0.1,
                                                         align=(Align.CENTER, Align.MIN, Align.MIN))
    below = b["pin_below"]
    pins = None
    for x, y in b["pins"]:
        p = Pos(x, -y, -below) * Box(b["pin_width"], 0.3, below + base_h * 0.6, align=low)
        pins = p if pins is None else pins + p
    lugs = None
    for x, y in b["lugs"]:
        lug = Pos(x, -y, -below) * Box(0.4, b["lug_width"], below + h * 0.7, align=low)
        lugs = lug if lugs is None else lugs + lug
    return [(base, PLASTIC, "base"), (frame, METAL, "frame"), (bushing, BRASS, "bushing"), (shaft, METAL, "shaft"),
            (pins, GOLD, "terminals"), (lugs, METAL, "lugs")]


def _slide_switch_tht(b: dict) -> list:
    """Upright through-hole slide switch (Alps SSSS2): metal cover on a plastic base, a square actuator
    standing out of the top (drawn in its middle position) and flat terminals through the board."""
    from build123d import Align, Box, Pos

    low = (Align.CENTER, Align.CENTER, Align.MIN)
    length, width, h, base_h = b["length"], b["width"], b["body_height"], b.get("base_height", 1.0)
    base = Box(length - 0.6, width - 0.2, base_h, align=low)
    cover = Pos(0, 0, base_h) * Box(length, width, h - base_h, align=low)
    aw, ad = b["actuator"]
    cover -= Pos(0, 0, h - 0.4) * Box(aw + 2 * b["travel"] + 0.3, ad + 0.2, 0.5, align=low)   # the slot it slides in
    knob = Pos(0, 0, h - 0.4) * Box(aw, ad, b["actuator_height"] + 0.4, align=low)
    below = b["terminal_below"]
    pins = None
    for x, y in b["terminals"]:
        p = Pos(x, -y, -below) * Box(b["terminal_width"], b["terminal_thickness"], below + base_h, align=low)
        pins = p if pins is None else pins + p
    return [(base, PLASTIC, "base"), (cover, METAL, "cover"), (knob, PLASTIC, "actuator"), (pins, METAL, "terminals")]


def _audio_jack_smt(b: dict) -> list:
    """Surface-mount 3.5 mm jack lying on the board (ShouHan PJ-342): a housing standing on its
    terminals, a round nose with the plug's bore towards footprint -x, locating pegs into the board.
    The footprint origin is the front face of the housing on the plug's axis."""
    from build123d import Align, Box, Cylinder, Pos, Rot

    low = (Align.CENTER, Align.CENTER, Align.MIN)
    length, width, h, z0 = b["length"], b["width"], b["body_height"], b["standoff"]
    axis_z = z0 + h / 2
    along_x = Rot(0, 90, 0)                                   # a cylinder along +z becomes one along +x
    bore = Pos(-b["nose_length"] - 0.1, 0, axis_z) * (along_x * Cylinder(b["bore_diameter"] / 2, b["bore_depth"], align=low))
    housing = Pos(length / 2, 0, z0) * Box(length, width, h, align=low) - bore
    nose = Pos(-b["nose_length"], 0, axis_z) * (along_x * Cylinder(b["nose_diameter"] / 2, b["nose_length"], align=low)) - bore
    feet = None
    for x, y, w, l in b["terminals"]:
        f = Pos(x, -y, 0) * Box(w, l, z0 + 0.3, align=low)
        feet = f if feet is None else feet + f
    pegs = None
    for x, y in b["pegs"]:
        p = Pos(x, -y, -b["peg_length"]) * Cylinder(b["peg_diameter"] / 2, b["peg_length"] + z0, align=low)
        pegs = p if pegs is None else pegs + p
    return [(housing, PLASTIC, "housing"), (nose, PLASTIC, "nose"), (feet, GOLD, "terminals"), (pegs, PLASTIC, "pegs")]


def _qfn(b: dict) -> list:
    """Small no-lead package: moulded body, a pin-1 dot on top and the lands underneath.
    `pads` are footprint x, y (down), width, height; `pin1_dot` the dot's footprint x, y."""
    from build123d import Align, Box, Cylinder, Pos

    low = (Align.CENTER, Align.CENTER, Align.MIN)
    h = b["height"]
    pads = None
    for x, y, w, l in b["pads"]:
        p = Pos(x, -y, 0) * Box(w, l, 0.1, align=low)
        pads = p if pads is None else pads + p
    body = Pos(0, 0, 0.02) * Box(b["width"], b["length"], h - 0.02, align=low) - pads
    px, py = b["pin1_dot"]
    dot = Pos(px, -py, h) * Cylinder(b.get("dot_diameter", 0.2) / 2, 0.01, align=low)
    return [(body, MOLD, "body"), (dot, MARK, "pin 1"), (pads & Box(b["width"], b["length"], 0.1, align=low), METAL, "pads")]


SHAPES = {"usb_c_receptacle": _usb_c_receptacle, "tact_switch": _tact_switch, "dfn_sensor": _dfn_sensor,
          "wire_header_side_smt": _wire_header_side_smt, "rotary_encoder": _rotary_encoder,
          "slide_switch_tht": _slide_switch_tht, "audio_jack_smt": _audio_jack_smt, "qfn": _qfn}


def build(model: dict, out_dir: Path = OUT) -> Path:
    from build123d import Color, Compound, export_step

    body = model["mechanical"]["body"]
    solids = []
    for shape, colour, name in SHAPES[body["shape"]](body):
        shape.color = Color(*colour)
        shape.label = name
        solids.append(shape)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / step_name(model["mpn"])
    export_step(Compound(label=model["mpn"], children=solids), str(path))
    return path


def main(argv: list[str]) -> int:
    wanted = set(argv[1:])
    for f in sorted(MODELS.glob("*.json")):
        model = json.loads(f.read_text(encoding="utf-8"))
        if not (model.get("mechanical") or {}).get("body") or (wanted and model["mpn"] not in wanted):
            continue
        path = build(model)
        from build123d import import_step
        box = import_step(str(path)).bounding_box()
        print(f"{model['mpn']}: {path.name}  x {box.min.X:.2f}..{box.max.X:.2f}  y {box.min.Y:.2f}..{box.max.Y:.2f}"
              f"  z {box.min.Z:.2f}..{box.max.Z:.2f}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
