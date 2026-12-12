"""Return stitching and selection from simulated, saved boards."""

import hashlib
from pathlib import Path

import pytest

from autoeda.kicad import pair_returns, pair_trials

CHANNELS = [
    {"name": "usb", "orientations": {"A": [], "B": []}, "legs": [{"nets": ["P", "N"]}]},
    {"name": "other", "route": False},
]


def screen(v, width=0.8):
    return {
        "cases": [
            {
                "name": "usb",
                "orientation": x,
                "status": "unverified",
                "metrics": {"height_v": h, "width_ui": width},
                "swing_v": 1.0,
                "fallback_mm": 1,
            }
            for x, h in zip("AB", (1.0, v))
        ]
    }


def test_weakest_plug_and_time_opening_set_score():
    def value(v, w):
        return pair_trials.score(CHANNELS, screen(v, w))["worst_opening"]

    assert value(0.5, 0.8) == pytest.approx(0.2)
    assert value(0.8, 0.4) < value(0.5, 0.8)
    assert value(1.5, 0.8) == pytest.approx(0.4)


@pytest.mark.parametrize("fault", ["missing", "closed", "invalid", "failed"])
def test_no_incomplete_or_failed_eye_can_win(fault):
    s = screen(0.0 if fault == "closed" else 1)
    if fault == "missing":
        s["cases"].pop()
    if fault == "invalid":
        s["cases"][1]["metrics"]["width_ui"] = float("nan")
    if fault == "failed":
        s["cases"][0]["status"] = "failed"
    with pytest.raises(ValueError):
        pair_trials.score(CHANNELS, s)


@pytest.mark.parametrize("fault", ["none", "audit", "returns", "blocked", "hash"])
def test_selects_best_eligible_saved_copper(tmp_path, monkeypatch, fault):
    from autoeda.kicad import audit, channels
    from autoeda.sim import si

    design = {"routing": {"eye_trials": 2, "channels": CHANNELS}}
    pcb = tmp_path / "test.kicad_pcb"
    pcb.write_bytes(b"fresh")
    pcb.with_suffix(".kicad_pro").write_bytes(b"project")

    def route(board, i):
        assert (
            board.read_bytes() == b"fresh"
            and board.with_suffix(".kicad_pro").read_bytes() == b"project"
        )
        board.write_bytes(bytes([i]))
        return {
            "status": "blocked" if fault == "blocked" else "unverified",
            "protected": ["P", "N"],
            "changed": True,
            "returns": {"missing": i if fault == "returns" else 0},
        }

    def measure(d, board):
        bad = fault == "audit" and board.read_bytes() == bytes([1])
        return {
            "status": "failed" if bad else "passed",
            "problems": ["skew"] if bad else [],
        }

    def simulate(root, d, board, report, output_dir):
        i = board.read_bytes()[0]
        digest = hashlib.sha256(board.read_bytes()).hexdigest()
        return screen(0.9 if i else 0.5) | {
            "board_sha256": "wrong" if fault == "hash" else digest
        }

    monkeypatch.setattr(channels, "routed_report", measure)
    monkeypatch.setattr(audit, "run", lambda *args: {})
    monkeypatch.setattr(si, "run", simulate)
    if fault == "hash":
        with pytest.raises(RuntimeError):
            pair_trials.optimize(tmp_path / "design.json", pcb, design, route)
        assert pcb.read_bytes() == b"fresh"
        return
    result = pair_trials.optimize(tmp_path / "design.json", pcb, design, route)
    if fault == "blocked":
        assert pcb.read_bytes() == b"fresh" and not result["changed"]
        return
    selected = 1 if fault == "none" else 0
    assert (
        pcb.read_bytes() == bytes([selected])
        and result["eye_search"]["selected"] == selected
    )
    assert result["status"] == "unverified" and Path(result["board"]) == pcb


def test_return_stitches_reuse_and_refuse_blank_or_obstructed_ground():
    items = [
        {"kind": "via", "net": n, "c": (x, 0), "d": 0.45}
        for n, x in (("P", 0), ("N", 1))
    ]

    def plan(existing=(), planes=lambda p: ["In1.Cu"], legal=lambda v: True):
        return pair_returns.plan(
            items, existing, "GND", 0.45, 0.2, 1.2, lambda n: 0.15, planes, legal
        )

    added, report = plan()
    assert len(added) == 1 and report["sites"][1]["action"] == "reused"
    assert plan([(0.5, 0.75)])[0] == []
    assert plan(planes=lambda p: [])[1]["missing"] == 2
    assert plan(legal=lambda v: False)[1]["missing"] == 2


def test_saved_board_requires_ground_fill_and_through_via():
    design = {
        "routing": {"channels": CHANNELS, "return_vias_mm": 1.0},
        "board": {"planes": ["In1.Cu"]},
    }
    base = {"top": "F.Cu", "bottom": "B.Cu"}
    dump = {
        "copper_layers": ["F.Cu", "In1.Cu", "B.Cu"],
        "vias": [
            base | {"net": "N", "at": [0, 0]},
            base | {"net": "GND", "at": [0.6, 0]},
            base | {"net": "GND", "at": [0, 0.4], "bottom": "In1.Cu"},
        ],
    }
    assert pair_returns.measure(design, dump, {})["missing"] == 1

    class Fill:
        def contains(self, p):
            return True

    row = pair_returns.measure(design, dump, {("GND", "In1.Cu"): Fill()})["sites"][0]
    assert row["nearby"] and row["distance_mm"] == 0.6
