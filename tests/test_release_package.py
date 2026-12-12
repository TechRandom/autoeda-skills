"""Release packaging (autoeda.fab.jlc.build_release) and its cross-checks (autoeda.fab.release_check).

Unit tests use synthetic boards and files; needs_kicad tests build real packages from hand-written
boards (tests/drc_fixtures.py) in pytest's temporary folder, and from a copy of the USB-LDO spike
when its generated board is present.
"""

from __future__ import annotations

import csv
import json
import shutil
import sys
import zipfile
from pathlib import Path

import pytest

from autoeda.fab import release_check as rc
from autoeda.fab.jlc import build_release, cpl_rotation, gerber_layers
from autoeda.fab.kicad_board import Board, Footprint, read_board, sha256_file
from autoeda.kicad import check

sys.path.insert(0, str(Path(__file__).parent))
from drc_fixtures import board_text, needs_kicad, resistor, segment, write_board  # noqa: E402

REPO = Path(__file__).resolve().parents[1]


def _fp(ref, x=105.0, y=105.0, side="top", lib="Resistor_SMD:R_0603_1608Metric", attrs=("smd",), rot=0.0):
    return Footprint(ref=ref, lib_id=lib, side=side, x=x, y=y, rot=rot, attrs=attrs)


def _board(*fps, copper=("F.Cu", "B.Cu")) -> Board:
    return Board(path=Path("x.kicad_pcb"), sha256="0" * 64, copper_layers=list(copper),
                 footprints={f.ref: f for f in fps})


def _part(ref, **kw):
    return {"ref": ref, "footprint": "Resistor_SMD:R_0603_1608Metric", "value": "1k",
            "manufacturer": "UNI-ROYAL", "mpn": "0603WAF1001T5E", "lcsc": "C21190", "at_mm": [105.0, 105.0]} | kw


# --------------------------------------------------------------------------------- board reader

def test_board_reader_on_fixture(tmp_path):
    pcb = write_board(tmp_path, copper=4, items=resistor("R1", 106, 105) + resistor("R2", 114, 104, 90, "bottom")
                      + segment(102, 103, 110, 103, 0.08, "SIG"))
    b = read_board(pcb)
    assert b.copper_layers == ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
    assert (b.footprints["R2"].side, b.footprints["R2"].rot, b.footprints["R1"].x) == ("bottom", 90.0, 106.0)
    assert [(t.net, t.layer, t.width) for t in b.tracks] == [("SIG", "F.Cu", 0.08)]
    assert b.sha256 == sha256_file(pcb)


def test_gerber_layers_follow_the_board():
    assert gerber_layers(["F.Cu", "B.Cu"])[:2] == ["F.Cu", "B.Cu"]
    six = gerber_layers(["F.Cu", "In1.Cu", "In2.Cu", "In3.Cu", "In4.Cu", "B.Cu"])
    assert six[:6] == ["F.Cu", "In1.Cu", "In2.Cu", "In3.Cu", "In4.Cu", "B.Cu"] and "Edge.Cuts" in six


# ------------------------------------------------------------------------------- design vs board

def test_design_and_board_agree():
    design = {"board": {"copper_layers": 2}, "parts": [_part("R1"), _part("R2", side="bottom", at_mm=[110, 105]),
                                                       _part("TP1", dnp=True, lcsc="", mpn="")]}
    board = _board(_fp("R1"), _fp("R2", 110, 105, "bottom", rot=180),
                   _fp("TP1", attrs=("exclude_from_pos_files", "exclude_from_bom", "dnp")),
                   _fp("H1", lib="MountingHole:MountingHole_2.2mm_M2", attrs=("exclude_from_pos_files", "exclude_from_bom")))
    assert rc.design_vs_board(design, board) == []
    design["parts"][1]["rot_deg"] = 90
    assert any("rotation" in s for s in rc.design_vs_board(design, board))


