"""Revision comparison on synthetic boards: no KiCad, no real project data."""
from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from autoeda import compare
from autoeda.project import sha

NAME = "cmp_demo"


# ---------------------------------------------------------------- fixtures

def base_design() -> dict:
    return {
        "schema_version": 1, "name": NAME,
        "board": {"origin_mm": [100, 100], "size_mm": [30, 20], "copper_layers": 2, "thickness_mm": 1.6,
                  "mounting": {"screw": "M2", "extra": [{"ref": "H1", "at_mm": [127, 117]}]}},
        "nets": {"+3V3": {"voltage": 3.3}, "VBUS": {"voltage": 5.0}},
        "netclasses": {"Default": {"track_mm": 0.25, "clearance_mm": 0.2, "via_mm": 0.7, "via_drill_mm": 0.3}},
        "product": {"anchors": [{"refs": ["J1"], "face": "back", "why": "cable leaves at the back"}]},
        "parts": [
            {"ref": "U1", "role": "MCU", "footprint": "RF_Module:Demo_Module", "mpn": "ESP32-C3-MINI-1",
             "lcsc": "C1", "pads": {"1": "GND", "2": "+3V3", "3": "SDA", "4": "SCL", "5": "LED"},
             "at_mm": [110.0, 110.0], "rot_deg": 0},
            {"ref": "U2", "role": "humidity sensor", "footprint": "Sensor_Humidity:Demo_DFN4", "mpn": "SHT40-AD1B",
             "lcsc": "C2", "pads": {"1": "SDA", "2": "SCL", "3": "+3V3", "4": "GND"},
             "at_mm": [120.0, 110.0], "rot_deg": 90},
            {"ref": "R1", "footprint": "Resistor_SMD:R_0603_1608Metric", "mpn": "0603WAF1001T5E", "lcsc": "C3",
             "value": "1k", "pads": {"1": "LED", "2": "N1"}, "at_mm": [105.0, 115.0], "rot_deg": 0},
            {"ref": "D1", "footprint": "LED_SMD:LED_0603_1608Metric", "mpn": "19-217/GHC", "lcsc": "C4",
             "pads": {"1": "N1", "2": "GND"}, "at_mm": [108.0, 115.0], "rot_deg": 0},
            {"ref": "J1", "footprint": "Connector_Demo:Header_1x02", "mpn": "HDR-2", "lcsc": "C5",
             "pads": {"1": "VBUS", "2": "GND"}, "at_mm": [102.0, 105.0], "rot_deg": 0,
             "place": {"edge": "left"}},
            {"ref": "R2", "footprint": "Resistor_SMD:R_0603_1608Metric", "mpn": "0603WAF1002T5E", "lcsc": "C6",
             "value": "10k", "pads": {"1": "SDA", "2": "+3V3"}, "dnp": True},
        ],
    }


def base_copper() -> dict:
    return {
        "tracks": [
            {"net": "SDA", "start": (112.0, 110.0), "end": (120.0, 110.0), "layer": "F.Cu"},
            {"net": "SCL", "start": (113.0, 110.0), "end": (121.0, 111.0), "layer": "F.Cu"},
            {"net": "LED", "start": (114.0, 110.0), "end": (105.0, 115.0), "layer": "B.Cu", "locked": True},
            {"net": "VBUS", "start": (102.0, 105.0), "end": (110.0, 105.0), "layer": "F.Cu", "width": 0.5},
        ],
        "vias": [{"net": "GND", "at": (115.0, 112.0), "drill": 0.3},
                 {"net": "SCL", "at": (117.0, 111.0), "drill": 0.3}],
        "outline": [((100, 100), (130, 100)), ((130, 100), (130, 120)), ((130, 120), (100, 120)),
                    ((100, 120), (100, 100))],
    }


def _pads(part) -> list[tuple]:
    """Pad geometry: through-hole for the connector, SMD otherwise."""
    tht = part["ref"].startswith("J")
    return [(str(num), net, (i * 2.54 if tht else i * 1.0, 0.0), tht)
            for i, (num, net) in enumerate(part["pads"].items())]


