"""Bounding boxes of binary glTF files, with no 3D library: what the assembly checks and step pictures need.

glTF requires every POSITION accessor to carry its `min` and `max`, so a model's extent is the scene's
node transforms applied to those boxes; no vertex is read. Boxes come back in the file's own frame
(glTF: metres, y up). `box_mm` converts to millimetres.
"""

from __future__ import annotations

import json
import struct
from pathlib import Path

Box = tuple[float, float, float, float, float, float]   # x0, y0, z0, x1, y1, z1


def _json(path: Path) -> dict:
    data = path.read_bytes()
    magic, _version, _length = struct.unpack_from("<4sII", data, 0)
    if magic != b"glTF":
        raise ValueError(f"{path} is not a binary glTF file")
    size, kind = struct.unpack_from("<I4s", data, 12)
    if kind != b"JSON":
        raise ValueError(f"{path}: first chunk is not JSON")
    return json.loads(data[20:20 + size].decode("utf-8"))


def _mul(a: list[float], b: list[float]) -> list[float]:
    """4x4 matrices in glTF's column-major order."""
    return [sum(a[k * 4 + r] * b[c * 4 + k] for k in range(4)) for c in range(4) for r in range(4)]


def _local(node: dict) -> list[float]:
    if "matrix" in node:
        return list(node["matrix"])
    x, y, z, w = node.get("rotation", [0.0, 0.0, 0.0, 1.0])
    sx, sy, sz = node.get("scale", [1.0, 1.0, 1.0])
    tx, ty, tz = node.get("translation", [0.0, 0.0, 0.0])
    r = [1 - 2 * (y * y + z * z), 2 * (x * y + z * w), 2 * (x * z - y * w),
         2 * (x * y - z * w), 1 - 2 * (x * x + z * z), 2 * (y * z + x * w),
         2 * (x * z + y * w), 2 * (y * z - x * w), 1 - 2 * (x * x + y * y)]
    return [r[0] * sx, r[1] * sx, r[2] * sx, 0.0, r[3] * sy, r[4] * sy, r[5] * sy, 0.0,
            r[6] * sz, r[7] * sz, r[8] * sz, 0.0, tx, ty, tz, 1.0]


def _apply(m: list[float], p: tuple[float, float, float]) -> tuple[float, float, float]:
    x, y, z = p
    return (m[0] * x + m[4] * y + m[8] * z + m[12], m[1] * x + m[5] * y + m[9] * z + m[13],
            m[2] * x + m[6] * y + m[10] * z + m[14])


def boxes(path: Path) -> list[tuple[str, Box]]:
    """(node name, box) for every mesh instance in the default scene, in the file's frame."""
    g = _json(path)
    nodes, meshes, acc = g.get("nodes", []), g.get("meshes", []), g.get("accessors", [])
    scene = g.get("scenes", [{}])[g.get("scene", 0)] if g.get("scenes") else {"nodes": list(range(len(nodes)))}
    out: list[tuple[str, Box]] = []
    ident = [1.0, 0, 0, 0, 0, 1.0, 0, 0, 0, 0, 1.0, 0, 0, 0, 0, 1.0]
    stack = [(n, ident, "") for n in scene.get("nodes", [])]
    while stack:
        i, parent, label = stack.pop()
        node = nodes[i]
        m = _mul(parent, _local(node))
        name = node.get("name") or label
        if "mesh" in node:
            pts = []
            for prim in meshes[node["mesh"]].get("primitives", []):
                a = acc[prim["attributes"]["POSITION"]]
                if "min" not in a or "max" not in a:
                    continue
                lo, hi = a["min"], a["max"]
                pts += [_apply(m, (x, y, z)) for x in (lo[0], hi[0]) for y in (lo[1], hi[1]) for z in (lo[2], hi[2])]
            if pts:
                out.append((name, (min(p[0] for p in pts), min(p[1] for p in pts), min(p[2] for p in pts),
                                   max(p[0] for p in pts), max(p[1] for p in pts), max(p[2] for p in pts))))
        stack += [(c, m, name) for c in node.get("children", [])]
    return out