@pytest.mark.parametrize("design_part, board_fp, expect", [
    (_part("R1"), None, "not on the board"),
    (_part("R1", footprint="Resistor_SMD:R_0402_1005Metric"), _fp("R1"), "design footprint"),
    (_part("R1", side="bottom"), _fp("R1"), "design side bottom"),
    (_part("R1", at_mm=[105.5, 105.0]), _fp("R1"), "design position"),
    (_part("R1"), _fp("R1", attrs=("smd", "dnp")), "marked DNP on the board"),
    (_part("R1"), _fp("R1", attrs=("smd", "exclude_from_pos_files")), "excluded from the board's position"),
    (_part("R1", dnp=True), _fp("R1"), "DNP in design.json but the board would have it placed"),
])
def test_design_board_mismatches_block(design_part, board_fp, expect):
    board = _board(*([board_fp] if board_fp else []))
    problems = rc.design_vs_board({"board": {"copper_layers": 2}, "parts": [design_part]}, board)
    assert any(expect in p for p in problems), problems


def test_unknown_board_part_and_layer_count_block():
    problems = rc.design_vs_board({"board": {"copper_layers": 4}, "parts": []}, _board(_fp("R9")))
    assert any("R9: on the board" in p for p in problems)
    assert any("4 copper layers" in p for p in problems)


def test_bom_groups_refuse_conflicts():
    groups, problems = rc.bom_groups({"parts": [_part("R1"), _part("R2"), _part("R3", lcsc="", mpn="")]})
    assert groups["C21190"]["Designator"] == ["R1", "R2"]
    assert problems == ["R3: no LCSC number or MPN; cannot be sourced"]
    _, problems = rc.bom_groups({"parts": [_part("R1"), _part("R2", footprint="Resistor_SMD:R_0402_1005Metric")]})
    assert any("Footprint" in p and "R2" in p for p in problems)
    _, problems = rc.bom_groups({"parts": [_part("R1"), _part("R2", lcsc="C99999")]})
    assert any("more than one LCSC" in p for p in problems)


def test_bom_and_cpl_must_match():
    bom = [{"Designator": "R1,R2"}, {"Designator": "U1"}]
    cpl = [{"Designator": d, "Mid X": "1", "Mid Y": "-1", "Layer": "Top", "Rotation": "0"} for d in ("R1", "R2", "U1")]
    assert rc.bom_vs_cpl(bom, cpl) == []
    out = rc.bom_vs_cpl(bom + [{"Designator": "C1"}], cpl[:2] + [cpl[0], cpl[2] | {"Designator": "J9", "Layer": "Middle"}])
    text = " ".join(out)
    assert "CPL lists R1 more than once" in text and "not placed by the CPL: C1, U1" in text
    assert "not bought in the BOM: J9" in text and "'Middle'" in text


def test_pos_file_checked_against_board():
    board = _board(_fp("R1", 105, 105), _fp("R2", 110, 106, "bottom", rot=90))
    rows = [{"Ref": "R1", "PosX": "105", "PosY": "-105", "Rot": "0", "Side": "top"},
            {"Ref": "R2", "PosX": "110", "PosY": "-106", "Rot": "90", "Side": "bottom"}]
    assert rc.pos_vs_board(rows, board) == []
    bad = rc.pos_vs_board([rows[0] | {"PosY": "105"}, rows[1] | {"Side": "top", "Rot": "270"}], board)
    assert len(bad) == 3
    assert rc.pos_vs_board(rows[:1], board) == ["R2: on the board for placement but missing from KiCad's position file"]


def _fake_gerbers(folder: Path, stem: str, layers: list[str]) -> None:
    folder.mkdir()
    for n, layer in enumerate(layers, 1):
        fn = f"Copper,L{n},Inr" if layer.endswith(".Cu") else "Other"
        draw = "X1Y1D01*\n" if layer == "Edge.Cuts" else ""
        (folder / f"{stem}-{layer.replace('.', '_')}.gbr").write_text(f"%TF.FileFunction,{fn}*%\nG01*\n{draw}M02*\n")
    for kind in ("PTH", "NPTH"):
        (folder / f"{stem}-{kind}.drl").write_text("M48\n%\nM30\n")


