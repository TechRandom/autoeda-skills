"""Routed bypass audit (autoeda.kicad.bypass) on small made-up boards: a short link, a long detour,
a missing path, a plane-only path, DNP decoys, a capacitor beside an enable pin on the same net,
sourced and unsourced limits, and the section inside the routing audit."""

from __future__ import annotations

import json

import pytest

from autoeda.checks import design_check
from autoeda.kicad import audit, bypass

LAYERS = ("F.Cu", "B.Cu")
STACK = audit.stack_for({"board": {"copper_layers": 2}}, list(LAYERS))


def square(x, y, half=0.3):
    return [{"outline": [[x - half, y - half], [x + half, y - half], [x + half, y + half], [x - half, y + half]],
             "holes": []}]


def pad(ref, num, net, x, y, layer="F.Cu"):
    return {"ref": ref, "num": num, "net": net, "at": [x, y], "layers": [layer], "hole": False, "drill": 0.0,
            "plated": True, "side": "top", "poly": square(x, y)}


def track(net, a, b, layer="F.Cu", w=0.25):
    return {"net": net, "layer": layer, "start": list(a), "end": list(b), "w": w, "locked": False}


def via(net, x, y):
    return {"net": net, "at": [x, y], "d": 0.6, "drill": 0.3, "top": "F.Cu", "bottom": "B.Cu", "type": 4,
            "locked": False}


def pour(net, layer, x0, y0, x1, y1):
    return {"net": net, "name": "", "layers": [layer], "rule_area": False, "filled": True,
            "fills": {layer: [{"outline": [[x0, y0], [x1, y0], [x1, y1], [x0, y1]], "holes": []}]}}


def board(pads, tracks=(), vias=(), zones=()):
    return {"copper_layers": list(LAYERS), "nets": {}, "pads": list(pads),
            "tracks": [{**t, "id": f"t{i}"} for i, t in enumerate(tracks)],
            "vias": [{**v, "id": f"v{i}"} for i, v in enumerate(vias)], "zones": list(zones), "outline": []}


def ic(pads, ref="U1", mpn="TEST-IC"):
    return {"ref": ref, "mpn": mpn, "footprint": "Package_SO:SOIC-8", "pads": pads}


def cap(ref, net, value="100nF", gnd="GND", **extra):
    return {"ref": ref, "footprint": "Capacitor_SMD:C_0402_1005Metric", "value": value,
            "pads": {"1": net, "2": gnd}, **extra}


def design(parts, links=None, **routing):
    d = {"board": {"copper_layers": 2}, "nets": {"GND": {"voltage": 0}, "VCC": {"voltage": 3.3}}, "parts": parts}
    if links is not None:
        routing["links"] = links
    if routing:
        d["routing"] = {"bypass": routing}
    return d


def run(dsg, dump):
    return bypass.report(dsg, dump, STACK)


def link_of(r, pin, cap_ref):
    return next(e for e in r["bypass"]["links"] if e["pin"] == pin and e["cap"] == cap_ref)


# U1 pin 1 (VCC) at the origin, pin 2 (GND) below it; C1 1.4 mm to the right, its GND pad beyond.
BASE_PADS = [pad("U1", "1", "VCC", 0, 0), pad("U1", "2", "GND", 0, 1.5),
             pad("C1", "1", "VCC", 1.4, 0), pad("C1", "2", "GND", 2.4, 0)]
GND_TRACKS = [track("GND", (2.4, 0), (2.4, 1.5)), track("GND", (2.4, 1.5), (0, 1.5))]
LINK = [{"pin": "U1.1", "cap": "C1"}]
PARTS = [ic({"1": "VCC", "2": "GND"}), cap("C1", "VCC")]


def test_a_short_direct_link_passes_with_its_measurements():
    r = run(design(PARTS, LINK), board(BASE_PADS, [track("VCC", (0, 0), (1.4, 0)), *GND_TRACKS]))
    assert r["status"] == "passed"
    e = link_of(r, "U1.1", "C1")
    assert e["supply"]["path"] == "track" and e["supply"]["length_mm"] == pytest.approx(1.4)
    assert e["supply"]["vias"] == 0 and e["supply"]["layers"] == ["F.Cu"]
    assert e["direct_mm"] == pytest.approx(1.4) and e["detour_mm"] == pytest.approx(0)
    assert e["return"]["path"] == "track" and e["return"]["length_mm"] == pytest.approx(3.9)
    assert not e.get("review_flag") and e["origin"] == "design"


