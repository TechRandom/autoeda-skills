"""Assembly motion, cable, user-pose and print-stack checks on the synthetic example and broken variants."""

import copy
import json
from pathlib import Path

import pytest

from autoeda.mech import motion

EXAMPLE = Path(motion.__file__).with_name("motion_example.json")


@pytest.fixture
def design():
    return json.loads(EXAMPLE.read_text(encoding="utf-8"))


def plan(d):
    return d["motion"]


def step(d, name):
    return next(s for s in plan(d)["steps"] if s["name"] == name)


def checks(result, severity="error"):
    return {f["check"] for f in result["findings"] if f["severity"] == severity}


def messages(result):
    return " | ".join(f["message"] for f in result["findings"])


# ---- the working example ---------------------------------------------------------------------------------

def test_example_passes_installation_and_removal(design):
    r = motion.check(design)
    assert r["status"] == "passed", messages(r)
    phases = [s["phase"] for s in r["steps"]]
    assert phases.count("install") == phases.count("removal") == 8
    assert r["steps"][-1]["name"] == "undo Seat board"
    fold = next(s for s in r["steps"] if s["name"] == "Fold display over")
    assert fold["samples"] > 500 and fold["min_gap_mm"] == pytest.approx(1.0)   # display passes the button
    assert any("reversed" in limit for limit in r["limits"])


def test_example_reports_cable_face_pin1_bends_and_slack(design):
    cable = motion.check(design)["cables"][0]
    assert cable["contact_face"] == {"arrives": [0.0, 0.0, 1.0], "required": [0.0, 0.0, 1.0], "ok": True}
    assert cable["pin1"]["ok"]
    assert [b["max_radius_mm"] for b in cable["bends"]] == [1.75, 1.75]
    assert cable["slack_installed_mm"] == pytest.approx(0.4)
    assert 0 < cable["min_slack_in_motion_mm"] < 4


def test_example_checks_tools_in_both_directions(design):
    r = motion.check(design)
    tools = {(t["tool"], t["step"]) for t in r["tools"]}
    assert ("M2 driver", "Drive screws") in tools and ("M2 driver", "undo Drive screws") in tools
    assert ("spudger", "Open latch") in tools and ("spudger", "undo Close latch") in tools
    assert all(t["status"] == "clear" for t in r["tools"])
    assert r["uses"][0]["presses"][0]["status"] == "clear"
    assert r["stacks"][0]["gap_mm"] == pytest.approx(3.6 - (1.6 + 0.8 + 0.135))


def test_run_accepts_board_or_run_folders(design, tmp_path):
    for folder in (tmp_path / "board", tmp_path / "board" / "out" / "runs" / "20260101T000000-abc"):
        folder.mkdir(parents=True)
        (folder / "design.json").write_text(json.dumps(design), encoding="utf-8")
        assert motion.run(folder)["status"] == "passed"
    del design["motion"]
    (tmp_path / "design.json").write_text(json.dumps(design), encoding="utf-8")
    assert motion.run(tmp_path)["status"] == "unverified"


def test_unreadable_plan_fails_without_raising(design, tmp_path):
    step(design, "Insert tail")["move"] = "no_such_body"
    (tmp_path / "design.json").write_text(json.dumps(design), encoding="utf-8")
    r = motion.run(tmp_path)
    assert r["status"] == "failed" and r["findings"][0]["check"] == "plan"
    assert "no_such_body" in r["findings"][0]["message"]


# ---- connector and cable faults --------------------------------------------------------------------------

def test_wrong_contact_face_after_folding_fails(design):
    plan(design)["cables"][0]["ends"][1]["face"] = [0, 0, -1]          # a bottom-contact connector
    r = motion.check(design)
    assert r["status"] == "failed" and "contact_face" in checks(r)
    assert not r["cables"][0]["contact_face"]["ok"]


def test_mirrored_pin1_fails(design):
    plan(design)["cables"][0]["ends"][1]["pin1"] = [0, -1, 0]
    assert "pin1" in checks(motion.check(design))