def test_gerber_set_and_zip_integrity(tmp_path):
    layers = gerber_layers(["F.Cu", "B.Cu"])
    g = tmp_path / "g"
    _fake_gerbers(g, "x", layers)
    assert rc.gerber_set(g, "x", layers, 2) == []
    z = tmp_path / "x.zip"
    with zipfile.ZipFile(z, "w") as zf:
        for f in sorted(g.iterdir()):
            zf.write(f, f.name)
    assert rc.zip_matches(z, g) == []
    (g / "x-F_Mask.gbr").write_text("%TF.FileFunction,Other*%\nG01*\n")      # truncated
    (g / "x-PTH.drl").unlink()
    out = " ".join(rc.gerber_set(g, "x", layers, 2) + rc.zip_matches(z, g))
    assert "x-F_Mask.gbr: incomplete" in out and "x-PTH.drl missing" in out and "differs" in out
    assert any("expected L1..L4" in p for p in rc.gerber_set(g, "x", layers, 4))


def test_drc_tool_failure_blocks_and_raises(tmp_path, monkeypatch):
    out = tmp_path / "out"
    pcb = write_board(out, "fx", items=resistor("R1", 105, 105))
    design = tmp_path / "design.json"
    design.write_text(json.dumps({"name": "fx", "board": {"copper_layers": 2}, "parts": [_part("R1")]}))
    (out / "release").mkdir()
    (out / "release" / "fx-gerbers.zip").write_bytes(b"old package")
    monkeypatch.setattr(check, "_cli_cmd", lambda: [sys.executable, "-c", "import sys; sys.exit(3)"])
    with pytest.raises(check.DrcError):
        build_release(design, pcb)
    rep = json.loads((out / "release" / "release.json").read_text())
    assert rep["status"] == "blocked" and rep["tool_failure"] and rep["authorization"]["order_approved"] is False
    assert sorted(p.name for p in (out / "release").iterdir()) == ["release.json"]
    assert (out / "release.previous" / "fx-gerbers.zip").read_bytes() == b"old package"


# ------------------------------------------------------------------------------ real packages

def _synthetic(tmp_path: Path, extra_items: str = "") -> tuple[Path, Path]:
    out = tmp_path / "out"
    pcb = write_board(out, "syn", items=resistor("R1", 106, 105) + resistor("R2", 114, 105, 90, "bottom", ("N3", "N4"))
                      + extra_items)
    design = tmp_path / "design.json"
    design.write_text(json.dumps({
        "name": "syn", "board": {"copper_layers": 2}, "build": {"boards": 5},
        "parts": [_part("R1", at_mm=[106, 105]), _part("R2", at_mm=[114, 105], rot_deg=270, side="bottom")]}))
    return design, pcb


@needs_kicad
def test_diagnostic_route_cannot_be_released(tmp_path):
    design, pcb = _synthetic(tmp_path)
    d = json.loads(design.read_bytes())
    d.setdefault("routing", {})["diagnostic_route"] = True
    design.write_text(json.dumps(d))
    rep = build_release(design, pcb)
    assert rep["status"] == "blocked" and rep["files"] == []
    assert any("Diagnostic routing" in reason for reason in rep["blockers"])


