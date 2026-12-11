"""DRC policy (autoeda.kicad.check): isolated project / fabrication / advisory passes, fail closed.

Tests marked needs_kicad run the real kicad-cli on hand-written boards (tests/drc_fixtures.py), each
in pytest's temporary folder. The rest drive run_drc with a fake kicad-cli to make it crash, hang,
or write bad reports.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from autoeda.fab import drc_rules
from autoeda.kicad import check
from autoeda.kicad.check import DrcError, condense, report_path, run_drc

sys.path.insert(0, str(Path(__file__).parent))
from drc_fixtures import needs_kicad, project_text, segment, via, write_board  # noqa: E402

A = "aaaaaaaa-0000-0000-0000-000000000001"
B = "bbbbbbbb-0000-0000-0000-000000000002"
C = "cccccccc-0000-0000-0000-000000000003"


def _errors(c: dict, type_: str | None = None) -> list[dict]:
    return [v for v in c["violations"] if v["severity"] == "error" and (type_ is None or v["type"] == type_)]


# ------------------------------------------------------------------------------------ rule files

def test_rule_files_follow_the_policy():
    two, multi = drc_rules.rules_for(2), drc_rules.rules_for(6)
    assert two.mandatory.name == "jlc_rules.kicad_dru" and two.track_min_mm == 0.10
    assert multi.mandatory.name == "jlc_rules_4layer.kicad_dru" and multi.track_min_mm == 0.09
    assert drc_rules.rules_for(4).mandatory == multi.mandatory
    assert drc_rules.rules_for(1).mandatory == two.mandatory
    for bad in (0, 3, 5):
        with pytest.raises(drc_rules.RulesError):
            drc_rules.rules_for(bad)


def test_mandatory_rules_may_not_downgrade():
    good = drc_rules.rules_for(2).mandatory.read_text(encoding="utf-8")
    sneaky = good + '\n(rule "x" (severity warning) (constraint track_width (min 0.15mm)))\n'
    with pytest.raises(drc_rules.RulesError, match="severities"):
        drc_rules.validate_mandatory(sneaky)
    with pytest.raises(drc_rules.RulesError, match="hole_to_hole"):
        drc_rules.validate_mandatory("(version 1)\n" + "\n".join(
            f"(rule \"r\" (constraint {c} (min 0.1mm)))" for c in drc_rules.REQUIRED_CONSTRAINTS if c != "hole_to_hole"))
    with pytest.raises(drc_rules.RulesError, match="warning"):
        drc_rules.validate_advisory('(version 1)\n(rule "p" (constraint track_width (min 0.2mm)))')


# --------------------------------------------------------------------------- real KiCad fixtures

@needs_kicad
def test_narrow_track_is_a_fabrication_error_not_a_preference(tmp_path):
    """Regression case for masked width errors. 0.06 mm under a 0.10 mm hard limit used to show only
    as a preferred-width warning. The project allows 0.05 mm, so only the fabrication pass can catch it."""
    pcb = write_board(tmp_path, items=segment(102, 105, 110, 105, 0.06, "A", uid=A), track=0.05)
    c = condense(run_drc(pcb))
    errs = _errors(c, "track_width")
    assert len(errs) == 1 and "fabrication" in errs[0]["tier"] and "project" not in errs[0]["tier"]
    assert "JLC min track width" in errs[0]["rule"] and errs[0]["nets"] == ["A"] and errs[0]["layers"] == ["F.Cu"]
    assert errs[0]["hint"]
    assert not c["ok"] and c["passes"]["fabrication"]["errors"] == 1 and c["passes"]["project"]["errors"] == 0
    assert len(c["width_audit"]) == 1 and c["width_audit"][0]["uuid"] == A
    assert c["width_audit"][0]["reported_by_kicad"] is True
    saved = json.loads(report_path(pcb).read_text(encoding="utf-8"))
    assert saved["autoeda"]["board_sha256"] == c["board_sha256"] and saved["autoeda"]["ok"] is False


@needs_kicad
def test_preferred_only_finding_is_advisory(tmp_path):
    pcb = write_board(tmp_path, items=segment(102, 105, 110, 105, 0.12, "A"))
    c = condense(run_drc(pcb))
    assert c["ok"] and c["errors"] == 0
    adv = [v for v in c["violations"] if v["tier"] == ["advisory"]]
    assert [v["type"] for v in adv] == ["track_width"] and adv[0]["severity"] == "warning"
    assert "Preferred track width" in adv[0]["rule"]


@needs_kicad
def test_stricter_net_class_is_enforced_by_the_project_pass(tmp_path):
    """The JLC clearance (0.10) is met; net class Tight asks 0.30 between its nets and others."""
    items = segment(102, 105, 110, 105, 0.2, "A") + segment(102, 105.32, 110, 105.32, 0.2, "B")
    pcb = write_board(tmp_path, items=items, classes=[("Tight", 0.3, ["B"])])
    c = condense(run_drc(pcb))
    errs = _errors(c, "clearance")
    assert len(errs) == 1 and errs[0]["tier"] == ["project"] and "Tight" in errs[0]["message"]
    assert sorted(errs[0]["nets"]) == ["A", "B"] and not c["ok"]


@needs_kicad
def test_edge_drill_and_ring_errors_on_two_layers(tmp_path):
    items = (segment(102, 100.15, 110, 100.15, 0.1, "E")            # copper 0.1 mm from the edge
             + via(115, 105, 0.3, 0.1, "V"))                         # 0.1 mm hole, 0.1 mm ring
    pcb = write_board(tmp_path, items=items, edge=0.05)
    c = condense(run_drc(pcb))
    types = {v["type"] for v in _errors(c)}
    assert {"copper_edge_clearance", "annular_width", "drill_out_of_range"} <= types, c["by_type"]
    edge = _errors(c, "copper_edge_clearance")[0]
    assert edge["tier"] == ["fabrication"] and "JLC copper to board edge" in edge["rule"]


@needs_kicad
def test_multilayer_board_gets_multilayer_limits(tmp_path):
    """0.095 mm passes JLC's multilayer 0.09 (and would fail two-layer 0.10); 0.075 fails."""
    items = segment(102, 103, 110, 103, 0.095, "OK", uid=B) + segment(102, 107, 110, 107, 0.075, "BAD", uid=A)
    pcb = write_board(tmp_path, copper=4, items=items, track=0.05, clearance=0.05)
    c = condense(run_drc(pcb))
    assert c["copper_layers"] == 4 and c["rules"]["stack"] == "multilayer"
    errs = _errors(c, "track_width")
    assert [v["nets"] for v in errs] == [["BAD"]]
    assert [a["uuid"] for a in c["width_audit"]] == [A]


