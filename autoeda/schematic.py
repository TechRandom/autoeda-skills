"""A readable KiCad schematic made from design.json, with ERC, netlist parity and PCB parity.

    uv run python -m autoeda.schematic boards/x/design.json [--pcb boards/x/out/x.kicad_pcb] [--no-render]

`design.json` is the source of truth; the schematic is generated from it, never edited by hand.
Each part becomes a symbol whose pins are the footprint's own pad numbers, named and typed from the
part model (autoeda/library/models/<MPN>.json), so KiCad's ERC sees real pin types: two power
outputs on one rail, an input power pin nothing drives, a no-connect pin that is wired, a pin left
open. Parts are grouped into functional blocks (an IC, connector or module and the passives on its
signal nets, or `"block": "<name>"` on a part), each framed with a title, and connected through net
labels at the pin ends.

`run()` writes to `<design dir>/out/schematic/`:
    <name>.kicad_sch, <name>.kicad_pro, autoeda.kicad_sym, sym-lib-table   the schematic project
    erc.json                 kicad-cli sch erc (JSON report)
    <name>.net               kicad-cli sch export netlist, compared pad for pad with the design
    <name>.pdf, <name>.png   the drawing (PDF from kicad-cli, PNG from PyMuPDF)
    schematic.md             blocks, parts, power tree, findings
    report.json              what run() returns
    parity/                  a copy of the board linked to the schematic, for KiCad's own parity check

and returns {"status": "passed" | "failed" | "unverified", "checks": {...}, "findings": [...],
"evidence": {...}, "coverage": {...}}. A check that could not run (no kicad-cli, a crash, a
missing report) is "unverified", never "passed". Parity alone can reproduce a mistake the design
carries, which is why the result also carries the design check's electrical findings and the
spec's intent assertions (autoeda.checks.intent).
"""

from __future__ import annotations

import argparse
import json
import math
import re
import shutil
import subprocess
import sys
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from autoeda.checks import pads as padgeo
from autoeda.checks.design_check import Finding, _kind, check as design_check, load_model
from autoeda.checks import intent as intent_mod

SCHEMA = 1
SCH_VERSION = "20250114"   # KiCad 9 file format; KiCad 10 reads it
G = 1.27                   # KiCad's connection grid
PIN_LEN = 2.54
CHAR_W = 1.27              # generous width of a 1.27 mm character, for layout only
LIB = "autoeda"
ELECTRICAL = {"models", "power", "voltage", "requires", "led", "nets", "design", "intent"}
TIMEOUT_S = 300

# part model pin type -> KiCad electrical type
ETYPE = {"power_in": "power_in", "ground": "power_in", "power_out": "power_out", "input": "input",
         "output": "output", "bidir": "bidirectional", "open_drain": "open_collector", "nc": "no_connect",
         "analog": "passive", "passive": "passive", "shield": "passive", "anode": "passive",
         "cathode": "passive"}
LEFT = {"power_in", "input", "ground"}
ORDER = {"power_in": 0, "power_out": 0, "input": 1, "output": 1, "bidir": 2, "open_drain": 2, "analog": 3,
         "passive": 4, "anode": 4, "cathode": 4, "shield": 5, "ground": 9, "nc": 9}


def natural(s: str) -> list:
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", str(s))]


def _q(s) -> str:
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def _n(v: float) -> str:
    return f"{round(v, 4):g}"


def _snap(v: float) -> float:
    return round(round(v / G) * G, 4)


def _up(v: float, step: float = 2 * G) -> float:
    return math.ceil(v / step - 1e-9) * step


# ---- symbols --------------------------------------------------------------------------------

@dataclass
class Pin:
    number: str
    name: str
    etype: str          # KiCad electrical type
    kind: str           # part model type, or "passive"
    left: bool
    net: str | None
    nc: bool


@dataclass
class Sym:
    ref: str
    lib_name: str       # without the library nickname
    pins: list[Pin]
    width: float
    height: float
    passive: bool
    part: dict
    x: float = 0.0
    y: float = 0.0
    lw: float = 0.0     # room for labels left of the pins
    rw: float = 0.0

    def pin_xy(self, i: int) -> tuple[float, float]:
        """Pin end in symbol coordinates (y up)."""
        side = [p for p in self.pins if p.left] if self.pins[i].left else [p for p in self.pins if not p.left]
        k = side.index(self.pins[i])
        y = self.height / 2 - 2 * G * (k + 1)
        x = -self.width / 2 - PIN_LEN if self.pins[i].left else self.width / 2 + PIN_LEN
        return x, y

    @property
    def cell(self) -> tuple[float, float]:
        return self.lw + 2 * PIN_LEN + self.width + self.rw, self.height + 8 * G


def part_pins(part: dict, model: dict | None) -> list[Pin]:
    """Every pin the symbol needs: the model's pins, every wired or no-connect pad, and (for a part
    with no model) every numbered pad of its footprint. Numbers are KiCad footprint pad numbers."""
    pads = part.get("pads", {})
    nc = set(part.get("no_connect", []))
    numbers = set(pads) | nc
    mpins = (model or {}).get("pins", {})
    numbers |= set(mpins)
    if not model:
        numbers |= padgeo.footprint_pads(part.get("footprint", "")) or set()
    out = []
    numbers = sorted(numbers, key=natural)
    two = len(numbers) <= 2 and not model
    for i, n in enumerate(numbers):
        spec = mpins.get(n, {})
        kind = spec.get("type", "passive")
        if two:
            left = i == 0
        elif model:
            left = kind in LEFT
        else:
            left = i < (len(numbers) + 1) // 2
        # an unwired pin the model marks optional is left open on purpose (the design check accepts it)
        out.append(Pin(n, str(spec.get("name", n)), ETYPE.get(kind, "unspecified"), kind, left,
                       pads.get(n), n in nc or (spec.get("optional") and n not in pads)))
    # Several pads of one part driving one net are one source (the four VBUS pads of a USB-C
    # receptacle): only the first stays a power output, or ERC calls the part its own second driver.
    driving: set[str] = set()
    for p in sorted(out, key=lambda p: natural(p.number)):
        if p.etype == "power_out" and p.net:
            if p.net in driving:
                p.etype = "passive"
            driving.add(p.net)
    if model:
        lefts = sorted((p for p in out if p.left), key=lambda p: (ORDER.get(p.kind, 5), natural(p.number)))
        rights = sorted((p for p in out if not p.left), key=lambda p: (ORDER.get(p.kind, 5), natural(p.number)))
        if (not rights or not lefts) and len(out) > 1:   # keep a symbol two-sided
            allp = sorted(out, key=lambda p: (ORDER.get(p.kind, 5), natural(p.number)))
            if len(allp) == 2 and {p.kind for p in allp} == {"anode", "cathode"}:
                allp.sort(key=lambda p: p.kind != "anode")   # a diode reads anode -> cathode
            half = (len(allp) + 1) // 2
            for i, p in enumerate(allp):
                p.left = i < half
            lefts, rights = allp[:half], allp[half:]
        out = lefts + rights
    return out


