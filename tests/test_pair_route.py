"""The differential pair router: channel definitions, the coupled search and its geometry on
synthetic fixtures (no KiCad), then the whole router on a small board KiCad builds (skipped where
KiCad is not installed). The board is a made-up USB device: a reversible USB-C receptacle, a
flow-through ESD array, a switch and a device, on four layers with a ground plane under the top."""

import hashlib
import json
import math
import shutil
import subprocess
from pathlib import Path

import pytest

np = pytest.importorskip("numpy", reason="Use --group cad to run the paired search tests")

from autoeda.kicad import pair_config as cfg
from autoeda.kicad.pair_grid import (Costs, Grid, Obstacle, gap_to, normal, offset_line, pair_tracks, search,
                                     seg_seg)

REPO = Path(__file__).resolve().parents[1]

CHANNEL = {
    "name": "data", "speed_mbps": 480,
    "orientations": {"A": ["J1.A6", "J1.A7"], "B": ["J1.B6", "J1.B7"]},
    "legs": [{"nets": ["USB_DP", "USB_DN"], "to": ["U3.1", "U3.2"], "through": [["U2.1", "U2.3"], ["U2.6", "U2.4"]]},
             {"nets": ["DEV_DP", "DEV_DN"], "from": ["U3.3", "U3.5"], "to": ["U4.1", "U4.2"]}],
    "max_skew_mm": 1.25, "gap_mm": 0.2, "width_mm": 0.16, "layers": ["F.Cu"]}


def _design(channels=None) -> dict:
    return {
        "name": "pair_fixture", "description": "synthetic USB pair fixture",
        "board": {"origin_mm": [100, 100], "size_mm": [40, 26], "corner_radius_mm": 1.0, "copper_layers": 4,
                  "thickness_mm": 1.6, "planes": ["In1.Cu"],
                  "stack": {"ground": "GND", "power": "+3V3", "name": "JLC04161H-3313"}},
        "netclasses": {
            "Default": {"track_mm": 0.2, "clearance_mm": 0.15, "via_mm": 0.45, "via_drill_mm": 0.2},
            "USB": {"track_mm": 0.16, "clearance_mm": 0.15, "via_mm": 0.45, "via_drill_mm": 0.2, "pair_ohm": 90,
                    "nets": ["USB_DP", "USB_DN", "DEV_DP", "DEV_DN"]}},
        "nets": {"VBUS": {"voltage": 5.0}, "+3V3": {"voltage": 3.3}, "GND": {"voltage": 0}},
        "zones": [{"net": "GND", "layers": ["F.Cu", "In1.Cu", "B.Cu"], "clearance_mm": 0.25, "min_width_mm": 0.2}],
        "parts": [
            {"ref": "J1", "footprint": "Connector_USB:USB_C_Receptacle_HRO_TYPE-C-31-M-12", "value": "USB-C",
             "pads": {"A4": "VBUS", "A9": "VBUS", "B4": "VBUS", "B9": "VBUS", "A1": "GND", "A12": "GND", "B1": "GND",
                      "B12": "GND", "SH": "GND", "A6": "USB_DP", "B6": "USB_DP", "A7": "USB_DN", "B7": "USB_DN"},
             "no_connect": ["A5", "B5", "A8", "B8"], "at_mm": [103.65, 113.0], "rot_deg": 270},
            {"ref": "U2", "footprint": "Package_TO_SOT_SMD:SOT-23-6", "value": "ESD",
             "pads": {"1": "USB_DP", "6": "USB_DP", "3": "USB_DN", "4": "USB_DN", "2": "GND", "5": "VBUS"},
             "at_mm": [114.0, 113.0], "rot_deg": 90},
            {"ref": "U3", "footprint": "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm", "value": "SWITCH",
             "pads": {"1": "USB_DP", "2": "USB_DN", "3": "DEV_DP", "4": "GND", "5": "DEV_DN", "8": "+3V3", "6": "VBUS"},
             "no_connect": ["7"], "at_mm": [124.0, 113.0], "rot_deg": 0},
            {"ref": "U4", "footprint": "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm", "value": "DEVICE",
             "pads": {"1": "DEV_DP", "2": "DEV_DN", "4": "GND", "8": "+3V3"},
             "no_connect": ["3", "5", "6", "7"], "at_mm": [133.0, 117.0], "rot_deg": 180}],
        "routing": {"channels": channels if channels is not None else [json.loads(json.dumps(CHANNEL))]},
    }