def test_a_long_detour_with_vias_is_ranked_flagged_and_given_a_local_suggestion():
    detour = [track("VCC", (0, 0), (0, -8)), track("VCC", (0, -8), (10, -8), layer="B.Cu"),
              track("VCC", (10, -8), (10, 0), layer="B.Cu"), track("VCC", (10, 0), (1.4, 0))]
    short = [track("VCC", (5, 3), (5, 3.5))]      # a second, well routed link for the ranking
    parts = PARTS + [ic({"1": "VCC", "2": "GND"}, ref="U2"), cap("C2", "VCC")]
    pads = BASE_PADS + [pad("U2", "1", "VCC", 5, 3), pad("U2", "2", "GND", 6, 3),
                        pad("C2", "1", "VCC", 5, 3.5), pad("C2", "2", "GND", 6, 3.5)]
    dump = board(pads, detour + short + GND_TRACKS + [track("GND", (6, 3), (6, 3.5))],
                 vias=[via("VCC", 0, -8), via("VCC", 10, 0)])
    r = run(design(parts, LINK + [{"pin": "U2.1", "cap": "C2"}]), dump)
    assert r["status"] == "passed"                # a heuristic flag never fails the audit
    e = link_of(r, "U1.1", "C1")
    assert e["supply"]["length_mm"] == pytest.approx(8 + 10 + 8 + 8.6)
    assert e["supply"]["vias"] == 2 and e["supply"]["layers"] == ["F.Cu", "B.Cu"]
    assert e["rank"] == 1 and e["review_flag"] and e["detour_ratio"] > 20
    assert link_of(r, "U2.1", "C2")["rank"] == 2
    warn = [f for f in r["findings"] if f["severity"] == "warning" and f["check"] == "bypass"]
    assert len(warn) == 1 and "not a limit" in warn[0]["message"]
    assert r["bypass"]["suggestions"][0]["link"] == "U1.1:C1" and "F.Cu" in r["bypass"]["suggestions"][0]["do"]
    assert r["bypass"]["reserve"][0] == {"net": "VCC", "from": "U1.1", "to": "C1.1", "layer": "F.Cu",
                                         "direct_mm": pytest.approx(1.4)}


def test_a_missing_path_fails_and_is_listed():
    r = run(design(PARTS, LINK), board(BASE_PADS, GND_TRACKS))
    assert r["status"] == "failed"
    e = link_of(r, "U1.1", "C1")
    assert e["supply"]["path"] == "missing" and e["rank"] == 1
    assert any(f["severity"] == "error" and "no copper joins" in f["message"] for f in r["findings"])
    assert r["bypass"]["suggestions"][0]["do"].startswith("connect U1.1 to C1")


def test_a_plane_only_path_is_unverified_with_the_copper_to_the_pour():
    pads = [pad("U1", "1", "VCC", 0, 0), pad("U1", "2", "GND", 0, 1.5),
            pad("C1", "1", "VCC", 5, 0), pad("C1", "2", "GND", 6, 0)]
    dump = board(pads, [track("VCC", (0, 0), (0.8, 0)), track("VCC", (5, 0), (4.2, 0)),
                        track("GND", (6, 0), (6, 1.5)), track("GND", (6, 1.5), (0, 1.5))],
                 vias=[via("VCC", 0.8, 0), via("VCC", 4.2, 0)], zones=[pour("VCC", "B.Cu", -1, -1, 7, 1)])
    r = run(design(PARTS, LINK), dump)
    assert r["status"] == "unverified"
    s = link_of(r, "U1.1", "C1")["supply"]
    assert s["path"] == "pour" and s["pour_layers"] == ["B.Cu"]
    assert s["to_pour_mm"] == pytest.approx(1.6) and s["vias"] == 2 and "track_only_mm" not in s


def test_a_pour_shorter_than_the_track_path_is_not_mistaken_for_the_track():
    pads = [pad("U1", "1", "VCC", 0, 0), pad("U1", "2", "GND", 0, 1.5),
            pad("C1", "1", "VCC", 5, 0), pad("C1", "2", "GND", 6, 0)]
    long_way = [track("VCC", (0, 0), (0, -10)), track("VCC", (0, -10), (5, -10)), track("VCC", (5, -10), (5, 0))]
    dump = board(pads, long_way + [track("VCC", (0, 0), (0.8, 0)), track("VCC", (5, 0), (4.2, 0)),
                                   track("GND", (6, 0), (6, 1.5)), track("GND", (6, 1.5), (0, 1.5))],
                 vias=[via("VCC", 0.8, 0), via("VCC", 4.2, 0)], zones=[pour("VCC", "B.Cu", -1, -1, 7, 1)])
    s = link_of(run(design(PARTS, LINK), dump), "U1.1", "C1")["supply"]
    assert s["path"] == "pour" and s["track_only_mm"] == pytest.approx(25)


