"""Independently check a pair of assembly meshes for a vertical approach using the exported GLB triangles.

World space here is glTF (metres, y up), converted to mm. A pair of triangles
cannot meet during the translation if separated along y for the entire travel,
or if a separating line exists between their projections onto the x-z plane.
A failed proof is inconclusive and requires inspection. This does not test the
earlier rotation, the user's hands, assembly tolerances or elastic deformation.
"""
from __future__ import annotations

import math
import argparse
import json
from pathlib import Path

from autoeda.mech import glb


def separated(a, b, margin):
    # The three edge normals of each projected triangle are separating-axis candidates.
    for points in (a, b):
        for i, p in enumerate(points):
            q = points[i - 1]
            nx, nz = q[2] - p[2], p[0] - q[0]
            pa = [nx * x + nz * z for x, _, z in a]
            pb = [nx * x + nz * z for x, _, z in b]
            gap = max(min(pa) - max(pb), min(pb) - max(pa))
            if gap > margin * math.hypot(nx, nz):
                return True
    return False


def vertical_clear(moving, fixed, start_mm, margin=0.01):
    """Both meshes must be nonempty. Conservative for sloping faces."""
    def bounds(tris):
        for t in tris:
            x, y, z = zip(*t)
            yield min(x), max(x), min(z), max(z), min(y), max(y), t

    obstacles = list(bounds(fixed))
    count = 0
    for left, right, front, back, low, high, a in bounds(moving):
        count += 1
        low += min(start_mm, 0) - margin
        high += max(start_mm, 0) + margin
        for x0, x1, z0, z1, y0, y1, b in obstacles:
            if (x0 > right + margin or x1 < left - margin or z0 > back + margin or z1 < front - margin
                    or y0 > high or y1 < low):
                continue
            if not separated(a, b, margin):
                return False
    return bool(obstacles and count)


def check(folder: Path, moving: str, fixed: str) -> dict:
    from autoeda.project import check_name
    plan = json.loads((folder / "assembly.json").read_bytes())
    keys = {p["name"]: p["keys"] for p in plan["parts"]}
    first, last = keys[check_name(moving)][-2:]
    other = keys[check_name(fixed)][-1]
    start = first["off"][1]
    if (not start or first["off"][0] or first["off"][2] or any(last["off"]) or any(other["off"])
            or other["t"] > first["t"] or any(k.get("rx") or k.get("tilt") for k in (first, last, other))):
        raise ValueError("Expected a vertical final approach with the other part already at rest")
    meshes = [glb.triangles(folder / (name + ".glb")) for name in (moving, fixed)]
    if any(t is None for t in meshes):
        raise ValueError("Install the cad group for GLB mesh checks")
    clear = vertical_clear(*[(t * 1000).tolist() for t in meshes], start)
    return {"moving": moving, "fixed": fixed, "vertical_start_mm": start,
            "status": "passed" if clear else "unverified", "scope": "last vertical motion, nominal GLB triangles only"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("assembly", type=Path)
    parser.add_argument("moving")
    parser.add_argument("fixed")
    args = parser.parse_args()
    result = check(args.assembly, args.moving, args.fixed)
    print(json.dumps(result))
    raise SystemExit(0 if result["status"] == "passed" else 1)
