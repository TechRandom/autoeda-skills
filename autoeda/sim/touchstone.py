"""Touchstone 1.x, full single-ended N-port matrices with real scalar reference."""

from __future__ import annotations

import hashlib
import math
import re
from pathlib import Path


def filename(name):
    if not isinstance(name, str) or not re.fullmatch(
        r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,99}\.s(?:[4-9]|1[0-6])p", name, re.I
    ):
        raise ValueError("Use a local .s4p to .s16p filename inside si-models")
    return name


def sources(folder, design):
    """The only external models staged for verification."""
    directory = folder / "si-models"
    for ch in design.get("routing", {}).get("channels", []):
        for link in ch.get("si", {}).get(
            "switches", [ch.get("si", {}).get("switch", {})]
        ):
            if "file" in link:
                path = directory / filename(link["file"])
                if not path.resolve().is_relative_to(folder.resolve()):
                    raise ValueError("Model must be in project")
                yield path


def read(path: Path, ports):
    import numpy as np

    n = int(Path(filename(path.name)).suffix[2:-1])
    if (
        not isinstance(ports, list)
        or len(ports) != 4
        or any(type(i) != int or not 1 <= i <= n for i in ports)
        or len(set(ports)) != 4
    ):
        raise ValueError(
            "Specify four distinct 1-based ports, input +/- then output +/-"
        )
    data = path.read_bytes()
    header = None
    values = []
    for row in data.decode("latin1").splitlines():
        row = row.partition("!")[0].strip()
        if not row:
            continue
        if row.startswith("#"):
            if header is not None:
                raise ValueError("Multiple option lines")
            header = row[1:].upper().split()
        else:
            values.extend(map(float, row.split()))
    if not header or len(header) != 5 or header[1] != "S" or header[3] != "R":
        raise ValueError(
            "Expected a Touchstone 1.x S matrix with explicit format and reference"
        )
    scale = {"HZ": 1, "KHZ": 1e3, "MHZ": 1e6, "GHZ": 1e9}.get(header[0])
    fmt, z = header[2], float(header[4])
    v = np.asarray(values).reshape(-1, 1 + 2 * n * n)
    if (
        not scale
        or fmt not in ("MA", "DB", "RI")
        or not math.isfinite(z)
        or z <= 0
        or len(v) < 2
        or not np.isfinite(v).all()
    ):
        raise ValueError("Invalid S parameters")
    f = v[:, 0] * scale
    if f[0] < 0 or not (np.diff(f) > 0).all():
        raise ValueError("Invalid frequency sweep")
    u, w = v[:, 1::2], v[:, 2::2]
    mat = (
        u + 1j * w
        if fmt == "RI"
        else (10 ** (u / 20) if fmt == "DB" else u) * np.exp(1j * np.deg2rad(w))
    )
    idx = np.asarray(ports) - 1
    # S submatrix corresponds to the other ports matched to z.
    mat = mat.reshape(-1, n, n)[:, idx][:, :, idx]
    if not np.isfinite(mat).all():
        raise ValueError("Non-finite S matrix")
    meta = dict(
        file=path.name,
        sha256=hashlib.sha256(data).hexdigest(),
        ports=ports,
        reference_ohm=z,
        unused_ports_matched=n - 4,
        min_hz=float(f[0]),
        max_hz=float(f[-1]),
    )
    return (f, mat, z), meta


def admittance(model, freq):
    """Interpolate complex S entries, then convert to nodal admittance."""
    import numpy as np

    f, s, z = model
    if min(freq) < f[0] or max(freq) > f[-1]:
        raise ValueError("Outside the measured Touchstone band")
    m = np.empty((len(freq), 4, 4), complex)
    for i in range(4):
        for j in range(4):
            m[:, i, j] = np.interp(freq, f, s[:, i, j])
    eye = np.eye(4)
    return np.linalg.solve(eye + m, eye - m) / z
