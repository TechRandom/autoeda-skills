"""Fit checks must bind to current mechanical inputs without invalidating copper."""
import json

import pytest

from autoeda import project, runs


def test_study_fingerprints_and_checkpoint(tmp_path):
    (tmp_path / "design.json").write_text('{"name": "demo"}')
    before = project.fingerprints(tmp_path)
    step = tmp_path / "case-study.step"
    step.write_bytes(b"first")
    after = project.fingerprints(tmp_path)
    assert {k for k in before if before[k] != after[k]} == {"enclosure", "order"}
    meta = tmp_path / "case-study.json"
    meta.write_text("{}")
    assert after["enclosure"] != project.fingerprints(tmp_path)["enclosure"]
    manifest = {"artifacts": runs.artifacts(tmp_path)}
    assert runs.intact(tmp_path, manifest)
    step.write_bytes(b"second")
    assert not runs.intact(tmp_path, manifest)


def test_case_check_contacts_and_overlap():
    c = pytest.importorskip("build123d")
    from autoeda.mech.case_study import check_shapes
    first = c.Box(1, 1, 1)
    second = c.Pos(1, 0, 0) * c.Box(1, 1, 1)
    board = c.Pos(2, 0, 0) * c.Box(1, 1, 1)
    case = c.Compound(children=[first, second])
    assert not check_shapes(case, board)["interference"]
    overlap = check_shapes(case, c.Pos(-.1, 0, 0) * board)
    assert len(overlap["interference"]) == 1
    assert overlap["interference"][0]["volume_mm3"] == pytest.approx(.1)
    clash = c.Compound(children=[first, c.Pos(-.25, 0, 0) * second])
    assert check_shapes(clash, board)["interference"][0]["volume_mm3"] == pytest.approx(.25)


def test_stale_case_refused(tmp_path):
    pytest.importorskip("build123d")
    from autoeda.mech.case_study import evaluate
    pcb = tmp_path / "test.kicad_pcb"
    pcb.write_bytes(b"pcb")
    step = tmp_path / "case-study.step"
    step.write_bytes(b"step")
    for board, case in [("wrong", project.sha(step)), (project.sha(pcb), "wrong")]:
        (tmp_path / "case-study.json").write_text(json.dumps(dict(board_sha256=board, case_sha256=case)))
        with pytest.raises(ValueError, match="match both"):
            evaluate(tmp_path, pcb)