def pcb_text(design: dict, copper: dict, locked_fps=()) -> str:
    lines = ['(kicad_pcb (version 20260206) (generator "pcbnew")',
             '\t(layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))']
    for p in design["parts"]:
        if p.get("dnp") or "at_mm" not in p:
            continue
        side = p.get("side", "top")
        layer = "B.Cu" if side == "bottom" else "F.Cu"
        rot = p.get("rot_deg", 0) + (180 if side == "bottom" else 0)
        lines.append(f'\t(footprint "{p["footprint"]}" (layer "{layer}") (at {p["at_mm"][0]} {p["at_mm"][1]} {rot})')
        if p["ref"] in locked_fps:
            lines.append("\t\t(locked yes)")
        lines.append(f'\t\t(property "Reference" "{p["ref"]}" (at 0 0 0))')
        tht = p["ref"].startswith("J")
        lines.append("\t\t(attr through_hole)" if tht else "\t\t(attr smd)")
        for num, net, (x, y), is_tht in _pads(p):
            if is_tht:
                lines.append(f'\t\t(pad "{num}" thru_hole circle (at {x} {y}) (size 1.7 1.7) (drill 1.0) '
                             f'(layers "*.Cu" "*.Mask") (net "{net}"))')
            else:
                lines.append(f'\t\t(pad "{num}" smd rect (at {x} {y}) (size 0.6 0.6) '
                             f'(layers "{layer}" "F.Mask") (net "{net}"))')
        lines.append("\t)")
    for i, t in enumerate(copper["tracks"]):
        lines.append(f'\t(segment (start {t["start"][0]} {t["start"][1]}) (end {t["end"][0]} {t["end"][1]}) '
                     f'(width {t.get("width", 0.25)}) (layer "{t["layer"]}") (net "{t["net"]}") '
                     + ("(locked yes) " if t.get("locked") else "") + f'(uuid "t{i}"))')
    for i, v in enumerate(copper["vias"]):
        lines.append(f'\t(via (at {v["at"][0]} {v["at"][1]}) (size {v.get("size", 0.7)}) (drill {v["drill"]}) '
                     f'(layers "F.Cu" "B.Cu") (net "{v["net"]}") (uuid "v{i}"))')
    for i, (a, b) in enumerate(copper["outline"]):
        lines.append(f'\t(gr_line (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (stroke (width 0.1) (type default)) '
                     f'(layer "Edge.Cuts") (uuid "e{i}"))')
    lines.append(")")
    return "\n".join(lines) + "\n"


def excellon(holes: list[tuple], plated: bool) -> str:
    tools = sorted({d for d, *_ in holes})
    out = ["M48", f"; #@! TF.FileFunction,{'Plated' if plated else 'NonPlated'},1,2,{'PTH' if plated else 'NPTH'}",
           "FMAT,2", "METRIC"]
    out += [f"T{i + 1}C{d:.3f}" for i, d in enumerate(tools)]
    out += ["%", "G90", "G05"]
    for i, d in enumerate(tools):
        out.append(f"T{i + 1}")
        out += [f"X{x:.2f}Y{-y:.2f}" for dd, x, y in holes if dd == d]
    out += ["M30"]
    return "\n".join(out) + "\n"


def make(tmp: Path, label: str, design=None, copper=None, *, pcb=True, release=True, run=False,
         firmware=None, locked_fps=(), mutate_release=None, artifacts=None) -> Path:
    design = design or base_design()
    copper = copper or base_copper()
    root = tmp / label
    out = root / "out"
    out.mkdir(parents=True)
    (root / "design.json").write_text(json.dumps(design, indent=1), encoding="utf-8")
    if run:
        (root / "manifest.json").write_text(json.dumps(
            {"run": label, "status": "completed", "completed": ["check", "verify"],
             "artifacts": artifacts if artifacts is not None else {}}), encoding="utf-8")
    if firmware is not None:
        (root / "firmware.json").write_text(json.dumps(firmware), encoding="utf-8")
    if not pcb:
        return root
    board = out / f"{NAME}.kicad_pcb"
    board.write_text(pcb_text(design, copper, locked_fps), encoding="utf-8")
    if not release:
        return root
    rel = out / "release"
    (rel / "gerbers").mkdir(parents=True)
    fitted = [p for p in design["parts"] if not p.get("dnp")]
    with (rel / f"{NAME}-bom.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Comment", "Designator", "Footprint", "LCSC Part #", "MPN", "Manufacturer"])
        for p in fitted:
            w.writerow([p.get("value", ""), p["ref"], p["footprint"].split(":")[1], p["lcsc"], p["mpn"], ""])
    with (rel / f"{NAME}-cpl.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Designator", "Mid X", "Mid Y", "Layer", "Rotation"])
        for p in fitted:
            w.writerow([p["ref"], f"{p['at_mm'][0]:.6f}", f"{-p['at_mm'][1]:.6f}", "Top", p.get("rot_deg", 0)])
    plated = [(v["drill"], *v["at"]) for v in copper["vias"]]
    for p in fitted:
        for _num, _net, (x, y), tht in _pads(p):
            if tht:
                plated.append((1.0, p["at_mm"][0] + x, p["at_mm"][1] + y))
    (rel / "gerbers" / f"{NAME}-PTH.drl").write_text(excellon(plated, True), encoding="ascii")
    (rel / "gerbers" / f"{NAME}-NPTH.drl").write_text(excellon([(2.2, 127.0, 117.0)], False), encoding="ascii")
    info = {"status": "candidate", "design_sha256": sha(root / "design.json"), "board_sha256": sha(board)}
    if mutate_release:
        mutate_release(rel, info)
    (rel / "release.json").write_text(json.dumps(info), encoding="utf-8")
    return root


