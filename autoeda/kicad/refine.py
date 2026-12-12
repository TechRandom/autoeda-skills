"""Refine short pad exits in a separate directory and require fresh DRC before use."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

from autoeda.kicad.check import condense, report_path, run_drc
from autoeda.kicad.paths import kicad_python


def _trial(pcb, folder, *, include=(), exclude=(), ref=None):
    board = folder / pcb.name
    for suffix in (".kicad_pcb", ".kicad_pro", ".kicad_dru"):
        source = pcb.with_suffix(suffix)
        if source.exists() or suffix != ".kicad_dru":
            shutil.copyfile(source, board.with_suffix(suffix))
    config = json.dumps(dict(include=list(include), exclude=list(exclude), ref=ref))
    proc = subprocess.run([str(kicad_python()), "-m", "autoeda.kicad.refine_board", str(board), config],
                          cwd=Path(__file__).resolve().parents[2], timeout=180,
                          capture_output=True, text=True)
    if proc.returncode:
        raise RuntimeError(f"Pad routing failed ({proc.returncode}) {proc.stderr[-1500:]}")
    changes = json.loads(proc.stdout)["changes"]
    if not changes:
        return {"status": "unchanged", "changes": []}, None
    if board.with_suffix(".kicad_pro").read_bytes() != pcb.with_suffix(".kicad_pro").read_bytes():
        raise RuntimeError("Project changed during pad routing")
    summary = condense(run_drc(board))
    result = {"status": "accepted" if summary["ok"] else "rejected", "changes": changes,
              "errors": summary["errors"], "unconnected": summary["unconnected"]}
    return result, summary


def check_route(pcb: Path, *, exclude=()):
    """Pipeline only. Swap the working copy and report only on successful DRC."""
    pcb = pcb.resolve()
    original = hashlib.sha256(pcb.read_bytes()).digest()
    with tempfile.TemporaryDirectory(dir=pcb.parent) as tmp:
        trial = Path(tmp) / pcb.name
        result, summary = _trial(pcb, trial.parent, exclude=exclude)
        if summary and summary["ok"]:
            if hashlib.sha256(pcb.read_bytes()).digest() != original:
                raise RuntimeError("Board changed during pad routing")
            report_path(pcb).unlink(missing_ok=True)
            trial.replace(pcb)
            report_path(trial).replace(report_path(pcb))
            return result, summary
    # Even an unchanged or rejected candidate needs a verdict for the actual board.
    return result, condense(run_drc(pcb))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("pcb", type=Path)
    ap.add_argument("--out", type=Path, required=True, help="New directory for a passing candidate")
    ap.add_argument("--net", action="append", default=[], help="Limit to a net (repeatable)")
    ap.add_argument("--ref", help="Only start at pads of this component")
    args = ap.parse_args()
    dest = args.out.resolve()
    if dest.exists():
        ap.error("Choose a new output directory")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        folder = Path(tmp) / "trial"
        folder.mkdir()
        result, summary = _trial(args.pcb.resolve(), folder, include=args.net, ref=args.ref)
        if summary and summary["ok"]:
            (folder / "refine.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
            folder.rename(dest)
            result["pcb"] = str(dest / args.pcb.name)
        print(json.dumps(result, indent=2))
        return int(result["status"] == "rejected")


if __name__ == "__main__":
    raise SystemExit(main())