def make_symbol(part: dict, model: dict | None) -> Sym:
    pins = part_pins(part, model)
    passive = not model and len(pins) <= 2 and _kind(part) in ("resistor", "capacitor", "other", "testpoint")
    nl = sum(p.left for p in pins)
    nr = len(pins) - nl
    rows = max(nl, nr, 1)
    height = (rows + 1) * 2 * G
    if passive:
        width = 4 * G
    else:
        name_w = max((len(p.name) for p in pins if p.left), default=0) + max(
            (len(p.name) for p in pins if not p.left), default=0)
        width = max(8 * G, _up(name_w * CHAR_W + 4 * G))
    sig = json.dumps([(p.number, p.name, p.etype, p.left) for p in pins] + [width, height, passive])
    base = re.sub(r"[^A-Za-z0-9_.-]", "_", (model or {}).get("mpn") or part.get("footprint", "X").split(":")[-1])
    lib_name = f"{base}_{uuid.uuid5(uuid.NAMESPACE_OID, sig).hex[:6]}"
    s = Sym(part["ref"], lib_name, pins, width, height, passive, part)
    s.lw = max((len(p.net or "") for p in pins if p.left), default=0) * CHAR_W + (2 * G if nl else 0)
    s.rw = max((len(p.net or "") for p in pins if not p.left), default=0) * CHAR_W + (2 * G if nr else 0)
    s.lw, s.rw = _up(s.lw), _up(s.rw)
    return s


def lib_symbol(s: Sym, nickname: str | None = LIB) -> str:
    name = f"{nickname}:{s.lib_name}" if nickname else s.lib_name
    hide = "(pin_numbers (hide yes)) (pin_names (offset 0) (hide yes))" if s.passive else "(pin_names (offset 0.762))"
    w, h = s.width / 2, s.height / 2
    pins = []
    for i, p in enumerate(s.pins):
        x, y = s.pin_xy(i)
        ang = 0 if p.left else 180
        pins.append(f"(pin {p.etype} line (at {_n(x)} {_n(y)} {ang}) (length {_n(PIN_LEN)}) "
                    f"(name {_q(p.name)} (effects (font (size 1.27 1.27)))) "
                    f"(number {_q(p.number)} (effects (font (size 1.27 1.27)))))")
    props = "".join(
        f"(property {_q(k)} {_q(v)} (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))"
        for k, v in (("Reference", s.part["ref"].rstrip("0123456789") or "U"), ("Value", s.lib_name),
                     ("Footprint", ""), ("Datasheet", ""), ("Description", "")))
    return (f"(symbol {_q(name)} {hide} (exclude_from_sim no) (in_bom yes) (on_board yes) {props}"
            f"(symbol {_q(s.lib_name + '_0_1')} (rectangle (start {_n(-w)} {_n(h)}) (end {_n(w)} {_n(-h)}) "
            f"(stroke (width 0.254) (type default)) (fill (type background))))"
            f"(symbol {_q(s.lib_name + '_1_1')} {' '.join(pins)}))")


FLAG_LIB = (f'(symbol "{LIB}:PWR_FLAG" (power) (pin_numbers (hide yes)) (pin_names (offset 0) (hide yes)) '
            '(exclude_from_sim no) (in_bom no) (on_board no) '
            '(property "Reference" "#FLG" (at 0 1.905 0) (effects (font (size 1.27 1.27)) (hide yes))) '
            '(property "Value" "PWR_FLAG" (at 0 3.81 0) (effects (font (size 1.27 1.27)))) '
            '(property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes))) '
            '(property "Datasheet" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes))) '
            '(property "Description" "Marks a net as powered from outside the drawn circuit" (at 0 0 0) '
            '(effects (font (size 1.27 1.27)) (hide yes))) '
            '(symbol "PWR_FLAG_0_0" (pin power_out line (at 0 0 90) (length 0) '
            '(name "~" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))) '
            '(symbol "PWR_FLAG_0_1" (polyline (pts (xy 0 0) (xy 0 1.27) (xy -1.016 1.905) (xy 0 2.54) '
            '(xy 1.016 1.905) (xy 0 1.27)) (stroke (width 0) (type default)) (fill (type none)))))')


# ---- blocks ---------------------------------------------------------------------------------

@dataclass
class Block:
    name: str
    title: str
    refs: list[str] = field(default_factory=list)


def _rails(design: dict) -> set[str]:
    meta = design.get("nets", {})
    return {n for n, m in meta.items() if m.get("voltage") is not None}


def blocks(design: dict, models: dict) -> list[Block]:
    """Functional blocks: an anchor (IC, module, connector, anything with three or more pads) and
    the parts tied to it by signal nets. Rails and ground do not bind (every part touches them),
    except to place a part that touches nothing else: then the nearest anchor on its rail, by pad
    distance on the board when placed. `"block": "<name>"` on a part overrides all of this."""
    parts = design["parts"]
    rails = _rails(design)
    by_ref = {p["ref"]: p for p in parts}
    explicit: dict[str, list[str]] = {}
    for p in parts:
        if p.get("block"):
            explicit.setdefault(str(p["block"]), []).append(p["ref"])
    free = [p for p in parts if not p.get("block")]
    anchors = [p for p in free if len(p.get("pads", {})) + len(p.get("no_connect", [])) >= 3
               or p["ref"].startswith(("J", "U", "SW", "Y", "BT"))]
    anchors.sort(key=lambda p: natural(p["ref"]))
    owner: dict[str, str] = {p["ref"]: p["ref"] for p in anchors}

    def signal_nets(p):
        return {n for n in p.get("pads", {}).values() if n not in rails}

    rest = [p for p in free if p["ref"] not in owner]

    def by_signal():
        """Follow signal nets out from what is placed (an LED behind its resistor takes two steps)."""
        for _ in range(len(rest) + 1):
            moved = False
            for p in rest:
                if p["ref"] in owner:
                    continue
                sn = signal_nets(p)
                best = None
                for q in parts:
                    if q is p or q["ref"] not in owner:
                        continue
                    shared = len(sn & signal_nets(q))
                    if shared:
                        score = shared * (2 if owner[q["ref"]] == q["ref"] else 1)
                        if best is None or score > best[0]:
                            best = (score, owner[q["ref"]])
                if best:
                    owner[p["ref"]] = best[1]
                    moved = True
            if not moved:
                return

    by_signal()
    for p in rest:  # rail-only parts (decoupling): the anchor nearest on a shared rail
        if p["ref"] in owner:
            continue
        nets = set(p.get("pads", {}).values())
        cands = [a for a in anchors if nets & set(a.get("pads", {}).values()) - {n for n in nets
                 if design.get("nets", {}).get(n, {}).get("voltage") == 0}]
        if not cands:
            continue
        best = None
        for a in cands:
            d = math.inf
            for pad, net in p.get("pads", {}).items():
                for apad, anet in a.get("pads", {}).items():
                    if anet == net and design.get("nets", {}).get(net, {}).get("voltage") != 0:
                        dd, _ = padgeo.pad_distance(p, pad, a, apad)
                        d = min(d, dd if dd is not None else math.inf)
            req = any(q.get("pin") in a.get("pads", {}) and a["pads"][q["pin"]] in nets
                      for q in (models.get(a["ref"]) or {}).get("requires", []) if q.get("kind") == "cap_to_ground")
            key = (0 if req else 1, d, natural(a["ref"]))
            if best is None or key < best[0]:
                best = (key, a["ref"])
        owner[p["ref"]] = best[1]
        by_signal()  # what hangs off this part by a signal net follows it
    out = []
    for a in anchors:
        refs = sorted((r for r, o in owner.items() if o == a["ref"]), key=natural)
        refs.remove(a["ref"])
        refs.insert(0, a["ref"])
        m = models.get(a["ref"]) or {}
        what = a.get("role") or m.get("kind") or ""
        title = f"{a['ref']}  {a.get('mpn') or a.get('value') or ''}" + (f"  ({what})" if what else "")
        out.append(Block(a["ref"], title, refs))
    for name, refs in explicit.items():
        out.append(Block(name, name, sorted(refs, key=natural)))
    loose = sorted((p["ref"] for p in parts if p["ref"] not in owner and not p.get("block")), key=natural)
    if loose:
        out.append(Block("other", "Other parts", loose))
    # tiny blocks with a single anchor and nothing else merge into one "connectors and singles" block
    singles = [b for b in out if len(b.refs) == 1 and b.name not in explicit and b.name != "other"]
    if len(singles) > 3:
        out = [b for b in out if b not in singles] + [Block("singles", "Single parts",
                                                            [r for b in singles for r in b.refs])]
    return out