# -- channel definitions --------------------------------------------------------------------------------

def test_a_channel_is_read_with_its_net_class_defaults():
    d = _design([{"name": "x", "legs": [{"nets": ["USB_DP", "USB_DN"], "from": ["J1.A6", "J1.A7"],
                                         "to": ["U3.1", "U3.2"]}]}])
    ch = cfg.channels(d)[0]
    assert (ch["width_mm"], ch["gap_mm"], ch["via_mm"]) == (0.16, 0.15, 0.45)
    assert ch["route"] and ch["layers"] is None and ch["link_layers"] is None
    full = cfg.channels(_design())[0]
    assert full["gap_mm"] == 0.2 and full["layers"] == ["F.Cu"]
    assert full["legs"][0]["through"] == [("U2.1", "U2.3"), ("U2.6", "U2.4")]
    assert cfg.waypoints(full["legs"][0], full["orientations"]["A"]) == [
        ("J1.A6", "J1.A7"), ("U2.1", "U2.3"), ("U2.6", "U2.4"), ("U3.1", "U3.2")]


@pytest.mark.parametrize("bad, words", [
    (CHANNEL | {"reference": "groud"}, "reference must be"),
    (CHANNEL | {"crossover_layer": True}, "crossover_layer"),
    (CHANNEL | {"link_layers": "F.Cu"}, "link_layers"),
    (CHANNEL | {"link_layers": ["F.Cu", "F.Cu"]}, "link_layers"),
    (CHANNEL | {"grid_mm": True}, "positive number"),
    ({"legs": []}, "no legs"),
    ({"legs": [{"nets": ["A", "A"], "from": ["U1.1", "U1.2"], "to": ["U2.1", "U2.2"]}]}, "two different net"),
    ({"legs": [{"nets": ["A", "B"], "to": ["U2.1", "U2.2"]}]}, "needs 'from'"),
    ({"legs": [{"nets": ["A", "B"], "from": ["U1.1"], "to": ["U2.1", "U2.2"]}]}, "two pads"),
    ({"orientations": {"A": ["J1.A6", "J1.A7"]},
      "legs": [{"nets": ["A", "B"], "to": ["U2.1", "U2.2"]}, {"nets": ["C", "D"], "to": ["U3.1", "U3.2"]}]},
     "leg 2 needs 'from'"),
    ({"gap_mm": -1, "legs": [{"nets": ["A", "B"], "from": ["U1.1", "U1.2"], "to": ["U2.1", "U2.2"]}]}, "positive"),
])
def test_a_malformed_channel_is_refused(bad, words):
    with pytest.raises(cfg.ChannelError, match=words):
        cfg.channels({"routing": {"channels": [{"name": "x", **bad}]}})


def test_a_shared_first_leg_is_laid_once_and_a_skipped_channel_not_at_all():
    fw = json.loads(json.dumps(CHANNEL))
    fw["name"] = "firmware"
    fw["legs"][1] = {"nets": ["MCU_DP", "MCU_DN"], "from": ["U3.6", "U3.7"], "to": ["U5.1", "U5.2"]}
    tasks, problems = cfg.tasks(cfg.channels(_design([CHANNEL, fw])))
    assert not problems
    assert [t["leg"]["nets"] for t in tasks] == [("USB_DP", "USB_DN"), ("DEV_DP", "DEV_DN"), ("MCU_DP", "MCU_DN")]
    assert tasks[0]["shared_with"] == ["firmware"]
    fw["route"] = False
    tasks, _ = cfg.tasks(cfg.channels(_design([CHANNEL, fw])))
    assert [t["channel"] for t in tasks] == ["data", "data"] and not tasks[0]["shared_with"]


