"""ngspice in batch mode: find it, run one netlist, read the results back.

Where it is looked for, in order:
  1. AUTOEDA_NGSPICE (the executable, or a folder holding ngspice_con.exe / ngspice.exe / ngspice);
  2. ngspice_con or ngspice on PATH;
  3. tools/ngspice/Spice64/bin/ngspice_con.exe in the repo (where setup would unpack the Windows build).
A path ending in .py is run with this Python: the tests use that for a stand-in that prints canned
output (tests/fake_ngspice.py).

A run is `<exe> -b <file.cir>` with stdout and stderr captured into `<file>.log`. Results come back
as lines `res_<name> = <number>` (from `print` of a `let` vector, or from `meas`). Anything missing,
a non-zero exit, or a known solver complaint is a failure, and the caller marks the evidence
unverified: it never turns into a pass.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
BUNDLED = REPO / "tools" / "ngspice" / "Spice64" / "bin" / "ngspice_con.exe"
NAMES = ("ngspice_con.exe", "ngspice.exe", "ngspice_con", "ngspice")
TIMEOUT_S = 120

_RESULT = re.compile(r"^\s*(res_[a-z0-9_]+)\s*=\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)", re.M)
_TROUBLE = re.compile(r"(no convergence|timestep too small|singular matrix|gmin stepping failed|"
                      r"source stepping failed|error|fatal|cannot|unknown|not found|failed)", re.I)


def find() -> Path | None:
    env = os.environ.get("AUTOEDA_NGSPICE")
    if env:
        p = Path(env)
        if p.is_dir():
            for n in NAMES:
                if (p / n).exists():
                    return p / n
            return None
        return p if p.exists() else None
    for n in ("ngspice_con", "ngspice"):
        w = shutil.which(n)
        if w:
            return Path(w)
    return BUNDLED if BUNDLED.exists() else None


def _command(exe: Path, *args: str) -> list[str]:
    if exe.suffix.lower() == ".py":
        return [sys.executable, str(exe), *args]
    return [str(exe), *args]


def _execute(cmd: list[str], cwd: Path) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=TIMEOUT_S,
                           stdin=subprocess.DEVNULL, errors="replace")
    except subprocess.TimeoutExpired as e:
        return -1, f"{e.stdout or ''}\n{e.stderr or ''}\nAUTOEDA: timed out after {TIMEOUT_S} s"
    except OSError as e:
        return -1, f"AUTOEDA: could not start ngspice: {e}"
    return p.returncode, (p.stdout or "") + ("\n" + p.stderr if p.stderr else "")


def version(exe: Path) -> str:
    code, out = _execute(_command(exe, "-v"), exe.parent if exe.parent.exists() else Path.cwd())
    for line in out.splitlines():
        if "ngspice" in line.lower() and any(c.isdigit() for c in line):
            return line.strip().strip("*").strip()
    return out.strip().splitlines()[0] if out.strip() else f"unknown (exit {code})"


@dataclass
class Run:
    ok: bool
    values: dict[str, float]
    log: Path
    returncode: int
    problems: list[str] = field(default_factory=list)


def netlist(title: str, circuit: str, analysis: list[str], measures: list[dict], extra: list[str]) -> str:
    """A batch deck. `measures`: {"name", "line"}; a line starting with 'meas' is used as written
    (its result name must be res_<name>), anything else becomes `let res_<name> = <line>`."""
    ctl = ["set noaskquit", "set filetype=ascii", *analysis]
    for m in measures:
        line = m["line"].strip()
        if line.lower().startswith("meas"):
            ctl.append(line)
        else:
            ctl += [f"let res_{m['name']} = {line}", f"print res_{m['name']}"]
    ctl += extra
    ctl.append("quit")
    return "\n".join([f"* {title}", circuit.strip(), ".control", *ctl, ".endc", ".end", ""])


def run(exe: Path, deck: str, path: Path, expect: list[str]) -> Run:
    """Write `deck` to `path`, run it, and return res_<name> for every name in `expect`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(deck.encode("utf-8"))
    log = path.with_suffix(".log")
    cmd = _command(exe, "-b", path.name)
    code, out = _execute(cmd, path.parent)
    log.write_bytes((f"$ {' '.join(cmd)}\n(exit {code})\n" + out).encode("utf-8"))
    values = {m.group(1)[4:]: float(m.group(2)) for m in _RESULT.finditer(out)}
    problems = []
    if code != 0:
        problems.append(f"ngspice exited with {code}")
    missing = [n for n in expect if n not in values]
    if missing:
        problems.append("no result for " + ", ".join(missing))
        trouble = [ln.strip() for ln in out.splitlines() if _TROUBLE.search(ln)][:6]
        problems += trouble
    return Run(ok=not problems, values=values, log=log, returncode=code, problems=problems)


def read_wrdata(path: Path, names: list[str]) -> dict[str, list[float]] | None:
    """ngspice `wrdata` writes x y pairs per vector: x1 y1 x2 y2 ... Return {"x": [...], name: [...]}."""
    if not path.exists():
        return None
    xs, cols = [], {n: [] for n in names}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = line.split()
        try:
            nums = [float(p) for p in parts]
        except ValueError:
            continue
        if len(nums) < 2 * len(names):
            continue
        xs.append(nums[0])
        for i, n in enumerate(names):
            cols[n].append(nums[2 * i + 1])
    return {"x": xs, **cols} if xs else None
