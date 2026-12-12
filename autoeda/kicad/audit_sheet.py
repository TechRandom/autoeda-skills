"""Independent two-terminal DC check of routed track, via and SMD pad copper.

Lengths in mm, resistances in ohms at 20 C. A square of metal has resistance
rho / thickness. Four-neighbour cell-centre links give a finite-volume sheet
model with insulating boundaries. Contacts are equipotential only on the
driven pads and on each via rim. This is not a thermal field solver.
"""

from __future__ import annotations

import math
import warnings
from collections import defaultdict

from autoeda.kicad.audit_net import RHO_OHM_MM, track_points

# Bound both the dense raster and sparse factorization on large boards.
MAX_PIXELS = 8_000_000
MAX_NODES = 350_000
MAX_CHANGE = 0.05


class Unsupported(ValueError):
    """No trustworthy sheet estimate for this load."""


def _geometry(nc, sh):
    layers = defaultdict(list)
    pads = defaultdict(list)
    for t in nc.tracks:
        layers[t["layer"]].append(sh.LineString(track_points(t)).buffer(t["w"] / 2))
    for pad in nc.pad_info.values():
        if pad.get("hole") or len(pad["layers"]) != 1:
            raise Unsupported("through-hole or multilayer pads")
        if not pad.get("poly"):
            raise Unsupported("missing pad outline")
        layer = pad["layers"][0]
        for ring in pad["poly"]:
            poly = sh.Polygon(ring["outline"], ring.get("holes"))
            if poly.is_empty or not poly.is_valid:
                raise Unsupported("invalid pad outline")
            layers[layer].append(poly)
            pads[layer].append((pad["ref"], poly))
    holes = defaultdict(list)
    for via in nc.vias:
        if not nc.stack.plating_mm < via["drill"] < via["d"]:
            raise Unsupported("invalid via barrel dimensions")
        for layer in nc.stack.span(via["top"], via["bottom"]):
            if layer in layers:
                holes[layer].append(via)
                layers[layer].append(sh.Point(via["at"]).buffer(via["d"] / 2))
    return {k: sh.union_all(v) for k, v in layers.items()}, pads, holes


def _mesh(stack, geometry, pitch):
    import numpy as np
    import shapely as sh

    copper, pads, holes = geometry
    edges = []
    ports = defaultdict(list)
    barrels = {}
    count = 0
    pixels = 0
    for layer in stack.layers:
        if layer not in copper:
            continue
        shape = copper[layer]
        x0, y0, x1, y1 = shape.bounds
        nx, ny = (math.ceil(d / pitch) for d in (x1 - x0, y1 - y0))
        pixels += nx * ny
        if pixels > MAX_PIXELS or count + shape.area / pitch**2 > MAX_NODES:
            raise Unsupported("mesh exceeds the audit size limit")
        x = x0 + (np.arange(nx) + 0.5) * pitch
        y = y0 + (np.arange(ny) + 0.5) * pitch
        mask = sh.contains_xy(shape, x[None, :], y[:, None])
        nodes = np.full(mask.shape, -1, dtype=np.int32)
        for v in holes[layer]:
            cx, cy = v["at"]
            radius = v["drill"] / 2
            # Only visit the small window containing this drill.
            ix = slice(*x.searchsorted([cx - v["d"], cx + v["d"]]))
            iy = slice(*y.searchsorted([cy - v["d"], cy + v["d"]]))
            dist = np.hypot(x[None, ix] - cx, y[iy, None] - cy)
            local = mask[iy, ix]
            local[dist < radius] = False
            rim = local & (dist < radius + pitch)
            if not rim.any() or np.any(nodes[iy, ix][rim] >= 0):
                raise Unsupported("unresolved or overlapping via rims")
            nodes[iy, ix][rim] = count
            if v["id"] in barrels:
                last, top = barrels[v["id"]]
                length = stack.barrel_mm(top, layer)
                if not length:
                    raise Unsupported("unknown via depth")
                p = stack.plating_mm
                area = math.pi * (v["drill"] - p) * p
                edges.append(([last], [count], [area / (length * RHO_OHM_MM)]))
            barrels[v["id"]] = count, layer
            count += 1
        free = mask & (nodes < 0)
        n = int(free.sum())
        if count + n > MAX_NODES:
            raise Unsupported("mesh exceeds the audit node limit")
        nodes[free] = count + np.arange(n)
        count += n
        for ref, pad in pads[layer]:
            left, bottom, right, top = pad.bounds
            ix = slice(*x.searchsorted([left, right]))
            iy = slice(*y.searchsorted([bottom, top]))
            ids = nodes[iy, ix][sh.contains_xy(pad, x[None, ix], y[iy, None])]
            if not (ids >= 0).any():
                raise Unsupported(f"unresolved pad on {ref}")
            ports[ref].append(ids[ids >= 0])
        conductance = stack.thickness[layer] / RHO_OHM_MM
        for a, b in ((nodes[:, 1:], nodes[:, :-1]), (nodes[1:], nodes[:-1])):
            valid = (a >= 0) & (b >= 0) & (a != b)
            edges.append((a[valid], b[valid], np.full(valid.sum(), conductance)))
    if not edges:
        raise Unsupported("empty copper mesh")
    return count, {k: np.unique(np.concatenate(v)) for k, v in ports.items()}, tuple(
        np.concatenate(col) for col in zip(*edges)
    )


