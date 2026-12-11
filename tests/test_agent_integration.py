"""Agent handoff and evidence boundaries that don't depend on a particular chat client."""
import re
from pathlib import Path

import pytest

from autoeda import gates, runs, stages
from autoeda.project import ROOT, fingerprints, read, save
from spike.usb_ldo.low_load import example


def test_portable_skills_and_references():
    skills = ROOT / ".agents/skills"
    index = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "AGENTS.md" in (ROOT / "CLAUDE.md").read_text(encoding="utf-8")
    assert len(list(skills.glob("*/SKILL.md"))) == 6
    for file in skills.glob("*/SKILL.md"):
        content = file.read_text(encoding="utf-8")
        assert content.startswith(f"---\nname: {file.parent.name}\ndescription: ")
        assert file.relative_to(ROOT).as_posix() in index
        for rel in re.findall(r"\]\((references/[^)]+)\)", content):
            assert (file.parent / rel).is_file()
    assert not (ROOT / "autoeda/web").exists()
    assert not (ROOT / "autoeda/mech/assembly_page.html").exists()


def test_legacy_and_new_designs_share_schema():
    schema = read(ROOT / "docs/design.schema.json")
    assert schema["properties"]["schema_version"]["const"] == 1
    original = read(ROOT / "spike/usb_ldo/design.json")
    modified = example()
    assert original["parts"] == modified["parts"]
    assert modified["nets"]["+3V3"]["load_a"] == .05
    assert "load_a" not in original["nets"]["+3V3"]


def stage_worker(root, stage, deadline):
    report = {"status": "passed"}
    if stage in ("verify", "release"):
        save(root / "out/demo.drc.json", {"generated_by": stage})
    if stage == "release":
        report.update(status="candidate", rotation_unverified=["J1"], problems=["unpriced"])
    save(root / (stage + ".json"), report)
    return report


def test_both_branches_keep_review_stable_and_selection_frozen(tmp_path, monkeypatch):
    monkeypatch.setattr(runs, "environment", lambda: {})
    monkeypatch.setattr(runs, "worker", stage_worker)
    monkeypatch.setattr(runs, "source_version", lambda: "test")
    save(tmp_path / "design.json", example())
    save(tmp_path / "measurements.json", {"measurements": {}})
    rid = runs.run(tmp_path, "verify")["run"]
    before = fingerprints(tmp_path)
    with pytest.raises(ValueError, match="run"):
        gates.open_gate(tmp_path, {"kind": "layout", "question": "Review?"})
    with pytest.raises(ValueError, match="release"):
        gates.open_gate(tmp_path, {"kind": "order", "question": "Order?", "run": rid})
    q = gates.open_gate(tmp_path, {"kind": "layout", "question": "Choose?", "run": rid})
    gates.decide(tmp_path, q["id"], True, comment="Select this layout")
    runs.run(tmp_path, "assembly", rid=rid)
    result = runs.run(tmp_path, "release", rid=rid)
    assert result["completed"] == ["check", "place", "route", "verify", "enclosure", "assembly", "release"]
    assert result["review"]["unverified_placements"] == 1
    assert result["review"]["problems"] == ["unpriced"]
    assert gates.currency(tmp_path, q, before) == "current"
    assert read(Path(result["directory"]) / "measurements.json") == {"measurements": {}}
    assert runs.promote(tmp_path, rid)["order_authorized"] is False
    with pytest.raises(ValueError, match="immutable"):
        runs.run(tmp_path, "render", rid=rid)
    with pytest.raises(ValueError, match="already"):
        runs.promote(tmp_path, rid)
    assert runs.promote(tmp_path, rid, restore=True)["restored"] is None
    save(tmp_path / "measurements.json", {"measurements": {"reading": 5}})
    assert before["order"] != fingerprints(tmp_path)["order"]
    assert before["layout"] == fingerprints(tmp_path)["layout"]


def test_standalone_analysis_never_promotes(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="from-pcb"):
        stages.sequence("fit")
    with pytest.raises(ValueError, match="from-pcb"):
        stages.sequence("place", True)
    monkeypatch.setattr(runs, "environment", lambda: {})
    monkeypatch.setattr(runs, "worker", stage_worker)
    monkeypatch.setattr(runs, "source_version", lambda: "test")
    save(tmp_path / "design.json", example())
    rid = runs.run(tmp_path, "simulate")["run"]
    with pytest.raises(ValueError, match="Standalone"):
        runs.run(tmp_path, "release", rid=rid)
    with pytest.raises(ValueError, match="verified"):
        runs.promote(tmp_path, rid)


