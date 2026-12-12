"""Declared differential channels (autoeda.kicad.channels): pad-centre lengths per orientation and
switch mode, via travel, flow-through clamps, coupling and plane voids, on small made-up boards."""

from __future__ import annotations

import pytest

from autoeda.kicad import audit

F, B = "F.Cu", "B.Cu"
STACK2 = audit.stack_for({"board": {"copper_layers": 2}}, [F, B])
BARREL = abs(STACK2.depth[F] - STACK2.depth[B])


def square(x, y, half):
    return [[x - half, y - half], [x + half, y - half], [x + half, y + half], [x - half, y + half]]


def pad(ref, num, net, x, y, half=0.1):
    return {"ref": ref, "num": num, "net": net, "at": [x, y], "layers": [F], "hole": False, "drill": 0.0,
            "plated": True, "side": "top", "poly": [{"outline": square(x, y, half), "holes": []}]}


def path(net, *pts, w=0.2, layer=F):
    return [{"net": net, "layer": layer, "start": list(a), "end": list(b), "w": w, "locked": False}
            for a, b in zip(pts, pts[1:])]


def via(net, x, y, d=0.4):
    return {"net": net, "at": [x, y], "d": d, "drill": 0.2, "top": F, "bottom": B, "type": 4, "locked": False}


def board(tracks, pads, vias=(), zones=()):
    return {"copper_layers": [F, B], "nets": {}, "pads": list(pads), "zones": list(zones), "outline": [],
            "tracks": [{**t, "id": f"t{i}"} for i, t in enumerate(tracks)],
            "vias": [{**v, "id": f"v{i}"} for i, v in enumerate(vias)]}


def design(channels, parts=(), max_uncoupled=None):
    return {"board": {"copper_layers": 2}, "nets": {}, "netclasses": {}, "parts": list(parts),
            "routing": {"audit": {"coupled_gap_mm": 0.5}, "channels": channels}}


def run(dsg, d):
    r = audit.audit(dsg, d)
    return r, {(c["name"], c["orientation"]): c for c in r["signals"]["channels"]}


def simple(**extra):
    return {"name": "data", "speed_mbps": 480, "orientations": {"A": ["J1.1", "J1.2"]},
            "legs": [{"nets": ["DP", "DN"], "to": ["U1.1", "U1.2"]}], "max_skew_mm": 1.25, "gap_mm": 0.2,
            "width_mm": 0.2, **extra}


ENDS = [pad("J1", "1", "DP", 0, 0), pad("J1", "2", "DN", 0, 0.4), pad("U1", "1", "DP", 20, 0), pad("U1", "2", "DN", 20, 0.4)]


def test_fixed_connector_from_without_orientations():
    spec = simple()
    spec["legs"][0]["from"] = spec.pop("orientations")["A"]
    tracks = path("DP", (0, 0), (20, 0)) + path("DN", (0, .4), (20, .4))
    _, results = run(design([spec]), board(tracks, ENDS))
    assert results["data", "default"]["status"] == "passed"
    assert results["data", "default"]["skew_mm"] == 0


def test_each_orientation_is_measured_from_its_own_contacts():
    # Type-C style: A6/B6 joined on DP, A7/B7 on DN; the B contacts sit at different distances
    pads = [pad("J1", "A6", "DP", 0, 0), pad("J1", "B6", "DP", 0, -2), pad("J1", "A7", "DN", 0, 0.4),
            pad("J1", "B7", "DN", 0, 1.4), pad("U1", "1", "DP", 20, 0), pad("U1", "2", "DN", 20, 0.4)]
    tracks = (path("DP", (0, -2), (0, 0), (20, 0)) + path("DN", (0, 1.4), (0, 0.4), (20, 0.4)))
    spec = simple(orientations={"A": ["J1.A6", "J1.A7"], "B": ["J1.B6", "J1.B7"]})
    r, ch = run(design([spec]), board(tracks, pads))
    a, b = ch[("data", "A")], ch[("data", "B")]
    for c in (a, b):
        assert {"name", "orientation", "status", "plus_mm", "minus_mm", "skew_mm", "legs"} <= set(c)
    assert a["plus_mm"] == pytest.approx(20) and a["minus_mm"] == pytest.approx(20) and a["skew_mm"] == 0
    assert b["plus_mm"] == pytest.approx(22) and b["minus_mm"] == pytest.approx(21)
    assert b["signed_mm"] == pytest.approx(1.0) and b["skew_mm"] == pytest.approx(1.0)
    assert a["status"] == b["status"] == "passed"
    # in orientation A the unused B6 contact is a stub on the plus conductor
    stubs = a["legs"][0]["plus"]["stubs"]
    assert stubs and stubs[0]["to"] == ["J1.B6"] and stubs[0]["length_mm"] == pytest.approx(2)
    cp = a["legs"][0]["plus"]["coupling"]
    assert cp["gap_mm"]["min"] == pytest.approx(0.2) and cp["coupled_fraction"] == 1.0
    assert cp["at_declared_gap_mm"] == pytest.approx(20)