def items(report, category):
    return [c["item"] for c in report["categories"][category]["changes"]]


# ---------------------------------------------------------------- identical and in-scope changes

def test_identical_revisions_pass_with_every_category_compared(tmp_path):
    a, b = make(tmp_path, "a"), make(tmp_path, "b")
    r = compare.run(a, b, expect="drills-only")
    assert r["status"] == "passed", r["unknown"]
    assert r["changed"] is False and not r["exceptions"] and not r["violations"]
    assert {k for k, v in r["categories"].items() if v["status"] == "compared"} == set(compare.CATEGORIES)
    assert r["categories"]["drills"]["source"] == "release Excellon files"
    assert "expected drill changes" in r["categories"]["drills"]["notes"][0]
    assert r["before"]["fitted"] == 5 and r["before"]["dnp"] == 1
    assert r["authorization"] == "none"


def test_drill_only_resize_passes_and_reports_resized_holes(tmp_path):
    a = make(tmp_path, "a")
    copper = base_copper()
    copper["vias"][1]["drill"] = 0.2
    design = base_design()
    design["netclasses"]["Default"]["via_drill_mm"] = 0.2
    b = make(tmp_path, "b", design, copper)
    r = compare.run(a, b, expect="drills-only")
    assert r["status"] == "passed", (r["exceptions"], r["unknown"])
    drills = r["categories"]["drills"]["changes"]
    assert [(c["kind"], c["before"], c["after"]) for c in drills] == [("changed", ["round", 0.3], ["round", 0.2])]
    assert items(r, "rules") == ["netclasses.Default.via_drill_mm"]
    assert any(x["check"] == "drill rules and fabrication tier" for x in r["recommendations"])


def test_board_holes_used_when_release_is_missing(tmp_path):
    a = make(tmp_path, "a", release=False)
    copper = base_copper()
    copper["vias"].append({"net": "GND", "at": (125.0, 118.0), "drill": 0.3})
    b = make(tmp_path, "b", copper=copper, release=False)
    r = compare.run(a, b)
    assert r["categories"]["drills"]["source"] == "pcb pads and vias"
    assert [c["kind"] for c in r["categories"]["drills"]["changes"]] == ["added"]
    assert r["categories"]["drills"]["changes"][0]["nets"] == ["GND"]
    # A new via is also copper, so a drill-only claim fails.
    r = compare.run(a, b, expect="drills-only")
    assert r["status"] == "failed"
    assert {c["category"] for c in r["exceptions"]} == {"copper"}


# ---------------------------------------------------------------- exceptions to a drill-only expectation

def test_drill_only_flags_a_moved_signal(tmp_path):
    a = make(tmp_path, "a")
    copper = base_copper()
    copper["vias"][1]["drill"] = 0.25
    copper["tracks"][0]["end"] = (120.0, 110.5)
    b = make(tmp_path, "b", copper=copper)
    r = compare.run(a, b, expect="drills-only")
    assert r["status"] == "failed"
    moved = [c for c in r["exceptions"] if c["category"] == "copper"]
    assert [c["item"] for c in moved] == ["tracks SDA"]
    assert moved[0]["before"] == 1 and moved[0]["after"] == 1
    assert any(x["check"] == "DRC and routing audit" and "SDA" in x["nets"] for x in r["recommendations"])