@needs_kicad
def test_project_cannot_ignore_a_critical_check(tmp_path):
    pro = project_text("fx", track=0.05, severities={"track_width": "ignore", "clearance": "warning"})
    pcb = write_board(tmp_path, items=segment(102, 105, 110, 105, 0.06, "A"), project=pro)
    c = condense(run_drc(pcb))
    assert len(_errors(c, "track_width")) == 1 and not c["ok"]
    assert any("track_width=ignore" in d["message"] for d in c["diagnostics"])


@needs_kicad
def test_missing_project_fails_closed(tmp_path):
    pcb = write_board(tmp_path, items=segment(102, 105, 110, 105, 0.25, "A"), project=None)
    c = condense(run_drc(pcb))
    assert not c["ok"] and _errors(c, "autoeda_project_missing")


@needs_kicad
def test_board_kicad_cannot_load_is_a_failure_not_a_pass(tmp_path):
    pcb = write_board(tmp_path, items="")
    pcb.write_text(pcb.read_text(encoding="utf-8").replace("(version 20260206)", "(version 99990101)"),
                   encoding="utf-8")
    report_path(pcb).write_text(json.dumps({"violations": [], "unconnected_items": []}), encoding="utf-8")
    with pytest.raises(DrcError) as e:
        run_drc(pcb)
    assert set(e.value.failures) == {"project", "fabrication", "advisory"}
    assert not report_path(pcb).exists()


# ------------------------------------------------------------------------- fail closed, no KiCad

def test_missing_board_does_not_return_yesterdays_report(tmp_path):
    pcb = tmp_path / "gone.kicad_pcb"
    stale = report_path(pcb)
    stale.write_text(json.dumps({"violations": [], "unconnected_items": [], "source": pcb.name}), encoding="utf-8")
    with pytest.raises(DrcError, match="cannot read board"):
        run_drc(pcb)
    assert not stale.exists()


def test_unreadable_board_fails_closed(tmp_path):
    pcb = tmp_path / "bad.kicad_pcb"
    pcb.write_text('(kicad_pcb (version 20260206) (layers (0 "F.Cu" signal)', encoding="utf-8")
    with pytest.raises(DrcError, match="unbalanced"):
        run_drc(pcb)


def test_condense_refuses_a_report_without_violation_lists():
    with pytest.raises(ValueError):
        condense({"violations": []})
    with pytest.raises(ValueError):
        condense({"unconnected_items": [], "violations": None})
    plain = condense({"violations": [], "unconnected_items": []})
    assert plain["ok"] is False and plain["policy"] is None   # a raw KiCad report is not a policy verdict


