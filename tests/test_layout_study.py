"""Explicit placement constraints and diagnostic supply checks."""
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import json
import pytest

from autoeda.checks.design_check import check
from autoeda.parts.catalog import Part
from autoeda.place.placer import Placer


def spike():
    return json.loads((Path(__file__).parents[1] / "spike/usb_ldo/design.json").read_text(encoding="utf-8"))


def test_local_bypass_takes_priority_over_component_order():
    d = spike()
    cap = next(p for p in d["parts"] if p["ref"] == "C1")
    earlier = deepcopy(cap)
    earlier.update(ref="C99", place={})
    d["parts"].insert(0, earlier)
    cap["place"] = {"near": "U1", "pin": "3"}
    assert "C1 at U1 pin 3" in [term.label for term in Placer(d).near]
    cap["value"] = "100nF"
    assert "C99 at U1 pin 3" in [term.label for term in Placer(d).near]


def test_antenna_clearance_excludes_back_pads_without_cutting_board():
    board = {"origin_mm": [0, 0], "size_mm": [30, 20],
             "copper_keepouts": [{"rect_mm": [10, 5, 20, 15], "owner": "U1"}]}
    parts = [{"ref": ref, "footprint": "TestPoint:TestPoint_Pad_D1.0mm", "pads": {"1": "N"},
              "side": side, "place": {"fixed": True}, "at_mm": [15, 10]}
             for ref, side in [("U1", "top"), ("TP1", "bottom")]]
    pl = Placer({"board": board, "parts": parts, "nets": {"N": {}}})
    assert pl.outside(0) == 0
    assert pl.outside(1) > 0
    assert not pl.cutouts


def test_diagnostic_keeps_shortages_visible_and_rejects_other_errors():
    part = Part("C1", "one", "test", "0603", "R", "R", "basic", 0, 0.01, "", "")
    catalog = SimpleNamespace(get=lambda key: part if key == "C1" else None)
    d = {"parts": [{"ref": "R1", "footprint": "Resistor_SMD:R_0603_1608Metric",
                    "lcsc": "C1", "mpn": "one", "value": "1k", "pads": {"1": "A", "2": "GND"}}],
         "nets": {"A": {}, "GND": {"voltage": 0}}}
    def shortages():
        return [f.severity for f in check(d, catalog) if " stock 0 " in f.message]
    assert shortages() == ["error"]
    d["routing"] = {"diagnostic_route": True}
    assert shortages() == ["warning"]
    d["parts"][0]["lcsc"] = "C2"
    assert any(f.severity == "error" and "not in the JLC catalogue" in f.message for f in check(d, catalog))


def test_ground_fanout_keeps_clear_of_acoustic_port(tmp_path):
    from autoeda.kicad.audit import kicad_dump
    from autoeda.kicad.paths import kicad_python
    from autoeda.pipeline import _kicad_step
    from shapely.geometry import LineString, Point

    try:
        kicad_python()
    except FileNotFoundError:
        pytest.skip("KiCad Python unavailable")
    d = {"name": "port", "board": {"origin_mm": [100, 100], "size_mm": [25, 25],
         "copper_layers": 4, "copper_keepouts": [{"rect_mm": [120, 120, 124, 124]}]},
         "parts": [{"ref": "U1", "value": "mic", "footprint": "AutoEDA:TDK_T5848_LGA8_Port",
                    "pads": {"3": "GND"}, "at_mm": [110.722, 110],
                    "no_connect": ["1", "2", "4", "5", "6", "7", "8"]},
                   {"ref": "TP1", "footprint": "TestPoint:TestPoint_Pad_D1.0mm", "value": "GND",
                    "pads": {"1": "GND"}, "at_mm": [115, 115]}], "nets": {"GND": {"voltage": 0}}}
    source = tmp_path / "design.json"
    source.write_text(json.dumps(d))
    pcb = tmp_path / "port.kicad_pcb"
    built = _kicad_step("autoeda.kicad.build_board", str(source), str(tmp_path))
    assert not built["problems"]
    _kicad_step("autoeda.kicad.stitch", str(pcb), "--phase", "pads", "--via", ".45",
                "--drill", ".2", "--clearance", ".14")
    copper = kicad_dump(pcb)
    assert any(z["rule_area"] and z["no_tracks"] and z["no_vias"]
               and len(z["layers"]) == 4 for z in copper["zones"])
    distances = [Point(110, 110).distance(LineString([t["start"], t["end"]])) - .325 - t["w"] / 2
                 for t in copper["tracks"]]
    assert .2 <= min(distances) < .35


def test_exact_segment_repair_requires_identity_and_preserves_layer():
    from autoeda.kicad.finish import replace_segments

    track = dict(id="t1", net="CLK", layer="B.Cu", start=[3, 4], end=[3, 8], w=.075, locked=False)
    plan = {"board_sha256": "original", "segments": [
        dict(net="CLK", layer="B.Cu", before=[[3, 4], [3, 8], .075], after=[[3, 4], [3, 8], .15])]}
    dump = {"tracks": [track]}
    result = replace_segments({}, dump, plan, "original")
    assert result["remove"] == [track]
    assert result["add"] == [dict(net="CLK", layer="B.Cu", start=[3, 4], end=[3, 8], w=.15, reuse="t1")]
    with pytest.raises(ValueError):
        replace_segments({}, dump, plan, "other")
    for changed in ({"w": .1}, {"locked": True}, {"layer": "F.Cu"}, {"net": "DATA"}):
        with pytest.raises(ValueError):
            replace_segments({}, {"tracks": [track | changed]}, plan, "original")
    with pytest.raises(ValueError):
        replace_segments({"routing": {"audit": {"fast": ["CLK"]}}}, dump, plan, "original")