def test_detached_stiffener_in_an_intermediate_pose_fails(design):
    p = plan(design)
    p["bodies"]["stiffener_film"] = {"boxes": [[27.5, 11, 1.6, 29.5, 19, 1.75]]}
    p["contacts"].append(["stiffener_film", "tail_stiffener"])
    p["steps"].insert(4, {"name": "Place film", "move": "stiffener_film", "path": [[0, 0, 5], [0, 0, 0]]})
    p["cables"][0]["stiffener"]["body"] = "stiffener_film"
    r = motion.check(design)
    assert "stiffener" in checks(r), messages(r)
    p["bodies"]["stiffener_film"]["parent"] = "tail_stiffener"          # bonded to the tail: moves with it
    p["steps"].pop(4)
    assert "stiffener" not in checks(motion.check(design))


def test_pinched_harness_is_found_although_the_bodies_are_clear(design):
    plan(design)["bodies"]["lid"]["boxes"].append([-0.5, 12, 3, 0.5, 18, 8])   # a rib beside the fold
    r = motion.check(design)
    assert not any(f["check"] == "collision" for f in r["findings"]), messages(r)
    assert "cable" in checks(r)
    assert any("pinches" in f["message"] and "Fit lid" in f["message"] for f in r["findings"])


def test_route_must_start_on_its_body_and_bend_gently(design):
    cable = plan(design)["cables"][0]
    cable["route"][0] = [2, 15, 5.5]
    cable["min_bend_radius_mm"] = 2.0
    r = motion.check(design)
    assert {"cable_end", "bend"} <= checks(r)


def test_cable_too_short_in_motion_only(design):
    hold, fold = step(design, "Hold display face down"), step(design, "Fold display over")
    hold["path"] = [{"off": [0, 0, 35], "deg": 180}, {"off": [0, 0, 15], "deg": 180}]
    fold["path"] = [{"off": [0, 0, 15], "deg": 180}, {"off": [0, 0, 0], "deg": 0}]
    r = motion.check(design)
    assert r["cables"][0]["slack_installed_mm"] > 0
    assert r["cables"][0]["min_slack_in_motion_mm"] < 0 and "slack" in checks(r)


def test_excess_wire_needs_a_place(design):
    wire = {"name": "battery lead", "kind": "wire", "length_mm": 40, "diameter_mm": 1.0, "min_bend_radius_mm": 1.5,
            "ends": [{"body": "board", "at": [20, 2, 1], "dir": [0, 0, 1]},
                     {"body": "case_base", "at": [20, -0.5, 3], "dir": [0, -1, 0]}],
            "route": [[20, 2, 1], [20, 2, 3], [20, -0.5, 3]]}
    plan(design)["cables"].append(wire)
    r = motion.check(design)
    assert r["status"] == "unverified" and "slack" in checks(r, "warning")
    wire["store"] = "coiled beside the cell"
    assert motion.check(design)["status"] == "passed"


def test_flex_turning_in_its_own_plane_is_flagged():
    d = {"name": "t", "board": {"size_mm": [20, 20]}, "parts": [], "motion": {
        "bodies": {"a": {"start": "installed", "boxes": [[-2, -1, -1, 0, 1, 1]]},
                   "b": {"start": "installed", "boxes": [[9, 10, -1, 11, 12, 1]]}},
        "cables": [{"name": "flex", "length_mm": 20.5, "width_mm": 1, "min_bend_radius_mm": 1,
                    "ends": [{"body": "a", "at": [0, 0, 0], "dir": [1, 0, 0], "face": [0, 0, 1]},
                             {"body": "b", "at": [10, 10, 0], "dir": [0, 1, 0], "face": [0, 0, 1]}],
                    "route": [[0, 0, 0], [10, 0, 0], [10, 10, 0]]}]}}
    r = motion.check(d)
    assert "twist" in checks(r, "warning")