def power_tree(design: dict, models: dict) -> list[dict]:
    """Each declared rail: what drives it (power outputs, `driven_by`, connector pins) and which
    power inputs it feeds."""
    meta = design.get("nets", {})
    tree = []
    for net, m in meta.items():
        if m.get("voltage") is None:
            continue
        src, loads, ext = [], [], []
        for p in design["parts"]:
            mod = models.get(p["ref"]) or {}
            for pad, n in p.get("pads", {}).items():
                if n != net:
                    continue
                t = (mod.get("pins", {}).get(pad) or {}).get("type")
                if t == "power_out":
                    src.append(f"{p['ref']}.{pad}")
                elif t == "power_in":
                    loads.append(f"{p['ref']}.{pad}")
                elif mod.get("kind") == "connector" or p["ref"].startswith("J"):
                    ext.append(f"{p['ref']}.{pad}")
        if m.get("driven_by"):
            src.append(f"({m['driven_by']})")
        tree.append({"net": net, "voltage": m["voltage"], "sources": src, "external": ext, "loads": loads})
    return tree


# ---- the sheet ------------------------------------------------------------------------------

def _uid(*parts) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "autoeda-schematic/" + "/".join(map(str, parts))))


def flag_nets(design: dict, models: dict) -> list[str]:
    """Nets powered from outside the drawn circuit: KiCad's ERC needs a PWR_FLAG on them, or it
    calls every power input on them undriven. Ground, rails with `driven_by`, and rails a connector
    brings in, unless a power output already drives them (a flag there would be a second driver)."""
    meta = design.get("nets", {})
    driven = set()
    for p in design["parts"]:
        mod = models.get(p["ref"]) or {}
        for pad, n in p.get("pads", {}).items():
            if (mod.get("pins", {}).get(pad) or {}).get("type") == "power_out":
                driven.add(n)
    out = []
    for net, m in meta.items():
        if net in driven:
            continue
        on = [(p, pad) for p in design["parts"] for pad, n in p.get("pads", {}).items() if n == net]
        if not on:
            continue
        external = any((models.get(p["ref"]) or {}).get("kind") == "connector" or p["ref"].startswith(("J", "BT"))
                       for p, _ in on)
        # A connector also carries data. A flag on a signal creates a fictitious
        # power driver and conflicts with real GPIOs in KiCad's ERC.
        supply = m.get("voltage") is not None or any(
            (models.get(p["ref"]) or {}).get("pins", {}).get(pad, {}).get("type") == "power_in"
            for p, pad in on)
        if m.get("voltage") == 0 or m.get("driven_by") or (external and supply):
            out.append(net)
    return sorted(out, key=natural)