def test_pad_centre_convention_counts_the_jog_inside_a_pad():
    pads = [pad("J1", "1", "DP", 0, 0, half=0.5), pad("J1", "2", "DN", 0, 1.4, half=0.5),
            pad("U1", "1", "DP", 20, 0), pad("U1", "2", "DN", 20, 1.4)]
    tracks = path("DP", (0.3, 0), (20, 0)) + path("DN", (0, 1.4), (20, 1.4))
    _, ch = run(design([simple()]), board(tracks, pads))
    leg = ch[("data", "A")]["legs"][0]
    assert leg["plus"]["length_mm"] == pytest.approx(20) and leg["plus"]["pad_links_mm"] == pytest.approx(0.3)
    assert leg["plus"]["planar_mm"] == pytest.approx(19.7)


def test_cancellation_between_legs_is_reported_leg_by_leg():
    pads = ENDS[:2] + [pad("U8", "8", "DP", 10, 0), pad("U8", "7", "DN", 10, 0.4),
                       pad("U8", "3", "RP", 11, 0), pad("U8", "4", "RN", 11, 0.4),
                       pad("U6", "1", "RP", 21, 0), pad("U6", "2", "RN", 21, 0.4)]
    tracks = (path("DP", (0, 0), (10, 0)) + path("DN", (0, 0.4), (4, 0.4), (4, 1.4), (6, 1.4), (6, 0.4), (10, 0.4))
              + path("RP", (11, 0), (14, 0), (14, -1), (16, -1), (16, 0), (21, 0)) + path("RN", (11, 0.4), (21, 0.4)))
    spec = simple(legs=[{"nets": ["DP", "DN"], "to": ["U8.8", "U8.7"]},
                        {"nets": ["RP", "RN"], "from": ["U8.3", "U8.4"], "to": ["U6.1", "U6.2"]}])
    r, ch = run(design([spec]), board(tracks, pads))
    c = ch[("data", "A")]
    assert [l["signed_mm"] for l in c["legs"]] == [pytest.approx(-2), pytest.approx(2)]
    assert c["legs"][0]["running_signed_mm"] == pytest.approx(-2) and c["legs"][1]["running_signed_mm"] == pytest.approx(0)
    assert c["skew_mm"] == pytest.approx(0, abs=1e-6) and c["status"] == "passed"
    assert any("cancellation" in w for w in c["warnings"])
    assert any(f["check"] == "channels" and "cancellation" in f["message"] for f in r["findings"])


def test_unequal_via_stacks_count_their_barrels():
    tracks = (path("DP", (0, 0), (5, 0)) + path("DP", (5, 0), (10, 0), layer=B) + path("DP", (10, 0), (20, 0))
              + path("DN", (0, 0.4), (20, 0.4)))
    d = board(tracks, ENDS, vias=[via("DP", 5, 0), via("DP", 10, 0)])
    r, ch = run(design([simple()]), d)
    c = ch[("data", "A")]
    p = c["legs"][0]["plus"]
    assert p["vias"] == 2 and p["layers"] == [F, B, F]
    assert p["vertical_mm"] == pytest.approx(2 * BARREL, abs=1e-3)
    assert c["plus_mm"] == pytest.approx(20 + 2 * BARREL, abs=1e-3) and c["minus_mm"] == pytest.approx(20)
    assert p["unused_barrel_mm"] == 0
    assert c["status"] == "failed" and any("unequal via stacks" in w for w in c["warnings"])
    # on the bottom layer the minus conductor has no mate: reported as such, not as a gap
    assert p["coupling"]["no_mate_on_layer_mm"] == pytest.approx(5)


def test_flow_through_clamp_passes_and_a_bypassed_clamp_fails():
    clamp = [pad("U2", "1", "DP", 5, 0), pad("U2", "3", "DP", 6, 0), pad("U2", "6", "DN", 5, 0.4), pad("U2", "4", "DN", 6, 0.4)]
    through = [["U2.1", "U2.6"], ["U2.3", "U2.4"]]       # [[plus in, minus in], [plus out, minus out]]
    spec = simple(legs=[{"nets": ["DP", "DN"], "to": ["U1.1", "U1.2"], "through": through}])
    dn = path("DN", (0, 0.4), (5, 0.4)) + path("DN", (6, 0.4), (20, 0.4))
    tracks = path("DP", (0, 0), (5, 0)) + path("DP", (6, 0), (20, 0)) + dn
    _, ch = run(design([spec]), board(tracks, ENDS + clamp))
    c = ch[("data", "A")]
    assert c["status"] == "passed" and c["plus_mm"] == pytest.approx(19)      # transit through U2 excluded
    assert c["legs"][0]["plus"]["through"] == {"pads": ["U2.1", "U2.3"], "bypassed": False, "in_order": True,
                                               "to_first_pad_mm": 5.0, "transit": "excluded"}

    # Continuous copper between the lands, including a short grid remainder
    # inside the second land, is still a flow-through path.
    bridged = tracks + path("DP", (5, 0), (5.975, 0), (6, 0)) + path("DN", (5, .4), (6, .4))
    _, linked = run(design([spec]), board(bridged, ENDS + clamp))
    c = linked["data", "A"]
    assert c["status"] == "passed"
    assert c["plus_mm"] == c["minus_mm"] == 20
    assert c["legs"][0]["plus"]["through"]["transit"] == "routed copper"

    clamp_b = [pad("U2", "1", "DP", 5, -1), pad("U2", "3", "DP", 6, -1)] + clamp[2:]
    tracks = path("DP", (0, 0), (20, 0)) + path("DP", (5, 0), (5, -1)) + path("DP", (6, -1), (6, 0)) + dn
    r, ch = run(design([spec]), board(tracks, ENDS + clamp_b))
    c = ch[("data", "A")]
    t = c["legs"][0]["plus"]["through"]
    assert t["bypassed"] and t["branch_to_first_pad_mm"] == pytest.approx(1) and t["branch_copper_mm"] == pytest.approx(2)
    assert c["status"] == "failed" and c["legs"][0]["minus"]["through"]["bypassed"] is False
    assert any(f["severity"] == "error" and "bypasses" in f["message"] for f in r["findings"])