# ---- sequence, latch and tool faults ---------------------------------------------------------------------

def test_insertion_off_the_mating_axis_fails(design):
    step(design, "Insert tail")["path"] = [[0, 0, 10], [0, 0, 0]]       # straight down onto the slot
    r = motion.check(design)
    assert "mating" in checks(r)


def test_mating_with_the_latch_closed_fails(design):
    p = plan(design)
    p["steps"] = [s for s in p["steps"] if "latch" not in s["name"]]
    assert "latch" in checks(motion.check(design))


def test_latch_hidden_by_a_later_part_is_unreachable(design):
    p = plan(design)
    close = step(design, "Close latch")
    p["steps"].remove(close)
    p["steps"].insert(p["steps"].index(step(design, "Fold display over")) + 1, close)
    r = motion.check(design)
    blocked = [t for t in r["tools"] if t["status"] == "blocked"]
    assert blocked and blocked[0]["by"] == "display" and "tool" in checks(r)


def test_wrong_order_collides(design):
    p = plan(design)
    lid = step(design, "Fit lid")
    p["steps"].remove(lid)
    p["steps"].insert(p["steps"].index(step(design, "Fold display over")), lid)
    r = motion.check(design)
    assert any(f["check"] == "collision" and set(f["refs"]) == {"display", "lid"} for f in r["findings"])


def test_bonded_parts_make_removal_destructive_and_stand_ins_unverified(design):
    p = plan(design)
    p["bonded"] = [["display", "standoffs"]]
    p["bodies"]["J3"]["stand_in"] = True
    r = motion.check(design)
    assert r["status"] == "unverified" and {"bonded", "stand_in"} <= checks(r, "warning")


# ---- user poses and stacks ---------------------------------------------------------------------------------

def test_grip_over_the_microphone_and_thumb_blocked(design):
    use = plan(design)["use"][0]
    use["hand"][1] = [42, 10, -3, 50, 20, 9.6]
    use["hand"].append([20, 20, 15, 40, 35, 25])
    r = motion.check(design)
    assert r["status"] == "failed"
    assert "covers mic" in messages(r) and r["uses"][0]["presses"][0]["status"] == "blocked"


@pytest.mark.parametrize("change, severity, check", [
    ({0: {"mm": 1.5}}, "warning", "print_layers"),               # not a whole number of layers
    ({0: {"mm": 0.4}}, "error", "print_layers"),                 # too few layers
    ({1: {"mm": 1.9}}, "warning", "stack"),                      # fits nominally, not at worst case
    ({1: {"mm": 2.5}}, "error", "stack"),                        # does not fit
    ({0: {"span_mm": 14}}, "warning", "print_span"),
])
def test_stack_layers_tolerances_and_spans(design, change, severity, check):
    layers = plan(design)["stacks"][0]["layers"]
    for i, fields in change.items():
        layers[i].update(fields)
    assert check in checks(motion.check(design), severity)


def test_critical_seat_needs_a_coupon(design):
    stack = plan(design)["stacks"][0]
    stack["critical"] = True
    assert "stack" in checks(motion.check(design), "warning")
    stack["coupon"] = "0.2 mm coupon measured 1.60 mm over the display"
    assert motion.check(design)["status"] == "passed"


def test_example_is_not_mutated(design):
    before = copy.deepcopy(design)
    motion.check(design)
    assert design == before


def test_a_part_that_jumps_between_steps_fails(design):
    step(design, "Fold display over")["path"][0]["deg"] = 170          # does not start where it was held
    r = motion.check(design)
    assert any(f["check"] == "sequence" and "jumps" in f["message"] for f in r["findings"])

@pytest.mark.parametrize("spacing", [0, -0.1, "1", False])
def test_invalid_sampling_fails(design, tmp_path, spacing):
    design["motion"]["sample_mm"] = spacing
    (tmp_path / "design.json").write_text(json.dumps(design))
    assert motion.run(tmp_path)["status"] == "failed"
