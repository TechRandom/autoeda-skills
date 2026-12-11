"""Routing audit (autoeda.kicad.audit): measurements on small made-up boards, and one real board
through KiCad when it is installed."""

from __future__ import annotations

import json
import math
import re
import shutil
from pathlib import Path

import pytest

from autoeda.kicad import audit, audit_net, audit_pairs, audit_power
from autoeda.kicad.audit_net import RHO_OHM_MM

REPO = Path(__file__).resolve().parents[1]


def square(x, y, half=0.5):
    return [{"outline": [[x - half, y - half], [x + half, y - half], [x + half, y + half], [x - half, y + half]], "holes": []}]


def pad(ref, num, net, x, y, layer="F.Cu", half=0.5):
    return {"ref": ref, "num": num, "net": net, "at": [x, y], "layers": [layer], "hole": False, "drill": 0.0,
            "plated": True, "side": "top", "poly": square(x, y, half)}


def track(net, a, b, w=0.5, layer="F.Cu", tid=None):
    return {"id": tid, "net": net, "layer": layer, "start": list(a), "end": list(b), "w": w, "locked": False}


def board(tracks=(), vias=(), pads=(), zones=(), layers=("F.Cu", "B.Cu")):
    ts = []
    for i, t in enumerate(tracks):
        ts.append({**t, "id": t["id"] or f"t{i}"})
    vs = [{**v, "id": v.get("id") or f"v{i}"} for i, v in enumerate(vias)]
    return {"copper_layers": list(layers), "nets": {}, "tracks": ts, "vias": vs, "pads": list(pads), "zones": list(zones),
            "outline": []}


def via(net, x, y, d=0.6, drill=0.3, top="F.Cu", bottom="B.Cu"):
    return {"net": net, "at": [x, y], "d": d, "drill": drill, "top": top, "bottom": bottom, "type": 4, "locked": False}


def design(parts, nets=None, netclasses=None, **extra):
    return {"board": {"copper_layers": 2}, "nets": nets or {}, "netclasses": netclasses or {},
            "parts": parts, **extra}


def part(ref, pads, value=None):
    p = {"ref": ref, "pads": pads, "mpn": f"NO-MODEL-{ref}"}
    if value is not None:
        p["value"] = value
    return p


STACK2 = audit.stack_for({"board": {"copper_layers": 2}}, ["F.Cu", "B.Cu"])


# ---- the resistor network ----------------------------------------------------------------------

def test_track_resistance_is_rho_l_over_wt():
    d = board([track("V", (0, 0), (10, 0), w=0.5)], pads=[pad("J1", "1", "V", 0, 0), pad("U1", "1", "V", 10, 0)])
    nc = audit_net.build(d, "V", STACK2)
    sol = audit_net.solve(nc, nc.part_nodes("J1"), nc.part_nodes("U1"))
    assert sol.ohms == pytest.approx(RHO_OHM_MM * 10 / (0.5 * 0.035), rel=1e-6)


def test_parallel_tracks_halve_and_a_via_adds_its_barrel():
    d = board([track("V", (0, 0), (10, 0)), track("V", (0, 0), (0, 2)), track("V", (0, 2), (10, 2)),
               track("V", (10, 2), (10, 0))],
              pads=[pad("J1", "1", "V", 0, 0), pad("U1", "1", "V", 10, 0)])
    nc = audit_net.build(d, "V", STACK2)
    r_line = RHO_OHM_MM * 10 / (0.5 * 0.035)
    r_loop = RHO_OHM_MM * 14 / (0.5 * 0.035)
    assert audit_net.solve(nc, nc.part_nodes("J1"), nc.part_nodes("U1")).ohms == pytest.approx(
        r_line * r_loop / (r_line + r_loop), rel=1e-6)

    d = board([track("V", (0, 0), (5, 0)), track("V", (5, 0), (10, 0), layer="B.Cu")], vias=[via("V", 5, 0)],
              pads=[pad("J1", "1", "V", 0, 0), pad("U1", "1", "V", 10, 0, layer="B.Cu")])
    nc = audit_net.build(d, "V", STACK2)
    dz = STACK2.depth["B.Cu"] - STACK2.depth["F.Cu"]
    barrel = RHO_OHM_MM * dz / (math.pi * (0.3 - 0.018) * 0.018)
    assert audit_net.solve(nc, nc.part_nodes("J1"), nc.part_nodes("U1")).ohms == pytest.approx(
        2 * RHO_OHM_MM * 5 / (0.5 * 0.035) + barrel, rel=1e-6)