def test_drill_only_flags_mpn_and_bom_changes(tmp_path):
    a = make(tmp_path, "a")
    design = base_design()
    design["parts"][2]["mpn"] = "0603WAF2201T5E"
    design["parts"][2]["lcsc"] = "C99"
    b = make(tmp_path, "b", design)
    r = compare.run(a, b, expect="drills-only")
    assert r["status"] == "failed"
    cats = {c["category"] for c in r["exceptions"]}
    assert cats == {"parts", "bom", "firmware"}
    assert "R1.mpn" in items(r, "parts")
    # R1 hangs off a controller pin: a changed part there can be a strap or load the firmware relies on.
    assert items(r, "firmware") == ["U1.5 (LED) bus"]
    assert r["recommendations"][0]["check"] == "parts and pin map"


def test_drill_only_flags_rule_outline_pose_and_cpl_changes(tmp_path):
    a = make(tmp_path, "a")
    design = base_design()
    design["netclasses"]["Default"]["clearance_mm"] = 0.15
    design["parts"][3]["rot_deg"] = 90
    copper = base_copper()
    copper["outline"][1] = ((130, 100), (131, 120))
    b = make(tmp_path, "b", design, copper)
    r = compare.run(a, b, expect="drills-only")
    assert r["status"] == "failed"
    cats = {c["category"] for c in r["exceptions"]}
    assert {"rules", "poses", "outline", "cpl"} <= cats  # a turned part is a pose; its pad copper is local
    assert "netclasses.Default.clearance_mm" in [c["item"] for c in r["exceptions"]]
    assert "D1.rot_deg" in items(r, "poses")


def test_rule_file_change_outside_drills_is_an_exception(tmp_path):
    a, b = make(tmp_path, "a"), make(tmp_path, "b")
    (a / "out" / f"{NAME}.kicad_dru").write_text('(version 1)\n(rule "hole" (constraint hole_size (min 0.3mm)))\n')
    (b / "out" / f"{NAME}.kicad_dru").write_text('(version 1)\n(rule "hole" (constraint hole_size (min 0.2mm)))\n'
                                                 '(rule "gap" (constraint clearance (min 0.1mm)))  # new\n')
    r = compare.run(a, b, expect="drills-only")
    assert r["status"] == "failed"
    out = [c["item"] for c in r["exceptions"]]
    assert out == ['(rule "gap" (constraint clearance (min 0.1mm)))']


# ---------------------------------------------------------------- protected and locked copper

def test_protected_net_change_fails_even_without_expectation(tmp_path):
    a = make(tmp_path, "a")
    copper = base_copper()
    copper["tracks"][1]["layer"] = "B.Cu"
    b = make(tmp_path, "b", copper=copper)
    assert compare.run(a, b, protect=["SDA"])["status"] == "passed"
    r = compare.run(a, b, protect=["SCL"])
    assert r["status"] == "failed"
    assert [v["item"] for v in r["violations"]] == ["tracks SCL"]
    assert "protected net SCL" in r["violations"][0]["reason"]


def test_protected_net_pad_reassignment_and_rename(tmp_path):
    a = make(tmp_path, "a")
    design = base_design()
    design["parts"][1]["pads"]["1"] = "SDA2"
    design["parts"][0]["pads"]["3"] = "SDA2"
    design["parts"][5]["pads"]["1"] = "SDA2"
    copper = base_copper()
    copper["tracks"][0]["net"] = "SDA2"
    b = make(tmp_path, "b", design, copper)
    r = compare.run(a, b, protect=["SDA"])
    assert r["status"] == "failed"
    reasons = {v["item"] for v in r["violations"]}
    assert {"protected net SDA", "U2.1", "U1.3", "tracks SDA"} <= reasons


def test_protected_net_absent_or_without_copper_is_unverified(tmp_path):
    a, b = make(tmp_path, "a"), make(tmp_path, "b")
    r = compare.run(a, b, protect=["NOPE"])
    assert r["status"] == "unverified"
    assert "protected net NOPE does not exist in the baseline" in r["unknown"]
    c, d = make(tmp_path, "c", pcb=False), make(tmp_path, "d", pcb=False)
    r = compare.run(c, d, protect=["SDA"])
    assert r["status"] == "unverified"
    assert any("need a readable PCB on both sides" in u for u in r["unknown"])


