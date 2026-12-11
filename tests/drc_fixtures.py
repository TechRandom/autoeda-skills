"""Small hand-written KiCad 10 boards for DRC and release tests (real kicad-cli, no pcbnew).

Every board is a 20 x 10 mm rectangle at (100, 100). Tracks and vias are placed on nets that have no
pads, so they dangle (a warning) but never leave open connections; parts carry one net per pad.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest


def kicad_available() -> bool:
    try:
        from autoeda.kicad.paths import kicad_cli
        return kicad_cli().exists()
    except FileNotFoundError:
        return False


needs_kicad = pytest.mark.skipif(not kicad_available(), reason="KiCad 10 kicad-cli not installed")


def _u() -> str:
    return str(uuid.uuid4())


def segment(x1, y1, x2, y2, width, net, layer="F.Cu", uid=None) -> str:
    return (f'\t(segment (start {x1} {y1}) (end {x2} {y2}) (width {width}) (layer "{layer}") '
            f'(net "{net}") (uuid "{uid or _u()}"))\n')


def via(x, y, size, drill, net, uid=None) -> str:
    return (f'\t(via (at {x} {y}) (size {size}) (drill {drill}) (layers "F.Cu" "B.Cu") '
            f'(net "{net}") (uuid "{uid or _u()}"))\n')


def resistor(ref, x, y, rot=0, side="top", nets=("N1", "N2"), value="1k") -> str:
    """An 0603 resistor (KiCad's land pattern) with a net per pad."""
    cu, mask, paste, silk, fab = (("B.Cu", "B.Mask", "B.Paste", "B.SilkS", "B.Fab") if side == "bottom"
                                  else ("F.Cu", "F.Mask", "F.Paste", "F.SilkS", "F.Fab"))
    mirror = " (justify mirror)" if side == "bottom" else ""
    pads = "".join(
        f'\t\t(pad "{n}" smd roundrect (at {dx} 0 {rot}) (size 0.8 0.95) (layers "{cu}" "{mask}" "{paste}") '
        f'(roundrect_rratio 0.25) (net "{net}") (uuid "{_u()}"))\n'
        for n, dx, net in (("1", -0.825, nets[0]), ("2", 0.825, nets[1])))
    return (f'\t(footprint "Resistor_SMD:R_0603_1608Metric"\n'
            f'\t\t(layer "{cu}") (uuid "{_u()}") (at {x} {y} {rot})\n'
            f'\t\t(property "Reference" "{ref}" (at 0 -1.6 {rot}) (layer "{silk}") (uuid "{_u()}") '
            f'(effects (font (size 1 1) (thickness 0.15)){mirror}))\n'
            f'\t\t(property "Value" "{value}" (at 0 1.6 {rot}) (layer "{fab}") (uuid "{_u()}") '
            f'(effects (font (size 1 1) (thickness 0.15)){mirror}))\n'
            f'\t\t(attr smd)\n{pads}\t)\n')


def board_text(copper: int = 2, items: str = "", version: int = 20260206) -> str:
    inner = "".join(f'\t\t({2 * k + 2} "In{k}.Cu" signal)\n' for k in range(1, copper - 1))
    return (f'(kicad_pcb\n\t(version {version})\n\t(generator "autoeda_test")\n\t(generator_version "10.0")\n'
            '\t(general (thickness 1.6) (legacy_teardrops no))\n\t(paper "A4")\n\t(layers\n'
            '\t\t(0 "F.Cu" signal)\n' + inner + '\t\t(2 "B.Cu" signal)\n'
            '\t\t(13 "F.Paste" user)\n\t\t(15 "B.Paste" user)\n'
            '\t\t(5 "F.SilkS" user "F.Silkscreen")\n\t\t(7 "B.SilkS" user "B.Silkscreen")\n'
            '\t\t(1 "F.Mask" user)\n\t\t(3 "B.Mask" user)\n\t\t(25 "Edge.Cuts" user)\n'
            '\t\t(35 "F.Fab" user)\n\t\t(33 "B.Fab" user)\n\t)\n'
            '\t(setup (pad_to_mask_clearance 0))\n'
            '\t(gr_rect (start 100 100) (end 120 110) (stroke (width 0.1) (type default)) (fill no) '
            f'(layer "Edge.Cuts") (uuid "{_u()}"))\n' + items + ')\n')


def project_text(stem: str, *, track=0.1, clearance=0.1, edge=0.2, annular=0.05, hole=0.05, via_d=0.2,
                 hole_to_hole=0.25, classes=(), severities=None, exclusions=None) -> str:
    rules = {"min_clearance": clearance, "min_track_width": track, "min_copper_edge_clearance": edge,
             "min_via_annular_width": annular, "min_through_hole_diameter": hole, "min_via_diameter": via_d,
             "min_hole_to_hole": hole_to_hole, "min_hole_clearance": 0.1, "min_resolved_spokes": 1}
    default = {"name": "Default", "clearance": clearance, "track_width": 0.2, "via_diameter": 0.6,
               "via_drill": 0.3, "priority": 2147483647}
    cls, pats = [default], []
    for k, (name, clr, nets) in enumerate(classes):
        cls.append(default | {"name": name, "clearance": clr, "priority": k})
        pats += [{"netclass": name, "pattern": n} for n in nets]
    ds: dict = {"rules": rules}
    if severities:
        ds["rule_severities"] = severities
    if exclusions:
        ds["drc_exclusions"] = exclusions
    return json.dumps({"board": {"design_settings": ds}, "meta": {"filename": f"{stem}.kicad_pro", "version": 3},
                       "net_settings": {"classes": cls, "meta": {"version": 4}, "netclass_assignments": None,
                                        "netclass_patterns": pats}}, indent=2)


def write_board(folder: Path, stem: str = "fx", *, copper: int = 2, items: str = "", project: str | None = "",
                **pro) -> Path:
    """Write <stem>.kicad_pcb (+ .kicad_pro unless project=None) into `folder`; return the board path."""
    folder.mkdir(parents=True, exist_ok=True)
    pcb = folder / f"{stem}.kicad_pcb"
    pcb.write_text(board_text(copper, items), encoding="utf-8")
    if project is not None:
        (folder / f"{stem}.kicad_pro").write_text(project or project_text(stem, **pro), encoding="utf-8")
    return pcb
