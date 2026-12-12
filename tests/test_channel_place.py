"""Differential-pair channels: spec checks, the fixed-board report and channel-aware placement.

The fixture is the public USB-LDO spike board with a made-up USB path added: the Type-C data
contacts, a flow-through clamp (SOT-23-6), a switch (QFN-16), a reader (SSOP-16) and a fixed
controller (SSOP-16) on the switch's other branch."""

import copy
import json
import random
from pathlib import Path

import pytest

from autoeda.place import channels
from autoeda.place.placer import Placer, place
from autoeda.kicad.paths import footprint_dir

ROOT = Path(__file__).parents[1]


def base(size=(40, 30)):
    try:
        if not (footprint_dir() / "Package_SO.pretty").is_dir():
            pytest.skip("KiCad footprint libraries are required for placement")
    except FileNotFoundError:
        pytest.skip("KiCad footprint libraries are required for placement")
    d = json.loads((ROOT / "spike" / "usb_ldo" / "design.json").read_text(encoding="utf-8"))
    d["placement"] = {"spacing_mm": 0.6, "edge_clearance_mm": 0.5}
    poses = {"J1": {"edge": "left"}, "J2": {"edge": "right"},
             "C3": {"near": "J1", "pin": "A4", "max_mm": 5}}
    d["board"]["size_mm"] = list(size)
    d["board"].pop("auto_size", None)
    for p in d["parts"]:
        if p["ref"] in poses:
            p["place"] = poses[p["ref"]]
        p.pop("at_mm", None)
        p.pop("rot_deg", None)
    j1 = next(p for p in d["parts"] if p["ref"] == "J1")
    j1["pads"] |= {"A6": "USB_DP", "B6": "USB_DP", "A7": "USB_DN", "B7": "USB_DN"}
    d["parts"] += [
        {"ref": "U2", "footprint": "Package_TO_SOT_SMD:SOT-23-6", "mpn": "", "value": "clamp",
         "pads": {"1": "USB_DP", "6": "USB_DP", "3": "USB_DN", "4": "USB_DN", "2": "GND", "5": "VBUS"}},
        {"ref": "U3", "footprint": "Package_DFN_QFN:QFN-16-1EP_3x3mm_P0.5mm_EP1.7x1.7mm", "mpn": "", "value": "switch",
         "pads": {"5": "USB_DP", "6": "USB_DN", "13": "RDR_DP", "14": "RDR_DN", "9": "MCU_DP", "10": "MCU_DN",
                  "1": "+3V3", "2": "GND"}},
        {"ref": "U4", "footprint": "Package_SO:SSOP-16_3.9x4.9mm_P0.635mm", "mpn": "", "value": "reader",
         "pads": {"16": "RDR_DP", "15": "RDR_DN", "1": "GND", "9": "+3V3"}},
        {"ref": "U5", "footprint": "Package_SO:SSOP-16_3.9x4.9mm_P0.635mm", "mpn": "", "value": "controller",
         "place": {"fixed": True}, "at_mm": [133.0, 124.0], "rot_deg": 0,
         "pads": {"3": "MCU_DP", "4": "MCU_DN", "1": "GND", "9": "+3V3"}},
    ]
    return d


STORAGE = {"name": "storage", "speed_mbps": 480,
           "orientations": {"A": ["J1.A6", "J1.A7"], "B": ["J1.B6", "J1.B7"]},
           "legs": [{"nets": ["USB_DP", "USB_DN"], "to": ["U3.5", "U3.6"],
                     "through": [["U2.1", "U2.3"], ["U2.6", "U2.4"]]},
                    {"nets": ["RDR_DP", "RDR_DN"], "from": ["U3.13", "U3.14"], "to": ["U4.16", "U4.15"]}],
           "max_skew_mm": 1.25, "gap_mm": 0.2, "width_mm": 0.16, "layers": ["F.Cu"]}
FIRMWARE = {"name": "firmware", "speed_mbps": 12, "route": False,
            "orientations": {"A": ["J1.A6", "J1.A7"], "B": ["J1.B6", "J1.B7"]},
            "legs": [{"nets": ["USB_DP", "USB_DN"], "to": ["U3.5", "U3.6"],
                      "through": [["U2.1", "U2.3"], ["U2.6", "U2.4"]]},
                     {"nets": ["MCU_DP", "MCU_DN"], "from": ["U3.9", "U3.10"], "to": ["U5.3", "U5.4"]}]}


def with_channels(d, *chans):
    d = copy.deepcopy(d)
    d.setdefault("routing", {})["channels"] = copy.deepcopy(list(chans))
    return d