def build(design: dict, project: str) -> tuple[str, str, dict]:
    """(schematic text, symbol library text, meta). Meta maps each ref to its symbol uuid."""
    parts = design["parts"]
    models = {p["ref"]: load_model(p.get("mpn", "")) for p in parts}
    syms = {p["ref"]: make_symbol(p, models[p["ref"]]) for p in parts}
    blks = blocks(design, models)
    root = _uid(project, "root")
    items: list[str] = []

    # layout: each block is columns of symbols; blocks fill rows across the page
    margin, gap, title_h = 10 * G, 4 * G, 6 * G
    col_max_h = 80.0
    placed_blocks = []
    for b in blks:
        cols: list[list[Sym]] = [[]]
        h = 0.0
        for i, r in enumerate(b.refs):
            s = syms[r]
            ch = s.cell[1]
            if cols[-1] and (h + ch > max(col_max_h, syms[b.refs[0]].cell[1]) or i == 1 and not syms[b.refs[0]].passive):
                cols.append([])
                h = 0.0
            cols[-1].append(s)
            h += ch
        widths = [max(s.cell[0] for s in c) for c in cols]
        heights = [sum(s.cell[1] for s in c) for c in cols]
        title_w = len(b.title) * 1.9 + 2 * gap   # 2 mm bold text
        placed_blocks.append((b, cols, widths, max(sum(widths) + gap * (len(cols) - 1) + 2 * gap, title_w),
                              max(heights) + title_h + gap))
    page_w = max(400.0, max(bw for *_, bw, _ in placed_blocks) + 2 * margin)
    x, y, row_h = margin, margin, 0.0
    frames = []
    for b, cols, widths, bw, bh in placed_blocks:
        if x + bw > page_w - margin and x > margin:
            x, y, row_h = margin, y + row_h + gap, 0.0
        cx = x + gap
        for c, w in zip(cols, widths):
            cy = y + title_h
            for s in c:
                s.x = _snap(cx + s.lw + PIN_LEN + s.width / 2)
                s.y = _snap(cy + 2 * G + s.height / 2)
                cy += s.cell[1]
            cx += w + gap
        frames.append((b, x, y, x + bw, y + bh))
        x += bw + gap
        row_h = max(row_h, bh)
    flags = flag_nets(design, models)
    fy = y + row_h + gap + title_h
    flag_x = margin + gap
    page_h = fy + (8 * G if flags else 0) + margin + 45
    if flags:
        frames.append((Block("flags", "Power from outside the circuit (PWR_FLAG)"), margin, fy - title_h,
                       max(margin + 40, margin + gap + len(flags) * 20 * G), fy + 6 * G))
        page_h = fy + 6 * G + margin + 45

    for b, x0, y0, x1, y1 in frames:
        items.append(f"(rectangle (start {_n(_snap(x0))} {_n(_snap(y0))}) (end {_n(_snap(x1))} {_n(_snap(y1))}) "
                     f"(stroke (width 0) (type dash)) (fill (type none)) (uuid {_q(_uid(project, 'frame', b.name))}))")
        items.append(f"(text {_q(b.title)} (exclude_from_sim no) (at {_n(_snap(x0 + G))} {_n(_snap(y0 + 3 * G))} 0) "
                     f"(effects (font (size 2 2) (bold yes)) (justify left bottom)) "
                     f"(uuid {_q(_uid(project, 'title', b.name))}))")

    meta = {"root": root, "symbols": {}, "blocks": [asdict(b) for b in blks], "flags": flags}
    for p in parts:
        s = syms[p["ref"]]
        su = _uid(project, "sym", p["ref"])
        meta["symbols"][p["ref"]] = su
        dnp = bool(p.get("dnp"))
        extra = [("MPN", p.get("mpn", "")), ("Manufacturer", p.get("manufacturer", "")), ("LCSC", p.get("lcsc", ""))]
        props = [
            f"(property \"Reference\" {_q(p['ref'])} (at {_n(s.x)} {_n(_snap(s.y - s.height / 2 - G))} 0) "
            f"(effects (font (size 1.27 1.27)) (justify bottom)))",
            f"(property \"Value\" {_q(p.get('value') or p.get('mpn') or s.lib_name)} "
            f"(at {_n(s.x)} {_n(_snap(s.y + s.height / 2 + 2 * G))} 0) (effects (font (size 1.27 1.27))))",
            f"(property \"Footprint\" {_q(p.get('footprint', ''))} (at {_n(s.x)} {_n(s.y)} 0) "
            f"(effects (font (size 1.27 1.27)) (hide yes)))",
            f"(property \"Datasheet\" \"\" (at {_n(s.x)} {_n(s.y)} 0) (effects (font (size 1.27 1.27)) (hide yes)))",
            f"(property \"Description\" \"\" (at {_n(s.x)} {_n(s.y)} 0) "
            f"(effects (font (size 1.27 1.27)) (hide yes)))",
        ] + [f"(property {_q(k)} {_q(v)} (at {_n(s.x)} {_n(s.y)} 0) (effects (font (size 1.27 1.27)) (hide yes)))"
             for k, v in extra if v]
        pin_uuids = " ".join(f"(pin {_q(pn.number)} (uuid {_q(_uid(project, 'pin', p['ref'], pn.number))}))"
                             for pn in s.pins)
        items.append(
            f"(symbol (lib_id {_q(LIB + ':' + s.lib_name)}) (at {_n(s.x)} {_n(s.y)} 0) (unit 1) "
            f"(exclude_from_sim no) (in_bom {'no' if dnp else 'yes'}) (on_board yes) (dnp {'yes' if dnp else 'no'}) "
            f"(uuid {_q(su)}) {' '.join(props)} {pin_uuids} "
            f"(instances (project {_q(project)} (path {_q('/' + root)} (reference {_q(p['ref'])}) (unit 1)))))")
        for i, pn in enumerate(s.pins):
            lx, ly = s.pin_xy(i)
            px, py = _n(s.x + lx), _n(s.y - ly)
            if pn.net:
                ang, just = (180, "right bottom") if pn.left else (0, "left bottom")
                items.append(f"(global_label {_q(pn.net)} (shape passive) (at {px} {py} {ang}) "
                             f"(effects (font (size 1.27 1.27)) "
                             f"(justify {just})) (uuid {_q(_uid(project, 'label', p['ref'], pn.number))}))")
            elif pn.nc or pn.kind == "nc":
                items.append(f"(no_connect (at {px} {py}) (uuid {_q(_uid(project, 'nc', p['ref'], pn.number))}))")
    for i, net in enumerate(flags):
        fx, fy2 = _snap(flag_x + i * 20 * G), _snap(fy + 4 * G)
        ref = f"#FLG{i + 1:02d}"
        items.append(
            f"(symbol (lib_id \"{LIB}:PWR_FLAG\") (at {_n(fx)} {_n(fy2)} 0) (unit 1) (exclude_from_sim no) "
            f"(in_bom no) (on_board no) (dnp no) (uuid {_q(_uid(project, 'flag', net))}) "
            f"(property \"Reference\" {_q(ref)} (at {_n(fx)} {_n(fy2 - 2 * G)} 0) (effects (font (size 1.27 1.27)) (hide yes))) "
            f"(property \"Value\" \"PWR_FLAG\" (at {_n(fx)} {_n(fy2 - 3 * G)} 0) (effects (font (size 1.27 1.27)))) "
            f"(property \"Footprint\" \"\" (at {_n(fx)} {_n(fy2)} 0) (effects (font (size 1.27 1.27)) (hide yes))) "
            f"(property \"Datasheet\" \"\" (at {_n(fx)} {_n(fy2)} 0) (effects (font (size 1.27 1.27)) (hide yes))) "
            f"(pin \"1\" (uuid {_q(_uid(project, 'flagpin', net))})) "
            f"(instances (project {_q(project)} (path {_q('/' + root)} (reference {_q(ref)}) (unit 1)))))")
        items.append(f"(global_label {_q(net)} (shape passive) (at {_n(fx)} {_n(fy2)} 0) "
                     f"(effects (font (size 1.27 1.27)) "
                     f"(justify left bottom)) (uuid {_q(_uid(project, 'flaglabel', net))}))")

    uniq = {}
    for s in syms.values():
        uniq.setdefault(s.lib_name, s)
    lib_syms = [lib_symbol(s) for s in uniq.values()] + [FLAG_LIB]
    w, h = _up(page_w, 10), _up(page_h, 10)
    date = datetime.now(timezone.utc).date().isoformat()
    text = (f"(kicad_sch (version {SCH_VERSION}) (generator \"autoeda\") (generator_version \"{SCHEMA}\") "
            f"(uuid {_q(root)}) (paper \"User\" {_n(w)} {_n(h)}) "
            f"(title_block (title {_q(design.get('title') or design.get('name') or project)}) (date {_q(date)}) "
            f"(comment 1 \"Generated from design.json by autoeda.schematic: edit the design, not this file\")) "
            f"(lib_symbols {' '.join(lib_syms)}) {' '.join(items)} "
            f"(sheet_instances (path \"/\" (page \"1\"))) (embedded_fonts no))")
    lib_text = (f"(kicad_symbol_lib (version {SCH_VERSION}) (generator \"autoeda\") (generator_version \"{SCHEMA}\") "
                + " ".join(lib_symbol(s, None) for s in uniq.values())
                + " " + FLAG_LIB.replace(f'"{LIB}:PWR_FLAG"', '"PWR_FLAG"', 1) + ")")
    meta["page_mm"] = [w, h]
    return _pretty(text), _pretty(lib_text), meta


