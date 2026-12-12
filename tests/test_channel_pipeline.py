"""The general router must never receive unprotected required differential nets."""

import json
from types import SimpleNamespace

import pytest

from autoeda import pipeline, runs
from autoeda.kicad import channels as channel_audit, refine
from autoeda.place import channels


@pytest.mark.parametrize("diagnostic", [False, True])
@pytest.mark.parametrize(
    "status, protected, measured",
    [
        ("blocked", [], None),
        ("unverified", ["P", "N"], "passed"),
        ("unverified", ["P", "N"], "failed"),
        ("unverified", ["P"], "passed"),
        ("routed", ["P"], "passed"),
        ("routed", ["P", "N"], None),
        ("routed", ["P", "N"], "failed"),
        ("routed", ["P", "N"], "unverified"),
        ("routed", ["P", "N"], "passed"),
    ],
)
def test_general_routing_only_after_a_complete_pair(
    tmp_path, monkeypatch, status, protected, measured, diagnostic
):
    leg = {"nets": ["P", "N"], "from": ["J1.1", "J1.2"], "to": ["U1.1", "U1.2"]}
    routing = {
        "diagnostic_route": diagnostic,
        "channels": [{"name": "data", "legs": [leg]}],
        "route_first": {"P": 0.4},
        "widen_mm": {"N": 0.5},
    }
    path = tmp_path / "design.json"
    path.write_text(
        json.dumps({"name": "test", "board": {}, "parts": [], "routing": routing})
    )
    monkeypatch.setattr(pipeline, "check_design", lambda *args: [])
    monkeypatch.setattr(
        pipeline, "Catalog", lambda: SimpleNamespace(close=lambda: None)
    )
    monkeypatch.setattr(channels, "report", lambda design: {"ok": True})
    def audit_pair(design, pcb):
        assert measured is not None
        return {"status": measured, "problems": [] if measured == "passed" else ["check copper"]}

    monkeypatch.setattr(channel_audit, "routed_report", audit_pair)
    calls = []

    def step(name, *args, **kwargs):
        step = name.rsplit(".", 1)[-1]
        calls.append(step)
        if step == "stitch":
            assert ("--pair-design" in args) == ("pads" in args and "pair_route" not in calls)
        if step == "pair_route":
            return {
                "status": status,
                "changed": measured is not None,
                "protected": protected,
                "channels": [
                    {"status": status, "name": "data", "problems": ["no path"]}
                ],
            }
        if step == "route":
            assert set(args[args.index("--done") + 1].split(",")) == {"P", "N"}
            return {"unrouted": 0}
        assert step in {"build_board", "stitch", "escape"}
        return {}

    monkeypatch.setattr(pipeline, "_kicad_step", step)

    def check(pcb, exclude):
        assert exclude == {"P", "N"}
        return {}, {"errors": 0, "unconnected": 0, "ok": True}

    monkeypatch.setattr(refine, "check_route", check)
    log = pipeline.run(path, through="route")
    assert "corridors" in log
    if (status == "routed" or diagnostic) and len(protected) == 2 and measured == "passed":
        assert calls.count("route") == 1 and "refine" in log
        if diagnostic:
            assert "routed" not in log and log["pair_audit_final"]["status"] == "passed"
            assert not log["diagnostic"]["release"]
        else:
            assert "routed" in log
    else:
        assert "routed" not in log and calls[-1] == "pair_route"
        if status != "routed":
            assert "data: no path" in runs.rejection("route", {"steps": log})
        elif measured != "passed":
            assert log["pair_audit"]["status"] == (measured or "unverified")
            assert log["pair_audit"]["problems"][0] in runs.rejection("route", {"steps": log})


