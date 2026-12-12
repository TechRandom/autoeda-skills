"""Synthetic power paths and independent, board-bound bench evidence."""

import hashlib
import json
import math

import pytest
from test_routing_audit import board, design, pad, part, track

from autoeda.kicad import audit


def example(length=10, width=0.2, peak=2, average=None, modes=None):
    rail = {"voltage": 5}
    if peak is not None:
        rail["max_a"] = peak
    if average is not None:
        rail["load_a"] = average
    d = design([part("J1", {"1": "V"}), part("U1", {"1": "V"})], nets={"V": rail})
    d["routing"] = {"audit": {"thermal_modes": modes or {}}}
    dump = board(
        [track("V", (0, 0), (length, 0), w=width)],
        pads=[pad("J1", "1", "V", 0, 0), pad("U1", "1", "V", length, 0)],
    )
    return d, dump


def path(r):
    return r["power"]["paths"][0]["loads_measured"][0]


def test_peak_only_and_bounded_average():
    unknown = audit.audit(*example())
    assert path(unknown)["thermal"]["classification"] == "needs_load_data"
    assert unknown["status"] == "unverified"
    playback = audit.audit(*example(average=0.01))
    m = path(playback)
    assert m["drop_mv"] == path(unknown)["drop_mv"]
    assert m["over_rise"] == path(unknown)["over_rise"]
    assert m["thermal"]["classification"] == "peak_sensitive"
    mode = m["thermal"]["modes"][0]
    assert mode["rms_a"] == pytest.approx([0.01, math.sqrt(0.02)], abs=1e-6)
    assert mode["loss_mw"][1] == pytest.approx(m["loss_mw"] * 0.005, abs=0.001)
    assert all(
        "measured" not in f for f in playback["findings"] if f.get("classification")
    )
    assert (
        path(audit.audit(*example(average=0.6)))["thermal"]["classification"]
        == "needs_waveform"
    )


def test_sustained_load_and_short_neck():
    modes = {"stress": {"V": {"continuous_a": 2}}}
    long = audit.audit(*example(modes=modes))
    short = audit.audit(*example(length=2, modes=modes))
    a, b = [path(r)["thermal"] for r in (long, short)]
    assert a["classification"] == "sustained_risk" and long["status"] == "unverified"
    assert b["classification"] == "model_disagreement"
    assert b["ipc_at_input_c"] == a["ipc_at_input_c"]
    assert a["axial_at_input_c"] == pytest.approx(b["axial_at_input_c"] * 25, abs=0.02)
    assert a["screen_threshold_a"]["axial"] < 2
    assert not long["power"]["thermal"]["readings"]


def test_splitting_track_does_not_fake_cooling():
    d, q = example(modes={"stress": {"V": {"rms_a": 1.8}}})
    before = path(audit.audit(d, q))["thermal"]
    # Interior endpoints must stay outside the pads. Nodes inside a pad are shorted.
    q["tracks"] = board(
        [track("V", (10 * i / 12, 0), (10 * (i + 1) / 12, 0), w=0.2) for i in range(12)]
    )["tracks"]
    after = path(audit.audit(d, q))["thermal"]
    # The reported primitive is shorter, but the electrical and heating estimates must match.
    assert (
        after.pop("critical_section")["length_mm"]
        < before.pop("critical_section")["length_mm"]
    )
    assert after == before


def test_duty_and_worst_of_multiple_modes():
    d, q = example(
        modes={
            "stress": {"V": {"continuous_a": 2}},
            "idle": {"V": {"low_a": 0.1, "high_a": 1, "duty": 0.03}},
        }
    )
    r = audit.audit(d, q)
    t = path(r)["thermal"]
    assert t["classification"] == "sustained_risk"
    assert t["modes"][1]["classification"] == "peak_sensitive"
    assert t["modes"][1]["rms_a"][0] == pytest.approx(math.sqrt(0.0397), abs=1e-6)
    assert r["status"] == "unverified"


@pytest.mark.parametrize(
    "spec",
    [
        {"mean_a": 3},
        {"rms_a": -1},
        {"mean_a": float("nan")},
        {"duty": 0.2},
        {"low_a": 0.1, "high_a": 1, "duty": 1.1},
        {"continuous_a": True},
        {"mean_a": 0.1, "rms_a": 0.2},
    ],
)
def test_invalid_thermal_mode_does_not_clear_warning(spec):
    r = audit.audit(*example(average=0.01, modes={"play": {"V": spec}}))
    assert r["status"] == "unverified"
    assert path(r)["thermal"]["classification"] == "needs_load_data"


def test_average_only_unverified_and_unknown_stack():
    assert (
        path(audit.audit(*example(peak=None, average=0.5)))["thermal"]["classification"]
        == "unverified"
    )
    d, q = example(average=0.01)
    d["board"]["stack"] = {"name": "unspecified"}
    t = path(audit.audit(d, q))["thermal"]
    assert t["classification"] == "unverified"
    assert t["axial_at_input_c"] is None


def test_per_load_not_scaled_as_one_waveform():
    d, q = example(average=0.01)
    r = audit.audit(d, q, {"V": {"U1": 1}})
    assert path(r)["thermal"]["classification"] == "unverified"