_TOK = re.compile(r'\(|\)|"(?:[^"\\]|\\.)*"|[^\s()]+')


def _tree(text: str) -> list:
    """Nested lists of raw tokens (strings keep their quotes)."""
    stack: list[list] = [[]]
    for tok in _TOK.findall(text):
        if tok == "(":
            stack.append([])
        elif tok == ")":
            done = stack.pop()
            stack[-1].append(done)
        else:
            stack[-1].append(tok)
    return stack[0][0]


def _pretty(text: str) -> str:
    """Indent an s-expression, short nodes on one line (KiCad does not need it; people and diffs do)."""
    def inline(node):
        return "(" + " ".join(inline(c) if isinstance(c, list) else c for c in node) + ")"

    def fmt(node, depth):
        pad = "\t" * depth
        one = inline(node)
        if depth >= 2 and len(one) <= 100 or all(not isinstance(c, list) for c in node):
            return pad + one
        head = [c for c in node if not isinstance(c, list)]
        lines = [pad + "(" + " ".join(head)]
        lines += [fmt(c, depth + 1) for c in node if isinstance(c, list)]
        return "\n".join(lines) + "\n" + pad + ")"

    return fmt(_tree(text), 0) + "\n"


def write(design: dict, out_dir: Path, project: str) -> dict:
    """Write the schematic project to `out_dir`; returns paths and the build meta."""
    out_dir.mkdir(parents=True, exist_ok=True)
    sch_text, lib_text, meta = build(design, project)
    sch = out_dir / f"{project}.kicad_sch"
    sch.write_bytes(sch_text.encode("utf-8"))
    (out_dir / f"{LIB}.kicad_sym").write_bytes(lib_text.encode("utf-8"))
    (out_dir / "sym-lib-table").write_bytes(
        f'(sym_lib_table\n\t(version 7)\n\t(lib (name "{LIB}") (type "KiCad") (uri "${{KIPRJMOD}}/{LIB}.kicad_sym") '
        f'(options "") (descr "generated by autoeda.schematic"))\n)\n'.encode("utf-8"))
    # our own footprints (AutoEDA:<name>) are in no global table; name them for this project
    from autoeda.kicad.paths import LOCAL_FOOTPRINTS
    libs = sorted(d for d in LOCAL_FOOTPRINTS.glob("*.pretty") if d.is_dir())
    (out_dir / "fp-lib-table").write_bytes(
        ("(fp_lib_table\n\t(version 7)\n" + "".join(
            f'\t(lib (name "{d.stem}") (type "KiCad") (uri "{d.as_posix()}") (options "") (descr "AutoEDA"))\n'
            for d in libs) + ")\n").encode("utf-8"))
    pro = out_dir / f"{project}.kicad_pro"
    if not pro.exists():
        pro.write_bytes(json.dumps({"meta": {"filename": pro.name, "version": 3}}, indent=2).encode("utf-8"))
    (out_dir / "schematic_meta.json").write_bytes(json.dumps(meta, indent=1).encode("utf-8"))
    return {"schematic": sch, "library": out_dir / f"{LIB}.kicad_sym", "project": pro, "meta": meta}


# ---- kicad-cli ------------------------------------------------------------------------------

class ToolUnavailable(RuntimeError):
    pass


