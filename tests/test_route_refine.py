"""Pad escape search, obstacle handling and transactional KiCad integration."""

import hashlib
import sys
from pathlib import Path

import pytest

from autoeda.kicad import refine
from autoeda.kicad.refine_board import _chains, _clear, options

sys.path.insert(0, str(Path(__file__).parent))
from drc_fixtures import needs_kicad, resistor, segment, write_board  # noqa: E402


def test_short_jog_and_width_transition():
    points = [(0, 0), (0, 900000), (100000, 1000000), (100000, 1100000),
              (-40000, 1240000), (-40000, 1600000)]
    widths = [160000, 160000, 160000, 120000, 160000]
    paths = list(options(points, widths, 160000))
    assert paths == [((0, 0), (-40000, 40000), (-40000, 1600000)), tuple(points)]
    assert not list(options(paths[0], [160000]*2, 160000))


def test_keep_long_tuned_and_wider_routes():
    assert not list(options([(0, 0), (0, 6000000)], [120000], 160000))
    assert not list(options([(0, 0), (1000000, 1000000), (2000000, 0)], [160000]*2, 160000))
    assert not list(options([(0, 0), (0, 1000000), (0, 2000000)], [160000, 200000], 160000))


@pytest.mark.parametrize("obstacle", [
    (((50, -20), (50, 20)), 1, 2),     # crossing trace
    (((50, 5), (50, 5)), 3, 2),        # via
    ((45, 2, 55, 8), 0, 2),            # pad
    (((50, 10), (50, 20)), 1, None),  # old unsplit branch
    (((50, 0), (50, 0)), 2, None),    # new same-net contact
    (((100, 0), (90, 20)), 2, None),  # acute junction
])
def test_cannot_take_shortcut(obstacle):
    old = [((0, 0), (50, 10), 2), ((50, 10), (100, 0), 2)]
    assert not _clear(old, ((0, 0), (100, 0)), 4, [obstacle])


def test_width_only_does_not_absorb_neighbour():
    old = [((0, 0), (100, 0), 2)]
    path = ((0, 0), (100, 0))
    assert not _clear(old, path, 6, [(((50, 4), (50, 4)), 2, None)])
    assert _clear(old, path, 6, [(((50, 0), (50, 0)), 2, None)])


def test_anchor_at_junction_and_via():
    tracks = {0: ((0, 0), (10, 0), 2), 1: ((10, 0), (20, 0), 2),
              2: ((20, 0), (30, 0), 2), 3: ((20, 0), (20, 10), 2)}
    pads = [((0, 0), "J1", "1", "D", ())]
    assert next(_chains(tracks, pads, [], None))[-1] == [0, 1]
    assert next(_chains(tracks, pads, [((10, 0), "D", 4)], None))[-1] == [0]
    assert not list(_chains(tracks, pads, [], "U1"))


def test_rejected_trial_rechecks_source(tmp_path, monkeypatch):
    pcb = tmp_path / "plain.kicad_pcb"
    pcb.write_bytes(b"original")

    def trial(source, folder, **kwargs):
        (folder / source.name).write_bytes(b"bad")
        return {"status": "rejected"}, {"ok": False}

    monkeypatch.setattr(refine, "_trial", trial)
    monkeypatch.setattr(refine, "run_drc", lambda path: path.read_bytes())
    monkeypatch.setattr(refine, "condense", lambda data: {"checked": data})
    result, check = refine.check_route(pcb)
    assert result["status"] == "rejected"
    assert check == {"checked": b"original"}
    assert pcb.read_bytes() == b"original"


@needs_kicad
def test_refill_and_verify_candidate(tmp_path):
    if not refine.kicad_python().exists():
        pytest.skip("KiCad Python unavailable")
    # Two real pads with a small avoidable dogleg between them.
    items = resistor("R1", 103.825, 104) + resistor("R2", 103.825, 107, nets=("N1", "N3"))
    points = [(103, 104), (103, 105), (103.15, 105.15), (103.15, 105.35), (103, 105.5), (103, 107)]
    items += "".join(segment(*a, *b, 0.15, "N1") for a, b in zip(points, points[1:]))
    board = write_board(tmp_path, items=items)
    original = board.read_bytes()
    protected, _ = refine.check_route(board, exclude=["N1"])
    assert protected["status"] == "unchanged" and board.read_bytes() == original
    result, summary = refine.check_route(board)
    assert result["status"] == "accepted"
    change, = result["changes"]
    assert change["segments_after"] == 1 and change["width_mm"] == 0.2
    assert summary["ok"] and summary["board_sha256"] == hashlib.sha256(board.read_bytes()).hexdigest()
    assert refine.report_path(board).exists()
    assert original != board.read_bytes()
