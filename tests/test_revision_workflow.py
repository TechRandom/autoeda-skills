"""Public fixtures for staged project resources, review bundles and read-only preflight."""
import json
from pathlib import Path
import subprocess
import sys
import zipfile

import pytest

from autoeda import handoff, preflight, project_library, runs
from autoeda.__main__ import main
from autoeda.checks.design_check import load_model
from autoeda.kicad.footprints import load
from autoeda.project import fingerprints, read, save, sha
from autoeda.schematic import ETYPE


def example(board, x=1):
    save(board / "design.json", {"name": "example", "board": {"size_mm": [15, 10]},
         "nets": {"GND": {}}, "parts": [{"ref": "U1", "mpn": "EXAMPLE", "footprint": "Board:Chip",
                                        "pads": {"1": "GND"}}]})
    save(board / "library/models/EXAMPLE.json",
         {"mpn": "EXAMPLE", "pins": {"1": {"name": "SD", "type": "tri_state"}}})
    fp = board / "library/footprints/Board.pretty/Chip.kicad_mod"
    fp.parent.mkdir(parents=True)
    fp.write_text(f'(footprint "Chip" (pad "1" smd rect (at {x} 0) (size 1 1) (layers "F.Cu")))')
    return fp


def test_resource_scope_and_staging(tmp_path, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b"
    fp = example(a)
    example(b, 2)
    first = fingerprints(a)
    save(a / "library/models/UNUSED.json", {})
    assert fingerprints(a) == first
    with project_library.scope(a):
        assert ETYPE[load_model("EXAMPLE")["pins"]["1"]["type"]] == "tri_state"
        assert load("Board:Chip").pads[0].x == 1
        with project_library.scope(b):
            assert load("Board:Chip").pads[0].x == 2
        assert load("Board:Chip").pads[0].x == 1
    monkeypatch.setattr(runs, "environment", lambda: {})
    root, manifest = runs._prepare(a, "check", None)
    assert not (root / "library/models/UNUSED.json").exists()
    fp.write_text("edited")
    assert fingerprints(a)["parts"] != first["parts"]
    assert runs.intact(root, manifest)
    with project_library.scope(root):
        code = ("from autoeda.kicad.footprints import load; from autoeda.checks.design_check import load_model; "
                "print(load('Board:Chip').pads[0].x, load_model('EXAMPLE')['mpn'])")
        assert subprocess.check_output([sys.executable, "-c", code], text=True).strip() == "1.0 EXAMPLE"
    (root / "library/models/EXAMPLE.json").write_text("{}")
    assert not runs.intact(root, manifest)


def test_local_identity_and_firmware_scope(tmp_path):
    example(tmp_path)
    before = fingerprints(tmp_path)
    design = read(tmp_path / "design.json")
    save(tmp_path / "design.json", design | {"firmware": {"target": "test"}})
    after = fingerprints(tmp_path)
    assert before["parts"] == after["parts"] and before["schematic"] != after["schematic"]
    save(tmp_path / "library/models/EXAMPLE.json", {"mpn": "wrong"})
    with project_library.scope(tmp_path), pytest.raises(ValueError, match="MPN"):
        load_model("EXAMPLE")


def test_preflight_repeated_findings_count_runs(tmp_path, capsys):
    save(tmp_path / "design.json", {"name": "example", "board": {}, "parts": []})
    issue = {"check": "parts", "message": "no stock", "refs": ["C1"]}
    for rid in ["a", "b"]:
        save(tmp_path / f"out/runs/{rid}/manifest.json", dict(stage="check", status="rejected",
                                                              blockers=[issue, issue, "Review check.json"]))
    assert len(preflight.repeated_blockers(tmp_path)) == 1
    assert main(["preflight", str(tmp_path), "--json"]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["repeat_blockers"][0]["runs"] == 2
    assert not (tmp_path / "out/.writer.lock").exists()


def candidate(board):
    example(board)
    root = board / "out/runs/trial"
    save(root / "design.json", read(board / "design.json"))
    release = root / "out/release"
    release.mkdir(parents=True)
    pcb = root / "out/example.kicad_pcb"
    pcb.write_bytes(b"test board")
    save(root / "verify.json", {"status": "unverified", "drc": {"ok": True, "board_sha256": sha(pcb)},
                                "audit": {"board": {"sha256": sha(pcb)}}})
    hashes = {}
    for ext in ["gerbers.zip", "bom.csv", "cpl.csv"]:
        path = release / ("example-" + ext)
        path.write_bytes(b"test")
        hashes[path.name] = {"sha256": sha(path)}
    save(root / "release.json", dict(status="candidate", file_hashes=hashes, board_sha256=sha(pcb),
                                      design_sha256=sha(root / "design.json")))
    save(root / "manifest.json", dict(status="completed", run="trial", inputs=fingerprints(board),
         results={"verify": "unverified", "release": "candidate"}, completed=["verify", "release"],
         artifacts=runs.artifacts(root)))
    return root, sha(pcb)


def test_private_handoff_no_authority_and_bound_attachments(tmp_path):
    root, h = candidate(tmp_path)
    part = tmp_path / "sample.stl"
    part.write_bytes(b"sample")
    spec = tmp_path / "attachments.json"
    save(spec, {"board_sha256": h, "groups": {"mechanical": {"variant": "v1", "files": {part.name: sha(part)}}}})
    result = handoff.package(tmp_path, "trial", spec)
    assert result["status"] == "candidate" and result["order_authorized"] is False
    with zipfile.ZipFile(result["archive"]) as z:
        assert z.read("additional/mechanical/sample.stl") == b"sample"
        assert "out/release/example-gerbers.zip" in z.namelist()
        assert json.loads(z.read("index.json"))["results"]["verify"] == "unverified"
    assert handoff.current(tmp_path, fingerprints(tmp_path))["intact"]
    part.write_bytes(b"different")
    with pytest.raises(ValueError, match="mismatched"):
        handoff.package(tmp_path, "trial", spec)
    assert handoff.current(tmp_path, fingerprints(tmp_path))["intact"]
    Path(result["archive"]).write_bytes(b"edited")
    assert not handoff.current(tmp_path, fingerprints(tmp_path))["intact"]
    (root / "out/release/example-cpl.csv").write_bytes(b"changed")
    with pytest.raises(ValueError, match="artifact changed"):
        handoff.package(tmp_path, "trial")


def test_package_rejects_stale_or_mixed_inputs(tmp_path):
    root, _ = candidate(tmp_path)
    save(tmp_path / "extras.json", {"board_sha256": "wrong"})
    with pytest.raises(ValueError, match="hash differs"):
        handoff.package(tmp_path, "trial", tmp_path / "extras.json")
    (tmp_path / "spec.md").write_text("changed")
    with pytest.raises(ValueError, match="Stale inputs"):
        handoff.package(tmp_path, "trial")
    assert not (tmp_path / "out/handoff").exists()

def test_coupon_and_section(tmp_path):
    import shutil
    from autoeda.mech import coupon
    with pytest.raises(ValueError):
        coupon.program(bounds=[0] * 6)
    with pytest.raises(ValueError):
        coupon.program(pocket=[2, 3, -1])
    if not shutil.which("sculta"):
        pytest.skip("Sculta CLI unavailable")
    gauge = tmp_path / "gauge"
    assert coupon.build(gauge, pocket=[4, 6, 2])["mesh"]["watertight"]
    section = coupon.build(tmp_path / "section", source=gauge / "coupon.stl", bounds=[-2, -2, 0, 2, 2, 1])
    assert section["mesh"]["size"] == pytest.approx([4, 4, 1])
    assert section["physical_fit"] == "unverified"


def test_manifest_needs_verification_and_no_extra_overrides(tmp_path):
    root, _ = candidate(tmp_path)
    m = read(root / "manifest.json")
    assert runs.intact(root, m)
    save(root / "library/models/added.json", {})
    assert not runs.intact(root, m)
    del m["artifacts"]["verify.json"]
    save(root / "manifest.json", m)
    with pytest.raises(ValueError, match="recorded verification"):
        handoff.package(tmp_path, "trial")
