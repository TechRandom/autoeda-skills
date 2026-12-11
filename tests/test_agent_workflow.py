"""The host is a local process. Tests use real board files only as read-only fixtures."""
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from autoeda import gates, reports, runs
from autoeda.__main__ import main
from autoeda.project import ROOT, board_lock, fingerprints, read, save, validate, sha
from autoeda.status import status


@pytest.fixture
def board(tmp_path):
    folder = tmp_path / "usb_ldo"
    folder.mkdir()
    shutil.copyfile(ROOT / "spike/usb_ldo/design.json", folder / "design.json")
    return folder


def test_status_legacy_is_read_only_and_handles_corrupt_gate(board):
    g = board / "gates"
    g.mkdir()
    (g / "bad.json").write_bytes(b"{")
    save(g / "01-order.json", {"kind": "order", "status": "open"})
    save(g / "02-parts.json", {"kind": "parts", "status": "open"})
    before = {p: sha(p) for p in board.rglob("*") if p.is_file()}
    result = status(board)
    assert result["status"] == "blocked" and not result["order_authorized"]
    assert "02-parts" == result["next"]
    assert any("corrupt" in x for x in result["blockers"])
    assert any("upstream" in x for x in result["blockers"])
    assert before == {p: sha(p) for p in board.rglob("*") if p.is_file()}


def test_hidden_warning_is_not_a_pass(board):
    save(board / "out/usb_ldo.drc.json",
         {"violations": [{"type": "track_width", "severity": "warning",
                          "description": "Preferred 0.15 mm, actual 0.0600 mm"}], "unconnected_items": []})
    assert status(board)["legacy_drc"]["below_fabrication_minimum"][0]["actual_mm"] == 0.06


def test_review_decision_and_replacement(board):
    original = gates.open_gate(board, {"kind": "parts", "question": "These?"})
    updated = gates.open_gate(board, {"kind": "parts", "question": "Changed?",
                                       "questions": [{"id": "b", "text": "Color?"}]})
    assert gates.get_gate(board, original["id"])["status"] == "superseded"
    g = gates.decide(board, updated["id"], True, {"b": "red"}, comment="Use red")
    assert g["decision"]["answers"] == {"b": "red"}
    with pytest.raises(ValueError):
        gates.decide(board, updated["id"], True)
    (board / "decisions.md").write_bytes(b"progress")
    assert gates.currency(board, g, fingerprints(board)) == "current"
    d = read(board / "design.json")
    d["parts"][0]["mpn"] = "alternate"
    save(board / "design.json", d)
    assert gates.currency(board, g, fingerprints(board)) == "stale"


def test_review_cannot_be_applied_after_change(board):
    g = gates.open_gate(board, {"kind": "spec", "question": "OK?"})
    (board / "spec.md").write_bytes(b"new limits")
    with pytest.raises(ValueError):
        gates.decide(board, g["id"], True)


def test_reports_without_catalog_and_with_named_nets(board, monkeypatch):
    from autoeda.parts import catalog

    def missing():
        raise FileNotFoundError

    monkeypatch.setattr(catalog, "Catalog", missing)
    parts = reports.parts(board)
    assert not parts["catalogue"] and parts["unpriced"]
    ground = next(row for row in reports.nets(board)["nets"] if row["net"] == "GND")
    assert "U1" in {pin["ref"] for pin in ground["pins"]}


def test_lock_blocks_another_interpreter(board):
    code = "import pathlib,sys; from autoeda.project import board_lock; board_lock(pathlib.Path(sys.argv[1])).__enter__()"
    with board_lock(board):
        proc = subprocess.run([sys.executable, "-c", code, str(board)], cwd=ROOT, capture_output=True, timeout=20)
        assert proc.returncode and b"Another writer" in proc.stderr
    with board_lock(board):
        pass


def test_stage_resume_and_drift(board, monkeypatch):
    monkeypatch.setattr(runs, "environment", lambda: {})
    monkeypatch.setattr(runs, "source_version", lambda: "test")
    original = sha(board / "design.json")
    first = runs.run(board, "check")
    assert first["status"] == "completed", first
    second = runs.run(board, "place", rid=first["run"])
    assert second["completed"] == ["check", "place"]
    assert sha(board / "design.json") == original
    (board / "spec.md").write_bytes(b"new revision")
    with pytest.raises(ValueError, match="changed"):
        runs.run(board, rid=first["run"])


def test_reject_changed_candidate_and_guard_restore(board, monkeypatch):
    monkeypatch.setattr(runs, "environment", lambda: {})
    monkeypatch.setattr(runs, "worker", lambda *a: {"status": "passed"})
    job = runs.run(board, "verify")
    rid = job["run"]
    with pytest.raises(ValueError, match="approval"):
        runs.promote(board, rid)
    q = gates.open_gate(board, {"kind": "layout", "question": "Choose?", "run": rid})
    gates.decide(board, q["id"], True, comment="Choose this routing")
    assert not runs.promote(board, rid)["order_authorized"]
    save(board / "accepted.json", {"run": "later"})
    with pytest.raises(ValueError, match="changed"):
        runs.promote(board, rid, restore=True)
    save(Path(job["directory"]) / "design.json", {})
    with pytest.raises(ValueError):
        runs.promote(board, rid)


def test_cancel_by_file_does_not_kill_unrelated_job(board):
    root = board / "out/runs/run1"
    save(root / "manifest.json", {"status": "running"})
    runs.cancel(board, "run1")
    with pytest.raises(InterruptedError):
        runs.worker(root, "check", time.monotonic() + 30)
    assert (board / "design.json").is_file()


def test_bad_inputs_emit_terminal_result(board, capsys):
    d = read(board / "design.json")
    d["parts"].append(d["parts"][0])
    save(board / "design.json", d)
    assert main(["run", str(board), "--json"]) == 2
    answer = json.loads(capsys.readouterr().out)
    assert answer["status"] == "failed" and "duplicate" in answer["blockers"][0]
    assert main(["resume", str(board), "--run", "../elsewhere"]) == 2
    assert "Invalid" in capsys.readouterr().out


def test_schema_and_new_project(tmp_path):
    d = tmp_path / "sensor"
    assert main(["new", str(d), "--brief", "Small desk sensor"]) == 0
    project = validate(read(d / "design.json"))
    assert project["board"]["mounting"]["screw"] == "M2"
    assert main(["new", str(d), "--brief", "Overwrite"]) == 2
    assert "Small" in (d / "brief.md").read_text()
    with pytest.raises(ValueError):
        validate(project | {"schema_version": 42})