def test_a_track_ending_on_another_track_splits_it():
    d = board([track("V", (0, 0), (10, 0)), track("V", (4, 0), (4, 6))],
              pads=[pad("J1", "1", "V", 0, 0), pad("U1", "1", "V", 10, 0), pad("U2", "1", "V", 4, 6)])
    nc = audit_net.build(d, "V", STACK2)
    sol = audit_net.solve(nc, nc.part_nodes("J1"), nc.part_nodes("U2"))
    assert sol.ohms == pytest.approx(RHO_OHM_MM * 10 / (0.5 * 0.035), rel=1e-6)   # 4 mm along, 6 mm up
    assert not nc.dangling


def test_a_part_with_two_pads_of_one_number_keeps_both():
    d = board([track("SW", (0, 0), (5, 0)), track("SW", (5, 0), (10, 0))],
              pads=[pad("SW1", "1", "SW", 0, 0), pad("SW1", "1", "SW", 5, 0), pad("U1", "1", "SW", 10, 0)])
    nc = audit_net.build(d, "SW", STACK2)
    assert len(nc.part_nodes("SW1")) == 2 and not nc.dangling


# ---- widths, connectivity, parity --------------------------------------------------------------

def test_track_below_the_fabricators_minimum_fails_and_a_neck_at_a_pin_does_not_warn():
    dsg = design([part("J1", {"1": "SIG"}), part("U1", {"1": "SIG"})],
                 netclasses={"Default": {"track_mm": 0.2, "nets": ["SIG"]}})
    d = board([track("SIG", (0, 0), (0.6, 0), w=0.15), track("SIG", (0.6, 0), (5, 0), w=0.06), track("SIG", (5, 0), (10, 0), w=0.2)],
              pads=[pad("J1", "1", "SIG", 0, 0), pad("U1", "1", "SIG", 10, 0)])
    r = audit.audit(dsg, d)
    assert r["status"] == "failed"
    errs = [f for f in r["findings"] if f["severity"] == "error"]
    assert len(errs) == 1 and errs[0]["check"] == "width" and errs[0]["measured"] == 0.06
    assert r["widths"]["nets"]["SIG"]["necks_at_pins"] == 1      # the 0.6 mm piece at J1's pad


def test_a_net_split_in_two_fails_unless_a_pour_joins_it():
    dsg = design([part("J1", {"1": "V"}), part("U1", {"1": "V"})])
    pads = [pad("J1", "1", "V", 0, 0), pad("U1", "1", "V", 10, 0)]
    d = board([track("V", (0, 0), (4, 0)), track("V", (6, 0), (10, 0))], pads=pads)
    r = audit.audit(dsg, d)
    assert r["status"] == "failed" and r["connectivity"]["split"][0]["net"] == "V"
    zone = {"net": "V", "name": "", "layers": ["F.Cu"], "rule_area": False, "filled": True,
            "fills": {"F.Cu": [{"outline": [[3, -1], [7, -1], [7, 1], [3, 1]], "holes": []}]}}
    r = audit.audit(dsg, {**d, "zones": [zone]})
    assert not r["connectivity"]["split"]


def test_board_pads_that_disagree_with_the_design_fail():
    dsg = design([part("J1", {"1": "V"}), part("U1", {"1": "W"}), part("U2", {"1": "V"})])
    d = board([track("V", (0, 0), (10, 0))], pads=[pad("J1", "1", "V", 0, 0), pad("U1", "1", "V", 10, 0)])
    r = audit.audit(dsg, d)
    assert r["parity"]["mismatch_count"] == 1 and r["parity"]["missing"] == ["U2"]
    assert r["status"] == "failed"


# ---- power paths -------------------------------------------------------------------------------

def _supply(w=0.5):
    # J1 -> junction at (5, 0) -> U1 at (10, 0) and U2 at (5, 5)
    pads = [pad("J1", "1", "VIN", 0, 0), pad("U1", "1", "VIN", 10, 0), pad("U2", "1", "VIN", 5, 5)]
    d = board([track("VIN", (0, 0), (5, 0), w=w), track("VIN", (5, 0), (10, 0), w=w), track("VIN", (5, 0), (5, 5), w=w)], pads=pads)
    dsg = design([part("J1", {"1": "VIN"}), part("U1", {"1": "VIN"}), part("U2", {"1": "VIN"})], nets={"VIN": {"voltage": 5.0}})
    return dsg, d