def test_one_pair_defined_two_ways_is_a_problem_and_done_nets_are_left_out():
    other = json.loads(json.dumps(CHANNEL))
    other["name"] = "other"
    del other["orientations"]
    other["legs"] = [{"nets": ["DEV_DP", "DEV_DN"], "from": ["U3.3", "U3.5"], "to": ["U9.1", "U9.2"]}]
    tasks, problems = cfg.tasks(cfg.channels(_design([CHANNEL, other])))
    assert len(problems) == 1 and "other pads" in problems[0]
    tasks, problems = cfg.tasks(cfg.channels(_design()), done={"USB_DP", "USB_DN"})
    assert [t["leg"]["nets"] for t in tasks] == [("DEV_DP", "DEV_DN")] and not problems
    _, problems = cfg.tasks(cfg.channels(_design()), done={"USB_DP"})
    assert "only one of" in problems[0]


# -- the search on synthetic fixtures ---------------------------------------------------------------------

def _free(grid: Grid, obstacles, half: float, clr: float, layers=("F.Cu",)):
    return [~grid.blocked(obstacles, l, lambda ob: max(clr, ob.clr) + half + grid.res) for l in layers]


def _min_gap(lines_a, lines_b) -> float:
    return min(seg_seg(a, b, c, d) for la in lines_a for a, b in zip(la, la[1:])
               for lb in lines_b for c, d in zip(lb, lb[1:]))


def test_the_two_tracks_bend_together_and_keep_their_gap_round_an_obstacle():
    w, gap, clr = 0.16, 0.2, 0.15
    h = (w + gap) / 2
    grid = Grid(0, 0, 12, 8, 0.1)
    wall = Obstacle("poly", "F.Cu", "GND", 0.15, pts=[(5, 0), (6, 0), (6, 5.5), (5, 5.5)])
    free = _free(grid, [wall], h + w / 2, clr)
    starts = [(*grid.cell(1, 2), 0, 0, 0.0)]
    goals = {(*grid.cell(11, 2), 0, 0): 0.0}
    found = search(grid, free, None, starts, goals, Costs())
    assert found is not None
    tr = pair_tracks(grid, found[1], h, 1)
    p = [line for _, line in tr["P"]]
    n = [line for _, line in tr["N"]]
    # centre to centre exactly one pitch everywhere: the copper gap is the gap
    assert _min_gap(p, n) - w == pytest.approx(gap, abs=1e-6)
    # the pair went round the wall, and both tracks keep the clearance from it
    assert max(y for line in p + n for _, y in line) > 5.5
    for line in p + n:
        for a, b in zip(line, line[1:]):
            assert gap_to(wall, a, b, w / 2) >= clr - 1e-6
    # synchronised bends: as many corners on each track
    assert len(p[0]) == len(n[0]) > 2


def test_a_pair_leaves_and_arrives_straight():
    grid = Grid(0, 0, 6, 6, 0.1)
    free = _free(grid, [], 0.26, 0.15)
    starts = [(*grid.cell(1, 1), 0, 0, 0.0)]          # leaving along +x
    goals = {(*grid.cell(5, 5), 0, 2): 0.0}           # arriving along +y
    _, path = search(grid, free, None, starts, goals, Costs())
    assert path[1][3] == path[0][3] == 0              # first step straight on
    assert path[-2][3] == path[-1][3] == 2            # last step straight in


