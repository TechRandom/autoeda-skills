"""Plane fan-out, mirrored differential launches and physical connector junctions."""

import math

import pytest

from autoeda.kicad.pair_join import join_at_via
from autoeda.kicad.pair_space import lanes


def test_escape_space_includes_reversible_contacts_and_both_faces():
    ch = {
        "name": "test",
        "width_mm": 0.16,
        "gap_mm": 0.2,
        "layers": ["F.Cu"],
        "orientations": {"A": ["P.1", "P.2"], "B": ["P.3", "P.4"]},
        "legs": [{"nets": ["P", "N"], "to": ["U.1", "U.2"]}],
    }
    d = {"routing": {"channels": [ch]}}
    pads = {
        name: ((x, y), 0.3, 1.45, net)
        for name, x, y, net in [
            ("P.1", 0.25, 0, "P"),
            ("P.2", -0.25, 0, "N"),
            ("P.3", -1, 0, "P"),
            ("P.4", 1, 0, "N"),
            ("U.1", 5, 8, "P"),
            ("U.2", 6, 8, "N"),
        ]
    }
    space = lanes(d, pads, 0.15)
    assert any(l.conflicts((-1, 1.5), 0.225, None) for l in space)
    assert any(l.conflicts((2.75, 4), 0.225, None) for l in space)
    assert not any(l.conflicts((-2, 1.5), 0.225, None) for l in space)
    assert any(l.conflicts(None, 0, ((1, 4), (4, 4), 0.2, "F.Cu")) for l in space)
    assert not any(l.conflicts(None, 0, ((1, 4), (4, 4), 0.2, "B.Cu")) for l in space)
    d["routing"]["channels"].append(ch | {"name": "shared", "layers": ["F.Cu", "B.Cu"]})
    assert lanes(d, pads, 0.15) == space
    d["routing"]["channels"].pop()
    ch["reserve"] = False
    assert not lanes(d, pads, 0.15)
    ch["reserve"] = True
    ch["route"] = False
    assert not lanes(d, pads, 0.15)


def test_connector_fanout_shares_exactly_one_join_with_the_link():
    def track(a, b):
        return {"kind": "seg", "net": "N", "w": 0.16, "layer": "F.Cu", "a": a, "b": b}

    pad, site = (0, 0), (0.1, 1)
    via = {"kind": "via", "net": "N", "c": site, "d": 0.45}
    part = {"items": [track(pad, (0, 2))], "length": {"N": 2}, "fanout_mm": {"N": 2}}
    link = {"net": "N", "items": [track(site, pad), via], "length_mm": 3.5}
    join_at_via(part, link, lambda items: ["obstacle"])
    assert len(part["items"]) == 1 and "shared_mm" not in link
    join_at_via(part, link, lambda items: [])
    assert link["items"] == [via] and link["junction_mm"] == site
    assert link["shared_mm"] == pytest.approx(math.dist(pad, site), abs=0.001)
    assert part["items"][0]["b"] == site == part["items"][1]["a"]


@pytest.mark.parametrize("direction", range(8))
def test_crossover_matches_both_layers_and_swaps_exits(direction):
    pytest.importorskip("numpy")
    from autoeda.kicad.pair_cross import candidates
    from autoeda.kicad.pair_grid import DIRS, Grid, seg_seg

    grid = Grid(-10, -10, 10, 10, 0.1)
    dx, dy = DIRS[direction]
    path = [(100 + i * dx, 100 + i * dy, 0, direction) for i in range(71)]
    args = (0.18, -1, 0.35, ["F.Cu"], "In2.Cu", ["P", "N"], 0.16, 0.45, 0.2)
    assert not list(candidates(grid, path[:12], *args))
    tr, patch, detail = next(candidates(grid, path, *args))
    for net in ("P", "N"):
        segments = [t for t in patch if t["net"] == net and t["kind"] == "seg"]
        assert len([t for t in patch if t["net"] == net and t["kind"] == "via"]) == 2
        assert segments[0]["a"] == pytest.approx(tr[net][0][1][-1])
        assert segments[-1]["b"] == pytest.approx(tr[net][1][1][0])
        assert all(a["b"] == b["a"] for a, b in zip(segments, segments[1:]))
    for layer in ("F.Cu", "In2.Cu"):
        runs = [
            [t for t in patch if t["net"] == net and t.get("layer") == layer]
            for net in ("P", "N")
        ]
        a, b = [sum(math.dist(t["a"], t["b"]) for t in ts) for ts in runs]
        assert a == pytest.approx(b) and a > 0
        assert (
            min(
                seg_seg(p["a"], p["b"], n["a"], n["b"])
                for p in runs[0]
                for n in runs[1]
            )
            >= 0.31
        )
