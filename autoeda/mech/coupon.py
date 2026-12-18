"""Make a local fit coupon or a pocket gauge using Sculta, in millimetres."""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import shutil
import subprocess


def program(bounds=None, pocket=None, clearances=(0.1, 0.2, 0.3)):
    if (bounds is None) == (pocket is None):
        raise ValueError("Choose one existing part section or one pocket gauge")
    if bounds is not None:
        if len(bounds) != 6 or not all(map(math.isfinite, bounds)):
            raise ValueError("Use six finite bounds")
        sizes = [hi - lo for lo, hi in zip(bounds[:3], bounds[3:], strict=True)]
        center = [(hi + lo) / 2 for lo, hi in zip(bounds[:3], bounds[3:], strict=True)]
        if min(sizes) <= 0:
            raise ValueError("Upper bounds must exceed lower bounds")
        return ('units("mm")\n_part = load("source.stl")\n'
                f'_cut = box({sizes[0]},{sizes[1]},{sizes[2]},at={tuple(center)})\n'
                'coupon = _part | intersect(_cut)\n')
    if (len(pocket) != 3 or not clearances or len(clearances) > 20 or
            not all(map(math.isfinite, (*pocket, *clearances))) or min(pocket) <= 0 or min(clearances) < 0):
        raise ValueError("Use positive dimensions and 1 to 20 nonnegative side clearances")
    x, y, depth = pocket
    pitch = x + 2 * max(clearances) + 2
    width = len(clearances) * pitch + 2
    height = y + 2 * max(clearances) + 4
    lines = ['units("mm")', f'gauge = box({width},{height},{depth+1},z0=0)']
    for i, gap in enumerate(clearances):
        at = (i - (len(clearances) - 1) / 2) * pitch
        lines.append(f"  | cut(box({x+2*gap},{y+2*gap},{depth+1},at=({at},0,{1+(depth+1)/2})))")
    # The corner notch identifies the first pocket after the gauge leaves the print bed.
    lines.append(f"  | cut(cyl(1,{depth+3},at=({-width/2},{-height/2},0),z0=-1))")
    return "\n".join(lines) + "\n"


def build(out: Path, *, source=None, bounds=None, pocket=None, clearances=(0.1, 0.2, 0.3)):
    exe = shutil.which("sculta")
    if not exe:
        raise FileNotFoundError("Put Sculta on PATH")
    if bool(source) != (bounds is not None):
        raise ValueError("Provide an STL and bounds together")
    script = program(bounds, pocket, clearances)
    if source and (source.suffix.lower() != ".stl" or not source.is_file()):
        raise ValueError("Expected a printable source STL")
    if any((p / "manifest.json").is_file() for p in out.resolve().parents):
        raise ValueError("Choose an output outside the source run")
    out.mkdir(parents=True, exist_ok=False)
    if source:
        shutil.copyfile(source, out / "source.stl")
    (out / "coupon.sculta").write_text(script, encoding="utf-8")

    def run(*args):
        p = subprocess.run([exe, *args, "--json"], cwd=out, capture_output=True, encoding="utf-8", timeout=120)
        if p.returncode:
            raise RuntimeError(p.stderr or p.stdout)
        return json.loads(p.stdout)

    result = run("eval", "--strict", "--out", "coupon.stl", "--render", "coupon.png", "coupon.sculta")
    inspected = run("inspect", "--unit", "mm", "coupon.stl")
    inv = inspected["invariants"]
    if not result["ok"] or not inv["watertight"] or min(inv["size"]) <= 0:
        raise ValueError("Invalid coupon mesh")
    if bounds:
        if any(lo < a - 0.01 or hi > b + 0.01 for lo, hi, a, b in
               zip(inv["bbox_min"], inv["bbox_max"], bounds[:3], bounds[3:], strict=True)):
            raise ValueError("Clipped mesh outside requested bounds")
    report = {"source": str(source) if source else None, "bounds_mm": bounds, "pocket_mm": pocket,
              "from_notch_clearance_per_side_mm": clearances if pocket else None,
              "mesh": inv, "warnings": result.get("warnings", []), "physical_fit": "unverified"}
    (out / "coupon.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--bounds", type=float, nargs=6, metavar=("X0", "Y0", "Z0", "X1", "Y1", "Z1"))
    parser.add_argument("--pocket", type=float, nargs=3, metavar=("X", "Y", "DEPTH"))
    parser.add_argument("--clearances", type=float, nargs="+", default=[0.1, 0.2, 0.3])
    print(json.dumps(build(**vars(parser.parse_args()))))