FAKE_CLI = r'''
import json, os, pathlib, sys, time
args = sys.argv[1:]
out = pathlib.Path(args[args.index("-o") + 1]); board = pathlib.Path(args[-1])
spec = json.loads(pathlib.Path(os.environ["FAKE_DRC_SPEC"]).read_text())
s = spec.get(board.parent.name, spec.get("*", {}))
if s.get("touch"):
    p = pathlib.Path(s["touch"]); p.write_bytes(p.read_bytes() + b"\n")
if s.get("sleep"):
    time.sleep(s["sleep"])
if "raw_text" in s:
    out.write_text(s["raw_text"])
elif s.get("write", True):
    rep = {"$schema": "https://schemas.kicad.org/drc.v1.json", "coordinate_units": "mm", "kicad_version": "10.0.8",
           "source": board.name, "violations": [], "unconnected_items": [], "schematic_parity": []}
    rep.update(s.get("report", {}))
    for k in s.get("drop", []):
        rep.pop(k, None)
    out.write_text(json.dumps(rep))
sys.exit(s.get("rc", 0))
'''


@pytest.fixture
def fake_cli(tmp_path, monkeypatch):
    script = tmp_path / "fake_kicad_cli.py"
    script.write_text(FAKE_CLI, encoding="utf-8")
    spec_path = tmp_path / "spec.json"
    monkeypatch.setenv("FAKE_DRC_SPEC", str(spec_path))
    monkeypatch.setattr(check, "_cli_cmd", lambda: [sys.executable, str(script)])

    def set_spec(spec: dict) -> None:
        spec_path.write_text(json.dumps(spec), encoding="utf-8")
    return set_spec


def _item(uid, what="Track [A] on F.Cu", x=105.0, y=105.0):
    return {"description": what, "pos": {"x": x, "y": y}, "uuid": uid}


@pytest.mark.parametrize("spec, reason", [
    ({"*": {"rc": 3, "write": False}}, "exited 3"),
    ({"*": {"rc": 0, "write": False}}, "no report"),
    ({"*": {"raw_text": "{not json"}}, "not valid JSON"),
    ({"*": {"drop": ["violations"]}}, "'violations'"),
    ({"*": {"drop": ["unconnected_items"]}}, "'unconnected_items'"),
    ({"*": {"report": {"source": "other.kicad_pcb"}}}, "other.kicad_pcb"),
    ({"*": {"report": {"kicad_version": "9.0.4"}}}, "KiCad 9.0.4"),
    ({"*": {"report": {"coordinate_units": "mils"}}}, "units"),
    ({"*": {"report": {"violations": [{"type": "x", "severity": "fatal", "items": []}]}}}, "malformed"),
    ({"advisory": {"rc": 1}}, "advisory: kicad-cli exited 1"),
])
def test_bad_kicad_runs_fail_closed(tmp_path, fake_cli, spec, reason):
    pcb = write_board(tmp_path / "b", items=segment(102, 105, 110, 105, 0.25, "A"))
    stale = report_path(pcb)
    stale.write_text(json.dumps({"violations": [], "unconnected_items": []}), encoding="utf-8")
    fake_cli(spec)
    with pytest.raises(DrcError, match=reason.split(":")[0]) as e:
        run_drc(pcb)
    assert reason.split(": ", 1)[-1] in str(e.value) + json.dumps(e.value.failures)
    assert not stale.exists()


def test_hung_kicad_times_out(tmp_path, fake_cli):
    pcb = write_board(tmp_path / "b", items="")
    fake_cli({"fabrication": {"sleep": 60}})
    with pytest.raises(DrcError, match="timed out"):
        run_drc(pcb, timeout_s=3)
    assert not report_path(pcb).exists()


def test_board_changed_during_drc_fails(tmp_path, fake_cli):
    pcb = write_board(tmp_path / "b", items="")
    fake_cli({"project": {"touch": str(pcb)}})
    with pytest.raises(DrcError, match="changed while DRC ran"):
        run_drc(pcb)
    assert not report_path(pcb).exists()


def test_schematic_parity_needs_a_schematic(tmp_path, fake_cli):
    pcb = write_board(tmp_path / "b", items="")
    fake_cli({})
    with pytest.raises(DrcError, match="kicad_sch"):
        run_drc(pcb, schematic_parity=True)