def test_locked_track_and_footprint_changes_fail(tmp_path):
    a = make(tmp_path, "a", locked_fps=("J1",))
    copper = base_copper()
    copper["tracks"][2]["width"] = 0.3
    b = make(tmp_path, "b", copper=copper, locked_fps=("J1",))
    r = compare.run(a, b)
    assert r["status"] == "failed"
    assert [v["item"] for v in r["violations"]] == ["locked track on LED"]
    design = base_design()
    design["parts"][4]["at_mm"] = [102.0, 106.0]
    c = make(tmp_path, "c", design, locked_fps=("J1",))
    r = compare.run(a, c)
    assert "locked footprint J1" in [v["item"] for v in r["violations"]]
    assert any(c["item"].startswith("interface_parts.J1") for c in r["categories"]["mechanical"]["changes"])


# ---------------------------------------------------------------- absent, stale and unreadable evidence

def test_one_sided_pcb_is_unverified_not_passed(tmp_path):
    a = make(tmp_path, "a")
    b = make(tmp_path, "b", pcb=False)
    r = compare.run(a, b)
    assert r["status"] == "unverified"
    assert r["categories"]["copper"]["status"] == "one-sided"
    r = compare.run(make(tmp_path, "c", pcb=False), make(tmp_path, "d", pcb=False))
    assert r["status"] == "passed" and set(r["unavailable"]) >= {"copper", "drills", "outline", "bom", "cpl"}
    r = compare.run(tmp_path / "c", tmp_path / "d", expect="drills-only")
    assert r["status"] == "unverified"
    assert "copper: unavailable but needed for this comparison" in r["unknown"]


def test_stale_release_is_not_trusted(tmp_path):
    def stale(rel, info):
        info["board_sha256"] = "0" * 64
    a = make(tmp_path, "a")
    b = make(tmp_path, "b", mutate_release=stale)
    r = compare.run(a, b)
    assert r["status"] == "unverified"
    assert r["categories"]["bom"]["status"] == "stale"
    assert r["categories"]["drills"]["source"] == "pcb pads and vias"
    assert r["after"]["release_bound"] is False


def test_unreadable_pcb_and_drill_file_are_reported(tmp_path):
    a = make(tmp_path, "a")
    b = make(tmp_path, "b")
    (b / "out" / f"{NAME}.kicad_pcb").write_text("not a board", encoding="utf-8")
    r = compare.run(a, b)
    assert r["status"] == "unverified"
    assert any("pcb unreadable" in u for u in r["unknown"])
    c = make(tmp_path, "c")
    (c / "out" / "release" / "gerbers" / f"{NAME}-PTH.drl").write_text("M48\nINCH,LZ\nT1C0.012\n%\nT1\nX01Y02\nM30\n")
    r = compare.run(a, c)
    assert r["status"] == "unverified"
    assert any("drill files unreadable" in u for u in r["unknown"])


def test_run_directories_and_changed_artifacts(tmp_path):
    a = make(tmp_path, "a", run=True)
    b = make(tmp_path, "b", run=True, artifacts={"design.json": "0" * 64})
    r = compare.run(a, b)
    assert r["before"]["kind"] == "run" and r["before"]["run"] == "a"
    assert r["status"] == "unverified"
    assert any("artifacts changed" in u for u in r["unknown"])


def test_design_and_pcb_disagreement_is_unverified(tmp_path):
    a = make(tmp_path, "a")
    design = base_design()
    b = make(tmp_path, "b", design)
    design["parts"][2]["at_mm"] = [106.0, 115.0]
    (b / "design.json").write_text(json.dumps(design), encoding="utf-8")
    r = compare.run(a, b)
    assert r["status"] == "unverified"
    assert any("disagree" in u for u in r["unknown"])


def test_bad_arguments(tmp_path):
    a = make(tmp_path, "a")
    with pytest.raises(ValueError, match="different"):
        compare.run(a, a)
    with pytest.raises(ValueError, match="Unknown expectation"):
        compare.run(a, make(tmp_path, "b"), expect="copper-only")
    (tmp_path / "empty").mkdir()
    with pytest.raises(ValueError, match="no design.json"):
        compare.run(a, tmp_path / "empty")
    with pytest.raises(ValueError, match="directory"):
        compare.run(a, a / "design.json")


# ---------------------------------------------------------------- firmware and mechanical interfaces