def _solve(mesh, source, sink):
    import numpy as np
    from scipy import sparse
    from scipy.sparse.linalg import MatrixRankWarning, spsolve

    n, ports, (i, j, g) = mesh
    a, b = ports[source], ports[sink]
    if np.intersect1d(a, b).size:
        raise Unsupported("overlapping source and sink contacts")
    # Merge the contacts, leaving passive pads free to spread current.
    index = np.arange(n, dtype=np.int32)
    index[a], index[b] = a[0], b[0]
    _, compact = np.unique(index, return_inverse=True)
    u, v = compact[a[0]], compact[b[0]]
    i, j = compact[i], compact[j]
    size = int(compact.max()) + 1
    matrix = sparse.coo_matrix(
        (np.r_[g, g, -g, -g], (np.r_[i, j, i, j], np.r_[i, j, j, i])),
        shape=(size, size),
    ).tocsc()
    matrix.eliminate_zeros()
    _, groups = sparse.csgraph.connected_components(matrix, directed=False)
    if groups[u] != groups[v]:
        raise Unsupported("mesh does not connect the terminals")
    # Floating islands have no current. Ground the sink and inject one amp.
    active = groups == groups[u]
    active[v] = False
    system = matrix[active][:, active]
    load = (np.flatnonzero(active) == u).astype(float)
    with warnings.catch_warnings():
        warnings.simplefilter("error", MatrixRankWarning)
        volts = spsolve(system, load, permc_spec="MMD_AT_PLUS_A")
    r = float(volts[load == 1][0])
    if not math.isfinite(r) or r <= 0 or not np.allclose(system @ volts, load, atol=1e-7, rtol=0):
        raise Unsupported("invalid sheet solution or current residual")
    return r


def compare(nc, pairs):
    """Share grids across loads. Refine a third time only where needed."""
    results = {k: {"status": "unverified", "meshes": []} for k in pairs}
    if not results:
        return results
    try:
        import shapely as sh
        from shapely.errors import GEOSException
        from scipy.sparse.linalg import MatrixRankWarning
    except ImportError:
        for row in results.values():
            row["reason"] = "install the cad dependency group for sheet resistance"
        return results
    try:
        geometry = _geometry(nc, sh)
        fine = min([0.025] + [t["w"] / 4 for t in nc.tracks])
        if not fine > 0:
            raise Unsupported("invalid track width")
        for pitch in (fine * 2, fine, fine * 0.75):
            pending = {k: row for k, row in results.items()
                       if row["status"] != "converged" and "reason" not in row}
            if not pending:
                break
            mesh = _mesh(nc.stack, geometry, pitch)
            for (src, dst), row in pending.items():
                try:
                    ohms = _solve(mesh, src, dst)
                except (Unsupported, MatrixRankWarning, RuntimeError) as exc:
                    row["reason"] = str(exc)
                    continue
                row["meshes"].append(dict(pitch_mm=pitch, nodes=mesh[0], r_mohm=ohms * 1000))
                if len(row["meshes"]) >= 2:
                    change = abs(row["meshes"][-2]["r_mohm"] / (ohms * 1000) - 1)
                    row["change_pct"] = round(change * 100, 3)
                    if change <= MAX_CHANGE:
                        row.update(status="converged", r_mohm=ohms * 1000)
            del mesh
    except (Unsupported, GEOSException, MemoryError, KeyError, ValueError) as exc:
        for row in results.values():
            if row["status"] != "converged":
                row.setdefault("reason", str(exc) or type(exc).__name__)
        return results
    for row in results.values():
        if row["status"] != "converged":
            row.setdefault("reason", "mesh refinement changed resistance by more than 5%")
    return results