def test_a_long_separated_run_is_found_on_both_conductors():
    tracks = path("DP", (0, 0), (20, 0)) + path("DN", (0, 0.4), (5, 0.4), (5, 2.4), (15, 2.4), (15, 0.4), (20, 0.4))
    _, ch = run(design([simple(max_uncoupled_mm=3, max_skew_mm=5)]), board(tracks, ENDS))
    c = ch[("data", "A")]
    plus, minus = c["legs"][0]["plus"]["coupling"], c["legs"][0]["minus"]["coupling"]
    assert minus["longest_uncoupled_mm"] == pytest.approx(13.4, abs=0.3)
    assert plus["longest_uncoupled_mm"] == pytest.approx(9, abs=0.5)
    assert plus["gap_mm"]["max"] == pytest.approx(2.2, abs=0.01)       # the median covers uncoupled samples too
    assert c["status"] == "failed" and sum("apart from its partner" in f for f in c["failures"]) == 2


def test_plane_voids_are_split_from_via_clearances():
    gnd = {"net": "GND", "name": "", "layers": [B], "rule_area": False, "filled": True,
           "fills": {B: [{"outline": square(10, 0, 12), "holes": [square(5, 0, 0.3), [[12, -4], [13, -4], [13, 4], [12, 4]]]}]}}
    tracks = path("DP", (0, 0), (20, 0)) + path("DN", (0, 0.4), (20, 0.4))
    d = board(tracks, ENDS, vias=[via("X", 5, 0)], zones=[gnd])
    r, ch = run(design([simple()]), d)
    pl = ch[("data", "A")]["legs"][0]["plus"]["plane"]
    assert pl["split_mm"] == pytest.approx(1.0, abs=0.26) and pl["via_clearance_mm"] == pytest.approx(0.6, abs=0.26)
    assert pl["voids"][0]["kind"] == "split" and pl["voids"][1]["near"] == ["via X at (5.000, 0.000)"]
    assert any("plane split" in m for m in ch[("data", "A")]["warnings"])


def test_a_declaration_that_does_not_match_the_board_is_unverified():
    tracks = path("DP", (0, 0), (20, 0)) + path("DN", (0, 0.4), (20, 0.4))
    swapped = simple(orientations={"A": ["J1.2", "J1.1"]})
    missing = simple(name="other", legs=[{"nets": ["DP", "DN"], "to": ["U9.1", "U1.2"]}])
    r, ch = run(design([swapped, missing]), board(tracks, ENDS))
    assert ch[("data", "A")]["status"] == "unverified" and ch[("data", "A")]["skew_mm"] is None
    assert "J1.2 (on DN)" in ch[("data", "A")]["unverified"][0]
    assert ch[("other", "A")]["status"] == "unverified" and "no pad of that name" in ch[("other", "A")]["unverified"][0]
    assert r["status"] == "unverified"


def test_an_unrouted_conductor_fails():
    tracks = path("DP", (0, 0), (20, 0)) + path("DN", (0, 0.4), (12, 0.4))
    r, ch = run(design([simple()]), board(tracks, ENDS))
    assert ch[("data", "A")]["status"] == "failed" and "not joined by copper" in ch[("data", "A")]["failures"][0]


def test_legacy_pair_stats_cover_both_halves_and_defer_to_channels():
    cls = {"USB": {"track_mm": 0.2, "clearance_mm": 0.15, "pair_ohm": 90, "nets": ["DP", "DN"]}}
    tracks = path("DP", (0, 0), (20, 0)) + path("DN", (0, 0.4), (5, 0.4), (5, 2.4), (15, 2.4), (15, 0.4), (20, 0.4))
    dsg = design([simple()])
    dsg["netclasses"] = cls
    r = audit.audit(dsg, board(tracks, ENDS))
    pair = r["signals"]["pairs"][0]
    assert set(pair["per_net"]) == {"DP", "DN"} and pair["superseded_by"] == ["data"]
    assert pair["sampled_mm"] == pytest.approx(20 + 24, abs=0.01)
    assert pair["gap_mm"]["max"] > 2 and pair["coupled_gap_stats_mm"]["max"] <= 0.5