def _cli(args: list[str], timeout: int = TIMEOUT_S) -> subprocess.CompletedProcess:
    from autoeda.kicad.paths import kicad_cli
    try:
        exe = kicad_cli()
    except FileNotFoundError as e:
        raise ToolUnavailable(str(e)) from e
    if not exe.exists():
        raise ToolUnavailable(f"{exe} not found")
    try:
        return subprocess.run([str(exe), *args], capture_output=True, text=True, timeout=timeout,
                              encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired as e:
        raise ToolUnavailable(f"kicad-cli {' '.join(args[:2])} timed out after {timeout} s") from e
    except OSError as e:
        raise ToolUnavailable(f"kicad-cli could not start: {e}") from e


def _fresh_report(path: Path, proc: subprocess.CompletedProcess, ok_codes=(0,)) -> dict:
    """The JSON report a kicad-cli run just wrote. Raises ToolUnavailable for a failed run, a
    missing report or one that is not JSON (an old report is deleted before each run)."""
    if proc.returncode not in ok_codes:
        raise ToolUnavailable(f"kicad-cli exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()[-400:]}")
    if not path.exists():
        raise ToolUnavailable(f"kicad-cli wrote no report ({path.name})")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ToolUnavailable(f"{path.name} is not valid JSON: {e}") from e


# ERC types that come from how this tool writes files, not from the circuit
ERC_TOOLING = {"lib_symbol_issues", "lib_symbol_mismatch", "footprint_link_issues", "endpoint_off_grid",
               "simulation_model_issue", "unresolved_variable"}


def erc(sch: Path) -> dict:
    report = sch.parent / "erc.json"
    report.unlink(missing_ok=True)
    proc = _cli(["sch", "erc", "--format", "json", "--units", "mm", "--severity-all", "-o", str(report), str(sch)])
    data = _fresh_report(report, proc, ok_codes=(0, 5))
    found, tooling = [], []
    for sheet in data.get("sheets", []):
        for v in sheet.get("violations", []):
            item = {"type": v.get("type"), "severity": v.get("severity"), "description": v.get("description"),
                    "items": [i.get("description") for i in v.get("items", [])]}
            (tooling if v.get("type") in ERC_TOOLING else found).append(item)
    if "sheets" not in data:
        raise ToolUnavailable("ERC report has no 'sheets' (unexpected schema)")
    return {"report": str(report), "violations": found, "tooling": tooling,
            "errors": sum(v["severity"] == "error" for v in found),
            "warnings": sum(v["severity"] == "warning" for v in found)}


def _strip(name: str) -> str:
    name = name[1:-1] if name.startswith('"') else name
    return name[1:] if name.startswith("/") and "/" not in name[1:] else name


def sch_netlist(sch: Path) -> dict[str, dict[str, str]]:
    """ref -> {pad: net} as KiCad reads the generated schematic (kicad-cli sch export netlist).
    Pins KiCad leaves unconnected come back as "unconnected-..." nets and are left out."""
    net = sch.with_suffix(".net")
    net.unlink(missing_ok=True)
    proc = _cli(["sch", "export", "netlist", "--format", "kicadsexpr", "-o", str(net), str(sch)])
    if proc.returncode != 0 or not net.exists():
        raise ToolUnavailable(f"netlist export failed: {(proc.stderr or proc.stdout).strip()[-400:]}")
    tree = _tree(net.read_text(encoding="utf-8"))
    out: dict[str, dict[str, str]] = {}
    for node in tree[1:]:
        if isinstance(node, list) and node and node[0] == "components":
            for comp in node[1:]:
                for c in comp[1:]:
                    if isinstance(c, list) and c[0] == "ref":
                        out.setdefault(_strip(c[1]), {})
        if isinstance(node, list) and node and node[0] == "nets":
            for n in node[1:]:
                name = next((_strip(c[1]) for c in n[1:] if isinstance(c, list) and c[0] == "name"), "")
                if name.startswith("unconnected-"):
                    continue
                for c in n[1:]:
                    if isinstance(c, list) and c[0] == "node":
                        ref = next(_strip(x[1]) for x in c[1:] if isinstance(x, list) and x[0] == "ref")
                        pin = next(_strip(x[1]) for x in c[1:] if isinstance(x, list) and x[0] == "pin")
                        out.setdefault(ref, {})[pin] = name
    return out


def netlist_findings(design: dict, got: dict[str, dict[str, str]]) -> list[Finding]:
    """The schematic as KiCad reads it must carry exactly the design's connections: anything else
    is a fault in this generator, and the drawing would mislead a reviewer."""
    f = []
    for p in design["parts"]:
        ref = p["ref"]
        have = {k: v for k, v in got.get(ref, {}).items()}
        if ref not in got:
            f.append(Finding("error", "schematic", f"{ref} is missing from the schematic netlist", [ref]))
            continue
        for pad, net in p.get("pads", {}).items():
            if have.get(pad) != net:
                f.append(Finding("error", "schematic", f"{ref}.{pad} is on {net} in the design but "
                                                       f"{have.get(pad) or 'unconnected'} in the schematic", [ref]))
        for pad in set(have) - set(p.get("pads", {})):
            f.append(Finding("error", "schematic", f"{ref}.{pad} is on {have[pad]} in the schematic but not wired "
                                                   f"in the design", [ref]))
    refs = {p["ref"] for p in design["parts"]}
    for ref in sorted(set(got) - refs, key=natural):
        if not ref.startswith("#"):
            f.append(Finding("error", "schematic", f"{ref} is in the schematic but not in the design", [ref]))
    return f


# ---- the board ------------------------------------------------------------------------------

POS_TOL_MM = 0.05


def pcb_findings(design: dict, pcb: Path) -> tuple[list[Finding], dict]:
    """The built board against the design, pad for pad: every part present with its footprint,
    side and position; every pad on the design's net; every no-connect pad on no net; nothing on
    the board that the design does not have (the placer's mounting holes excepted)."""
    f: list[Finding] = []
    board = {fp["ref"]: fp for fp in padgeo.pcb_footprints(pcb)}
    checked_pads = 0
    for p in design["parts"]:
        ref = p["ref"]
        fp = board.get(ref)
        if fp is None:
            f.append(Finding("error", "pcb", f"{ref} is in the design but not on the board", [ref]))
            continue
        if p.get("footprint") and fp["lib_id"] != p["footprint"]:
            f.append(Finding("error", "pcb", f"{ref} uses {fp['lib_id']} on the board, {p['footprint']} in the design",
                             [ref]))
        side = "bottom" if padgeo.is_bottom(p) else "top"
        if fp["side"] != side:
            f.append(Finding("error", "pcb", f"{ref} is on the {fp['side']} of the board, the design puts it on the "
                                             f"{side}", [ref]))
        by_num: dict[str, list[dict]] = {}
        for pad in fp["pads"]:
            by_num.setdefault(pad["number"], []).append(pad)
        for num, net in p.get("pads", {}).items():
            got = {x["net"] for x in by_num.get(num, [])}
            checked_pads += 1
            if not by_num.get(num):
                f.append(Finding("error", "pcb", f"{ref}.{num} ({net}) has no pad on the board", [ref]))
            elif got != {net}:
                f.append(Finding("error", "pcb", f"{ref}.{num} is on {', '.join(sorted(got)) or 'no net'} on the board, "
                                                 f"{net} in the design", [ref]))
        wired = set(p.get("pads", {}))
        for num, pads in by_num.items():
            if not num or num in wired:
                continue
            nets = {x["net"] for x in pads if x["net"] and not x["net"].startswith("unconnected-")}
            if nets:
                why = "marked no_connect" if num in p.get("no_connect", []) else "not wired"
                f.append(Finding("error", "pcb", f"{ref}.{num} is {why} in the design but on {', '.join(sorted(nets))} "
                                                 f"on the board", [ref]))
        if "at_mm" in p:
            dx = math.hypot(fp["at"][0] - p["at_mm"][0], fp["at"][1] - p["at_mm"][1])
            worst = 0.0
            for num, pads in by_num.items():
                want = padgeo.pad_points(p, num) if num else None
                if want:
                    for x in pads:
                        worst = max(worst, min(math.hypot(x["xy"][0] - a, x["xy"][1] - b) for a, b in want))
            if dx > POS_TOL_MM or worst > POS_TOL_MM:
                f.append(Finding("error", "pcb", f"{ref} on the board is {dx:.2f} mm from the design's position, pads up to "
                                                 f"{worst:.2f} mm off (rotation or side differs)", [ref]))
    refs = {p["ref"] for p in design["parts"]}
    extra = sorted((r for r in board if r not in refs), key=natural)
    holes = [r for r in extra if board[r]["lib_id"].startswith("MountingHole:")]
    for r in extra:
        if r not in holes:
            f.append(Finding("error", "pcb", f"{r} ({board[r]['lib_id']}) is on the board but not in the design", [r]))
    return f, {"footprints": len(board), "pads_compared": checked_pads, "mounting_holes": holes}


PARITY_FAIL = {"missing_footprint", "extra_footprint", "duplicate_footprints", "net_conflict",
               "footprint_symbol_mismatch", "footprint_filters_mismatch"}


def link_board(pcb_text: str, project: str, symbols: dict[str, str]) -> str:
    """The board text with each footprint linked to its schematic symbol (path, sheet), which the
    compiler does not write; KiCad's parity check matches symbols to footprints by these links."""
    out = []
    pos = 0
    for m in re.finditer(r'\n(\t*)\(footprint "', pcb_text):
        start = m.start()
        end = pcb_text.find('(property "Reference" ', start)
        nxt = pcb_text.find("\n\t(footprint ", start + 1)
        if end < 0 or (0 <= nxt < end):
            continue
        ref = re.match(r'\(property "Reference" "((?:[^"\\]|\\.)*)"', pcb_text[end:]).group(1)
        uid = symbols.get(ref)
        if not uid:
            continue
        body = pcb_text[pos:end]
        if re.search(r'\(path "', pcb_text[start:end]):
            continue
        indent = m.group(1) + "\t"
        out.append(body)
        out.append(f'(path "/{uid}")\n{indent}(sheetname "/")\n{indent}(sheetfile "{project}.kicad_sch")\n{indent}')
        pos = end
    out.append(pcb_text[pos:])
    return "".join(out)


def kicad_parity(sch: Path, pcb: Path, out_dir: Path, project: str, symbols: dict[str, str]) -> dict:
    """KiCad's own schematic parity (`kicad-cli pcb drc --schematic-parity`) on a linked copy of
    the board beside a copy of the schematic. Only the parity section is read; the board's DRC is
    another check's business."""
    d = out_dir / "parity"
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    for src in sch.parent.iterdir():
        if src.suffix in (".kicad_sch", ".kicad_sym") or src.name in ("sym-lib-table", "fp-lib-table"):
            shutil.copy2(src, d / src.name)
    pro = pcb.with_suffix(".kicad_pro")
    if pro.exists():
        shutil.copy2(pro, d / f"{project}.kicad_pro")
    else:
        shutil.copy2(sch.with_suffix(".kicad_pro"), d / f"{project}.kicad_pro")
    for extra in (".kicad_dru",):
        if pcb.with_suffix(extra).exists():
            shutil.copy2(pcb.with_suffix(extra), d / f"{project}{extra}")
    board = d / f"{project}.kicad_pcb"
    board.write_bytes(link_board(pcb.read_text(encoding="utf-8"), project, symbols).encode("utf-8"))
    report = d / "parity.json"
    proc = _cli(["pcb", "drc", "--schematic-parity", "--format", "json", "--units", "mm", "--severity-all",
                 "-o", str(report), str(board)])
    data = _fresh_report(report, proc, ok_codes=(0, 5))
    if "schematic_parity" not in data:
        raise ToolUnavailable("DRC report has no 'schematic_parity' section (parity not run)")
    items = [{"type": v.get("type"), "severity": v.get("severity"), "description": v.get("description"),
              "items": [i.get("description") for i in v.get("items", [])]} for v in data["schematic_parity"]]
    return {"report": str(report), "violations": items,
            "failing": [v for v in items if v["type"] in PARITY_FAIL and not _hole(v) and not _nc(v)]}


def _nc(v: dict) -> bool:
    """KiCad names an unconnected schematic pin's net "unconnected-(...)" and then reports the
    board pad that rightly has no net as a conflict. Not a mismatch (pcb_parity checks those pads)."""
    return (v["type"] == "net_conflict" and "missing net given by schematic (unconnected-" in (v["description"] or "")
            and all("<no net>" in (i or "") for i in v["items"]))


def _hole(v: dict) -> bool:
    """A mounting hole the placer adds (H1..H4) has no symbol; that extra footprint is expected."""
    return v["type"] == "extra_footprint" and all(re.search(r"\bH\d+\b", i or "") for i in v["items"] or [""])


# ---- pictures and reports -------------------------------------------------------------------

def render(sch: Path) -> dict:
    """PDF from kicad-cli, PNG from the PDF (PyMuPDF), for review in chat."""
    pdf = sch.with_suffix(".pdf")
    pdf.unlink(missing_ok=True)
    proc = _cli(["sch", "export", "pdf", "-o", str(pdf), str(sch)])
    if proc.returncode != 0 or not pdf.exists():
        raise ToolUnavailable(f"PDF export failed: {(proc.stderr or proc.stdout).strip()[-300:]}")
    out = {"pdf": str(pdf)}
    try:
        try:
            import pymupdf as fitz
        except ImportError:
            import fitz  # PyMuPDF before 1.24
        doc = fitz.open(pdf)
        page = doc[0]
        zoom = min(4.0, 3000 / max(page.rect.width, 1))
        png = sch.with_suffix(".png")
        page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False).save(png)
        out["png"] = str(png)
    except Exception as e:  # noqa: BLE001  a picture is a convenience, the PDF is the deliverable
        out["png_error"] = str(e)
    return out