def test_drop_is_judged_against_the_designs_limit():
    dsg, d = _supply(w=0.2)
    dsg["routing"] = {"audit": {"currents_a": {"VIN": 2.0}, "max_drop_v": {"VIN": 0.04}, "temp_c": 20}}
    r = audit.audit(dsg, d)
    path = r["power"]["paths"][0]
    assert path["sources"] == ["J1"] and sorted(path["loads"]) == ["U1", "U2"]
    m = {x["to"]: x for x in path["loads_measured"]}
    r10 = RHO_OHM_MM * 10 / (0.2 * 0.035)
    assert m["U1"]["r_mohm"] == pytest.approx(r10 * 1000, rel=1e-3)
    assert m["U1"]["drop_mv"] == pytest.approx(2.0 * r10 * 1000, rel=1e-3)
    assert m["U1"]["status"] == "failed" and r["status"] == "failed"
    assert any(f["check"] == "power" and f["severity"] == "warning" and "IPC-2221" in f["message"] for f in r["findings"])


def test_per_load_currents_add_up_in_shared_copper():
    dsg, d = _supply()
    dsg["routing"] = {"audit": {"currents_a": {"VIN": {"U1": 1.0, "U2": 0.5}}, "temp_c": 20}}
    r = audit.audit(dsg, d)
    m = {x["to"]: x for x in r["power"]["paths"][0]["loads_measured"]}
    r5 = RHO_OHM_MM * 5 / (0.5 * 0.035)
    assert m["U1"]["drop_mv"] == pytest.approx((1.5 * r5 + 1.0 * r5) * 1000, abs=0.06)
    assert m["U2"]["drop_mv"] == pytest.approx((1.5 * r5 + 0.5 * r5) * 1000, abs=0.06)


def test_a_path_only_a_pour_completes_is_unverified_not_passed():
    dsg = design([part("J1", {"1": "V"}), part("U1", {"1": "V"})], nets={"V": {"voltage": 3.3, "max_a": 1.0}})
    zone = {"net": "V", "name": "", "layers": ["F.Cu"], "rule_area": False, "filled": True,
            "fills": {"F.Cu": [{"outline": [[3, -1], [7, -1], [7, 1], [3, 1]], "holes": []}]}}
    d = board([track("V", (0, 0), (4, 0)), track("V", (6, 0), (10, 0))], zones=[zone],
              pads=[pad("J1", "1", "V", 0, 0), pad("U1", "1", "V", 10, 0)])
    r = audit.audit(dsg, d)
    assert r["status"] == "unverified"
    assert r["power"]["paths"][0]["loads_measured"][0]["status"] == "unverified"


def test_a_net_with_no_current_is_measured_but_unverified():
    dsg, d = _supply()
    dsg["routing"] = {"widen_mm": {"VIN": 0.8}}
    r = audit.audit(dsg, d)
    assert r["status"] == "unverified"
    assert all("r_mohm" in m for m in r["power"]["paths"][0]["loads_measured"])


def test_a_sense_resistor_chain_adds_up():
    dsg = design([part("J1", {"1": "A"}), part("R1", {"1": "A", "2": "B"}, value="0.01"), part("U1", {"1": "B"})],
                 nets={"A": {"voltage": 4.0}, "B": {"voltage": 4.0}})
    dsg["routing"] = {"audit": {"currents_a": {"A": 1.0, "B": 1.0}}}
    d = board([track("A", (0, 0), (5, 0)), track("B", (6, 0), (10, 0))],
              pads=[pad("J1", "1", "A", 0, 0), pad("R1", "1", "A", 5, 0), pad("R1", "2", "B", 6, 0), pad("U1", "1", "B", 10, 0)])
    r = audit.audit(dsg, d)
    chain = r["power"]["chains"][0]
    assert chain["nets"] == ["A", "B"] and chain["parts_mohm"] == {"R1": 10.0}
    assert chain["total_mohm"] == pytest.approx(10.0 + 9 * RHO_OHM_MM / (0.5 * 0.035) * 1000, rel=1e-3)


# ---- fast pairs --------------------------------------------------------------------------------

