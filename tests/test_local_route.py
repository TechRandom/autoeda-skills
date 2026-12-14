"""Small synthetic geometries exercise the same planners used by the staged CLI."""

import copy

import pytest

pytest.importorskip("shapely")
pytest.importorskip("numpy")

from autoeda import stages
from autoeda.kicad import sections
from autoeda.kicad.copper import Field, silk_plan, widen
from autoeda.kicad.finish import unchanged
from autoeda.kicad.local_route import plan_repair
from autoeda.kicad.spacing import shift, spread

F, B = "F.Cu", "B.Cu"


def test_ripup_keeps_detached_vias_alive_through_refill(monkeypatch, tmp_path):
    import runpy
    import sys
    import weakref
    from types import SimpleNamespace

    detached = []

    class Via:
        def __init__(self, x):
            self.x = x

        def GetClass(self):
            return "PCB_VIA"

        def GetNetname(self):
            return "S"

        def GetPosition(self):
            return point(self.x, 0)

        def GetWidth(self, layer):
            assert layer == 0
            return 450000

        def IsLocked(self):
            return False

    def point(x, y):
        return SimpleNamespace(x=x, y=y)

    def refill(zones):
        assert len(detached) == 3 and all(ref() is not None for ref in detached)

    board = SimpleNamespace(
        GetTracks=lambda: [Via(x * 1000000) for x in range(3)],
        Remove=lambda item: detached.append(weakref.ref(item)),
        Zones=lambda: [],
    )
    api = SimpleNamespace(
        F_Cu=0, VECTOR2I=point, LoadBoard=lambda path: board,
        ZONE_FILLER=lambda b: SimpleNamespace(Fill=refill),
        SaveBoard=lambda path, b: all(ref() is not None for ref in detached),
    )
    monkeypatch.setitem(sys.modules, "pcbnew", api)
    apply = runpy.run_module("autoeda.kicad.finish_board")["apply"]
    remove = [dict(net="S", at=[x, 0], d=0.45) for x in range(3)]
    result = apply(tmp_path / "trial.kicad_pcb", dict(remove=remove, add=[], silk=[]))
    assert result["status"] == "saved"


def rect(x, y, w, h):
    return {"outline": [[x, y], [x + w, y], [x + w, y + h], [x, y + h]], "holes": []}


def track(net, p, q, i="t", width=0.15):
    return dict(net=net, start=p, end=q, id=i, layer=F, locked=False, w=width)


def example():
    d = {
        "board": {"planes": []},
        "routing": {
            "local_repair": {"nets": ["S"]},
            "channels": [{"legs": [{"nets": ["P", "N"]}]}],
        },
    }
    pads = [
        dict(
            ref=f"J{i}",
            num="1",
            net="S",
            at=[x, 3],
            layers=[F],
            poly=[rect(x - 0.2, 2.8, 0.4, 0.4)],
        )
        for i, x in enumerate([1, 7])
    ]
    dump = dict(
        copper_layers=[F, B],
        nets={n: {} for n in ["S", "P", "N", "T"]},
        tracks=[],
        vias=[],
        pads=pads,
        zones=[],
        outline=[rect(0, 0, 8, 6)],
    )
    return d, dump


@pytest.mark.parametrize("name", ["optimize", "repair"])
def test_staged_board_required(name):
    with pytest.raises(ValueError):
        stages.sequence(name)
    assert stages.sequence(name, True) == [name]


def test_route_crosses_barrier_on_back_and_keeps_pair():
    d, q = example()
    q["tracks"].append(track("P", [4, 0], [4, 6]))
    original = copy.deepcopy(q)
    plan = plan_repair(d, q)
    assert plan["details"]["S"]["remaining"] == 1
    assert sum("d" in t for t in plan["add"]) == 2
    assert any(t.get("layer") == B for t in plan["add"])
    assert original == q and not plan["remove"]
    d["netclasses"] = {"Default": {"layers": "outer"}}
    d["board"]["planes"] = [B]
    q["zones"] = [
        dict(
            net="",
            rule_area=True,
            no_vias=True,
            no_tracks=False,
            layers=[F, B],
            outline=[rect(0, 0, 8, 6)],
        )
    ]
    assert not plan_repair(d, q)["add"]


def test_locked_and_protected_are_not_ripped():
    d, q = example()
    q["tracks"].append(track("T", [4, 0], [4, 6]) | {"locked": True})
    d["routing"]["local_repair"]["ripup"] = ["T"]
    assert plan_repair(d, q)["remove"] == []
    for name in ("P", "missing"):
        d["routing"]["local_repair"]["ripup"] = [name]
        with pytest.raises(ValueError):
            plan_repair(d, q)


def test_no_route_through_rule_area():
    d, q = example()
    q["zones"] = [
        dict(
            net="",
            rule_area=True,
            no_vias=True,
            no_tracks=True,
            layers=[F, B],
            outline=[rect(3, 0, 1, 6)],
        )
    ]
    assert not plan_repair(d, q)["add"]