def test_parity_findings_block(tmp_path, fake_cli):
    pcb = write_board(tmp_path / "b", items="")
    pcb.with_suffix(".kicad_sch").write_text("(kicad_sch)", encoding="utf-8")
    parity = [{"type": "missing_footprint", "severity": "error", "description": "Missing footprint R9",
               "items": [{"description": "Symbol R9", "uuid": C}]}]
    fake_cli({"project": {"report": {"schematic_parity": parity}}, "*": {"drop": ["schematic_parity"]}})
    raw = run_drc(pcb, schematic_parity=True)
    c = condense(raw)
    assert raw["schematic_parity"] == parity and not c["ok"] and _errors(c)[0]["tier"] == ["parity"]
    # copied into the project pass only: fabrication and advisory need no schematic
    fake_cli({"*": {"drop": ["schematic_parity"]}})
    with pytest.raises(DrcError, match="schematic_parity"):
        run_drc(pcb, schematic_parity=True)


def test_passes_are_merged(tmp_path, fake_cli):
    narrow_hidden = "dddddddd-0000-0000-0000-000000000004"
    items = segment(102, 103, 110, 103, 0.06, "A", uid=A) + segment(102, 107, 110, 107, 0.05, "Z", uid=narrow_hidden)
    pcb = write_board(tmp_path / "b", items=items)
    width_p = {"type": "track_width", "severity": "error", "description": "Track width (board setup min 0.1)",
               "items": [_item(A)]}
    width_f = width_p | {"description": "Track width (rule 'JLC min track width' min width 0.1000 mm; actual 0.0600 mm)"}
    excluded = {"type": "courtyards_overlap", "severity": "exclusion", "description": "Courtyards overlap",
                "items": [_item(B, "Footprint R1"), _item(C, "Footprint R2")]}
    open_ = {"type": "unconnected_items", "severity": "error", "description": "Missing connection",
             "items": [_item(B, "Pad 1 [N] of R1 on F.Cu"), _item(C, "Pad 2 [N] of R2 on F.Cu")]}
    pref = {"type": "clearance", "severity": "error", "description": "Clearance (rule 'Preferred clearance')",
            "items": [_item(B), _item(C)]}
    fake_cli({
        "project": {"report": {"violations": [width_p, excluded], "unconnected_items": [open_]}},
        "fabrication": {"report": {"violations": [width_f], "unconnected_items": [open_]}},
        "advisory": {"report": {"violations": [width_p | {"severity": "warning"}, pref]}},
    })
    c = condense(run_drc(pcb))
    by = {(v["type"], tuple(v["tier"])): v for v in c["violations"]}
    width = by[("track_width", ("project", "fabrication"))]
    assert width["severity"] == "error" and len(width["messages"]) == 2
    assert by[("courtyards_overlap", ("project",))]["severity"] == "error"   # an exclusion does not excuse
    assert by[("clearance", ("advisory",))]["severity"] == "warning"         # advisory never blocks
    audit = by[("track_width", ("audit",))]                                   # KiCad missed it; the audit did not
    assert audit["severity"] == "error" and audit["nets"] == ["Z"]
    assert c["unconnected"] == 1 and "escape" in c["unconnected_items"][0]["hint"]
    assert c["errors"] == 3 and c["advisory"] == 1 and not c["ok"]
    assert sorted(a["uuid"] for a in c["width_audit"]) == sorted([A, narrow_hidden])


def test_each_pass_gets_its_own_rules_and_project(tmp_path, fake_cli, monkeypatch):
    pro = project_text("fx", severities={"track_width": "ignore"}, exclusions=["track_width|1|2|x"])
    pcb = write_board(tmp_path / "b", items="", project=pro)
    pcb.with_suffix(".kicad_dru").write_text("(version 1)\n(rule old (severity ignore) (constraint clearance (min 0mm)))")
    seen = {}
    real_start = check._start_pass

    def spy(name, root, stem, data, pro_text, dru_text, extra, parity):
        seen[name] = (json.loads(pro_text), dru_text, parity)
        return real_start(name, root, stem, data, pro_text, dru_text, extra, parity)
    monkeypatch.setattr(check, "_start_pass", spy)
    fake_cli({})
    raw = run_drc(pcb)
    assert seen["project"][1].strip() == "(version 1)"
    assert "JLC min track width" in seen["fabrication"][1] and "(severity" not in drc_rules.strip_comments(seen["fabrication"][1])
    assert "Preferred track width" in seen["advisory"][1]
    for name in ("project", "fabrication"):
        ds = seen[name][0]["board"]["design_settings"]
        assert ds["rule_severities"]["track_width"] == "error" and ds["drc_exclusions"] == []
    assert seen["advisory"][0]["board"]["design_settings"]["rule_severities"]["track_width"] == "ignore"
    msgs = " ".join(d["message"] for d in raw["autoeda"]["diagnostics"])
    assert "exclusion" in msgs and "not used" in msgs
    assert raw["autoeda"]["ok"] is True and json.loads(report_path(pcb).read_text())["autoeda"]["policy"] == 1