@pytest.fixture
def model(monkeypatch):
    """U1 (TEST-IC) needs 100 nF on pin 1, as a part model would say."""
    req = {"mpn": "TEST-IC", "pins": {}, "requires": [
        {"kind": "cap_to_ground", "pin": "1", "min_f": 1e-7, "max_dist_mm": 3, "source": "test datasheet p1"}]}
    real = design_check.load_model
    monkeypatch.setattr(design_check, "load_model", lambda mpn: req if mpn == "TEST-IC" else real(mpn))


def test_a_dnp_decoy_beside_the_pin_is_never_counted(model):
    parts = PARTS + [cap("C9", "VCC", dnp=True)]
    pads = BASE_PADS + [pad("C9", "1", "VCC", 0.6, 0.6), pad("C9", "2", "GND", 0.6, 1.2)]
    dump = board(pads, [track("VCC", (0, 0), (1.4, 0)), track("VCC", (0, 0), (0.6, 0.6)), *GND_TRACKS])
    r = run(design(parts), dump)
    assert r["status"] == "passed"
    assert [(e["pin"], e["cap"], e["origin"]) for e in r["bypass"]["links"]] == [("U1.1", "C1", "model")]
    assert "alternative" not in r["bypass"]["links"][0]


def test_a_hinted_dnp_capacitor_is_reported_and_the_fitted_one_audited(model):
    parts = PARTS + [cap("C9", "VCC", dnp=True, place={"near": "U1", "pin": 1})]
    dump = board(BASE_PADS + [pad("C9", "1", "VCC", 0.6, 0.6), pad("C9", "2", "GND", 0.6, 1.2)],
                 [track("VCC", (0, 0), (1.4, 0)), *GND_TRACKS])
    r = run(design(parts), dump)
    assert r["status"] == "passed"
    assert link_of(r, "U1.1", "C9")["supply"]["path"] == "not_fitted"
    assert link_of(r, "U1.1", "C1")["supply"]["path"] == "track"
    assert any(f["severity"] == "warning" and "C9 is DNP" in f["message"] for f in r["findings"])


def test_a_required_capacitor_that_is_only_dnp_fails(model):
    parts = [ic({"1": "VCC", "2": "GND"}), cap("C9", "VCC", dnp=True, place={"near": "U1", "pin": "1"})]
    dump = board([pad("U1", "1", "VCC", 0, 0), pad("U1", "2", "GND", 0, 1.5),
                  pad("C9", "1", "VCC", 0.6, 0.6), pad("C9", "2", "GND", 0.6, 1.2)])
    r = run(design(parts), dump)
    assert r["status"] == "failed"
    assert any(f["severity"] == "error" and "no fitted capacitor" in f["message"] for f in r["findings"])


def test_a_capacitor_beside_an_enable_pin_on_the_same_net_is_measured_from_the_supply_pin():
    # EN (U1.3) is tied to VCC. C1 sits next to EN; only a 12 mm loop joins EN to the VCC pin.
    parts = [ic({"1": "VCC", "2": "GND", "3": "VCC"}), cap("C1", "VCC")]
    pads = [pad("U1", "1", "VCC", 0, 0), pad("U1", "2", "GND", 0, 1.5), pad("U1", "3", "VCC", 0, 3),
            pad("C1", "1", "VCC", 1, 3), pad("C1", "2", "GND", 2, 3)]
    tracks = [track("VCC", (1, 3), (0, 3)), track("VCC", (0, 3), (-5, 3)), track("VCC", (-5, 3), (-5, 0)),
              track("VCC", (-5, 0), (0, 0)), track("GND", (2, 3), (2, 1.5)), track("GND", (2, 1.5), (0, 1.5))]
    r = run(design(parts, LINK), board(pads, tracks))
    e = link_of(r, "U1.1", "C1")
    assert e["direct_mm"] == pytest.approx(3.162, abs=1e-3)
    assert e["supply"]["length_mm"] == pytest.approx(1 + 5 + 3 + 5) and e["review_flag"]