def test_widen_run_around_obstacle():
    d, q = example()
    q["tracks"] = [
        track("S", [1, 3], [7, 3]),
        track("T", [3.8, 3.32], [4.2, 3.32], "x"),
    ]
    changes = widen(Field(d, q), {"S": 0.8})
    parts = changes[0]["new"]
    assert parts[0]["w"] == parts[-1]["w"] == 0.8
    assert min(t["w"] for t in parts) <= 0.23
    assert all(a["end"] == b["start"] for a, b in zip(parts, parts[1:]))
    q["tracks"][0]["locked"] = True
    assert not widen(Field(d, q), {"S": 0.8})


def test_silk_clips_only_reported_segments():
    d, q = example()
    q["silk_lines"] = [
        dict(uuid=i, start=[0, 3], end=[2, 3], front=True, width=0.12)
        for i in ("abc", "xyz")
    ]
    plan = silk_plan(
        Field(d, q),
        {"violations": [{"type": "silk_over_copper", "items": [{"uuid": "abc"}]}]},
    )
    assert len(plan) == 1 and plan[0]["uuid"] == "abc"
    assert len(plan[0]["pieces"]) == 2 and plan[0]["pieces"][0][0][0] > 0.2


def test_parallel_shift_does_not_move_ends():
    pts = [[1, 2], [2, 3], [5, 3], [6, 2]]
    changed = shift(pts, 0.05)
    assert changed[0] == pts[0] and changed[-1] == pts[-1]
    assert changed[1][1] == changed[2][1] == 3.05
    assert not shift(pts, 2)


def test_spread_preserves_branch_and_pair():
    d, q = example()
    pts = [[1, 2], [2, 3], [5, 3], [6, 2]]
    q["tracks"] = [
        track("S", p, r, str(i)) for i, (p, r) in enumerate(zip(pts, pts[1:]))
    ]
    q["tracks"].append(track("T", [3, 3.26], [4, 3.26], "bar"))
    assert len(spread(Field(d, q), set())) == 3
    q["tracks"].append(track("S", [2, 3], [2, 4], "branch"))
    assert not spread(Field(d, q), set())
    before = copy.deepcopy(q)
    q["tracks"][0]["locked"] = True
    assert not unchanged(before, q, {"P", "N"})


def test_corner_sweep_holds_centres_and_checks_all_extremes(monkeypatch):
    calls = []

    def solve(wp, wn, gap, cu, h1, h2, er, resolution):
        assert wp + gap == pytest.approx(0.36)
        calls.append((wp, h1))
        return (110 if h1 > 0.1 else 90), 5.0

    monkeypatch.setattr(sections, "cross_section", solve)
    params = (0.16, 0.16, 0.2, 0.035, 0.1, None, 4)
    result = sections.sensitivity(
        params, 90, 0.15, {"width_mm": 0.01, "height_fraction": 0.1}
    )
    assert result == {"min_ohm": 90, "max_ohm": 110, "status": "outside"}
    assert len(set(calls)) == 4
    assert (
        sections.sensitivity(params, 90, 0.15, {"width_mm": 0.2})["status"]
        == "unsupported"
    )


def test_copper_counts_not_limited_by_report_size():
    from autoeda.kicad.finish import coverage

    d, q = example()
    q["tracks"] = [
        track("S", [2, 2], [6, 2], "a", 0.1),
        track("T", [2, 2.23], [6, 2.23], "b"),
    ]
    report = coverage(d, q)
    assert report["below_0_127"] == 1 and report["narrow_mm"] == 4
    assert report["estimated_close_pairs"] == 1


@pytest.mark.parametrize("mode", ["more_warnings", "open", "locked", "success"])
def test_trial_adopts_only_verified_copper(tmp_path, monkeypatch, mode):
    from autoeda.kicad import finish

    d, q = example()
    pcb = tmp_path / "board.kicad_pcb"
    pcb.write_bytes(b"input")
    pcb.with_suffix(".kicad_pro").write_text("{}")
    new = copy.deepcopy(q)
    new["tracks"].append(track("S", [1, 3], [7, 3]) | {"locked": mode == "locked"})

    def drc(path):
        path.with_suffix(".drc.json").write_bytes(path.read_bytes())
        final = path != pcb
        return dict(
            errors=0,
            opens=int(final and mode == "open"),
            warnings=int(final and mode == "more_warnings"),
            by_type={},
            unconnected_items=[],
        )

    monkeypatch.setattr(finish, "run_drc", drc)
    monkeypatch.setattr(finish, "summary", lambda raw: raw)
    monkeypatch.setattr(finish, "condense", lambda raw: raw)
    monkeypatch.setattr(finish, "kicad_dump", lambda path: q if path == pcb else new)
    monkeypatch.setattr(finish, "kicad_python", lambda: tmp_path / "python")
    monkeypatch.setattr(
        finish,
        "optimize",
        lambda *a: dict(remove=[], add=new["tracks"], silk=[], details={}),
    )

    def apply(args, **kw):
        from pathlib import Path

        Path(args[-2]).write_bytes(b"changed")

    monkeypatch.setattr(finish.subprocess, "run", apply)
    result = finish.trial(d, pcb, "optimize")
    assert result["adopted"] == (mode == "success")
    assert (
        pcb.read_bytes()
        == pcb.with_suffix(".drc.json").read_bytes()
        == (b"changed" if mode == "success" else b"input")
    )
