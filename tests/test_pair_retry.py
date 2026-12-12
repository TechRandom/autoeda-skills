"""A continuation is accepted on the staged board only if it is an improvement."""

from pathlib import Path

import pytest

from autoeda import pipeline, stages
from autoeda.kicad import channels, check, retry


def design():
    return {
        "routing": {
            "channels": [{"legs": [{"nets": ["P", "N"]}]}],
            "retry_nets": ["S"],
            "diagnostic_route": True,
        },
        "zones": [{"net": "GND"}],
    }


def test_moving_a_ratsnest_endpoint_does_not_count_as_progress():
    report = {
        "passes": {"project": {"unconnected": 24}, "fabrication": {"unconnected": 24}},
        "unconnected": 35,
    }
    assert retry.connection_count(report) == 24
    assert retry.connection_count(report | {"unconnected": 30}) == 24
    report["passes"]["project"]["unconnected"] = 25
    assert retry.connection_count(report) == 25


def test_requires_existing_board_and_preserves_protected_nets(tmp_path):
    assert stages.sequence("reroute", True) == ["reroute"]
    with pytest.raises(ValueError):
        stages.sequence("reroute")
    for opts in [
        {"diagnostic_route": False},
        {"retry_nets": ["P"]},
        {"retry_nets": ["GND"]},
        {"retry_nets": "S"},
    ]:
        d = design()
        d["routing"].update(opts)
        with pytest.raises(ValueError):
            retry.reroute(d, tmp_path / "fixture.kicad_pcb")


def test_fingerprint_ignores_unrelated_copper_and_import_ids():
    t = {"id": "t1", "net": "P", "w": 0.16, "locked": True}
    via = {"id": "v1", "net": "GND", "at": [1, 2], "locked": True}

    def digest(tracks, vias):
        return channels.protected_digest(design(), {"tracks": tracks, "vias": vias})

    before = digest([t], [via])
    assert before == digest(
        [{"net": "S"}, t | {"id": "new"}], [via, via | {"locked": False}]
    )
    assert before != digest([t | {"w": 0.15}], [via])
    assert before != digest([t], [via | {"at": [1, 3]}])


@pytest.mark.parametrize(
    "errors,opens,protected,adopt",
    [
        (0, 1, "old", True),
        (1, 1, "old", False),
        (0, 2, "old", False),
        (0, 0, "changed", False),
    ],
)
def test_only_adopt_a_better_round(
    tmp_path, monkeypatch, errors, opens, protected, adopt
):
    pcb = tmp_path / "fixture.kicad_pcb"
    pcb.write_bytes(b"old")

    def measure(d, path):
        return {
            "status": "passed",
            "protected_sha256": "old" if path == pcb else protected,
        }

    def verify(path):
        path.with_suffix(".drc.json").write_bytes(path.read_bytes())
        return {
            "board_sha256": "test",
            "errors": 0 if path == pcb else errors,
            "unconnected": 2 if path == pcb else opens,
        }

    def route(module, path, *args):
        assert args[args.index("--done") + 1] == "N,P"
        assert args[args.index("--retry-net") + 1] == "S"
        assert Path(path) != pcb
        Path(path).write_bytes(b"new")
        return {}

    monkeypatch.setattr(pipeline, "_kicad_step", route)
    monkeypatch.setattr(channels, "routed_report", measure)
    monkeypatch.setattr(check, "run_drc", verify)
    monkeypatch.setattr(check, "condense", lambda raw: raw)
    result = retry.reroute(design(), pcb)
    assert result["adopted"] is adopt and result["status"] == "unverified"
    assert (
        pcb.read_bytes()
        == pcb.with_suffix(".drc.json").read_bytes()
        == (b"new" if adopt else b"old")
    )
