"""Track impedance on an outer layer over a ground plane (microstrip), from the stack-up.

    uv run python -m autoeda.checks.impedance 0.36 0.15          # width and gap in mm, JLC 4-layer 7628
    uv run python -m autoeda.checks.impedance --pair 90          # width for a pair the router lays loosely

Formulas: IPC-2141 surface microstrip, Z0 = 87 / sqrt(er + 1.41) x ln(5.98 h / (0.8 w + t)), good for
w/h between 0.1 and 2; edge-coupled pair, Zdiff = 2 Z0 (1 - 0.48 exp(-0.96 s / h)). They are within a
few percent of a field solver in that range, which is what a 15 % USB tolerance needs; a board sold
with an impedance guarantee is checked against the fabricator's own calculator at the order.

Stack-ups are the fabricator's published figures. JLC04161H-7628 (4 layers, 1.6 mm): top copper
0.035 mm on 0.2104 mm of 7628 prepreg, dielectric constant 4.4, over the first inner layer.
JLC06161H-3313 (6 layers, 1.6 mm): 0.035 mm on 0.0994 mm of 3313 prepreg, 4.1, then a 0.55 mm core,
0.1088 mm of 2116, a 0.55 mm core and 0.0994 mm of 3313 again (jlcpcb.com/impedance, read 2026-11-16).
"""

from __future__ import annotations

import json
import math
import sys

STACKS = {
    "JLC04161H-7628": {"h_mm": 0.2104, "er": 4.4, "t_mm": 0.035,
                       "source": "JLCPCB impedance stack-up JLC04161H-7628: L1 to L2 prepreg 7628, 0.2104 mm, Dk 4.4"},
    # Four layers on thin prepreg: the same top geometry as the six-layer build, so a 90 ohm pair is
    # 0.16 mm wide, not 0.34. (jlcpcb.com/impedance, read 2026-11-16: top copper 0.035 mm, prepreg
    # 3313 0.0994 mm, core 1.265 mm, inner copper 0.0152 mm; Dk of 3313 prepreg 4.1. The page gives
    # no price for any build: whether this one costs more than 7628 shows in JLC's quote.)
    "JLC04161H-3313": {"h_mm": 0.0994, "er": 4.1, "t_mm": 0.035,
                       "source": "JLCPCB impedance stack-up JLC04161H-3313: L1 to L2 prepreg 3313, 0.0994 mm, Dk 4.1"},
    "JLC06161H-3313": {"h_mm": 0.0994, "er": 4.1, "t_mm": 0.035,
                       "source": "JLCPCB impedance stack-up JLC06161H-3313: L1 to L2 prepreg 3313, 0.0994 mm, Dk 4.1"},
}


def microstrip(w_mm: float, stack: str = "JLC04161H-7628") -> float:
    s = STACKS[stack]
    return 87.0 / math.sqrt(s["er"] + 1.41) * math.log(5.98 * s["h_mm"] / (0.8 * w_mm + s["t_mm"]))


def pair(w_mm: float, gap_mm: float, stack: str = "JLC04161H-7628") -> float:
    s = STACKS[stack]
    return 2.0 * microstrip(w_mm, stack) * (1.0 - 0.48 * math.exp(-0.96 * gap_mm / s["h_mm"]))


def loose_pair_width(target: float = 90.0, tolerance: float = 0.15, gap_mm: float = 0.15,
                     stack: str = "JLC04161H-7628") -> dict:
    """Track width for a pair the router does not keep together: side by side at `gap_mm` the pair
    reads low, far apart it reads 2 x Z0. The width is the one that centres both ends in the
    tolerance band; `ok` says whether both are inside it."""
    best = None
    for k in range(9, 80):  # from JLC's narrowest multilayer track
        w = k / 100.0
        lo, hi = pair(w, gap_mm, stack), 2.0 * microstrip(w, stack)
        worst = max(abs(lo - target), abs(hi - target))
        if best is None or worst < best[0]:
            best = (worst, w, lo, hi)
    worst, w, lo, hi = best
    return {"width_mm": w, "gap_mm": gap_mm, "together_ohm": round(lo, 1), "apart_ohm": round(hi, 1),
            "single_ohm": round(microstrip(w, stack), 1), "target_ohm": target,
            "ok": worst <= target * tolerance, "stack": stack, "source": STACKS[stack]["source"]}


if __name__ == "__main__":
    a = sys.argv[1:]
    if a and a[0] == "--pair":
        print(json.dumps(loose_pair_width(float(a[1]) if len(a) > 1 else 90.0), indent=2))
    else:
        w, g = float(a[0]), float(a[1]) if len(a) > 1 else 0.15
        print(json.dumps({"width_mm": w, "gap_mm": g, "single_ohm": round(microstrip(w), 1), "pair_ohm": round(pair(w, g), 1)}, indent=2))
