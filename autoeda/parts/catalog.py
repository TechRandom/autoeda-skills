"""Query the local JLC parts catalogue (jlcparts cache.sqlite3, format source-db-v2).

Tiers, cheapest first for JLC assembly:
  basic      library_type='base'                    no loading fee
  preferred  library_type='expand' and preferred=1  no fee on Economic PCBA
  extended   library_type='expand' and preferred=0  ~$3 per unique part per order
"""

from __future__ import annotations

import os
import sys

import json
import sqlite3
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

# Supply an isolated, refreshed JLC snapshot to the CLI and its stage workers.
DEFAULT_DB = Path(os.environ.get("AUTOEDA_CATALOG_DB") or
                  Path(__file__).resolve().parents[2] / "data" / "jlcparts" / "cache.sqlite3").resolve()

_TIER_RANK = {"basic": 0, "preferred": 1, "extended": 2}


def _tier(library_type: str, preferred: int) -> str:
    if library_type == "base":
        return "basic"
    return "preferred" if preferred else "extended"


def _price_breaks(raw: str) -> list[tuple[int, float]]:
    out = []
    for seg in raw.split(","):
        if ":" not in seg:
            continue
        qty, price = seg.split(":", 1)
        lo = qty.split("-", 1)[0]
        try:
            out.append((int(lo), float(price)))
        except ValueError:
            continue
    return out


@dataclass
class Part:
    lcsc: str
    mpn: str
    manufacturer: str
    package: str
    category: str
    subcategory: str
    tier: str
    stock: int
    unit_price_usd: float | None
    description: str
    datasheet: str
    attributes: dict = field(default_factory=dict)
    price_breaks: list = field(default_factory=list)  # [(from_qty, usd)]
    attrition: dict = field(default_factory=dict)      # JLC buying rules, see autoeda.fab.jlc_order
    fetched_at: str | None = None   # when jlcparts last read this part from JLC (UTC date)
    present: bool = True            # False: JLC no longer lists it

    @property
    def priced(self) -> bool:
        return bool(self.price_breaks) or self.unit_price_usd is not None

    def to_dict(self) -> dict:
        return asdict(self)


def _iso(ts) -> str | None:
    try:
        return datetime.fromtimestamp(int(ts), timezone.utc).date().isoformat() if ts else None
    except (TypeError, ValueError, OSError, OverflowError):
        return None


class Catalog:
    def __init__(self, db_path: Path = DEFAULT_DB):
        if not db_path.exists():
            raise FileNotFoundError(
                f"{db_path} missing. Run: python -m autoeda.parts.fetch_db"
            )
        self.path = db_path
        self._db = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)

    def source(self) -> dict:
        """Where stock and prices come from and how old they are. Every cost and stock figure is
        only as fresh as this, so reports carry it; recheck part, stock and quote before ordering."""
        when = datetime.fromtimestamp(self.path.stat().st_mtime, timezone.utc)
        return {"catalogue": "jlcparts local copy", "path": str(self.path),
                "file_date": when.date().isoformat(),
                "age_days": (datetime.now(timezone.utc) - when).days}

    def close(self) -> None:
        self._db.close()

    _COLS = (
        "lcsc, mfr, manufacturer, package, category, subcategory, library_type, preferred, "
        "stock, price, description, datasheet, attributes, attrition, fetched_at, present"
    )

    def _row(self, r) -> Part:
        (lcsc, mfr, manu, pkg, cat, sub, lib, pref, stock, price, desc, ds, attrs, attr, fetched, present) = r
        try:
            rules = json.loads(attr) if attr else {}
        except json.JSONDecodeError:
            rules = {}
        breaks = _price_breaks(price or "")
        return Part(
            lcsc=f"C{lcsc}",
            mpn=mfr,
            manufacturer=manu,
            package=pkg,
            category=cat,
            subcategory=sub,
            tier=_tier(lib, pref),
            stock=stock,
            unit_price_usd=breaks[0][1] if breaks else None,
            description=desc,
            datasheet=ds,
            attributes=json.loads(attrs) if attrs else {},
            price_breaks=breaks,
            attrition=rules,
            fetched_at=_iso(fetched),
            present=bool(present),
        )

    def get(self, lcsc: str | int) -> Part | None:
        num = int(str(lcsc).lstrip("Cc"))
        r = self._db.execute(
            f"select {self._COLS} from jlc_components where lcsc=?", (num,)
        ).fetchone()
        return self._row(r) if r else None

    def search(
        self,
        text: str | None = None,
        *,
        subcategory: str | None = None,
        package: str | None = None,
        min_stock: int = 100,
        max_tier: str = "extended",
        limit: int = 20,
    ) -> list[Part]:
        """Search in-stock parts, cheapest tier first, then most stock.

        `text` matches MPN, description or attributes (all words must appear).
        `subcategory` and `package` are substring matches.
        """
        where = ["stock >= ?"]
        args: list = [min_stock]
        if max_tier == "basic":
            where.append("library_type = 'base'")
        elif max_tier == "preferred":
            where.append("(library_type = 'base' or preferred = 1)")
        if subcategory:
            where.append("subcategory like ?")
            args.append(f"%{subcategory}%")
        if package:
            where.append("package like ?")
            args.append(f"%{package}%")
        for word in (text or "").split():
            where.append("(mfr like ? or description like ? or attributes like ?)")
            args += [f"%{word}%"] * 3
        sql = (
            f"select {self._COLS} from jlc_components where {' and '.join(where)} "
            "order by case when library_type='base' then 0 when preferred=1 then 1 else 2 end, "
            "stock desc limit ?"
        )
        args.append(limit)
        return [self._row(r) for r in self._db.execute(sql, args)]


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # part descriptions are often Chinese
    import argparse

    ap = argparse.ArgumentParser(description="Search the local JLC parts catalogue")
    ap.add_argument("text", nargs="?")
    ap.add_argument("--lcsc")
    ap.add_argument("--sub")
    ap.add_argument("--pkg")
    ap.add_argument("--tier", default="extended", choices=list(_TIER_RANK))
    ap.add_argument("--min-stock", type=int, default=100)
    ap.add_argument("-n", type=int, default=10)
    a = ap.parse_args()
    cat = Catalog()
    parts = [cat.get(a.lcsc)] if a.lcsc else cat.search(
        a.text, subcategory=a.sub, package=a.pkg, max_tier=a.tier, min_stock=a.min_stock, limit=a.n
    )
    for p in parts:
        if p:
            print(f"{p.lcsc:>9} {p.tier:9} {p.stock:>9} ${p.unit_price_usd or 0:<7.4f} "
                  f"{p.manufacturer[:18]:18} {p.mpn[:24]:24} {p.package[:14]:14} {p.description[:70]}")