def markdown(result: dict, design: dict, meta: dict, tree: list[dict]) -> str:
    by_ref = {p["ref"]: p for p in design["parts"]}
    lines = [f"# Schematic: {design.get('title') or design.get('name')}", "",
             f"Status **{result['status']}**. Generated {result['generated']} from `design.json`; "
             f"edit the design, not the schematic.", ""]
    lines += ["## Checks", "", "| Check | Status | Note |", "| --- | --- | --- |"]
    for k, v in result["checks"].items():
        lines.append(f"| {k} | {v['status']} | {v.get('note', '')} |")
    lines += ["", "## Power tree", ""]
    for r in tree:
        src = ", ".join(r["sources"] + r["external"]) or "**nothing**"
        lines.append(f"- **{r['net']}** ({r['voltage']} V) from {src}; feeds {', '.join(r['loads']) or 'no power input'}")
    lines += ["", "## Blocks", ""]
    for b in meta["blocks"]:
        lines.append(f"### {b['title']}")
        lines.append("")
        for r in b["refs"]:
            p = by_ref[r]
            nets = sorted(set(p.get("pads", {}).values()), key=natural)
            lines.append(f"- {r} {p.get('value') or p.get('mpn') or ''} {('- ' + p['role']) if p.get('role') else ''}"
                         f" [{', '.join(nets)}]")
        lines.append("")
    bad = [x for x in result["findings"] if x["severity"] in ("error", "warning")]
    lines += ["## Findings", ""] + ([f"- {x['severity']} [{x['check']}] {', '.join(x['refs'])}: {x['message']}"
                                     for x in bad] or ["None."])
    return "\n".join(lines) + "\n"


# ---- run ------------------------------------------------------------------------------------

def _status(errors: int, ran: bool = True, unverified_note: str | None = None) -> str:
    if errors:
        return "failed"
    if not ran or unverified_note:
        return "unverified"
    return "passed"


