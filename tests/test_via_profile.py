"""Regression for the explicit multilayer 0.30 drill / 0.45 land profile."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from autoeda.kicad import via_rules
from autoeda.kicad.check import condense, run_drc
from autoeda.kicad.paths import kicad_python

sys.path.insert(0, str(Path(__file__).parent))
from drc_fixtures import needs_kicad, via, write_board  # noqa: E402


def example():
    return {"board": {"copper_layers": 4},
            "netclasses": {"Default": {"via_mm": 0.45, "via_drill_mm": 0.3,
                                       "clearance_mm": 0.13, "track_mm": 0.15}},
            "routing": {"via_profile": "0.30/0.45", "plane_via_mm": 0.45, "plane_via_drill_mm": 0.3}}


def test_explicit_opt_in():
    assert not via_rules.standard_drill({})
    assert via_rules.standard_drill(example())
    for path, value in [(("board", "copper_layers"), 2), (("routing", "via_profile"), "other"),
                        (("routing", "plane_via_drill_mm"), 0.2),
                        (("routing", "channels"), [{"via_drill_mm": 0.2}]),
                        (("netclasses", "Other"), {"via_mm": 0.45, "via_drill_mm": 0.2})]:
        d = example()
        d[path[0]][path[1]] = value
        with pytest.raises(ValueError):
            via_rules.standard_drill(d)


def test_session_drill_repair():
    assert via_rules.import_drill_nm(450000, 300000, True) == 300000
    assert via_rules.import_drill_nm(450000, 300000, False) == 200000
    assert via_rules.import_drill_nm(450000, 200000, True) == 300000
    assert via_rules.import_drill_nm(550000, 300000, False) == 300000


@needs_kicad
@pytest.mark.parametrize("enabled", [True, False])
def test_project_and_real_drc(tmp_path, enabled):
    d = example()
    if not enabled:
        del d["routing"]["via_profile"]
    board = write_board(tmp_path, copper=4, items=via(105, 105, 0.45, 0.30, "N1"))
    pro = board.with_suffix(".kicad_pro")
    script = ("import sys,json;from pathlib import Path;"
              "from autoeda.kicad.build_board import write_project;"
              "write_project(json.loads(sys.argv[1]),Path(sys.argv[2]))")
    subprocess.run([str(kicad_python()), "-c", script, json.dumps(d), str(pro)], check=True)
    assert via_rules.project_profile(board) is enabled
    rules = json.loads(pro.read_bytes())["board"]["design_settings"]["rules"]
    assert rules["min_via_annular_width"] == (0.075 if enabled else 0.10)
    assert rules["min_through_hole_diameter"] == (0.30 if enabled else 0.20)
    result = condense(run_drc(board))
    assert result["passes"]["fabrication"]["errors"] == 0
    assert result["passes"]["project"]["errors"] == (0 if enabled else 1)
    assert result["passes"]["advisory"]["warnings"] >= 1
    if enabled:
        other = write_board(tmp_path, stem="small", copper=4, project=pro.read_text(),
                            items=via(106, 105, 0.45, 0.20, "N1") + via(108, 105, 0.45, 0.32, "N2"))
        assert condense(run_drc(other))["passes"]["project"]["errors"] >= 2