def test_a_via_in_the_middle_of_a_short_track_does_not_make_it_zero_length():
    # both ends of the 1.4 mm track lie within the via's reach; the copper is still there
    dump = board(BASE_PADS, [track("VCC", (0, 0), (1.4, 0), w=0.5), *GND_TRACKS], vias=[via("VCC", 0.7, 0)])
    s = link_of(run(design(PARTS, LINK), dump), "U1.1", "C1")["supply"]
    assert s["length_mm"] == pytest.approx(1.4) and s["vias"] == 0


def test_a_chain_of_wide_short_tracks_is_not_read_as_zero_length():
    # 0.35 mm pieces of 0.9 mm track: each end lies within its neighbours' copper
    chain = [track("VCC", (x / 4, 0), ((x + 1) / 4, 0), w=0.9) for x in range(4)]
    pads = [pad("U1", "1", "VCC", -0.3, 0), pad("U1", "2", "GND", 0, 1.5),
            pad("C1", "1", "VCC", 1.3, 0), pad("C1", "2", "GND", 2.4, 0)]
    s = link_of(run(design(PARTS, LINK), board(pads, chain + GND_TRACKS)), "U1.1", "C1")["supply"]
    assert s["length_mm"] == pytest.approx(0.5)      # pad reach to pad reach; audit_net alone merges it to 0
    assert s["layers"] == ["F.Cu"]


def test_a_small_capacitor_beside_a_bulk_one_on_the_same_pin_does_not_warn(model):
    parts = PARTS + [cap("C2", "VCC", value="10nF", place={"near": "U1", "pin": "1"})]
    pads = BASE_PADS + [pad("C2", "1", "VCC", 0, -1), pad("C2", "2", "GND", 0, -2)]
    tracks = [track("VCC", (0, 0), (1.4, 0)), track("VCC", (0, 0), (0, -1)), *GND_TRACKS,
              track("GND", (0, -2), (-1, -2)), track("GND", (-1, -2), (-1, 1.5)), track("GND", (-1, 1.5), (0, 1.5))]
    r = run(design(parts, [{"pin": "U1.1", "cap": "C1"}, {"pin": "U1.1", "cap": "C2"}]), board(pads, tracks))
    assert r["status"] == "passed" and not [f for f in r["findings"] if f["severity"] == "warning"]
    r = run(design([ic({"1": "VCC", "2": "GND"}), cap("C2", "VCC", value="10nF")], [{"pin": "U1.1", "cap": "C2"}]),
            board([pad("U1", "1", "VCC", 0, 0), pad("U1", "2", "GND", 0, 1.5), pad("C2", "1", "VCC", 0, -1),
                   pad("C2", "2", "GND", 0, -2)], tracks[1:2] + tracks[-3:]))
    assert any(f["severity"] == "warning" and "all smaller" in f["message"] for f in r["findings"])


def test_a_placement_hint_on_a_capacitor_that_is_not_to_ground_is_not_a_bypass_link():
    parts = [ic({"1": "VCC", "2": "GND", "3": "BOOT"}), cap("C7", "BOOT", gnd="SW", place={"near": "U1", "pin": 3})]
    dump = board([pad("U1", "1", "VCC", 0, 0), pad("U1", "2", "GND", 0, 1.5), pad("U1", "3", "BOOT", 0, 3),
                  pad("C7", "1", "BOOT", 1, 3), pad("C7", "2", "SW", 2, 3)])
    assert run(design(parts), dump)["bypass"]["links"] == []


def test_a_sourced_limit_fails_and_an_unsourced_one_only_warns():
    tracks = [track("VCC", (0, 0), (0, -3)), track("VCC", (0, -3), (1.4, -3)), track("VCC", (1.4, -3), (1.4, 0)),
              *GND_TRACKS]
    sourced = [{"pin": "U1.1", "cap": "C1", "max_routed_mm": 5, "source": "regulator datasheet p12 layout"}]
    r = run(design(PARTS, sourced), board(BASE_PADS, tracks))
    assert r["status"] == "failed"
    err = [f for f in r["findings"] if f["severity"] == "error"]
    assert len(err) == 1 and err[0]["limit"] == 5 and err[0]["measured"] == pytest.approx(7.4)
    r = run(design(PARTS, [{"pin": "U1.1", "cap": "C1", "max_routed_mm": 5}]), board(BASE_PADS, tracks))
    assert r["status"] == "passed"
    assert any(f["severity"] == "warning" and "advisory" in f["message"] for f in r["findings"])