_COMPONENT = {5120: "b", 5121: "B", 5122: "h", 5123: "H", 5125: "I", 5126: "f"}
_WIDTH = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4}


def triangles(path: Path):
    """Every triangle of the default scene in the file's frame, as a numpy array (n, 3, 3), or None
    when numpy is missing or the file uses a compression this reader does not know."""
    try:
        import numpy as np
    except ImportError:
        return None
    data = path.read_bytes()
    size = struct.unpack_from("<I", data, 12)[0]
    g = json.loads(data[20:20 + size].decode("utf-8"))
    if any(e in (g.get("extensionsRequired") or []) for e in ("KHR_draco_mesh_compression", "EXT_meshopt_compression")):
        return None
    at = 20 + size
    at += (4 - at % 4) % 4
    blob = b""
    if at + 8 <= len(data):
        blen, kind = struct.unpack_from("<I4s", data, at)
        if kind == b"BIN\x00":
            blob = data[at + 8:at + 8 + blen]
    views, acc = g.get("bufferViews", []), g.get("accessors", [])

    def read(i):
        a = acc[i]
        v = views[a["bufferView"]]
        n, w = a["count"], _WIDTH[a["type"]]
        dt = np.dtype("<" + _COMPONENT[a["componentType"]])
        start = v.get("byteOffset", 0) + a.get("byteOffset", 0)
        stride = v.get("byteStride") or dt.itemsize * w
        if stride == dt.itemsize * w:
            arr = np.frombuffer(blob, dtype=dt, count=n * w, offset=start).reshape(n, w)
        else:
            arr = np.ndarray(shape=(n, w), dtype=dt, buffer=blob, offset=start, strides=(stride, dt.itemsize))
        return arr.astype(np.float64) if dt.kind == "f" else arr.astype(np.int64)

    nodes, meshes = g.get("nodes", []), g.get("meshes", [])
    scene = g.get("scenes", [{}])[g.get("scene", 0)] if g.get("scenes") else {"nodes": list(range(len(nodes)))}
    ident = [1.0, 0, 0, 0, 0, 1.0, 0, 0, 0, 0, 1.0, 0, 0, 0, 0, 1.0]
    out = []
    stack = [(n, ident) for n in scene.get("nodes", [])]
    while stack:
        i, parent = stack.pop()
        node = nodes[i]
        m = _mul(parent, _local(node))
        if "mesh" in node:
            M = np.array(m).reshape(4, 4).T
            for prim in meshes[node["mesh"]].get("primitives", []):
                if prim.get("mode", 4) != 4 or "POSITION" not in prim["attributes"]:
                    continue
                pos = read(prim["attributes"]["POSITION"])
                pos = pos @ M[:3, :3].T + M[:3, 3]
                idx = read(prim["indices"]).reshape(-1) if "indices" in prim else np.arange(len(pos))
                idx = idx[: len(idx) - len(idx) % 3].reshape(-1, 3)
                out.append(pos[idx])
        stack += [(c, m) for c in node.get("children", [])]
    return np.concatenate(out) if out else np.zeros((0, 3, 3))


def union(bs: list[Box]) -> Box | None:
    if not bs:
        return None
    return (min(b[0] for b in bs), min(b[1] for b in bs), min(b[2] for b in bs),
            max(b[3] for b in bs), max(b[4] for b in bs), max(b[5] for b in bs))


def box_mm(path: Path) -> Box | None:
    """The whole file's box in millimetres (glTF frame: x right, y up, z towards the front)."""
    b = union([bx for _, bx in boxes(path)])
    return None if b is None else tuple(round(v * 1000.0, 3) for v in b)  # type: ignore[return-value]