def reading(hot=62, uncertainty=1):
    return {
        "net": "V",
        "mode": "charge",
        "site": "charging connector",
        "hotspot_c": hot,
        "uncertainty_c": uncertainty,
        "ambient_c": 25,
        "source": "synthetic test",
    }


@pytest.mark.parametrize(
    "hot,expected,status",
    [
        (62, "measured_over_limit", "failed"),
        (61, "inconclusive", "unverified"),
        (49, "measured_rise_exceeded", "unverified"),
        (34, "within_measured_limits", "passed"),
    ],
)
def test_independent_bench_evidence(hot, expected, status):
    d, q = example(peak=0.3, width=1)
    d["routing"]["audit"]["max_temperature_c"] = {"charging connector": 60}
    bench = {"board_sha256": "a" * 64, "readings": [reading(hot)]}
    r = audit.audit(d, q, thermal_evidence=bench, board_hash="a" * 64)
    assert r["power"]["thermal"]["readings"][0]["classification"] == expected
    assert r["status"] == status


def test_stale_or_malformed_measurement_prevents_verified_result():
    d, q = example(peak=0.3, width=1)
    for item in (
        {"board_sha256": "b" * 64, "readings": [reading()]},
        {"board_sha256": "a" * 64, "readings": [reading(62, -1)]},
    ):
        r = audit.audit(d, q, thermal_evidence=item, board_hash="a" * 64)
        assert not r["power"]["thermal"]["readings"]
        assert r["status"] == "unverified"


def test_run_imports_actual_measurements_and_retains_peak_drop_error(
    tmp_path, monkeypatch
):
    d, q = example(average=0.01)
    cfg = d["routing"]["audit"]
    cfg.update(max_temperature_c={"charging connector": 60}, max_drop_v={"V": 0.01})
    pcb = tmp_path / "test.kicad_pcb"
    pcb.write_bytes(b"board")
    data = tmp_path / "design.json"
    data.write_text(json.dumps(d))
    bench = tmp_path / "measurements.json"
    bench.write_text(
        json.dumps(
            {
                "measurements": {},
                "routing_thermal": {
                    "board_sha256": hashlib.sha256(b"board").hexdigest(),
                    "readings": [reading(31), reading(65)],
                },
            }
        )
    )
    monkeypatch.setattr(audit, "kicad_dump", lambda *a: q)
    result = audit.run(data, pcb)
    assert result["status"] == "failed"
    assert result["counts"]["error"] == 2
    assert (
        result["measurements_sha256"] == hashlib.sha256(bench.read_bytes()).hexdigest()
    )
    assert path(result)["thermal"]["classification"] == "peak_sensitive"
    assert path(result)["status"] == "failed"


def test_profile_targets_only_selected_load():
    from test_routing_audit import _supply

    d, q = _supply(w=0.2)
    d["routing"] = {
        "audit": {
            "currents_a": {"VIN": 2},
            "thermal_modes": {
                "play": {"VIN": {"mean_a": 0.01}},
                "high": {"VIN": {"load": "U1", "continuous_a": 2}},
            },
        }
    }
    r = audit.audit(d, q)
    loads = {m["to"]: m["thermal"] for m in r["power"]["paths"][0]["loads_measured"]}
    assert loads["U1"]["classification"] == "sustained_risk"
    assert loads["U2"]["classification"] == "peak_sensitive"
    d["routing"]["audit"]["thermal_modes"]["high"]["VIN"]["load"] = "missing"
    assert audit.audit(d, q)["status"] == "unverified"


def test_no_limit_or_invalid_file_never_hides_errors(tmp_path, monkeypatch):
    d, q = example(peak=0.3, width=1)
    bench = {"board_sha256": "a" * 64, "readings": [reading(31)]}
    r = audit.audit(d, q, thermal_evidence=bench, board_hash="a" * 64)
    assert r["power"]["thermal"]["readings"][0]["classification"] == "no_site_limit"
    assert r["status"] == "unverified"
    d["routing"]["audit"]["max_drop_v"] = {"V": 0.00001}
    pcb = tmp_path / "sample.kicad_pcb"
    pcb.write_bytes(b"sample")
    design_file = tmp_path / "design.json"
    design_file.write_text(json.dumps(d))
    (tmp_path / "measurements.json").write_text("{")
    monkeypatch.setattr(audit, "kicad_dump", lambda *a: q)
    r = audit.run(design_file, pcb)
    assert r["status"] == "failed"
    assert any(
        f["check"] == "thermal" and f["severity"] == "unverified" for f in r["findings"]
    )


def test_report_and_template_include_provenance(tmp_path):
    from autoeda.kicad.thermal_report import write

    d, q = example(modes={"active": {"V": {"mean_a": 0.01, "source": "test fixture"}}})
    r = audit.audit(d, q)
    r["board"] = {"sha256": "a" * 64}
    write(tmp_path, r)
    report = (tmp_path / "thermal.md").read_text()
    assert "test fixture" in report and "Peak sensitive" in report
    assert "No valid measurements" in report
    template = json.loads((tmp_path / "thermal.template.json").read_text())
    assert template["routing_thermal"]["board_sha256"] == "a" * 64
    assert not (tmp_path / "measurements.json").exists()
