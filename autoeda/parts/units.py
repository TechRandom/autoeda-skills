"""Parse engineering quantities as JLC/LCSC write them: '5.1kΩ', '1uF', '±10%', '600Ω@100MHz', '62.5mW'."""

from __future__ import annotations

import math
import re

_PREFIX = {
    "p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "μ": 1e-6, "m": 1e-3,
    "": 1.0, "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9,
}
_NUM = re.compile(r"^\s*([-+±]?\d+(?:\.\d+)?)\s*([pnuµμmkKMG]?)\s*([A-Za-zΩ%℃]*)")


def parse(text: str | None, unit: str | None = None) -> float | None:
    """Return the first quantity in `text` in base units, or None.

    `unit` (e.g. 'Ω', 'F', 'V', '%') rejects values in a different unit.
    Ratings like '600Ω@100MHz' return the part before '@'. '±5%' returns 0.05.
    """
    if not text:
        return None
    head = text.split("@", 1)[0].split("~", 1)[0]
    m = _NUM.match(head)
    if not m:
        return None
    num, prefix, rest = m.groups()
    value = float(num.lstrip("±+"))
    if rest == "%" or head.strip().endswith("%"):
        return None if unit not in (None, "%") else value / 100.0
    # 'm' alone is milli only when a unit follows ('mΩ'); 'M' is always mega.
    if prefix == "m" and not rest:
        return None if unit else value * 1e-3
    got_unit = rest or ""
    if unit and got_unit and not got_unit.startswith(unit):
        return None
    return value * _PREFIX[prefix]


def close(a: float, b: float, rel: float = 1e-6) -> bool:
    return math.isclose(a, b, rel_tol=rel)


def fmt(value: float, unit: str) -> str:
    """Format 5100 'Ω' -> '5.1kΩ', 1e-6 'F' -> '1uF'."""
    for p, scale in (("G", 1e9), ("M", 1e6), ("k", 1e3), ("", 1.0), ("m", 1e-3),
                     ("u", 1e-6), ("n", 1e-9), ("p", 1e-12)):
        if abs(value) >= scale * 0.999:
            return f"{value / scale:g}{p}{unit}"
    return f"{value:g}{unit}"