def test_controller_pad_swap_is_a_firmware_change(tmp_path):
    a = make(tmp_path, "a", pcb=False)
    design = base_design()
    design["parts"][0]["pads"]["3"], design["parts"][0]["pads"]["4"] = "SCL", "SDA"
    b = make(tmp_path, "b", design, pcb=False)
    r = compare.run(a, b)
    assert items(r, "firmware") == ["U1.3", "U1.4"]
    assert r["categories"]["firmware"]["controllers"] == ["U1"]
    rec = next(x for x in r["recommendations"] if x["check"] == "firmware pin map and behaviour")
    assert rec["priority"] == 1 and rec["refs"] == ["U1"]


def test_same_pin_new_device_on_bus_needs_firmware_review(tmp_path):
    a = make(tmp_path, "a", pcb=False)
    design = base_design()
    design["parts"][1]["mpn"] = "SHT45-AD1B"
    design["parts"].append({"ref": "U3", "footprint": "Sensor_Demo:Demo", "mpn": "BMP390", "lcsc": "C7",
                            "pads": {"1": "SDA", "2": "SCL", "3": "+3V3", "4": "GND"}, "at_mm": [124.0, 114.0]})
    b = make(tmp_path, "b", design, pcb=False)
    r = compare.run(a, b)
    fw = items(r, "firmware")
    assert "U1.3 (SDA) bus" in fw and "U1.4 (SCL) bus" in fw
    assert not any("GND" in i or "+3V3" in i for i in fw)  # supply nets are not buses
    bus = next(c for c in r["categories"]["firmware"]["changes"] if c["item"] == "U1.3 (SDA) bus")
    assert bus["after"] == ["U3.1"] and "U2" in bus["refs"]


def test_explicit_firmware_map_is_checked_against_each_design(tmp_path):
    fw = {"target": "fw-1", "pins": {"U1.3": "SDA", "U1.4": "SCL", "U1.5": "LED"}}
    a = make(tmp_path, "a", pcb=False, firmware=fw)
    design = base_design()
    design["parts"][0]["pads"]["5"] = "BUZZER"
    b = make(tmp_path, "b", design, pcb=False, firmware=fw | {"target": "fw-2"})
    r = compare.run(a, b)
    fwc = items(r, "firmware")
    assert "target" in fwc and "after: U1.5 firmware map vs design" in fwc and "U1.5" in fwc
    assert r["categories"]["firmware"]["source"] == "firmware.json"
    c = make(tmp_path, "c", pcb=False)
    r = compare.run(a, c)
    assert r["status"] == "unverified"
    assert any("firmware.json exists on one side only" in u for u in r["unknown"])


def test_mechanical_interfaces(tmp_path):
    a = make(tmp_path, "a", pcb=False)
    design = base_design()
    design["board"]["mounting"]["extra"][0]["at_mm"] = [126, 117]
    design["board"]["thickness_mm"] = 1.0
    design["product"]["anchors"][0]["face"] = "left"
    b = make(tmp_path, "b", design, pcb=False)
    r = compare.run(a, b)
    mech = items(r, "mechanical")
    assert "board.mounting.extra[H1].at_mm" in mech and "board.thickness_mm" in mech
    assert any(i.startswith("product.anchors") for i in mech)
    assert "board.thickness_mm" in items(r, "rules")
    assert any(x["check"] == "enclosure and assembly" for x in r["recommendations"])


def test_fitted_set_and_added_parts(tmp_path):
    a = make(tmp_path, "a")
    design = base_design()
    design["parts"][5].pop("dnp")
    design["parts"][5]["at_mm"] = [115.0, 117.0]
    b = make(tmp_path, "b", design)
    r = compare.run(a, b)
    assert "R2.fitted" in items(r, "parts")
    assert "R2" in items(r, "bom") and "R2" in items(r, "cpl")
    assert any(x["check"] == "fitted set" for x in r["recommendations"])


# ---------------------------------------------------------------- readers

