"""What the router is told about tracks that are already there (autoeda/kicad/route.py, _exact_wiring).
Runs under KiCad's Python on the spike board; skipped where KiCad is not installed."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from autoeda.kicad import paths

REPO = Path(__file__).resolve().parents[1]
try:
    KICAD_PYTHON = paths.kicad_python()
except FileNotFoundError:
    KICAD_PYTHON = None
pytestmark = pytest.mark.skipif(KICAD_PYTHON is None or not KICAD_PYTHON.exists(), reason="KiCad is not installed")

# Two tracks of one net that meet half a micron off the micron grid, the second in line with a third:
# KiCad writes the meeting point rounded to a whole micron and the two in line as one path.
_HANDOFF = """
import json, re, sys
from pathlib import Path
sys.path.insert(0, {repo!r})
import pcbnew
from autoeda.kicad import route
board = pcbnew.LoadBoard({pcb!r})
net = next(n for n in board.GetNetsByName().values() if n.GetNetCode() and n.GetNetname() != "GND")
def track(a, b):
    t = pcbnew.PCB_TRACK(board)
    t.SetStart(pcbnew.VECTOR2I(*a)); t.SetEnd(pcbnew.VECTOR2I(*b))
    t.SetWidth(pcbnew.FromMM(0.25)); t.SetLayer(pcbnew.F_Cu); t.SetNet(net)
    board.Add(t)
x, y = 123456500, 104321500                      # nm: 123456.5 um, 104321.5 um
track((x, y - 2000000), (x, y))
track((x, y), (x + 1000000, y))
track((x + 1000000, y), (x + 2000000, y))
dsn = {dsn!r}
assert pcbnew.ExportSpecctraDSN(board, dsn)
before = open(dsn, encoding="utf-8").read()
n = route._exact_wiring(Path(dsn), board)
after = open(dsn, encoding="utf-8").read()
wires = re.findall(r"\\(wire \\(path \\S+ \\S+\\s+([-\\d. ]+)\\)", after[after.rfind("(wiring"):])
print(json.dumps({{"kicad_keeps_the_half_micron": "123456.5" in before[before.rfind("(wiring"):],
                  "tracks": n, "wires": len(wires), "points_per_wire": sorted({{len(w.split()) // 2 for w in wires}}),
                  "exact": sum("123456.5 -104321.5" in w for w in wires),
                  "network_kept": after[:after.rfind("(wiring")] == before[:before.rfind("(wiring")]}}))
"""


def _kicad(*args: str) -> dict:
    p = subprocess.run([str(KICAD_PYTHON), *args], cwd=REPO, capture_output=True, text=True, timeout=300)
    assert p.returncode == 0, p.stderr[-2000:]
    return json.loads(p.stdout[p.stdout.index("{"):])


def test_tracks_go_back_to_the_router_exactly_and_one_wire_each(tmp_path):
    shutil.copy(REPO / "spike/usb_ldo/design.json", tmp_path / "design.json")
    built = _kicad("-m", "autoeda.kicad.build_board", str(tmp_path / "design.json"), str(tmp_path / "out"))
    assert not built["problems"]
    res = _kicad("-c", _HANDOFF.format(repo=str(REPO), pcb=str(tmp_path / "out" / "usb_ldo.kicad_pcb"),
                                       dsn=str(tmp_path / "out" / "t.dsn")))
    assert not res["kicad_keeps_the_half_micron"]      # the reason for the rewrite; if this fails, KiCad was fixed
    assert res["tracks"] == res["wires"] == 3 and res["points_per_wire"] == [2]
    assert res["exact"] == 2 and res["network_kept"]   # both tracks that meet there end on the exact point