def test_pair_skew_coupling_and_a_stub_are_measured():
    cls = {"USB": {"track_mm": 0.2, "clearance_mm": 0.15, "pair_ohm": 90, "nets": ["D_P", "D_N"]}}
    dsg = design([part("J1", {"1": "D_P", "2": "D_N"}), part("U1", {"1": "D_P", "2": "D_N"}), part("TP1", {"1": "D_P"})],
                 netclasses=cls, routing={"audit": {"coupled_gap_mm": 0.5}})
    pads = [pad("J1", "1", "D_P", 0, 0, half=0.1), pad("J1", "2", "D_N", 0, 0.4, half=0.1),
            pad("U1", "1", "D_P", 20, 0, half=0.1), pad("U1", "2", "D_N", 20, 0.4, half=0.1),
            pad("TP1", "1", "D_P", 10, -5, half=0.5)]
    tracks = [track("D_P", (0, 0), (20, 0), w=0.2), track("D_P", (10, 0), (10, -5), w=0.2),
              track("D_N", (0, 0.4), (10, 0.4), w=0.2), track("D_N", (10, 0.4), (12, 3), w=0.2),
              track("D_N", (12, 3), (14, 0.4), w=0.2), track("D_N", (14, 0.4), (20, 0.4), w=0.2)]
    r = audit.audit(dsg, board(tracks, pads=pads))
    pair = r["signals"]["pairs"][0]
    assert pair["pair"] == ["D_P", "D_N"] and pair["between"] == ["J1", "U1"]
    detour = 2 * math.hypot(2, 2.6) - 4
    assert pair["skew_mm"] == pytest.approx(detour, abs=0.01)
    assert pair["gap_mm"]["min"] == pytest.approx(0.2, abs=1e-6)
    assert 0.7 < pair["coupled_fraction"] < 0.95
    stub = pair["nets"]["D_P"]["stubs"][0]
    assert stub["length_mm"] == pytest.approx(5.0, abs=0.01) and stub["to"] == ["TP1.1"]
    msgs = [f["message"] for f in r["findings"]]
    assert any("differ by" in m for m in msgs) and any("branch off" in m for m in msgs)


def test_partner_names():
    nets = {"USB_DP", "USB_DN", "X_P", "X_N", "A+", "A-"}
    assert audit_pairs.partner("USB_DP", nets) == "USB_DN"
    assert audit_pairs.partner("X_N", nets) == "X_P"
    assert audit_pairs.partner("A+", nets) == "A-"
    assert audit_pairs.partner("SOLO", nets) is None


# ---- the entry point ---------------------------------------------------------------------------

def test_run_without_a_board_writes_an_unverified_report(tmp_path):
    dsg = tmp_path / "design.json"
    dsg.write_text(json.dumps(design([])), encoding="utf-8")
    pcb = tmp_path / "missing.kicad_pcb"
    r = audit.run(dsg, pcb)
    assert r["status"] == "unverified" and r["findings"][0]["check"] == "tool"
    assert json.loads((tmp_path / "audit.json").read_text(encoding="utf-8"))["status"] == "unverified"


def _kicad():
    try:
        from autoeda.kicad.paths import kicad_python
        return kicad_python().exists()
    except FileNotFoundError:
        return False


USB_LDO = REPO / "spike" / "usb_ldo"


@pytest.mark.skipif(not _kicad() or not (USB_LDO / "out" / "usb_ldo.kicad_pcb").exists(),
                    reason="needs KiCad and the routed USB-LDO example")
def test_usb_ldo_board_through_kicad(tmp_path):
    src = USB_LDO / "out" / "usb_ldo.kicad_pcb"
    pcb = tmp_path / src.name
    shutil.copy2(src, pcb)
    r = audit.run(USB_LDO / "design.json", pcb, currents={"VBUS": 0.5, "+3V3": 0.3})
    assert r["schema"] == audit.SCHEMA and (tmp_path / "audit.json").exists()
    assert r["counts"]["error"] == 0, [f for f in r["findings"] if f["severity"] == "error"]
    assert not r["connectivity"]["split"] and r["parity"]["mismatch_count"] == 0
    measured = [m for p in r["power"]["paths"] for m in p["loads_measured"] if "r_mohm" in m]
    assert measured and all(m["r_mohm"] > 0 for m in measured)

    # the same board with one track narrowed below JLC's two-layer minimum
    text = pcb.read_text(encoding="utf-8")
    narrowed = re.sub(r"(\(segment\b.*?\(width )([0-9.]+)", lambda m: m.group(1) + "0.06", text, count=1, flags=re.S)
    assert narrowed != text
    pcb.write_bytes(narrowed.encode("utf-8"))
    r = audit.run(USB_LDO / "design.json", pcb, currents={"VBUS": 0.5, "+3V3": 0.3})
    assert r["status"] == "failed"
    assert any(f["check"] == "width" and f["severity"] == "error" and f["measured"] == 0.06 for f in r["findings"])
