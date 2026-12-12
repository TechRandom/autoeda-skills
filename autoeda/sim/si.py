"""Routed differential channel screening, using frequency-domain nodal analysis.

Each physical segment is a lossless transmission line. All branches remain
attached. Use the differential impedance / 2 for each leg (odd-mode
approximation). No claim to predict mode conversion along parallel lines.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import math
from pathlib import Path

from autoeda.kicad.audit_geom import seg_dist
from autoeda.sim import touchstone


def _number(cfg, key, default, minimum=0):
    x = cfg.get(key, default)
    if type(x) not in (int, float) or not math.isfinite(x) or x < minimum:
        raise ValueError(f"Invalid {key}")
    return x


def _pad_node(nodes, net, layer, at):
    """SES round trips may move a pad centre by one KiCad internal unit per axis."""
    key = (net, layer, *at)
    if key in nodes:
        return nodes[key]
    hits = [i for (n, l, x, y), i in nodes.items() if n == net and l == layer
            and max(abs(x-at[0]), abs(y-at[1])) <= 0.0000010001]
    if len(hits) > 1:
        raise ValueError("Ambiguous pad centre after coordinate rounding")
    return hits[0] if hits else None


class Network:
    def __init__(self, channel, orientation, stack, profiles, dump, folder):
        self.cfg = c = channel.get("si", {})
        self.nodes = {}
        self.shunts = []
        self.lines = []
        self.links = []
        self.models = []
        self.unknown = 0
        self.bits_per_s = _number(channel, "speed_mbps", None, 0.001) * 1e6
        self.v = _number(c, "swing_v", 0.8, 1e-6)
        self.rise = _number(c, "rise_ps", 500, 1) * 1e-12
        self.source = _number(c, "source_ohm", 45, 1)
        self.load = _number(c, "load_ohm", 45, 1)
        self.inputs = None
        prev = None
        switch_cfg = c.get("switches", [c.get("switch", {})])
        pad_names = {}
        for p in dump["pads"]:
            pad_names.setdefault((p["net"], p["ref"] + "." + p["num"]), []).append(p)
        for i, leg in enumerate(channel["legs"]):
            nets = leg["nets"]
            first = channel["orientations"][orientation] if not i else leg["from"]
            for net in nets:
                self._wire(dump, net, stack, profiles.get(net, {}))

            def pins(names):
                pair = []
                for net, name in zip(nets, names, strict=True):
                    pads = pad_names.get((net, name), [])
                    if len(pads) != 1:
                        raise ValueError(f"Ambiguous contact {name}")
                    p = pads[0]
                    hits = [
                        hit
                        for l in p["layers"]
                        if (hit := _pad_node(self.nodes, net, l, p["at"])) is not None
                    ]
                    if len(hits) != 1:
                        raise ValueError(
                            f"Need one routed surface pad centre at {name}"
                        )
                    pair.append(hits[0])
                return pair

            start = pins(first)
            if prev is None:
                self.inputs = start
                for pair in channel["orientations"].values():
                    for j in pins(pair):
                        self.shunts.append((j, _number(c, "connector_pf", 0.5)))
            else:
                link = switch_cfg[i - 1] if i <= len(switch_cfg) else {}
                if "file" in link:
                    path = folder / touchstone.filename(link["file"])
                    model, meta = touchstone.read(path, link.get("ports"))
                    self.links.append((prev + start, model))
                    self.models.append(meta)
                else:
                    ron = _number(link, "ron_ohm", 3, 0.001)
                    cap = _number(link, "on_pf", 6)
                    self.links.append((prev + start, ron))
                    self.models.append(dict(ron_ohm=ron, on_pf=cap, model="lumped"))
                    for j in prev + start:
                        self.shunts.append((j, cap / 2))
            clamps = set()
            for pair in leg.get("through", []):
                for name, j in zip(pair, pins(pair)):
                    if name.split(".")[0] not in clamps:
                        self.shunts.append((j, _number(c, "esd_pf", 2.5)))
                clamps.update(name.split(".")[0] for name in pair)
            prev = pins(leg["to"])
        self.outputs = prev
        for j in prev:
            self.shunts.append((j, _number(c, "load_pf", 3)))
        if not self.lines:
            raise ValueError("No routed transmission lines")
        if len(self.nodes) > 500:
            raise ValueError("Network exceeds dense solver limit")
        # A missing junction must not produce a plausible flat eye.
        adj = [set() for _ in self.nodes]
        for i, j, *_ in self.lines:
            adj[i].add(j)
            adj[j].add(i)
        for pins, _ in self.links:
            for i, j in zip(pins[:2], pins[2:]):
                adj[i].add(j)
                adj[j].add(i)
        for a, b in zip(self.inputs, self.outputs):
            visited = set()
            pending = [a]
            while pending:
                v = pending.pop()
                if v not in visited:
                    visited.add(v)
                    pending.extend(adj[v])
            if b not in visited:
                raise ValueError("Missing exact centreline connection")

    def _wire(self, dump, net, stack, profiles):
        tracks = [t for t in dump["tracks"] if t["net"] == net]
        if not tracks or any("mid" in t for t in tracks):
            raise ValueError(f"Missing or curved trace on {net}")
        points = {(t["layer"], *t[k]) for t in tracks for k in ("start", "end")}

        def node(q):
            return self.nodes.setdefault((net, *q), len(self.nodes))

        used = set()
        for t in tracks:
            a, b = t["start"], t["end"]
            section = profiles.get(t["id"], {})
            coverage = section.get("coverage", 0)
            # Model the measured and fallback portions separately in the
            # length-weighted track average. Keep the unsupported length visible.
            default_delay = 5.6 if t["layer"] in ("F.Cu", "B.Cu") else 6.75
            z = (section.get("ohm", 90) * coverage + 90 * (1 - coverage)) / 2
            ps = section.get("ps_mm", default_delay) * coverage + default_delay * (
                1 - coverage
            )
            # Split collinear overlaps and T junctions once.
            pts = sorted(
                q for q in points if q[0] == t["layer"] and seg_dist(q[1:], a, b) < 1e-6
            )
            for p, q in zip(pts, pts[1:]):
                if (p, q) in used:
                    continue
                used.add((p, q))
                length = math.dist(p[1:], q[1:])
                self.unknown += length * (1 - coverage)
                self.lines.append((node(p), node(q), z, length * ps * 1e-12))
        for via in dump["vias"]:
            if via["net"] != net:
                continue
            if not stack.depth:
                raise ValueError("Missing via depths")
            pts = sorted(
                (q for q in points if q[1:] == tuple(via["at"])),
                key=lambda q: stack.depth[q[0]],
            )
            if not pts:
                raise ValueError("Via not joined at its centre")
            for p, q in zip(pts, pts[1:]):
                self.lines.append(
                    (
                        node(p),
                        node(q),
                        _number(self.cfg, "via_ohm", 45, 1),
                        stack.barrel_mm(p[0], q[0]) * 6.75e-12,
                    )
                )
            for p in pts:
                self.shunts.append(
                    (node(p), _number(self.cfg, "via_pf", 0.3) / len(pts))
                )
        for p in dump["pads"]:
            if p["net"] != net:
                continue
            for l in p["layers"]:
                hit = _pad_node(self.nodes, net, l, p["at"])
                if hit is not None:
                    self.shunts.append((hit, _number(self.cfg, "pad_pf", 0.25)))

    def transfer(self, f):
        """Complex differential Vout for one volt open-circuit differential drive."""
        import numpy as np

        size = len(self.nodes)
        y = np.zeros((len(f), size, size), complex)
        b = np.zeros((len(f), size), complex)
        for j, sign in zip(self.inputs, (1, -1)):
            y[:, j, j] += 1 / self.source
            b[:, j] = sign * 0.5 / self.source
        for j in self.outputs:
            y[:, j, j] += 1 / self.load
        w = 2j * np.pi * f
        for j, c in self.shunts:
            y[:, j, j] += w * c * 1e-12

        def stamp(i, j, diag, mutual):
            y[:, i, i] += diag
            y[:, j, j] += diag
            y[:, i, j] += mutual
            y[:, j, i] += mutual

        for i, j, z, delay in self.lines:
            stamp(i, j, 1 / (z * np.tanh(w * delay)), -1 / (z * np.sinh(w * delay)))
        for pins, model in self.links:
            if isinstance(model, tuple):
                mat = touchstone.admittance(model, f)
                for i, j in itertools.product(range(4), repeat=2):
                    y[:, pins[i], pins[j]] += mat[:, i, j]
            else:
                for i, j in zip(pins[:2], pins[2:]):
                    stamp(i, j, 1 / model, -1 / model)
        if size >= 48:
            # Long routes have many degree-two vertices. Dense, threaded solves
            # spend most of their time processing zero entries in this case.
            from scipy.sparse import csc_matrix
            from scipy.sparse.linalg import splu
            try:
                sol = np.stack([splu(csc_matrix(a)).solve(rhs) for a, rhs in zip(y, b)])
            except RuntimeError as exc:
                raise ValueError("Singular channel matrix") from exc
        else:
            sol = np.linalg.solve(y, b[..., None])[..., 0]
        return sol[:, self.outputs[0]] - sol[:, self.outputs[1]]


def eye(network):
    """Fold one steady-state PRBS7 period. Capture worst one/zero separation."""
    import numpy as np

    sps = 64
    reg = 127
    bits = []
    for _ in range(127):
        bits.append(reg & 1)
        reg = ((reg << 1) & 127) | (((reg >> 6) ^ (reg >> 5)) & 1)
    bits = np.array(bits, dtype=bool)
    drive = np.repeat(np.where(bits, network.v, -network.v), sps)
    f = np.fft.rfftfreq(len(drive), 1 / (network.bits_per_s * sps))
    lower = max([1e5] + [m["min_hz"] for m in network.models if "min_hz" in m])
    upper = min([float(f[-1])] + [m["max_hz"] for m in network.models if "max_hz" in m])
    if lower >= upper or upper < network.bits_per_s:
        raise ValueError("Model bandwidth too low for the data rate")
    # Sample the frequency response then interpolate onto the harmonics.
    # Endpoint hold below fmin, no invented response above measured bandwidth.
    grid = np.linspace(lower, upper, 513)
    h = np.concatenate([network.transfer(chunk) for chunk in np.array_split(grid, 33)])
    filt = np.interp(f, grid, h, right=0)
    filt[0] = filt[0].real
    filt *= np.exp(-0.5 * (2 * np.pi * f * network.rise / 2.563) ** 2)
    out = np.fft.irfft(np.fft.rfft(drive) * filt)
    if not np.isfinite(out).all():
        raise ValueError("Non-finite waveform")
    # Correlate to find the bit delay. Never relabel bits by received sign.
    corr = np.fft.irfft(np.fft.rfft(out) * np.fft.rfft(drive).conj())
    lag = int(corr.argmax())
    if lag > len(out) // 2:
        lag -= len(out)
    if abs(lag) >= 4 * sps:
        raise ValueError("No plausible PRBS phase alignment")
    rows = np.roll(out, -lag).reshape(-1, sps)
    opening = rows[bits].min(axis=0) - rows[~bits].max(axis=0)
    height = float(opening[sps // 2])
    left = right = sps // 2
    if height > 0:
        while left > 0 and opening[left - 1] > 0:
            left -= 1
        while right < sps and opening[right] > 0:
            right += 1
    metrics = {
        "height_v": round(height, 5),
        "width_ui": (right - left) / sps,
        "alignment_ui": lag / sps,
        "band_hz": [lower, upper],
        "bits": len(bits),
        "samples_per_bit": sps,
    }
    return metrics, np.hstack((rows, np.roll(rows, -1, axis=0)))


def _plot(rows, path):
    # Only numbers from the solver enter the SVG.
    top = max(float(abs(rows).max()) * 1.08, 0.001)
    lines = [
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 640 290">',
        '<rect width="640" height="290" fill="#102332"/>',
        '<path d="M56 136H616M196 16V256M336 16V256M476 16V256" stroke="#516378" stroke-dasharray="3 4"/>',
    ]
    for row in rows:
        pts = " ".join(
            f"{56 + 560 * i / len(row):.2f},{136 - 120 * v / top:.2f}"
            for i, v in enumerate(row)
        )
        lines.append(
            f'<polyline points="{pts}" fill="none" stroke="#40d9c0" stroke-opacity=".16" stroke-width="1.25"/>'
        )
    lines.append(
        '<g fill="#fcfcfc" font-size="12" font-family="sans-serif" text-anchor="middle">'
    )
    for x, y, text in [
        (27, 22, f"+{top:.2f} V"),
        (27, 140, "0 V"),
        (27, 256, f"-{top:.2f} V"),
        (56, 277, "0 UI"),
        (336, 277, "1 UI"),
        (616, 277, "2 UI"),
    ]:
        lines.append(f'<text x="{x}" y="{y}">{text}</text>')
    path.write_text("".join(lines) + "</g></svg>", encoding="utf-8")


def run(root: Path, design, pcb, audit, *, output_dir=None):
    """Simulate the actual board. A screen can fail a requested limit, never certify USB."""
    from autoeda.kicad.audit import kicad_dump, stack_for

    root = Path(root)
    dest = Path(output_dir) if output_dir is not None else root / "out" / "si"
    dest.mkdir(exist_ok=True, parents=True)
    for old in dest.glob("eye-*.svg"):
        old.unlink()
    report = dest / "si.json"
    report.unlink(missing_ok=True)
    digest = hashlib.sha256(pcb.read_bytes()).hexdigest()
    result = {
        "status": "unverified",
        "board_sha256": digest,
        "cases": [],
        "limits": [
            "PRBS7 frequency-domain engineering screen, not a compliance mask or measurement",
            "Lossless lines, odd-mode approximation, ideal references, no cable or package unless modelled",
            "Unmodelled sections use nominal line values. Extrapolation below the first sample uses endpoint hold. "
            "No harmonics above the available bandwidth. Unused switch ports are matched.",
        ],
    }
    try:
        if digest != audit.get("board", {}).get("sha256"):
            raise ValueError("Routing audit does not match PCB")
        import numpy as np

        dump = kicad_dump(pcb)
        if hashlib.sha256(pcb.read_bytes()).hexdigest() != digest:
            raise ValueError("PCB changed during simulation")
        stack = stack_for(design, dump["copper_layers"])
        profiles = {
            net: t["tracks"]
            for p in audit["signals"]["impedance"]
            for net, t in p["traces"].items()
        }
        for index, ch in enumerate(design["routing"]["channels"], 1):
            if not ch.get("orientations"):
                ch = ch | {"orientations": {"default": ch["legs"][0]["from"]}}
            for orientation in ch["orientations"]:
                case = dict(
                    name=ch.get("name") or f"channel{index}",
                    orientation=orientation,
                    status="unverified",
                    speed_mbps=ch.get("speed_mbps"),
                )
                result["cases"].append(case)
                try:
                    net = Network(
                        ch, orientation, stack, profiles, dump, root / "si-models"
                    )
                    metrics, rows = eye(net)
                    stem = f"eye-{len(result['cases']):02d}"
                    _plot(rows, dest / (stem + ".svg"))
                    case.update(
                        metrics=metrics,
                        eye=stem + ".svg",
                        models=net.models,
                        fallback_mm=round(net.unknown, 3),
                        assumptions=net.cfg,
                        source_ohm=net.source,
                        load_ohm=net.load,
                        swing_v=net.v,
                        rise_ps=net.rise * 1e12,
                    )
                    if (
                        metrics["height_v"] <= 0
                        or metrics["height_v"] < _number(net.cfg, "min_eye_v", 0)
                        or metrics["width_ui"] < _number(net.cfg, "min_width_ui", 0)
                    ):
                        case["status"] = result["status"] = "failed"
                        case["reason"] = (
                            "Closed eye or declared engineering limit missed"
                        )
                except (
                    ValueError,
                    OSError,
                    ArithmeticError,
                    np.linalg.LinAlgError,
                ) as exc:
                    case["reason"] = str(exc)
    except (ImportError, OSError, ValueError, RuntimeError, KeyError) as exc:
        result["reason"] = str(exc)
    report.write_text(json.dumps(result, indent=2, allow_nan=False), encoding="utf-8")
    return result