def hand_placed(**moves):
    """A placed board: J1 flush on the left, the path running right along y = 111, every part
    turned so its pair pins face the way the pair goes and keep its polarity order."""
    d = with_channels(base(), STORAGE, FIRMWARE)
    pos = {"J1": ([103.65, 111.0], 270), "U2": ([113.0, 111.0], 0), "U3": ([120.0, 111.0], 270),
           "U4": ([128.0, 109.6], 180), "U5": ([133.0, 124.0], 0),
           "R1": ([104.0, 120.0], 0), "R2": ([106.0, 120.0], 0), "C3": ([108.0, 120.0], 0),
           "C1": ([110.0, 120.0], 0), "U1": ([114.0, 122.0], 0), "C2": ([118.0, 122.0], 0),
           "R3": ([122.0, 122.0], 0), "D1": ([125.0, 122.0], 0), "J2": ([137.0, 112.0], 0)}
    pos |= moves
    for p in d["parts"]:
        p["at_mm"], p["rot_deg"] = pos[p["ref"]]
    return d


# -- spec ----------------------------------------------------------------------------------
def test_no_channels_report_is_empty_and_placer_has_no_term():
    d = base()
    assert channels.report(d) == {"ok": True, "channels": [], "problems": []}
    assert Placer(d).chan is None
    assert Placer(with_channels(d)).chan is None  # an empty list is no channel


def test_no_channels_places_exactly_as_before():
    d = base()
    a, ra = place(d, seed=3, iterations=2500, restarts=1)
    b, rb = place(with_channels(d) | {"placement": d["placement"] | {"channels": {"weight": 3.0}}},
                  seed=3, iterations=2500, restarts=1)
    assert [p["at_mm"] for p in a["parts"]] == [p["at_mm"] for p in b["parts"]]
    assert "channels" not in ra and "channels" not in rb


@pytest.mark.parametrize("change, message", [
    (lambda c: c["legs"][0].update(to=["U3.5", "U3.7"]), "U3 has no pad 7"),
    (lambda c: c["legs"][0].update(to=["U3.6", "U3.5"]), "U3.6 is on USB_DN, not USB_DP"),
    (lambda c: c.pop("orientations"), "needs 'from' or the channel needs 'orientations'"),
    (lambda c: c["legs"][1].update(nets=["RDR_DP"]), "nets must be [positive net, negative net]"),
    (lambda c: c["legs"][1].pop("from"), "leg 2: needs 'from'"),
    (lambda c: c.update(gap_mm=-1), "gap_mm must be a number"),
    (lambda c: c["legs"][0]["through"].append(["U9.1", "U9.2"]), "no part U9"),
])
def test_bad_specs_are_refused_with_the_reason(change, message):
    c = copy.deepcopy(STORAGE)
    change(c)
    d = with_channels(hand_placed(), c)
    with pytest.raises(ValueError, match=message.replace("[", r"\[").replace("]", r"\]")):
        channels.parse(d)
    rep = channels.report(d)
    assert not rep["ok"] and message in rep["problems"][0]
    with pytest.raises(ValueError):
        Placer(d)


def test_defaults():
    d = with_channels(hand_placed(), {"name": "x", "legs": [{"nets": ["USB_DP", "USB_DN"], "from": ["J1.A6", "J1.A7"],
                                                            "to": ["U2.1", "U2.3"]}]})
    (ch,) = channels.parse(d)
    assert (ch.gap_mm, ch.width_mm, ch.layers, ch.max_skew_mm, ch.route, ch.weight) == (0.2, 0.16, ("F.Cu",), None, True, 1.0)
    assert channels.settings(d) == channels.PLACEMENT_DEFAULTS
    with pytest.raises(ValueError, match="unknown keys"):
        channels.settings(d | {"placement": {"channels": {"wieght": 2}}})


# -- report on a fixed board ------------------------------------------------------------------
def test_report_is_pure_and_measures_both_orientations():
    d = hand_placed()
    before = copy.deepcopy(d)
    rep = channels.report(d)
    assert d == before
    storage = next(c for c in rep["channels"] if c["name"] == "storage")
    a, b = storage["orientations"]
    assert (a["name"], b["name"]) == ("A", "B")
    # B6 sits 1 mm further along the connector row than A6, B7 1 mm the other way
    assert a["p_mm"] != b["p_mm"] and a["legs"][1] == b["legs"][1]
    for o in (a, b):
        assert o["skew_mm"] == pytest.approx(o["p_mm"] - o["n_mm"], abs=2e-3)
        assert o["vias_min"] == [0, 0] and o["escapes_blocked"] == []
    # Type-C: one orientation swaps polarity at the contacts; that is expected, not a problem
    swaps = [c for o in (a, b) for c in o["crossings"]]
    assert len(swaps) == 1 and swaps[0]["orientation_contacts"]
    assert storage["notes"] and storage["blockers"] == [] and storage["ok"], storage["problems"]
    firmware = next(c for c in rep["channels"] if c["name"] == "firmware")
    assert not firmware["route"] and rep["shared_legs"] == [{"leg": "firmware leg 1", "same_as": "storage leg 1"}]
    assert rep["ok"]