def test_a_shorter_fitted_alternative_is_reported_separately():
    parts = PARTS + [cap("C2", "VCC")]
    pads = BASE_PADS + [pad("C2", "1", "VCC", 0, -1), pad("C2", "2", "GND", 0, -2)]
    tracks = [track("VCC", (0, 0), (0, 6)), track("VCC", (0, 6), (1.4, 6)), track("VCC", (1.4, 6), (1.4, 0)),
              track("VCC", (0, 0), (0, -1)), *GND_TRACKS]
    e = link_of(run(design(parts, LINK), board(pads, tracks)), "U1.1", "C1")
    assert e["cap"] == "C1"                                   # never substituted
    assert e["alternative"]["cap"] == "C2" and e["alternative"]["shorter_than_intended"]
    assert e["alternative"]["supply"]["length_mm"] == pytest.approx(1)


def test_return_leg_missing_fails_and_the_plane_under_the_supply_leg_is_measured():
    r = run(design(PARTS, LINK), board(BASE_PADS, [track("VCC", (0, 0), (1.4, 0))]))
    assert r["status"] == "failed" and link_of(r, "U1.1", "C1")["return"]["path"] == "missing"
    dump = board(BASE_PADS, [track("VCC", (0, 0), (1.4, 0)), *GND_TRACKS], zones=[pour("GND", "B.Cu", -1, -1, 0.7, 2)])
    e = link_of(run(design(PARTS, LINK), dump), "U1.1", "C1")
    assert e["return_plane"]["plane_by_layer"] == {"F.Cu": "B.Cu"}
    assert e["return_plane"]["fraction"] == pytest.approx(0.5, abs=0.1)


def test_no_intent_is_unverified_alone_and_only_information_inside_the_routing_audit():
    dsg = design([ic({"1": "VCC", "2": "GND"}, mpn="NO-MODEL")])
    dump = board([pad("U1", "1", "VCC", 0, 0), pad("U1", "2", "GND", 0, 1.5)])
    assert run(dsg, dump)["status"] == "unverified"
    r = audit.audit(dsg, dump)
    assert not [f for f in r["findings"] if f["check"] == "bypass" and f["severity"] != "info"]


def test_the_routing_audit_carries_the_section_and_its_errors():
    r = audit.audit(design(PARTS, LINK), board(BASE_PADS, GND_TRACKS))
    assert r["status"] == "failed" and r["bypass"]["counts"]["missing"] == 1
    assert any(f["check"] == "bypass" and f["severity"] == "error" for f in r["findings"])


def test_a_declared_link_to_a_capacitor_off_the_pins_net_is_an_error():
    parts = PARTS + [cap("C5", "OTHER")]
    r = run(design(parts, [{"pin": "U1.1", "cap": "C5"}]), board(BASE_PADS, GND_TRACKS))
    assert r["status"] == "failed" and "has no pad on" in r["findings"][0]["message"]


def test_run_without_a_board_writes_an_unverified_report(tmp_path):
    dsg = tmp_path / "design.json"
    dsg.write_text(json.dumps(design(PARTS, LINK)), encoding="utf-8")
    r = bypass.run(dsg, tmp_path / "missing.kicad_pcb", out=tmp_path / "bypass.json")
    assert r["status"] == "unverified"
    assert json.loads((tmp_path / "bypass.json").read_text(encoding="utf-8"))["status"] == "unverified"

def test_sourced_bias_and_invalid_limits(model):
    dump = board(BASE_PADS, [track("VCC", (0, 0), (1.4, 0)), *GND_TRACKS])
    for key, value in (("effective_f", 5e-8), ("max_routed_mm", "2"), ("max_vias", -1), ("max_via", 2)):
        r = run(design(PARTS, [dict(LINK[0], source="test data", **{key: value})]), dump)
        assert r["status"] == "failed"
    r = run(design([dict(PARTS[0], dnp=True), PARTS[1]]), dump)
    assert not r["bypass"]["links"]

def test_plane_return_is_unverified_even_with_short_supply():
    dump = board(BASE_PADS, [track("VCC", (0, 0), (1.4, 0))],
                 zones=[pour("GND", "F.Cu", -1, -1, 3, 2)])
    r = run(design(PARTS, LINK), dump)
    assert link_of(r, "U1.1", "C1")["return"]["path"] == "pour"
    assert r["status"] == "unverified"