def test_excellon_reader_units_slots_and_routes():
    text = "\n".join(["M48", "; #@! TF.FileFunction,NonPlated,1,2,NPTH", "INCH", "T1C0.0394", "T2C0.0236", "%",
                      "T1", "X1.0Y2.0", "Y3.0", "T2", "X0.5Y0.5G85X0.5Y0.7",
                      "G00X1.0Y1.0", "M15", "G01X1.2Y1.0", "M16", "G05", "M30"])
    holes = compare.read_excellon(text)
    assert all(h["plated"] is False for h in holes)
    rounds = [h for h in holes if h["hole"][0] == "round"]
    assert [h["at"] for h in rounds] == [(25.4, 50.8), (25.4, 76.2)]
    assert rounds[0]["hole"] == ("round", 1.001)
    slots = [h["at"] for h in holes if h["hole"][0] == "slot"]
    assert slots == [((12.7, 12.7), (12.7, 17.78)), ((25.4, 25.4), (30.48, 25.4))]
    with pytest.raises(ValueError):
        compare.read_excellon("M48\nMETRIC\nT1C0.3\n%\nT1\nX10Y20\nM30\n", True)
    with pytest.raises(ValueError):
        compare.read_excellon("M48\nMETRIC\nT1C0.3\n%\nT1\nX1.0Y2.0\nM30\n")  # plating unknown


def test_pcb_reader_arcs_zones_and_locked_tokens(tmp_path):
    text = pcb_text(base_design(), base_copper()).rstrip().rstrip(")") + "\n".join([
        '\t(arc (start 100 100) (mid 101 101) (end 102 100) (width 0.2) (layer "F.Cu") (net "SDA") (uuid "a1"))',
        '\t(segment locked (start 1 1) (end 2 2) (width 0.2) (layer "F.Cu") (net 3 "OLD") (tstamp "x"))',
        '\t(zone (net "GND") (layers "F.Cu" "B.Cu") (uuid "z") (polygon (pts (xy 100 100) (xy 130 100) (xy 130 120)))'
        ' (filled_polygon (layer "F.Cu") (pts (xy 1 1) (xy 2 2) (xy 3 1))))',
        ")"])
    path = tmp_path / "x.kicad_pcb"
    path.write_text(text, encoding="utf-8")
    pcb = compare.read_pcb(path)
    arc = next(t for t in pcb["tracks"] if t["key"][0] == "arc")
    assert arc["length"] == pytest.approx(3.1416, abs=1e-3)
    old = next(t for t in pcb["tracks"] if t["net"] == "OLD")
    assert old["locked"]
    assert pcb["zones"][0]["key"][1] == ("F.Cu", "B.Cu") and len(pcb["zones"][0]["key"][2][0]) == 3
    assert len(pcb["outline"]) == 4
    j1 = [h for h in pcb["holes"] if h["owner"].startswith("J1")]
    assert [h["at"] for h in j1] == [(102.0, 105.0), (104.54, 105.0)]


def test_flatten_keys_lists_by_identity():
    flat = compare._flatten({"extra": [{"ref": "H1", "at_mm": [1, 2]}, {"ref": "H2", "at_mm": [3, 4]}],
                             "xs": [1, 2], "none": []})
    assert flat == {"extra[H1].at_mm": [1, 2], "extra[H2].at_mm": [3, 4], "xs": [1, 2], "none": []}
    assert not compare._tree_diff({"a": 1.0}, {"a": 1.0 + 1e-9}, "rules")

def test_protection_applies_beyond_display_limit(tmp_path, monkeypatch):
    a = make(tmp_path, "a")
    copper = base_copper()
    for tr in copper["tracks"][:2]:
        tr["layer"] = "B.Cu" if tr["layer"] == "F.Cu" else "F.Cu"
    b = make(tmp_path, "b", copper=copper)
    monkeypatch.setattr(compare, "LIMIT", 1)
    for net in ("SCL", "SDA"):
        r = compare.run(a, b, protect=[net])
        assert r["status"] == "failed"
        assert r["categories"]["copper"]["truncated"] > 0


def test_compare_contract_and_motion_only(tmp_path):
    a, b = make(tmp_path, "a"), make(tmp_path, "b")
    p = b / "design.json"
    d = json.loads(p.read_text(encoding="utf-8"))
    d.update(firmware={"target": "new"}, motion={"sample_mm": 0.05})
    p.write_text(json.dumps(d), encoding="utf-8")
    r = compare.run(a, b, expect="drills-only")
    assert r["status"] == "failed"
    assert all(r["categories"][k]["count"] for k in ("firmware", "mechanical"))

def test_protected_pad_movement_fails_even_when_tracks_match(tmp_path):
    a = make(tmp_path, "a")
    design = base_design()
    design["parts"][1]["at_mm"][1] += 0.3
    b = make(tmp_path, "b", design)
    r = compare.run(a, b, protect=["SCL"])
    assert r["status"] == "failed"
    assert any("moved part" in v["reason"] for v in r["violations"])