def test_a_layer_change_is_a_pair_of_vias_side_by_side():
    w, gap = 0.16, 0.2
    h = (w + gap) / 2
    grid = Grid(0, 0, 10, 4, 0.1)
    # the top layer is cut by a wall the full height: only the inner layer goes through
    wall = Obstacle("poly", "F.Cu", "GND", 0.15, pts=[(4.5, -1), (5.5, -1), (5.5, 5), (4.5, 5)])
    free = _free(grid, [wall], h + w / 2, 0.15, layers=("F.Cu", "In2.Cu"))
    vfree = np.ones((grid.ny, grid.nx), dtype=bool)
    via_half = 0.35
    jump = 2 * math.ceil((via_half - h + 0.1) / 0.1)
    found = search(grid, free, vfree, [(*grid.cell(1, 2), 0, 0, 0.0)], {(*grid.cell(9, 2), 1, 0): 0.0},
                   Costs(via=1.0), jump)
    assert found is not None
    tr = pair_tracks(grid, found[1], h, 1, via_half)
    assert len(tr["vias"]) == 1                       # top -> inner; the goal is on the inner layer
    c, d, vp, vn = tr["vias"][0]
    assert math.dist(vp, vn) == pytest.approx(2 * via_half)
    # the vias stand across the direction of travel, P on the left
    nx, ny = normal(d)
    assert (vp[0] - c[0]) * nx + (vp[1] - c[1]) * ny > 0
    assert [L for L, _ in tr["P"]] == [0, 1] and [L for L, _ in tr["N"]] == [0, 1]
    # each track meets its own via
    assert tr["P"][0][1][-1] == pytest.approx(vp) and tr["P"][1][1][0] == pytest.approx(vp)


def test_offset_lines_are_mitred():
    centre = [(0, 0), (1, 0), (2, 1)]
    line = offset_line(centre, 0.2)
    assert line[0] == pytest.approx((0, -0.2))
    # every piece runs parallel to its centre line piece, exactly the offset away
    for (a, b), (c, d) in zip(zip(line, line[1:]), zip(centre, centre[1:])):
        assert seg_seg(a, b, c, d) == pytest.approx(0.2, abs=1e-9)
        assert (b[0] - a[0]) * (d[1] - c[1]) - (b[1] - a[1]) * (d[0] - c[0]) == pytest.approx(0, abs=1e-9)


def test_no_path_is_an_answer_not_a_guess():
    grid = Grid(0, 0, 6, 4, 0.1)
    wall = Obstacle("poly", "F.Cu", "GND", 0.15, pts=[(2.5, -1), (3.0, -1), (3.0, 5), (2.5, 5)])
    free = _free(grid, [wall], 0.26, 0.15)
    assert search(grid, free, None, [(*grid.cell(1, 2), 0, 0, 0.0)], {(*grid.cell(5, 2), 0, 0): 0.0}, Costs()) is None


# -- on a board KiCad builds --------------------------------------------------------------------------------

try:
    from autoeda.kicad import paths
    KICAD_PYTHON = paths.kicad_python()
    KICAD_CLI = paths.kicad_cli()
except FileNotFoundError:
    KICAD_PYTHON = KICAD_CLI = None
needs_kicad = pytest.mark.skipif(KICAD_PYTHON is None or not KICAD_PYTHON.exists(), reason="KiCad is not installed")


def _kicad(*args: str) -> tuple[int, dict]:
    p = subprocess.run([str(KICAD_PYTHON), *args], cwd=REPO, capture_output=True, text=True, timeout=900)
    assert p.returncode in (0, 1), p.stderr[-2000:]
    return p.returncode, json.loads(p.stdout[p.stdout.index("{"):])


@pytest.fixture(scope="module")
def built(tmp_path_factory) -> Path:
    if KICAD_PYTHON is None or not KICAD_PYTHON.exists():
        pytest.skip("KiCad is not installed")
    d = tmp_path_factory.mktemp("pairs")
    (d / "design.json").write_text(json.dumps(_design()), encoding="utf-8")
    _, res = _kicad("-m", "autoeda.kicad.build_board", str(d / "design.json"), str(d / "out"))
    assert not res["problems"]
    return d / "out" / "pair_fixture.kicad_pcb"


def _copy(built: Path, tmp_path: Path, design: dict) -> tuple[Path, Path]:
    for f in built.parent.iterdir():
        if f.suffix in (".kicad_pcb", ".kicad_pro", ".kicad_dru"):
            shutil.copy(f, tmp_path / f.name)
    (tmp_path / "design.json").write_text(json.dumps(design), encoding="utf-8")
    return tmp_path / built.name, tmp_path / "design.json"