def run(design_path: Path, pcb: Path | None = None, *, render_png: bool = True) -> dict:
    """Generate the schematic, run ERC and every parity check that applies, and report.

    `pcb`: the built board to compare; by default `<design dir>/out/<name>.kicad_pcb` when it
    exists. Without a board the PCB checks are listed under `not_checked`, and do not make the
    result unverified: the schematic stage stands on its own before layout."""
    design_path = Path(design_path)
    design = json.loads(design_path.read_text(encoding="utf-8"))
    project = design.get("name") or design_path.parent.name
    out_dir = design_path.parent / "out" / "schematic"
    findings: list[Finding] = []
    checks: dict[str, dict] = {}
    evidence: dict = {"design": str(design_path)}
    not_checked: list[str] = []

    # 1. the design's own electrical checks and the spec's assertions
    try:
        assertions = intent_mod.load(design_path, design)
        intent_err = None
    except ValueError as e:
        assertions, intent_err = None, str(e)
    dc = [x for x in design_check(design, None, assertions) if x.check in ELECTRICAL]
    if intent_err:
        dc.append(Finding("error", "intent", f"intent assertions unreadable: {intent_err}"))
    findings += dc
    elec = [x for x in dc if x.check != "intent"]
    checks["design"] = {"status": _status(sum(x.severity == "error" for x in elec)),
                        "note": f"{sum(x.severity == 'error' for x in elec)} errors, "
                                f"{sum(x.severity == 'warning' for x in elec)} warnings"}
    unmodelled = [x.refs[0] for x in elec if x.check == "models" and x.message.startswith("no pin model")]
    if unmodelled and checks["design"]["status"] == "passed":
        checks["design"] = {"status": "unverified", "note": f"no pin model for {', '.join(unmodelled)}"}
    ia = (assertions or {}).get("assertions", [])
    cov = intent_mod.coverage(design, ia) if ia else {"assertions": 0}
    ierr = sum(x.severity == "error" for x in dc if x.check == "intent")
    gaps = None if ia else "no intent assertions (intent.json)"
    if ia and cov.get("rails_without_assertion"):
        gaps = f"rails with no assertion: {', '.join(cov['rails_without_assertion'])}"
    checks["intent"] = {"status": _status(ierr, True, gaps),
                        "note": gaps or f"{len(ia)} assertions, {ierr} broken"}
    if assertions and assertions.get("file"):
        evidence["intent"] = assertions["file"]

    # 2. the schematic
    try:
        w = write(design, out_dir, project)
    except Exception as e:  # noqa: BLE001  a generator crash is reported, not raised
        checks["schematic"] = {"status": "failed", "note": f"generator failed: {e}"}
        return _finish(design_path, design, out_dir, findings, checks, evidence, not_checked, None, None)
    sch = w["schematic"]
    meta = w["meta"]
    evidence["schematic"] = str(sch)
    evidence["blocks"] = [{"title": b["title"], "refs": b["refs"]} for b in meta["blocks"]]
    try:
        got = sch_netlist(sch)
        nf = netlist_findings(design, got)
        findings += nf
        evidence["netlist"] = str(sch.with_suffix(".net"))
        checks["schematic"] = {"status": _status(len(nf)), "note": f"{len(design['parts'])} parts, "
                               f"{len(meta['blocks'])} blocks, netlist {'matches' if not nf else 'differs from'} the design"}
    except ToolUnavailable as e:
        checks["schematic"] = {"status": "unverified", "note": f"written, but KiCad could not read it back: {e}"}

    try:
        e = erc(sch)
        for v in e["violations"]:
            sev = "error" if v["severity"] == "error" else "warning"
            findings.append(Finding(sev, "erc", f"{v['type']}: {v['description']} ({'; '.join(filter(None, v['items']))})",
                                    _refs_in(v["items"])))
        checks["erc"] = {"status": _status(e["errors"]),
                         "note": f"{e['errors']} errors, {e['warnings']} warnings"
                                 + (f", {len(e['tooling'])} tooling notices ignored" if e["tooling"] else "")}
        evidence["erc"] = e["report"]
        evidence["erc_tooling_ignored"] = sorted({v["type"] for v in e["tooling"]})
    except ToolUnavailable as ex:
        checks["erc"] = {"status": "unverified", "note": str(ex)}

    # 3. the board
    if pcb is None:
        cand = design_path.parent / "out" / f"{project}.kicad_pcb"
        pcb = cand if cand.exists() else None
    if pcb is None or not Path(pcb).exists():
        if pcb is not None:
            checks["pcb_parity"] = {"status": "failed", "note": f"{pcb} does not exist"}
        else:
            not_checked += ["pcb_parity", "kicad_parity"]
    else:
        pcb = Path(pcb)
        evidence["pcb"] = str(pcb)
        try:
            pf, info = pcb_findings(design, pcb)
            findings += pf
            checks["pcb_parity"] = {"status": _status(len(pf)),
                                    "note": f"{info['pads_compared']} pads compared, {len(pf)} mismatches"
                                            + (f"; mounting holes {', '.join(info['mounting_holes'])}"
                                               if info["mounting_holes"] else "")}
        except Exception as ex:  # noqa: BLE001  an unreadable board is an unverified check
            checks["pcb_parity"] = {"status": "unverified", "note": f"board unreadable: {ex}"}
        try:
            kp = kicad_parity(sch, pcb, out_dir, project, meta["symbols"])
            for v in kp["violations"]:
                sev = "error" if v in kp["failing"] else "info" if _nc(v) or _hole(v) else "warning"
                findings.append(Finding(sev, "kicad_parity", f"{v['type']}: {v['description']} "
                                                             f"({'; '.join(filter(None, v['items']))})",
                                        _refs_in(v["items"])))
            checks["kicad_parity"] = {"status": _status(len(kp["failing"])),
                                      "note": f"{len(kp['violations'])} parity items, {len(kp['failing'])} failing"}
            evidence["kicad_parity"] = kp["report"]
        except ToolUnavailable as ex:
            checks["kicad_parity"] = {"status": "unverified", "note": str(ex)}

    pictures = None
    if render_png:
        try:
            pictures = render(sch)
            evidence.update(pictures)
        except ToolUnavailable as ex:
            evidence["render_error"] = str(ex)
    return _finish(design_path, design, out_dir, findings, checks, evidence, not_checked, meta, cov)


def _refs_in(texts: list) -> list[str]:
    refs = set()
    for t in texts or []:
        for m in re.finditer(r"\b(?:Symbol|Footprint|Pin)?\s*([A-Z]{1,3}\d+)\b", t or ""):
            refs.add(m.group(1))
    return sorted(refs, key=natural)


def _finish(design_path, design, out_dir, findings, checks, evidence, not_checked, meta, cov) -> dict:
    states = [c["status"] for c in checks.values()]
    status = "failed" if "failed" in states else "unverified" if "unverified" in states else "passed"
    order = {"error": 0, "warning": 1, "info": 2}
    result = {
        "schema": SCHEMA,
        "stage": "schematic",
        "status": status,
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "checks": checks,
        "not_checked": not_checked,
        "findings": [asdict(x) for x in sorted(findings, key=lambda x: order.get(x.severity, 3))],
        "evidence": evidence,
        "coverage": cov or {},
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    if meta is not None:
        models = {p["ref"]: load_model(p.get("mpn", "")) for p in design["parts"]}
        tree = power_tree(design, models)
        result["power_tree"] = tree
        md = out_dir / "schematic.md"
        md.write_bytes(markdown(result, design, meta, tree).encode("utf-8"))
        evidence["summary"] = str(md)
    rep = out_dir / "report.json"
    evidence["report"] = str(rep)
    rep.write_bytes(json.dumps(result, indent=1, ensure_ascii=False).encode("utf-8"))
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("design", type=Path)
    ap.add_argument("--pcb", type=Path, default=None)
    ap.add_argument("--no-render", action="store_true")
    ap.add_argument("--json", action="store_true", help="print the whole result, not a summary")
    a = ap.parse_args()
    r = run(a.design, a.pcb, render_png=not a.no_render)
    if a.json:
        print(json.dumps(r, indent=1, ensure_ascii=False))
    else:
        print(f"status: {r['status']}")
        for k, v in r["checks"].items():
            print(f"  {k:13} {v['status']:10} {v.get('note', '')}")
        if r["not_checked"]:
            print(f"  not checked: {', '.join(r['not_checked'])}")
        for x in r["findings"]:
            if x["severity"] == "error":
                print(f"  error [{x['check']}] {', '.join(x['refs'])}: {x['message']}")
        print(f"report: {r['evidence'].get('report')}")
    return {"passed": 0, "unverified": 2, "failed": 1}[r["status"]]


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