@needs_kicad
def test_candidate_package_is_checked_and_not_authorized(tmp_path):
    design, pcb = _synthetic(tmp_path)
    rel = pcb.parent / "release"
    rel.mkdir()
    (rel / "stale.txt").write_text("from an earlier run")
    rep = build_release(design, pcb)
    assert rep["status"] == "candidate" and rep["blockers"] == [], rep["blockers"]
    assert rep["authorization"]["order_approved"] is False
    assert rep["drc"]["ok"] and rep["drc"]["run_here"] and rep["board_sha256"] == sha256_file(pcb)
    assert (pcb.parent / "release.previous" / "stale.txt").exists() and not (rel / "stale.txt").exists()
    on_disk = json.loads((rel / "release.json").read_text())
    assert on_disk["status"] == "candidate" and on_disk["file_hashes"] == rep["file_hashes"]
    for f in rep["files"]:
        assert rep["file_hashes"][Path(f).name]["sha256"] == sha256_file(Path(f))
    with zipfile.ZipFile(rel / "syn-gerbers.zip") as z:
        names = z.namelist()
    assert "syn-F_Cu.gtl" in names and "syn-B_Cu.gbl" in names and "syn-PTH.drl" in names
    cpl = {r["Designator"]: r for r in csv.DictReader((rel / "syn-cpl.csv").open(encoding="utf-8"))}
    assert cpl["R2"]["Layer"] == "Bottom" and float(cpl["R2"]["Rotation"]) == cpl_rotation(90, True, 0)
    assert {u["ref"] for u in rep["rotation_unverified"]} >= {"R2"}
    assert rep["rotation_summary"]["placed"] == 2 and rep["bom_lines"] == 1
    assert not list(pcb.parent.glob(".release-staging-*"))

    # Even matching PCB bytes cannot establish freshness of the project and rules.
    drc = json.loads(check.report_path(pcb).read_text())
    again = build_release(design, pcb, drc=drc)
    assert again["status"] == "candidate" and again["drc"]["run_here"] is True
    forged = check.condense(drc) | {"board_sha256": "f" * 64}
    assert build_release(design, pcb, drc=forged)["drc"]["run_here"] is True


@needs_kicad
def test_narrow_track_blocks_the_package(tmp_path):
    design, pcb = _synthetic(tmp_path, segment(102, 108, 110, 108, 0.06, "SIG"))
    rel = pcb.parent / "release"
    rel.mkdir()
    (rel / "syn-gerbers.zip").write_bytes(b"yesterday")
    rep = build_release(design, pcb)
    assert rep["status"] == "blocked" and rep["files"] == [] and rep["authorization"]["order_approved"] is False
    assert any("track_width" in b for b in rep["blockers"])
    assert sorted(p.name for p in rel.iterdir()) == ["release.json"]
    assert (pcb.parent / "release.previous" / "syn-gerbers.zip").read_bytes() == b"yesterday"


@needs_kicad
def test_design_out_of_step_with_board_blocks(tmp_path):
    design, pcb = _synthetic(tmp_path)
    d = json.loads(design.read_text())
    d["parts"][1]["side"] = "top"
    design.write_text(json.dumps(d))
    rep = build_release(design, pcb)
    assert rep["status"] == "blocked" and any("R2: design side top" in b for b in rep["blockers"])


@needs_kicad
@pytest.mark.skipif(not (REPO / "spike/usb_ldo/out/usb_ldo.kicad_pcb").exists(), reason="USB-LDO spike not built")
def test_usb_ldo_spike_copy_is_a_candidate(tmp_path):
    src = REPO / "spike/usb_ldo"
    (tmp_path / "out").mkdir()
    shutil.copy2(src / "design.json", tmp_path / "design.json")
    for ext in ("kicad_pcb", "kicad_pro"):
        shutil.copy2(src / "out" / f"usb_ldo.{ext}", tmp_path / "out" / f"usb_ldo.{ext}")
    rep = build_release(tmp_path / "design.json", tmp_path / "out" / "usb_ldo.kicad_pcb")
    assert rep["status"] == "candidate", rep["blockers"]
    assert rep["authorization"]["order_approved"] is False
    assert len(rep["rotation_unverified"]) == rep["rotation_summary"]["unverified"] > 0