def _digest(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _drc(pcb: Path) -> dict:
    out = pcb.with_suffix(".pairs.drc.json")
    subprocess.run([str(KICAD_CLI), "pcb", "drc", "--format", "json", "--units", "mm", "--severity-all",
                    "-o", str(out), str(pcb)], capture_output=True, timeout=300)
    return json.loads(out.read_text(encoding="utf-8"))


PAIR_NETS = ("USB_DP", "USB_DN", "DEV_DP", "DEV_DN")


@needs_kicad
def test_crossover_cannot_use_a_plane(built, tmp_path):
    channel = CHANNEL | {"crossover_layer": "In1.Cu"}
    pcb, design = _copy(built, tmp_path, _design([channel]))
    original = _digest(pcb)
    code, result = _kicad("-m", "autoeda.kicad.pair_route", str(pcb), str(design))
    assert code == 1 and result["status"] == "blocked"
    assert "ground-referenced signal layer" in str(result)
    assert not result["changed"] and _digest(pcb) == original


@needs_kicad
def test_balanced_crossover_preserves_polarity_on_a_real_board(tmp_path):
    channel = {"name": "demo", "layers": ["F.Cu"], "crossover_layer": "In2.Cu",
               "legs": [{"nets": ["USB_DP","USB_DN"], "from": ["U1.10","U1.11"],
                         "to": ["U2.2","U2.3"]}]}
    d = _design([channel])
    d["routing"]["return_vias_mm"] = 1.5
    d["parts"] = [
        {"ref": ref, "footprint": "Package_DFN_QFN:QFN-16-1EP_3x3mm_P0.5mm_EP1.7x1.7mm",
         "value": "demo", "at_mm": [x,113.0], "rot_deg": 0,
         "pads": {str(n): pins.get(n, "GND") for n in range(1,18)}}
        for ref, x, pins in [("U1",108, {10:"USB_DP",11:"USB_DN"}),
                             ("U2",132, {2:"USB_DP",3:"USB_DN"})]]
    path = tmp_path / "design.json"
    path.write_text(json.dumps(d))
    _, res = _kicad("-m","autoeda.kicad.build_board",str(path),str(tmp_path/"out"))
    assert not res["problems"]
    pcb = tmp_path / "out/pair_fixture.kicad_pcb"
    code, rep = _kicad("-m","autoeda.kicad.pair_route",str(pcb),str(path))
    assert code == 0 and rep["status"] == "unverified" and rep["changed"], rep
    assert rep["channels"][0]["crossovers"][0]["vias_per_net"] == 2
    assert rep["returns"]["added"] > 0 and rep["returns"]["missing"] == 0
    assert set(rep["protected"]) == {"USB_DP", "USB_DN"}
    drc = _drc(pcb)
    assert not [v for v in drc["violations"] if v["severity"] == "error"]
    assert not [v for v in drc["unconnected_items"] if "USB_" in json.dumps(v)]
    from autoeda.kicad.audit import kicad_dump
    dump = kicad_dump(pcb)
    from autoeda.kicad import pair_returns, audit_pairs
    actual = pair_returns.measure(d, dump, audit_pairs._fills(dump))
    assert len(actual["sites"]) == 4 and actual["missing"] == 0
    assert len([v for v in dump["vias"] if v["net"] == "GND" and v["locked"]]) == rep["returns"]["added"]
    for net in ("USB_DP","USB_DN"):
        assert len([v for v in dump["vias"] if v["net"] == net and v["locked"]]) == 2


@needs_kicad
def test_the_router_lays_both_legs_coupled_and_drc_clean(built, tmp_path):
    pcb, design = _copy(built, tmp_path, _design())
    code, res = _kicad("-m", "autoeda.kicad.pair_route", str(pcb), str(design))
    assert code == 0 and res["changed"], res
    assert res["status"] in ("routed", "unverified"), res
    assert set(res["protected"]) == set(PAIR_NETS)
    ch = res["channels"][0]
    leg1, leg2 = ch["legs"]
    kinds = [p["kind"] for p in leg1["parts"]]
    # connector to the ESD lands, through them pad to pad, then on to the switch
    assert kinds == ["coupled", "through hop", "through hop", "coupled"]
    assert {(p["from"], p["to"]) for p in leg1["parts"] if p["kind"] == "through hop"} == {
        ("U2.1", "U2.6"), ("U2.3", "U2.4")}
    assert len(leg1["links"]) == 2 and {l["orientation"] for l in leg1["links"]} == {
        "A" if leg1["primary_orientation"] == "B" else "B"}
    if any(link["vias"] for link in leg1["links"]):
        assert res["status"] == "unverified"
        assert any("unverified return paths" in p for p in ch["problems"])
    assert [p["kind"] for p in leg2["parts"]] == ["coupled"]
    assert all(p["layers"] == ["F.Cu"] for p in leg1["parts"] + leg2["parts"])
    # the signed differences add up over the legs, for both plug orientations
    assert set(ch["skew"]) == {"A", "B"}
    for o in ch["skew"].values():
        assert abs(o["skew_mm"]) <= 1.25 and o["complete"]
    assert ch["impedance"]["F.Cu"]["zdiff_ohm"] == pytest.approx(89.2, abs=3)
    drc = _drc(pcb)
    involving = [v for v in drc["violations"] if any(n in json.dumps(v) for n in PAIR_NETS)]
    assert involving == []
    assert not [u for u in drc["unconnected_items"] if any(n in json.dumps(u) for n in PAIR_NETS)]
    # the new copper is locked: later steps route round it
    check = ("import sys, json, pcbnew\n"
             "b = pcbnew.LoadBoard(sys.argv[1])\n"
             "t = [x for x in b.GetTracks() if x.GetNetname() in sys.argv[2].split(',')]\n"
             "print(json.dumps({'n': len(t), 'locked': all(x.IsLocked() for x in t)}))")
    _, lk = _kicad("-c", check, str(pcb), ",".join(PAIR_NETS))
    assert lk["n"] > 20 and lk["locked"]


@needs_kicad
def test_a_pad_on_the_wrong_net_blocks_the_channel_and_leaves_the_board_alone(built, tmp_path):
    bad = json.loads(json.dumps(CHANNEL))
    bad["legs"][0]["to"] = ["U3.2", "U3.1"]            # polarity swapped in the definition
    pcb, design = _copy(built, tmp_path, _design([bad]))
    before = _digest(pcb)
    code, res = _kicad("-m", "autoeda.kicad.pair_route", str(pcb), str(design))
    assert code == 1 and res["status"] == "blocked" and res["protected"] == [] and not res["changed"]
    assert "U3.2 is on net USB_DN, not USB_DP" in res["channels"][0]["problems"][0]
    assert _digest(pcb) == before


@needs_kicad
def test_a_channel_on_a_layer_its_pads_are_not_on_is_blocked(built, tmp_path):
    other = json.loads(json.dumps(CHANNEL))
    other["layers"] = ["B.Cu"]
    other["reference"] = "any"
    pcb, design = _copy(built, tmp_path, _design([other]))
    before = _digest(pcb)
    code, res = _kicad("-m", "autoeda.kicad.pair_route", str(pcb), str(design))
    assert code == 1 and res["status"] == "blocked"
    assert "the channel may route on ['B.Cu']" in json.dumps(res)
    assert _digest(pcb) == before


@needs_kicad
def test_done_nets_are_skipped_and_route_false_is_reported(built, tmp_path):
    second = {"name": "slow", "route": False, "legs": [{"nets": ["DEV_DP", "DEV_DN"], "from": ["U3.3", "U3.5"],
                                                       "to": ["U4.1", "U4.2"]}]}
    pcb, design = _copy(built, tmp_path, _design([CHANNEL, second]))
    code, res = _kicad("-m", "autoeda.kicad.pair_route", str(pcb), str(design), "--done", "USB_DP,USB_DN",
                       "--dry-run")
    assert code == 0 and not res["changed"] and res["protected"] == []
    assert sorted(res["would_protect"]) == ["DEV_DN", "DEV_DP"]
    data, slow = res["channels"]
    assert data["legs"][0]["status"] == "protected already"
    assert slow["status"] == "skipped"