def test_rejections_name_failed_requirements():
    result = {"simulate": {"status": "failed", "requirements": [{"status": "failed", "id": "regulation"}]}}
    assert runs.rejection("verify", result)[0]["id"] == "regulation"


def test_report_wont_reuse_an_old_svg(tmp_path, monkeypatch):
    from autoeda import reports
    previous = tmp_path / "last.svg"
    previous.write_bytes(b"old")
    monkeypatch.setattr(reports.subprocess, "run", lambda *a, **k: reports.subprocess.CompletedProcess([], 0))
    assert not reports._export_svg(tmp_path / "a.kicad_pcb", previous, "F.Cu", [0, 0, 1, 1], "fake")
    assert previous.read_bytes() == b"old"


def test_feed_resistance_matches_the_specific_pulse_load():
    from autoeda.sim.circuit import Circuit
    source = example()
    path = {"sources": ["U1"], "net": "+3V3", "loads_measured": [
        {"from": "U1", "to": "J2", "r_mohm_at_60c": 45.0},
        {"from": "U1", "to": "R3", "r_mohm_at_60c": 35.0, "pour_in_parallel": True}]}
    design = stages.simulation_design(source, {"board": {"sha256": "abc"}, "power": {"paths": [path]}})
    circuit = Circuit(design)
    value, origin, known = circuit.copper("+3V3", "U1", "J2")
    assert known and value == pytest.approx(.045) and "abc" in origin
    assert not circuit.copper("+3V3", "U1", "R3")[2]
    assert "sim" not in source


def test_vertical_sweep_distinguishes_a_slot_from_an_obstruction():
    from autoeda.mech.sweep import vertical_clear
    # Bounding boxes overlap. The projected triangles are separated diagonally.
    moving = [[(0, 0, 0), (1, 0, 0), (0, 0, 1)]]
    slot = [[(.2, 1, 1), (1, 1, 1), (1, 1, .2)]]
    obstacle = [[(0, 1, 0), (1, 1, 0), (0, 1, 1)]]
    assert vertical_clear(moving, slot, 2)
    assert not vertical_clear(moving, obstacle, 2)
    assert vertical_clear(moving, obstacle, .5)
    assert not vertical_clear(moving, [], 2)


def test_plug_reservations_before_placement():
    from autoeda.mech.product import plug_reservations
    case = {"features": {r: {"plug_mm": [12, 6]} for r in ("J1", "J2")}}
    anchors = [{"refs": ["J1"], "face": "back", "at": .5}, {"refs": ["J2"], "face": "back", "at": .6}]
    design = {"board": {"size_mm": [60, 40]}, "product": {"anchors": anchors}, "enclosure": case}
    assert plug_reservations(design)[0][-1] == ["J1", "J2"]
    anchors[1]["face"] = "front"
    assert not plug_reservations(design)
    design["board"] = {"shape": "round", "diameter_mm": 70}
    for anchor, clock in zip(anchors, [11.9, .1]):
        anchor.update(face="rim", clock=clock)
    assert plug_reservations(design)
    design["product"]["internal"] = ["J2"]
    assert not plug_reservations(design)


def test_external_pcb_stages_referenced_models_and_records_standins(tmp_path):
    pcb = tmp_path / "a.kicad_pcb"
    out = tmp_path / "run"
    out.mkdir()
    (out / pcb.name).write_bytes(b'(model "${KIPRJMOD}/models3d/TYPE-C-31-M-12.step")')
    assert runs.stage_models(pcb, out) == {"TYPE-C-31-M-12.step": "library stand-in"}
    (tmp_path / "models3d").mkdir()
    (tmp_path / "models3d/TYPE-C-31-M-12.step").write_bytes(b"updated body")
    assert runs.stage_models(pcb, out) == {"TYPE-C-31-M-12.step": "project"}
    assert (out / "models3d/TYPE-C-31-M-12.step").read_bytes() == b"updated body"