def test_report_finds_swaps_blocked_escapes_blockers_and_vias():
    # the clamp turned half round: its lands come in the wrong polarity order
    rep = channels.report(hand_placed(U2=([113.0, 111.0], 180)))
    st = rep["channels"][0]
    assert any("polarity swaps" in p for p in st["problems"]) and not rep["ok"]
    # the reader turned so its pins face away from the switch: the pair runs under its body
    st = channels.report(hand_placed(U4=([128.0, 109.6], 0)))["channels"][0]
    assert any("under its own part" in p for p in st["problems"])
    # a fixed part in the corridor between clamp and switch costs a detour
    st = channels.report(hand_placed(C2=([116.5, 111.0], 0)))["channels"][0]
    (blk,) = st["blockers"]
    assert blk["ref"] == "C2" and blk["leg"] == 1 and blk["detour_mm"] > 0 and st["score"] > \
        channels.report(hand_placed())["channels"][0]["score"]
    # a reader on the bottom cannot be reached on F.Cu alone
    d = hand_placed()
    next(p for p in d["parts"] if p["ref"] == "U4")["side"] = "bottom"
    st = channels.report(d)["channels"][0]
    assert st["orientations"][0]["vias_min"] == [1, 1]


def test_report_names_parts_not_placed():
    d = hand_placed()
    del next(p for p in d["parts"] if p["ref"] == "U3")["at_mm"]
    rep = channels.report(d)
    assert not rep["ok"] and "U3" in rep["problems"][0]


def test_route_false_channel_is_reported_not_scored():
    d = with_channels(hand_placed(C2=([116.5, 111.0], 0)), FIRMWARE)
    rep = channels.report(d)
    assert rep["ok"] and rep["channels"][0]["problems"]  # problems shown, not counted
    pl = Placer(d)
    assert pl.chan.chans == [] and pl.chan.parts == frozenset()


# -- placement ---------------------------------------------------------------------------------
def test_fast_cost_matches_reference_with_channels():
    d = with_channels(base(), STORAGE, FIRMWARE)
    pl = Placer(d, seed=2)
    pl._initial()
    pl.chan.seed()
    pl._track()
    rng = random.Random(4)
    movable = [i for i, it in enumerate(pl.items) if not it.fixed]
    for _ in range(25):
        i, j = rng.sample(movable, 2)
        assert pl._cost(i) == pytest.approx(pl.local_cost({i}), rel=1e-9, abs=1e-6)
        assert pl._cost(i, j) == pytest.approx(pl.local_cost({i, j}), rel=1e-9, abs=1e-6)
        assert pl._breach(i) == pytest.approx(pl.violation({i}), rel=1e-9, abs=1e-6)


def test_seed_turns_and_places_the_channel_parts_first():
    d = with_channels(base(), STORAGE)
    pl = Placer(d, seed=1)
    pl._initial()
    pl.chan.seed()
    rep = channels.evaluate(pl.chan.all, pl.chan.geo, d, pl.chan.clear)
    st = rep["channels"][0]
    for o in st["orientations"]:
        assert [c for c in o["crossings"] if not c["orientation_contacts"]] == []
        assert o["escapes_blocked"] == [] and o["skew_ok"]
    # J1 only slides along its edge; the seed never pulls it off
    assert set(pl.chan.seeded) == {"J1", "U2", "U3", "U4"}
    assert pl.chan.seeded["J1"][0] == pytest.approx(100 + 3.65) and pl.chan.seeded["J1"][2] == 270


@pytest.fixture(scope="module")
def placed_pair():
    d = base()
    plain = place(d, seed=1, iterations=12000, restarts=1)
    aware = place(with_channels(d, STORAGE, FIRMWARE), seed=1, iterations=12000, restarts=1)
    return d, plain, aware


def test_channel_aware_placement_is_legal_and_keeps_the_pair_clean(placed_pair):
    d, _, (design, rep) = placed_pair
    assert rep["ok"], (rep["overlaps"], rep["outside"], [n for n in rep["near"] if not n["ok"]])
    st = rep["channels"]["channels"][0]
    assert st["name"] == "storage" and st["ok"], st["problems"]
    # fixed anchors stay where they are
    j1 = next(p for p in design["parts"] if p["ref"] == "J1")
    u5 = next(p for p in design["parts"] if p["ref"] == "U5")
    assert j1["at_mm"][0] == pytest.approx(100 + 3.65) and j1["rot_deg"] == 270
    assert u5["at_mm"] == [133.0, 124.0] and u5["rot_deg"] == 0
    # the stand-alone report agrees with the placer's
    again = channels.report(design)["channels"][0]
    assert again["orientations"] == st["orientations"] and again["blockers"] == st["blockers"]


def test_channel_aware_placement_beats_plain_on_the_channel(placed_pair):
    _, (plain, _), (aware, _) = placed_pair
    score = lambda des: channels.report(with_channels(des, STORAGE))["channels"][0]["score"]
    assert score(aware) < score(plain)


def test_hold_keeps_the_seeded_parts():
    d = with_channels(base(), STORAGE)
    d["placement"] = d["placement"] | {"channels": {"hold": True}}
    out, rep = place(d, seed=1, iterations=3000, restarts=1)
    seeded = rep["channels"]["placement"]["seeded"]
    for p in out["parts"]:
        if p["ref"] in seeded:
            assert p["at_mm"] == pytest.approx(seeded[p["ref"]][:2], abs=1e-3)
            assert p["rot_deg"] == seeded[p["ref"]][2]