def test_pair_failure_is_diagnostic_only_for_valid_blocked_report(monkeypatch):
    monkeypatch.setattr(pipeline, "kicad_python", lambda: "python")
    result = SimpleNamespace(returncode=1, stdout='{"status":"blocked"}', stderr="")
    monkeypatch.setattr(pipeline.subprocess, "run", lambda *a, **kw: result)
    assert pipeline._kicad_step("autoeda.kicad.pair_route")["status"] == "blocked"
    result.stdout = '{"status":"routed"}'
    with pytest.raises(RuntimeError):
        pipeline._kicad_step("autoeda.kicad.pair_route")


def test_locked_pair_survives_real_session_import(tmp_path):
    """Four dummy resistors exercise pair routing plus an unrelated single-ended net."""
    from autoeda.kicad.audit import kicad_dump
    from autoeda.kicad.paths import kicad_python, footprint_dir

    tools = pipeline.REPO / "tools"
    if not (tools / "freerouting/freerouting-2.5.0.jar").exists() or not next(
        (tools / "jre").glob("*/bin/java.exe"), None
    ):
        pytest.skip("Local Freerouting and Java required")
    try:
        if (
            not kicad_python().is_file()
            or not (footprint_dir() / "Resistor_SMD.pretty").exists()
        ):
            pytest.skip("KiCad Python and footprint library required")
    except FileNotFoundError:
        pytest.skip("KiCad required")

    parts = [
        {
            "ref": f"R{i + 1}",
            "footprint": "Resistor_SMD:R_0402_1005Metric",
            "value": "5.1k",
            "mpn": "0402WGF5101TCE",
            "lcsc": "C25905",
            "pads": {"1": "P", "2": "N"} if i < 2 else {"1": "S", "2": "GND"},
            "at_mm": [x, y],
            "rot_deg": 90,
            "side": "top",
        }
        for i, (x, y) in enumerate([(105, 110), (130, 110), (105, 120), (130, 120)])
    ]
    rules = {
        "track_mm": 0.15,
        "clearance_mm": 0.15,
        "via_mm": 0.45,
        "via_drill_mm": 0.2,
    }
    planes = ["In1.Cu", "In2.Cu"]
    channel = {
        "name": "demo",
        "speed_mbps": 480,
        "width_mm": 0.16,
        "gap_mm": 0.2,
        "layers": ["F.Cu"],
        "legs": [
            {"nets": ["P", "N"], "from": ["R1.1", "R1.2"], "to": ["R2.1", "R2.2"]}
        ],
    }
    design = {
        "name": "demo",
        "parts": parts,
        "nets": {"GND": {"role": "ground"}},
        "board": {
            "origin_mm": [100, 100],
            "size_mm": [35, 25],
            "shape": "rect",
            "copper_layers": 4,
            "planes": planes,
            "stack": {"layers": 4, "name": "JLC04161H-3313", "ground": "GND"},
        },
        "zones": [
            {"net": "GND", "layers": planes, "clearance_mm": 0.25, "min_width_mm": 0.2}
        ],
        "netclasses": {
            "Default": rules,
            "Pair": rules | {"track_mm": 0.16, "nets": ["P", "N"], "pair_ohm": 90},
        },
        "routing": {
            "channels": [channel],
            "passes": 4,
            "tries": 1,
            "timeout_s": 60,
            "widen_mm": {"N": 0.35},
        },
    }
    (tmp_path / "out").mkdir()
    path = tmp_path / "design.json"
    path.write_text(json.dumps(design))
    steps = pipeline.run(path, through="route", max_grow=0)
    assert steps["pairs"]["status"] == "routed" and "routed" in steps
    assert steps["drc"]["errors"] == steps["drc"]["unconnected"] == 0
    assert steps["pair_audit"]["status"] == "passed"
    board = kicad_dump(tmp_path / "out/demo.kicad_pcb")
    traces = [t for t in board["tracks"] if t["net"] in ("P", "N")]
    assert len(traces) == steps["pairs"]["laid"] > 0
    assert all(t["locked"] and t["w"] == 0.16 for t in traces)
    assert any(t["net"] == "S" for t in board["tracks"])
