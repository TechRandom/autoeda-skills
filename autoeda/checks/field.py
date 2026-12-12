"""Electrostatic pair cross sections. Geometry in mm, capacitance in F/m.

Finite volume discretisation of div(epsilon grad V) = 0, aligned to every
metal edge and dielectric boundary. The odd excitation is +0.5 and -0.5 V.
Per unit length energy at one volt differential gives the equivalent pair
capacitance. Repeat in vacuum for the quasi-TEM inductance. This is a local
estimate, not a model of a launch or an impedance certificate.
"""

from __future__ import annotations

import math
from functools import lru_cache

EPS0 = 8.8541878128e-12
C = 299792458.0


@lru_cache(maxsize=384)
def cross_section(wp, wn, gap, thickness, bottom, top, er, *, resolution=8):
    """Two coplanar traces. bottom/top are face-to-plane gaps, top=None for air."""
    import numpy as np
    from scipy.sparse import coo_matrix
    from scipy.sparse.linalg import spsolve

    dims = (wp, wn, gap, thickness, bottom) + (() if top is None else (top,))
    if not all(math.isfinite(x) and x > 0 for x in dims) or not 1 <= er <= 30:
        raise ValueError("Invalid cross section")
    if not 3 <= resolution <= 32:
        raise ValueError("Mesh resolution must be 3 to 32")

    # Stretch cells away from edges. Shared nodes lie exactly on the metal.
    def mesh(edges):
        cells = []
        for lo, hi in zip(edges, edges[1:]):
            n = max(
                3,
                min(
                    3 * resolution,
                    math.ceil(resolution * math.sqrt((hi - lo) / min(wp, wn))),
                ),
            )
            cells.extend(
                lo + (hi - lo) * (1 - np.cos(np.linspace(0, math.pi, n + 1)[:-1])) / 2
            )
        return np.array(cells + [edges[-1]])

    margin = 6 * max(wp, wn, bottom, top or 0)
    x = mesh([-margin, 0, wp, wp + gap, wp + gap + wn, wp + gap + wn + margin])
    y = mesh([-bottom, 0, thickness, thickness + (top or margin)])
    X, Y = np.meshgrid(x, y)
    idx = np.arange(X.size).reshape(X.shape)
    metal = (Y >= 0) & (Y <= thickness)
    voltage = np.full_like(X, np.nan)
    voltage[0, :] = 0
    if top is not None:
        voltage[-1, :] = 0
    voltage[metal & (X >= 0) & (X <= wp)] = 0.5
    voltage[metal & (X >= wp + gap) & (X <= wp + gap + wn)] = -0.5
    fixed = np.isfinite(voltage.ravel())
    dx, dy = np.diff(x), np.diff(y)

    def cap(dk):
        eps = np.where((y[:-1] >= 0) & (top is None), 1.0, dk)
        # Cell contributions to each of its four edges. Exterior edges have
        # zero normal flux except where the voltage is constrained above.
        hx = (dy * eps)[:, None] / (2 * dx[None, :])
        hy = dx[None, :] * eps[:, None] / (2 * dy[:, None])
        gx = np.pad(hx, ((1, 0), (0, 0))) + np.pad(hx, ((0, 1), (0, 0)))
        gy = np.pad(hy, ((0, 0), (1, 0))) + np.pad(hy, ((0, 0), (0, 1)))
        a = np.r_[idx[:, :-1].ravel(), idx[:-1, :].ravel()]
        b = np.r_[idx[:, 1:].ravel(), idx[1:, :].ravel()]
        g = np.r_[gx.ravel(), gy.ravel()]
        lap = coo_matrix(
            (np.r_[g, g, -g, -g], (np.r_[a, b, a, b], np.r_[a, b, b, a]))
        ).tocsr()
        v = voltage.ravel().copy()
        free = lap[~fixed]
        v[~fixed] = spsolve(free[:, ~fixed], -(free[:, fixed] @ v[fixed]))
        return float(EPS0 * (g @ ((v[a] - v[b]) ** 2)))

    vacuum = cap(1.0)
    loaded = cap(er) if top is None else vacuum * er
    return (1 / (C * math.sqrt(loaded * vacuum)), math.sqrt(loaded / vacuum) * 1e9 / C)
