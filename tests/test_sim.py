"""autoeda.sim: hand calculation, ngspice handling, statuses and evidence.

Every test copies a design into tmp_path (the boards on disk are never written). Most run with
spice="off" so they need no solver; tests/fake_ngspice.py stands in for failures; the tests marked
`real_ngspice` run the real solver when it is installed (AUTOEDA_NGSPICE, PATH or tools/ngspice).
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from autoeda.sim import ngspice, run, schema
from autoeda.sim.circuit import Circuit

REPO = Path(__file__).resolve().parents[1]
USB = REPO / "spike" / "usb_ldo" / "design.json"
FAKE = Path(__file__).with_name("fake_ngspice.py")
NGSPICE = ngspice.find()
real_ngspice = pytest.mark.skipif(NGSPICE is None or NGSPICE.suffix == ".py", reason="ngspice not installed")


def _load(src: Path) -> dict:
    return json.loads(src.read_text(encoding="utf-8"))


def _write(tmp_path: Path, design: dict, name: str = "board") -> Path:
    d = tmp_path / name
    d.mkdir(parents=True, exist_ok=True)
    p = d / "design.json"
    p.write_bytes(json.dumps(design, indent=2).encode("utf-8"))
    return p


def _part(design: dict, ref: str) -> dict:
    return next(p for p in design["parts"] if p["ref"] == ref)


def _reqs(res: dict) -> dict:
    return {r["id"]: r for r in json.loads(Path(res["files"]["requirements"]).read_text(encoding="utf-8"))}


def _usb(load_a: float | None = 0.05) -> dict:
    d = _load(USB)
    if load_a is not None:
        d["nets"]["+3V3"]["load_a"] = load_a
    return d


def test_expressions_are_arithmetic_only():
    assert schema.evaluate("min(a, b) * 2 + exp(0)", {"a": 1, "b": 3}) == 3.0
    for bad in ("__import__('os')", "a.real", "[1][0]", "lambda: 1"):
        with pytest.raises(schema.CaseError):
            schema.evaluate(bad, {"a": 1.0})


def test_corners_cover_every_end_and_schema_errors_are_listed():
    case = {"id": "x", "block": "t", "inputs": {
        "a": {"nom": 1, "min": 0.9, "max": 1.1, "source": "s"},
        "b": {"nom": 2, "min": 1, "max": 3, "source": "s"},
        "k": {"nom": 5, "source": "s"}},
        "outputs": {"y": {"expr": "a * b + k"}}}
    labels = [c["label"] for c in schema.corners(case)]
    assert labels[0] == "nominal" and len(labels) == 5
    assert schema.validate(case) == []
    bad = copy.deepcopy(case)
    bad["inputs"]["a"]["min"] = 2.0
    del bad["inputs"]["b"]["source"]
    bad["requirements"] = [{"id": "r", "output": "nope", "max": 1}]
    errs = schema.validate(bad)
    assert any("min" in e for e in errs) and any("no source" in e for e in errs) and any("unknown output" in e for e in errs)


# ---- USB-LDO: the known answer and its failing variants -------------------------------------------
def test_usb_ldo_known_result_passes(tmp_path):
    res = run(_write(tmp_path, _usb()), spice="off")
    assert res["status"] == "passed", res["requirements"]
    case = json.loads((Path(res["out_dir"]) / "cases" / "led.D1.json").read_text(encoding="utf-8"))
    nominal = case["envelope"]["i_led"]["nom"]
    # (3.3 V - about 2 V) / 1 k: the spike's own comment says 1.3 mA
    assert 1.2e-3 < nominal < 1.45e-3
    reqs = _reqs(res)
    assert reqs["led.D1.i_max"]["simulated"]["status"] == "not_run"
    assert reqs["ldo.U1.thermal"]["calculated"]["status"] == "passed"


def test_usb_ldo_as_drawn_is_unverified_without_a_load(tmp_path):
    res = run(_write(tmp_path, _usb(load_a=None)), spice="off")
    assert res["status"] == "unverified"
    r = _reqs(res)["ldo.U1.thermal"]
    assert r["status"] == "unverified" and "load_a" in r["calculated"]["why"]
    case = json.loads((Path(res["out_dir"]) / "cases" / "ldo.U1.json").read_text(encoding="utf-8"))
    # the package allows about 100 mA from 5.25 V, not the 200 mA rating
    assert 0.08 < case["envelope"]["i_thermal"]["min"] < 0.13


def test_usb_ldo_small_resistor_fails_led_current(tmp_path):
    d = _usb()
    _part(d, "R3")["value"] = "47"
    res = run(_write(tmp_path, d), spice="off")
    assert res["status"] == "failed"
    r = _reqs(res)["led.D1.i_max"]
    assert r["status"] == "failed" and r["calculated"]["max"] > 0.025


def test_usb_ldo_full_load_fails_thermal(tmp_path):
    res = run(_write(tmp_path, _usb(load_a=0.2)), spice="off")
    r = _reqs(res)["ldo.U1.thermal"]
    assert res["status"] == "failed" and r["status"] == "failed"
    assert r["calculated"]["max"] > 125


def test_measurements_are_read_and_judged(tmp_path):
    p = _write(tmp_path, _usb())
    (p.parent / "measurements.json").write_bytes(json.dumps({"measurements": {
        "led.D1.i_max": {"value": 0.0013, "unit": "A", "date": "2026-12-11", "by": "test"},
        "led.D1.i_min": {"value": 0.0001, "unit": "A"}}}).encode("utf-8"))
    res = run(p, spice="off")
    reqs = _reqs(res)
    assert reqs["led.D1.i_max"]["measured"]["status"] == "passed"
    assert reqs["led.D1.i_min"]["measured"]["status"] == "failed"
    assert res["status"] == "failed"
    assert "measurements.json" in res["provenance"]["measurements"]


def test_artifacts_provenance_and_no_stale_evidence(tmp_path):
    p = _write(tmp_path, _usb())
    out = p.parent / "out" / "sim"
    out.mkdir(parents=True)
    (out / "stale.json").write_text("{}")
    res = run(p, spice="off")
    assert not (out / "stale.json").exists()
    for f in ("sim.json", "requirements.json", "bench.md", "bench.json", "report.md", "measurements.template.json"):
        assert (out / f).exists(), f
    prov = res["provenance"]
    assert len(prov["design_sha256"]) == 64 and prov["library"]["sha256"]
    assert "XC6206P332MR-G" in prov["part_models"] and "XC6206P332MR-G" in prov["library"]["entries_used"]
    bench = (out / "bench.md").read_text(encoding="utf-8")
    assert "led.D1.i_max" in bench and "gap.copper" in bench
    case = json.loads((out / "cases" / "led.D1.json").read_text(encoding="utf-8"))
    assert case["case"]["models"][0]["pin_order"] and case["corners"][0]["label"] == "nominal"
    assert all(spec.get("source") for spec in case["case"]["inputs"].values())


def test_hand_written_case_in_the_design(tmp_path):
    d = _usb()
    d["sim"] = {"cases": [{
        "id": "user.rc", "block": "custom", "title": "RC filter corner",
        "inputs": {"r": {"nom": 1000, "min": 990, "max": 1010, "unit": "ohm", "source": "R"},
                   "c": {"nom": 1e-7, "min": 0.9e-7, "max": 1.1e-7, "unit": "F", "source": "C"}},
        "outputs": {"fc": {"expr": "1 / (2 * 3.14159265 * r * c)", "unit": "Hz"}},
        "requirements": [{"id": "user.rc.fc", "output": "fc", "min": 1000, "max": 2000, "text": "corner"}]}]}
    res = run(_write(tmp_path, d), spice="off")
    assert _reqs(res)["user.rc.fc"]["status"] == "passed"


def test_missing_model_data_is_unverified(tmp_path):
    d = _usb()
    _part(d, "D1")["mpn"] = "NO-SUCH-LED"
    res = run(_write(tmp_path, d), spice="off")
    case = next(c for c in res["cases"] if c["id"] == "led.D1")
    assert case["status"] == "unverified" and res["status"] == "unverified"


# ---- ngspice handling ------------------------------------------------------------------------------
def test_require_without_ngspice_is_unverified(tmp_path):
    res = run(_write(tmp_path, _usb()), spice="require", ngspice_path=tmp_path / "missing.exe")
    assert res["status"] == "unverified"
    r = _reqs(res)["led.D1.i_max"]
    assert r["simulated"]["status"] == "unverified" and r["calculated"]["status"] == "passed"


def test_convergence_failure_is_unverified(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_NGSPICE", "converge")
    res = run(_write(tmp_path, _usb()), spice="auto", ngspice_path=FAKE)
    reqs = _reqs(res)
    assert res["status"] == "unverified"
    r = reqs["led.D1.i_max"]
    assert r["status"] == "unverified" and "Timestep too small" in r["simulated"]["why"]
    log = Path(res["out_dir"]) / "spice" / "led.D1" / "c0.log"
    assert "no convergence" in log.read_text(encoding="utf-8")
    assert r["calculated"]["status"] == "passed"  # the hand calculation is kept, not overwritten


def test_spice_disagreement_is_unverified(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_NGSPICE", "wrong")
    res = run(_write(tmp_path, _usb()), spice="auto", ngspice_path=FAKE)
    r = _reqs(res)["led.D1.i_max"]
    assert r["status"] == "unverified" and "disagree" in r["simulated"]["why"]


def test_missing_results_are_unverified(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_NGSPICE", "silent")
    res = run(_write(tmp_path, _usb()), spice="auto", ngspice_path=FAKE)
    assert "no result for" in _reqs(res)["led.D1.i_max"]["simulated"]["why"]


@real_ngspice
def test_real_ngspice_agrees_with_the_hand_calculation(tmp_path):
    res = run(_write(tmp_path, _usb()), spice="require")
    assert res["status"] == "passed", [r for r in res["requirements"] if r["status"] != "passed"]
    assert _reqs(res)["led.D1.i_max"]["simulated"]["status"] == "passed"


@real_ngspice
def test_real_ngspice_fails_the_failing_variant(tmp_path):
    d = _usb()
    _part(d, "R3")["value"] = "47"
    r = _reqs(run(_write(tmp_path, d), spice="require"))["led.D1.i_max"]
    assert r["simulated"]["status"] == "failed" and r["status"] == "failed"


@real_ngspice
def test_real_ngspice_runs_a_hand_written_ac_case(tmp_path):
    """The example in docs/simulation.md: a user case with its own SPICE deck."""
    d = _usb()
    d["sim"] = {"cases": [{
        "id": "user.rc", "block": "custom", "title": "RC filter corner",
        "inputs": {"r": {"nom": 1000, "min": 990, "max": 1010, "unit": "ohm", "source": "R"},
                   "c": {"nom": 1e-7, "min": 0.9e-7, "max": 1.1e-7, "unit": "F", "source": "C"}},
        "outputs": {"fc": {"expr": "1 / (2 * 3.14159265 * r * c)", "unit": "Hz"}},
        "requirements": [{"id": "user.rc.fc", "output": "fc", "min": 1000, "max": 2000, "text": "corner"}],
        "models": [{"name": "RC", "kind": "ideal", "source": "-", "valid": {"fc": [10, 1e6]}}],
        "spice": {"circuit": "V1 in 0 AC 1\nR1 in out {r}\nC1 out 0 {c}", "params": {"f_stop": "100 * fc"},
                  "analysis": ["ac dec 50 10 {f_stop}"],
                  "measures": [{"name": "fc", "line": "meas ac res_fc WHEN vdb(out)=-3.0103", "compare": "fc"}]}}]}
    r = _reqs(run(_write(tmp_path, d), spice="require"))["user.rc.fc"]
    assert r["simulated"]["status"] == "passed" and len(r["simulated"]["corners"]) == 3


def test_outside_the_model_range_is_unverified_not_simulated(tmp_path):
    d = _usb()
    _part(d, "R3")["value"] = "4.7"
    res = run(_write(tmp_path, d), spice="require", ngspice_path=FAKE)  # never reached: range check first
    r = _reqs(res)["led.D1.i_max"]
    assert r["simulated"]["status"] == "unverified" and "valid for i_led" in r["simulated"]["why"]
    assert r["status"] == "failed"  # the hand calculation still fails it
    assert not (Path(res["out_dir"]) / "spice" / "led.D1").exists()
