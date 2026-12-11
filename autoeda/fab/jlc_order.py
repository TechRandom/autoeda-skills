"""What a JLC PCBA order of N boards actually buys and costs, part by part.

JLC assembles at least PCBA_MIN_BOARDS boards, and buys parts by its own per-part rules, which the
catalogue carries in the `attrition` field:
  lossNumber        extra parts added for loss during assembly (e.g. 10 for a 0603 resistor)
  leastNumber       smallest quantity JLC will buy of that part (e.g. 20)
  leastPatchNumber  smallest quantity it will place
  minPurchaseNum    supplier minimum
So one 0603 resistor per board on a 5-board order costs 20 resistors, not 5. Prices come from the
part's price breaks at the quantity actually bought. Extended parts add a loading fee per unique part.

A part the catalogue gives no price for is an unpriced line: it counts $0 in `parts_usd` (so sums
stay numbers), but `priced` is False, `order_summary` lists it under `unpriced` and says the total
is incomplete, and `autoeda.parts.select` never ranks it by cost.

Not included: PCB fabrication, assembly setup, stencil, and per-joint fees (JLC quotes those).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass

PCBA_MIN_BOARDS = 5         # JLC PCBA minimum assembled quantity (project default)
EXTENDED_FEE_USD = 3.0      # loading fee per unique Extended part, per order
FEE_TIERS = ("extended",)   # Basic and Preferred parts carry no loading fee
EXCLUDES = "PCB fabrication, assembly setup, stencil and per-joint fees"


@dataclass
class OrderLine:
    lcsc: str
    tier: str
    qty_per_board: int
    boards: int
    needed: int          # qty_per_board * boards + JLC's loss allowance
    buy: int             # what JLC actually buys after its minimums
    unit_usd: float | None
    parts_usd: float     # 0 when unpriced: read `priced` before trusting it
    fee_usd: float
    stock: int
    priced: bool = True  # False: the catalogue has no price for this part

    @property
    def total_usd(self) -> float:
        return self.parts_usd + self.fee_usd

    @property
    def in_stock(self) -> bool:
        return self.stock >= self.buy

    def to_dict(self) -> dict:
        return asdict(self) | {"total_usd": round(self.total_usd, 4) if self.priced else None}


def unit_price(breaks: list[tuple[int, float]], qty: int) -> float | None:
    """Price per part at `qty`, from (from-quantity, price) breaks."""
    price = None
    for lo, p in sorted(breaks):
        if qty >= lo or price is None:
            price = p
    return price


def order_line(part, qty_per_board: int, boards: int = PCBA_MIN_BOARDS) -> OrderLine:
    """`part` is an autoeda.parts.catalog.Part."""
    a = getattr(part, "attrition", None) or {}
    needed = qty_per_board * boards + int(a.get("lossNumber") or 0)
    buy = max(needed, int(a.get("leastNumber") or 0), int(a.get("leastPatchNumber") or 0),
              int(a.get("minPurchaseNum") or 0))
    breaks = getattr(part, "price_breaks", None)
    unit = unit_price(breaks, buy) if breaks else getattr(part, "unit_price_usd", None)
    return OrderLine(
        lcsc=part.lcsc, tier=part.tier, qty_per_board=qty_per_board, boards=boards, needed=needed,
        buy=buy, unit_usd=unit, parts_usd=round(buy * (unit or 0.0), 4),
        fee_usd=EXTENDED_FEE_USD if part.tier in FEE_TIERS else 0.0, stock=part.stock,
        priced=unit is not None,
    )


def order_summary(lines: list[OrderLine], boards: int, not_costed: list[str] | None = None) -> dict:
    """Totals over the priced lines. `complete` is False when a line has no price or a part could
    not be costed at all (`not_costed`: refs or keys without a catalogue entry); the total is then
    a lower bound, never a quote."""
    parts = sum(x.parts_usd for x in lines)
    fees = sum(x.fee_usd for x in lines)
    unpriced = sorted(x.lcsc for x in lines if not getattr(x, "priced", True))
    missing = sorted(not_costed or [])
    return {
        "boards": boards,
        "bom_lines": len(lines),
        "parts_usd": round(parts, 2),
        "extended_fees_usd": round(fees, 2),
        "total_usd": round(parts + fees, 2),
        "per_board_usd": round((parts + fees) / boards, 2) if boards else None,
        "unpriced": unpriced,
        "not_costed": missing,
        "complete": not unpriced and not missing,
        "excludes": EXCLUDES,
    }
