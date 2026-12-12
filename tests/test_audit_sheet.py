"""Numerical and routing-audit checks using only synthetic copper."""
import math

import pytest

from autoeda.kicad import audit, audit_net, audit_sheet, thermal_report
from test_routing_audit import STACK2, board, pad, track, via
from test_trace_heat import example, path

pytest.importorskip("scipy")
pytest.importorskip("shapely")


def estimate(dump, stack=STACK2):
    nc = audit_net.build(dump, "V", stack)
    return audit_sheet.compare(nc, [("J1", "U1")])[("J1", "U1")]


def test_rectangular_sheet_matches_squares_and_ignores_overlaps():
    _, dump = example(length=11, width=0.5)
    row = estimate(dump)
    expected = 1000 * audit_net.RHO_OHM_MM * 10 / (0.035 * 0.5)
    assert row["status"] == "converged"
    assert row["r_mohm"] == pytest.approx(expected, rel=0.008)
    dump["tracks"] = board([
        track("V", (0, 0), (6, 0)), track("V", (4, 0), (11, 0)),
        track("V", (4, 0), (6, 0)),
    ])["tracks"]
    assert estimate(dump)["r_mohm"] == pytest.approx(row["r_mohm"], rel=1e-7)


def test_pad_contacts_and_parallel_branches():
    pads = [pad(ref, k, "V", x, y, half=0.25) for ref, x in [("J1", 0), ("U1", 10)]
            for k, y in [("1", 0), ("2", 2)]]
    tracks = [track("V", (0, y), (10, y)) for y in (0, 2)]
    both = estimate(board(tracks, pads=pads))
    single = estimate(board(tracks[:1], pads=pads[::2]))
    assert both["r_mohm"] == pytest.approx(single["r_mohm"] / 2)


def test_barrel_scales_with_actual_stack_and_plating():
    dump = board(
        [track("V", (0, 0), (2, 0)), track("V", (2, 0), (4, 0), layer="B.Cu")],
        vias=[via("V", 2, 0)],
        pads=[pad("J1", "1", "V", 0, 0), pad("U1", "1", "V", 4, 0, layer="B.Cu")],
    )
    st = audit_net.Stack(STACK2.layers, STACK2.thickness, {"F.Cu": 0, "B.Cu": 1.0})
    first = estimate(dump, st)
    st.depth["B.Cu"] += 1
    second = estimate(dump, st)
    p = st.plating_mm
    barrel = 1000 * audit_net.RHO_OHM_MM / (math.pi * (0.3 - p) * p)
    assert second["r_mohm"] - first["r_mohm"] == pytest.approx(barrel, rel=1e-5)
    dump["vias"] = []
    assert estimate(dump, st)["status"] == "unverified"


def test_larger_sheet_estimate_drives_drop_loss_and_thermal_limits():
    # Short primitives within one another's widths are shorted in the track model.
    d, dump = example(width=0.5, peak=2, modes={"run": {"V": {"continuous_a": 1}}})
    dump["tracks"] = board([track("V", (0, 0), (2, 0))] + [
        track("V", (2 + i / 5, 0), (2 + (i + 1) / 5, 0)) for i in range(40)
    ])["tracks"]
    cfg = d["routing"]["audit"]
    cfg.update(temp_c=20, max_drop_v={"V": 0.01})
    report = audit.audit(d, dump)
    m = path(report)
    assert m["sheet"]["status"] == "converged"
    assert m["resistance_model"] == "sheet"
    assert m["track_r_mohm"] < 5 < m["r_mohm"]
    assert m["drop_mv"] == pytest.approx(2 * m["sheet"]["r_mohm"], abs=0.05)
    assert m["loss_mw"] == pytest.approx(4 * m["r_mohm"], abs=0.08)
    assert m["thermal"]["modes"][0]["loss_mw"][0] == pytest.approx(m["r_mohm"], abs=0.01)
    assert m["status"] == report["status"] == "failed"
    report["board"] = {"sha256": "a" * 64}
    assert "sheet | converged" in thermal_report.review(report)


def test_lower_estimate_cannot_relax_existing_drop_limit():
    d, dump = example(width=0.5)
    d["routing"]["audit"].update(temp_c=20, max_drop_v={"V": 0.019})
    m = path(audit.audit(d, dump))
    assert m["sheet"]["r_mohm"] < m["track_r_mohm"]
    assert m["resistance_model"] == "track"
    assert m["status"] == "failed"


def test_refinement_retries_and_rejects_instability(monkeypatch):
    d, dump = example(width=1, peak=0.3)
    values = iter([0.002, 0.003, 0.00301, 0.002, 0.003, 0.005])
    monkeypatch.setattr(audit_sheet, "_solve", lambda *_: next(values))
    row = estimate(dump)
    assert len(row["meshes"]) == 3 and row["status"] == "converged"
    report = audit.audit(d, dump)
    m = path(report)
    assert m["sheet"]["status"] == "unverified"
    assert m["resistance_model"] == "track"
    assert m["thermal"]["classification"] == "unverified"
    assert report["status"] == "unverified"


def test_limits_fail_closed_and_track_failures_survive(monkeypatch):
    d, dump = example()
    monkeypatch.setattr(audit_sheet, "MAX_PIXELS", 10)
    d["routing"]["audit"]["max_drop_v"] = {"V": 0.001}
    report = audit.audit(d, dump)
    assert "size limit" in path(report)["sheet"]["reason"]
    assert report["status"] == "failed"
    assert any(f["severity"] == "unverified" and "sheet" in f["message"] for f in report["findings"])


def test_explicit_skip_and_unsupported_inputs():
    d, dump = example()
    cfg = d["routing"]["audit"]
    cfg["sheet_resistance"] = False
    assert path(audit.audit(d, dump))["sheet"]["status"] == "skipped"
    cfg["sheet_resistance"] = "false"
    with pytest.raises(ValueError, match="sheet_resistance"):
        audit.audit(d, dump)
    cfg["sheet_resistance"] = True
    assert path(audit.audit(d, dump, {"V": {"U1": 1}}))["sheet"]["reason"] == "simultaneous loads"
    dump["pads"][0]["poly"] = []
    assert estimate(dump)["status"] == "unverified"


def test_convergence_for_one_load_survives_budget_limit_for_another(monkeypatch):
    _, dump = example(width=0.5)
    dump["pads"].append(pad("U2", "1", "V", 4, 0))
    nc = audit_net.build(dump, "V", STACK2)
    values = iter([0.01, 0.02, 0.0101, 0.015])
    monkeypatch.setattr(audit_sheet, "_solve", lambda *_: next(values))
    monkeypatch.setattr(audit_sheet, "MAX_NODES", 14500)
    pairs = [("J1", "U1"), ("J1", "U2")]
    checks = audit_sheet.compare(nc, pairs)
    assert checks[pairs[0]]["status"] == "converged"
    assert checks[pairs[1]]["status"] == "unverified"
    assert "limit" in checks[pairs[1]]["reason"]


def test_unresolved_track_currents_cannot_pass_width_screen():
    d, dump = example(width=1, peak=0.3)
    dump["tracks"] = board(
        [track("V", (i / 5, 0), ((i + 1) / 5, 0), w=1) for i in range(50)]
    )["tracks"]
    m = path(audit.audit(d, dump))
    assert m["track_r_mohm"] == 0
    assert m["sheet"]["status"] == "converged"
    assert m["drop_mv"] > 0
    assert m["thermal"]["classification"] == "unverified"
