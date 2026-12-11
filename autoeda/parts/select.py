"""Parametric part selection from the local JLC catalogue.

Each finder returns candidates ranked by what they really cost on the order: the quantity JLC
buys for N boards (its loss allowance and minimum buys included) at that quantity's price break,
plus the Extended loading fee; then JLC tier; then stock. Parts without stock for the whole order
are dropped. Values are compared numerically, so a search for 1 kΩ never returns 5.1 kΩ or 51 kΩ.

    uv run python -m autoeda.parts.select resistor 5.1k --pkg 0603
    uv run python -m autoeda.parts.select capacitor 1u --pkg 0603 --vmin 16
    uv run python -m autoeda.parts.select resistor 10k --qty 4 --boards 10
"""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass

from autoeda.fab.jlc_order import PCBA_MIN_BOARDS, order_line
from autoeda.parts.catalog import Catalog, Part
from autoeda.parts.units import close, parse

_TIER = {"basic": 0, "preferred": 1, "extended": 2}

SUB_RESISTOR = "Chip Resistor - Surface Mount"
SUB_MLCC = "Multilayer Ceramic Capacitors MLCC - SMD/SMT"
SUB_LED = "LED Indication - Discrete"
SUB_LDO = "Voltage Regulators - Linear, Low Drop Out (LDO) Regulators"

# Package names in the JLC catalogue for common imperial chip sizes.
PACKAGES = {"0201": "0201", "0402": "0402", "0603": "0603", "0805": "0805", "1206": "1206"}


@dataclass
class Need:
    """How many of a part the order consumes: per board, times the boards JLC assembles."""
    qty_per_board: int = 1
    boards: int = PCBA_MIN_BOARDS

    @property
    def total(self) -> int:
        """Lower bound before JLC's per-part loss allowance and minimum buys (a stock pre-filter)."""
        return self.qty_per_board * self.boards


def _rank(parts: list[Part], need: Need) -> list[Part]:
    """Priced parts by real order cost, tier, stock. A part without a price would count $0 and come
    first, so unpriced ones are not cost-ranked at all: they follow, by tier and stock."""
    lines = {p.lcsc: order_line(p, need.qty_per_board, need.boards) for p in parts}
    ok = [p for p in parts if lines[p.lcsc].in_stock]
    priced = [p for p in ok if lines[p.lcsc].priced]
    unpriced = [p for p in ok if not lines[p.lcsc].priced]
    return (sorted(priced, key=lambda p: (round(lines[p.lcsc].total_usd, 2), _TIER[p.tier], -min(p.stock, 10**6)))
            + sorted(unpriced, key=lambda p: (_TIER[p.tier], -min(p.stock, 10**6))))


def _pool(cat: Catalog, sub: str, package: str | None, need: Need, limit: int = 50000) -> list[Part]:
    return cat.search(None, subcategory=sub, package=package, min_stock=need.total, limit=limit)


def resistor(cat: Catalog, ohms: float, package: str = "0603", tol_max: float = 0.01,
             power_min_w: float = 0.0, need: Need = Need()) -> list[Part]:
    out = []
    for p in _pool(cat, SUB_RESISTOR, package, need):
        r = parse(p.attributes.get("Resistance"), "Ω")
        tol = parse(p.attributes.get("Tolerance"), "%")
        pw = parse(p.attributes.get("Power(Watts)"), "W") or 0.0
        if r is not None and close(r, ohms) and (tol is None or tol <= tol_max + 1e-12) and pw >= power_min_w:
            out.append(p)
    return _rank(out, need)


def capacitor(cat: Catalog, farads: float, package: str = "0603", v_min: float = 10.0,
              dielectrics: tuple[str, ...] = ("X7R", "X5R", "C0G", "NP0"), need: Need = Need()) -> list[Part]:
    out = []
    for p in _pool(cat, SUB_MLCC, package, need):
        c = parse(p.attributes.get("Capacitance"), "F")
        v = parse(p.attributes.get("Voltage Rating"), "V")
        d = p.attributes.get("Temperature Coefficient", "")
        if c is not None and close(c, farads) and v is not None and v >= v_min and \
                any(x in d for x in dielectrics):
            out.append(p)
    return _rank(out, need)


def led(cat: Catalog, color: str, package: str = "0603", need: Need = Need()) -> list[Part]:
    out = [p for p in _pool(cat, SUB_LED, package, need)
           if color.lower() in p.attributes.get("Illumination Color", "").lower()]
    return _rank(out, need)


def ldo(cat: Catalog, vout: float, iout_min: float, vin_max_min: float, need: Need = Need()) -> list[Part]:
    out = []
    for p in _pool(cat, SUB_LDO, None, need):
        vo = parse(p.attributes.get("Output Voltage"), "V")
        io = parse(p.attributes.get("Output Current"), "A")
        vi = parse(p.attributes.get("Voltage - Supply"), "V")
        if vo is not None and close(vo, vout, 1e-3) and io is not None and io >= iout_min and \
                vi is not None and vi >= vin_max_min:
            out.append(p)
    return _rank(out, need)


def _summary(p: Part, need: Need) -> dict:
    o = order_line(p, need.qty_per_board, need.boards)
    return {"lcsc": p.lcsc, "tier": p.tier, "stock": p.stock, "mpn": p.mpn,
            "manufacturer": p.manufacturer, "package": p.package,
            "catalogue_date": getattr(p, "fetched_at", None),
            "order": {"boards": need.boards, "buy": o.buy, "unit_usd": o.unit_usd,
                      "parts_usd": round(o.parts_usd, 3) if o.priced else None, "fee_usd": o.fee_usd,
                      "total_usd": round(o.total_usd, 3) if o.priced else None, "priced": o.priced}}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("kind", choices=["resistor", "capacitor", "led", "ldo"])
    ap.add_argument("value", help="e.g. 5.1k, 1u, red, 3.3")
    ap.add_argument("--pkg", default="0603")
    ap.add_argument("--vmin", type=float, default=10.0)
    ap.add_argument("--imin", type=float, default=0.1)
    ap.add_argument("-n", type=int, default=5)
    ap.add_argument("--qty", type=int, default=1, help="how many of this part per board")
    ap.add_argument("--boards", type=int, default=PCBA_MIN_BOARDS,
                    help=f"boards in the order (JLC PCBA minimum {PCBA_MIN_BOARDS})")
    a = ap.parse_args()
    need = Need(a.qty, max(a.boards, PCBA_MIN_BOARDS))
    cat = Catalog()
    if a.kind == "resistor":
        res = resistor(cat, parse(a.value + "Ω", "Ω"), a.pkg, need=need)
    elif a.kind == "capacitor":
        res = capacitor(cat, parse(a.value + "F", "F"), a.pkg, a.vmin, need=need)
    elif a.kind == "led":
        res = led(cat, a.value, a.pkg, need=need)
    else:
        res = ldo(cat, float(a.value), a.imin, a.vmin, need=need)
    print(json.dumps([_summary(p, need) for p in res[: a.n]], indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
