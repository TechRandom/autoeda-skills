"""Check a supplier quote and the files given to the supplier against the exact revision, offline.

    supplier.run(board, quote, baseline=previous_quote) -> report dict

`board` is a board folder or a staged run folder holding `design.json`. A board folder with an
`accepted.json` resolves to its accepted run; otherwise the package is read from `out/release/`.
`quote` is a JSON snapshot the user captured from the supplier (schema `autoeda.supplier-quote/1`,
documented in docs/supplier.md). Nothing here contacts a supplier, uploads, confirms or pays.

The report says `"status"`:

* `failed`: the quote or the supplier files disagree with the fitted design or the original
  package: a fitted line omitted, left unselected, a wrong part or quantity, an undeclared or
  doubly applied placement change, a footprint changed under the same reference, an unexplained
  Gerber archive member change, an original package file changed since export.
* `unverified`: nothing disagrees, but some evidence is missing or not current: cached stock, a
  missing price, costs whose exclusions are not stated, no revision binding, no supplier file set,
  a baseline with a different basis so its price change cannot be read as one.
* `passed`: every fitted line, quantity, file and adjustment matched, and every stock and price
  figure is a live supplier figure for the stated basis.

None of these is approval to order: `authorization.order_approved` is always false.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import zipfile
from pathlib import Path

from autoeda.fab import release_check as rc
from autoeda.fab.jlc_order import PCBA_MIN_BOARDS

SCHEMA = "autoeda.supplier-quote/1"
REPORT_SCHEMA = "autoeda.quote-diff/1"
POS_TOL_MM = 0.001
ROT_TOL_DEG = 0.01
MONEY_TOL = 0.005
# Fields of the quote basis that must agree for two quotes' prices to be compared.
BASIS_KEYS = ("boards", "pcb_qty", "layers", "thickness_mm", "assembly_sides", "finish", "process_tier",
              "via_option", "review_options", "currency")
REQUIRED_BASIS = ("boards", "layers", "assembly_sides", "finish", "currency")
COST_KEYS = ("pcb", "assembly", "setup", "stencil", "components", "extended_fees", "handling", "shipping",
             "tax", "customs", "discount", "other")
STOCK_OK = ("live", "account")            # supplier-reported at capture time
STOCK_BASES = ("live", "account", "cached", "preorder")
ZIP_CHANGES = ("added", "removed", "modified", "renamed")
NOT_AUTHORIZED = ("A matched quote is evidence for the order review, not approval to order. Supplier "
                  "preview, confirmation, upload and payment stay with the user.")
_CPL_ALIASES = {"designator": "ref", "ref": "ref", "mid x": "x", "posx": "x", "pos x": "x", "mid y": "y",
                "posy": "y", "pos y": "y", "layer": "layer", "side": "layer", "rotation": "rot", "rot": "rot"}


class QuoteError(ValueError):
    """The quote file cannot be read as a supplier-quote snapshot at all."""


class _Findings:
    def __init__(self):
        self.failed: list[str] = []
        self.unverified: list[str] = []
        self.notes: list[str] = []

    def fail(self, area: str, msg: str):
        self.failed.append(f"{area}: {msg}")

    def unknown(self, area: str, msg: str):
        self.unverified.append(f"{area}: {msg}")

    def note(self, area: str, msg: str):
        self.notes.append(f"{area}: {msg}")


# ---------------------------------------------------------------------------------------------
# inputs

def _sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha(path: Path) -> str:
    return _sha_bytes(path.read_bytes())


def load_quote(path: Path) -> dict:
    """Read and shape-check a quote snapshot. Raises QuoteError when it is not one."""
    path = Path(path)
    try:
        q = json.loads(path.read_bytes())
    except (OSError, ValueError) as exc:
        raise QuoteError(f"{path}: cannot read the quote: {exc}") from exc
    if not isinstance(q, dict) or q.get("schema") != SCHEMA:
        found = q.get("schema") if isinstance(q, dict) else None
        raise QuoteError(f"{path}: not a {SCHEMA} snapshot (schema {found!r})")
    if not isinstance(q.get("basis"), dict):
        raise QuoteError(f"{path}: 'basis' must be an object")
    if not isinstance(q.get("lines"), list) or not all(isinstance(x, dict) for x in q["lines"]):
        raise QuoteError(f"{path}: 'lines' must be a list of objects")
    for key in ("costs", "package", "bound_to"):
        if key in q and not isinstance(q[key], dict):
            raise QuoteError(f"{path}: '{key}' must be an object")
    return q


def locate(board: Path) -> dict:
    """Which design.json and release folder a BOARD argument means."""
    board = Path(board)
    if not (board / "design.json").is_file():
        raise FileNotFoundError(f"{board}: no design.json")
    run = None
    accepted = board / "accepted.json"
    if accepted.is_file() and not (board / "manifest.json").is_file():
        rid = json.loads(accepted.read_bytes()).get("run")
        if rid:
            from autoeda.project import run_dir
            candidate = run_dir(board, rid)
            if not (candidate / "design.json").is_file():
                raise FileNotFoundError(f"Accepted run {rid} is missing its design")
            run = candidate
    root = run or board
    release_dir = root / "out" / "release"
    return {"root": root, "design": root / "design.json", "run": run.name if run else None,
            "release_dir": release_dir if (release_dir / "release.json").is_file() else None}


def fitted_parts(design: dict) -> dict[str, dict]:
    return {p["ref"]: p for p in design.get("parts", []) if rc.fitted(p) and p.get("ref")}


def _num(v):
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v) if math.isfinite(v) else None
    try:
        number = float(str(v).strip().lower().removesuffix("mm").strip())
        return number if math.isfinite(number) else None
    except ValueError:
        return None


def _refs(line: dict) -> list[str]:
    d = line.get("designators", [])
    if isinstance(d, str):
        d = d.split(",")
    return [str(r).strip() for r in d if str(r).strip()]


# ---------------------------------------------------------------------------------------------
# quote against the design

def check_basis(design: dict, q: dict, f: _Findings) -> dict:
    basis = q["basis"]
    for key in REQUIRED_BASIS:
        if basis.get(key) in (None, ""):
            f.unknown("basis", f"the quote does not state {key}")
    planned = max(int(design.get("build", {}).get("boards", PCBA_MIN_BOARDS)), PCBA_MIN_BOARDS)
    boards = basis.get("boards")
    for key in ("boards", "pcb_qty", "layers"):
        if key in basis and (type(basis[key]) is not int or basis[key] < 1):
            f.fail("basis", f"{key} must be a positive integer")
    if "thickness_mm" in basis and (_num(basis["thickness_mm"]) or 0) <= 0:
        f.fail("basis", "thickness_mm must be a positive measurement")
    if isinstance(boards, int) and boards != planned:
        f.unknown("basis", f"quote is for {boards} boards; the package's stock and cost were checked for "
                           f"{planned}")
    if isinstance(boards, int) and boards < PCBA_MIN_BOARDS:
        f.fail("basis", f"{boards} assembled boards is below the PCBA minimum of {PCBA_MIN_BOARDS}")
    layers = design.get("board", {}).get("copper_layers")
    if _num(basis.get("layers")) is not None and layers is not None and _num(basis["layers"]) != float(layers):
        f.fail("basis", f"quote is for {basis['layers']} layers, the design has {layers}")
    thick = design.get("board", {}).get("thickness_mm")
    if _num(basis.get("thickness_mm")) is not None and thick is not None \
            and abs(_num(basis["thickness_mm"]) - float(thick)) > 1e-6:
        f.fail("basis", f"quote is for {basis['thickness_mm']} mm board, the design has {thick} mm")
    sides = sorted({p.get("side", "top") for p in fitted_parts(design).values()})
    need = "both" if sides == ["bottom", "top"] else (sides[0] if sides else "top")
    got = basis.get("assembly_sides")
    if got and got != need:
        if need == "both" or (got != "both" and got != need):
            f.fail("basis", f"quote assembles {got}, fitted parts are on {need}")
        else:
            f.note("basis", f"quote assembles both sides, fitted parts are only on {need}")
    return {"planned_boards": planned, "fitted_sides": need, **{k: basis.get(k) for k in BASIS_KEYS}}


def check_lines(design: dict, q: dict, f: _Findings) -> dict:
    """Every fitted reference on exactly one selected line, with the right part and quantity."""
    parts = fitted_parts(design)
    every = {p.get("ref"): p for p in design.get("parts", [])}
    _, problems = rc.bom_groups(design)
    for p in problems:
        f.fail("design", p)
    boards = q["basis"].get("boards") if isinstance(q["basis"].get("boards"), int) else None
    seen: dict[str, int] = {}
    out = {"fitted_refs": len(parts), "quote_lines": len(q["lines"]), "missing": [], "unselected": [],
           "wrong_part": [], "quantity": [], "extra": [], "dnp": [], "duplicate": []}
    for i, line in enumerate(q["lines"]):
        refs = _refs(line)
        tag = line.get("lcsc") or line.get("mpn") or f"line {i + 1}"
        if not refs:
            f.fail("bom", f"{tag}: quote line names no designators")
            out["extra"].append(tag)
            continue
        if "selected" not in line:
            f.unknown("bom", f"{tag}: selection not recorded")
        elif type(line["selected"]) is not bool:
            f.fail("bom", f"{tag}: selected must be true or false")
        selected = line.get("selected", True) is True
        qty = line.get("qty_per_board")
        for ref in refs:
            if ref in seen:
                out["duplicate"].append(ref)
                f.fail("bom", f"{ref}: on quote lines {seen[ref] + 1} and {i + 1}")
            seen[ref] = i
            part = parts.get(ref)
            if part is None:
                if ref in every:
                    out["dnp"].append(ref)
                    f.fail("bom", f"{ref}: DNP in the design but quoted on {tag}")
                else:
                    out["extra"].append(ref)
                    f.fail("bom", f"{ref}: quoted on {tag} but not in the design")
                continue
            if not selected or qty == 0:
                out["unselected"].append(ref)
                continue
            wrong = [k for k in ("lcsc", "mpn") if part.get(k) and line.get(k) and part[k] != line[k]]
            if part.get("lcsc") and not line.get("lcsc"):
                wrong.append("lcsc")
            if wrong:
                out["wrong_part"].append(ref)
                f.fail("bom", f"{ref}: quote {', '.join(f'{k} {line.get(k)!r}' for k in wrong)}, design "
                              f"{', '.join(f'{k} {part.get(k)!r}' for k in wrong)}")
        if selected and qty != 0:
            fitted_here = [r for r in refs if r in parts]
            if type(qty) is not int or qty != len(fitted_here):
                out["quantity"].append(tag)
                f.fail("bom", f"{tag}: quote quantity per board {qty!r}, design fits {len(fitted_here)} "
                              f"({', '.join(fitted_here)})")
            order_qty = line.get("order_qty")
            if "order_qty" in line and type(order_qty) is not int:
                f.fail("bom", f"{tag}: order_qty must be a whole number")
            if isinstance(order_qty, int) and boards and isinstance(qty, int) and order_qty < qty * boards:
                out["quantity"].append(tag)
                f.fail("bom", f"{tag}: orders {order_qty}, needs at least {qty * boards} for {boards} boards")
    if out["unselected"]:
        f.fail("bom", "the supplier left these fitted references unselected or at zero quantity, so they "
                      f"will not be placed: {', '.join(sorted(out['unselected']))}")
    out["missing"] = sorted(set(parts) - set(seen))
    if out["missing"]:
        f.fail("bom", f"fitted but on no quote line: {', '.join(out['missing'])}")
    return out


def check_stock(q: dict, f: _Findings) -> dict:
    by_basis: dict[str, list[str]] = {b: [] for b in STOCK_BASES}
    by_basis["unknown"] = []
    short = []
    boards = q["basis"].get("boards") if isinstance(q["basis"].get("boards"), int) else None
    default = q.get("stock_basis")
    for i, line in enumerate(q["lines"]):
        if line.get("selected", True) is False or not _refs(line):
            continue
        tag = line.get("lcsc") or line.get("mpn") or f"line {i + 1}"
        basis = line.get("stock_basis", default)
        by_basis[basis if basis in STOCK_BASES else "unknown"].append(tag)
        need = line.get("order_qty")
        if not isinstance(need, int) and isinstance(line.get("qty_per_board"), int) and boards:
            need = line["qty_per_board"] * boards
        stock = line.get("stock")
        if isinstance(stock, int) and isinstance(need, int) and stock < need:
            short.append(tag)
            (f.fail if basis in STOCK_OK else f.unknown)(
                "stock", f"{tag}: {basis or 'unstated'} stock {stock} < {need} needed")
        elif type(stock) is not int:
            f.unknown("stock", f"{tag}: no stock figure")
    for basis in ("cached", "preorder", "unknown"):
        if by_basis[basis]:
            f.unknown("stock", f"{basis} availability, not a live supplier figure: {', '.join(by_basis[basis])}")
    if by_basis["account"]:
        f.note("stock", f"supplied from account inventory: {', '.join(by_basis['account'])}")
    return {"by_basis": {k: v for k, v in by_basis.items() if v}, "short": short, "captured": q.get("captured")}


def check_costs(q: dict, f: _Findings) -> dict:
    costs = q.get("costs") or {}
    excluded = q.get("excluded")
    unknown_keys = sorted(set(costs) - set(COST_KEYS) - {"total"})
    if unknown_keys:
        f.note("cost", f"cost items not modelled, counted in the sum: {', '.join(unknown_keys)}")
    if not isinstance(excluded, list):
        f.unknown("cost", "the quote does not say which costs are excluded (shipping, tax, customs...)")
        excluded = []
    included = {k: v for k, v in costs.items() if k != "total" and k not in excluded}
    bad = [k for k, v in included.items() if _num(v) is None]
    if bad:
        f.unknown("cost", f"unreadable or missing amounts: {', '.join(bad)}")
    total = _num(costs.get("total"))
    listed = round(sum(_num(v) or 0.0 for v in included.values()), 2)
    if total is None:
        f.unknown("cost", "no quote total")
    elif not bad and abs(total - listed) > MONEY_TOL:
        f.unknown("cost", f"listed items sum to {listed:.2f}, the quote total is {total:.2f}")
    unpriced, ext_sum, tiers = [], 0.0, {}
    for i, line in enumerate(q["lines"]):
        if line.get("selected", True) is False or not _refs(line):
            continue
        tag = line.get("lcsc") or line.get("mpn") or f"line {i + 1}"
        tiers.setdefault(line.get("tier") or "unstated", []).append(tag)
        ext = _num(line.get("ext_price"))
        if ext is None and _num(line.get("unit_price")) is not None and isinstance(line.get("order_qty"), int):
            ext = _num(line["unit_price"]) * line["order_qty"]
        if ext is None:
            unpriced.append(tag)
        else:
            ext_sum += ext
    if unpriced:
        f.unknown("cost", f"no price on selected lines: {', '.join(unpriced)}")
    comp = _num(costs.get("components"))
    if comp is not None and not unpriced and abs(comp - ext_sum) > max(MONEY_TOL, 0.01 * len(q["lines"])):
        f.note("cost", f"line prices sum to {ext_sum:.2f}, the components cost is {comp:.2f}")
    if "unstated" in tiers:
        f.note("cost", f"no part tier stated (loading fees unknown): {', '.join(tiers['unstated'])}")
    return {"currency": q["basis"].get("currency"), "items": costs, "excluded": excluded,
            "listed_total": listed, "total": total, "line_total": round(ext_sum, 4), "unpriced": unpriced,
            "tiers": {k: len(v) for k, v in tiers.items()}}


def compare_cached(release: dict | None, q: dict, f: _Findings) -> dict | None:
    """The quote's live figures beside the local catalogue snapshot the package was costed from."""
    if not release or not (release.get("order") or {}).get("lines"):
        return None
    cached = {x["lcsc"]: x for x in release["order"]["lines"] if x.get("lcsc")}
    changes = []
    for line in q["lines"]:
        c = cached.get(line.get("lcsc"))
        if c is None or line.get("selected", True) is False:
            continue
        row = {"lcsc": line["lcsc"]}
        for mine, theirs in (("unit_price", "unit_usd"), ("stock", "stock"), ("tier", "tier")):
            if line.get(mine) is not None and c.get(theirs) is not None and line[mine] != c[theirs]:
                row[mine] = {"cached": c[theirs], "quote": line[mine]}
        if len(row) > 1:
            changes.append(row)
            if "tier" in row:
                f.note("cached", f"{line['lcsc']}: tier {row['tier']['cached']} in the catalogue snapshot, "
                                 f"{row['tier']['quote']} in the quote (changes the loading fee)")
    return {"snapshot_date": release.get("date"), "currency": "USD", "changes": changes}


# ---------------------------------------------------------------------------------------------
# the original package and the files given to the supplier

def check_release(where: dict, design_bytes: bytes, release: dict | None, q: dict, f: _Findings) -> dict:
    out = {"release_dir": str(where["release_dir"]) if where["release_dir"] else None, "run": where["run"],
           "status": release.get("status") if release else None, "original_intact": None}
    design_sha = _sha_bytes(design_bytes)
    bound = q.get("bound_to") or {}
    if not bound.get("design_sha256") or not bound.get("board_sha256"):
        f.unknown("revision", "the quote must name both the design and board hashes")
    if bound.get("design_sha256") and bound["design_sha256"] != design_sha:
        f.fail("revision", "the quote is bound to a different design.json")
    if release is None:
        f.unknown("package", "no release package found, so the supplier files cannot be checked")
        return out
    if release.get("status") != "candidate":
        f.unknown("package", f"release status is {release.get('status')!r}, not a candidate")
    if not release.get("design_sha256") or not release.get("board_sha256"):
        f.unknown("revision", "the original release lacks design or board identity")
    pcb = where["root"] / "out" / (json.loads(design_bytes)["name"] + ".kicad_pcb")
    if pcb.is_file() and release.get("board_sha256") and _sha(pcb) != release["board_sha256"]:
        f.fail("revision", "routed PCB differs from the release")
    if release.get("design_sha256") and release["design_sha256"] != design_sha:
        f.fail("package", "the release package was built from a different design.json")
    if bound.get("board_sha256") and bound["board_sha256"] != release.get("board_sha256"):
        f.fail("revision", "the quote is bound to a different board than the release package")
    intact = True
    for name, entry in (release.get("file_hashes") or {}).items():
        p = where["release_dir"] / name
        if not p.is_file():
            intact = False
            f.fail("package", f"original {name} is missing from the release folder")
        elif _sha(p) != entry.get("sha256"):
            intact = False
            f.fail("package", f"original {name} changed since export; restore the untouched original")
    out["original_intact"] = intact
    return out


def _release_file(where: dict, release: dict | None, suffix: str) -> Path | None:
    if not release or not where["release_dir"]:
        return None
    names = [n for n in (release.get("file_hashes") or {}) if n.endswith(suffix)]
    return where["release_dir"] / names[0] if len(names) == 1 else None


def _package_file(qpath: Path, entry) -> tuple[Path | None, str | None]:
    if entry is None:
        return None, None
    if isinstance(entry, str):
        entry = {"path": entry}
    p = Path(entry.get("path", ""))
    return (p if p.is_absolute() else qpath.parent / p), entry.get("sha256")


def check_zip(original: Path, uploaded: Path, declared: list, f: _Findings, *, recorded: dict | None = None) -> dict:
    """Compare archive members by name and bytes; every difference must be declared."""
    def members(path: Path) -> dict[str, str] | None:
        try:
            with zipfile.ZipFile(path) as z:
                if len(z.namelist()) != len(set(z.namelist())):
                    f.fail("files", f"{path.name}: duplicate member names")
                    return None
                bad = z.testzip()
                if bad:
                    f.fail("files", f"{path.name}: member {bad} is corrupt")
                return {n: _sha_bytes(z.read(n)) for n in z.namelist() if not n.endswith("/")}
        except (OSError, zipfile.BadZipFile) as exc:
            f.fail("files", f"{path.name}: {exc}")
            return None
    a, b = members(original), members(uploaded)
    out = {"original": original.name, "uploaded": uploaded.name, "added": [], "removed": [], "modified": [],
           "renamed": [], "explained": [], "unexplained": []}
    if a is None or b is None:
        return out
    if recorded:
        drift = sorted(n for n, e in recorded.items() if a.get(n) != e.get("sha256"))
        if drift:
            f.fail("files", f"{original.name} does not hold the exported Gerbers recorded in release.json: "
                            f"{', '.join(drift)}")
    removed = {n: h for n, h in a.items() if n not in b}
    added = {n: h for n, h in b.items() if n not in a}
    for n, h in list(added.items()):
        same = [r for r, rh in removed.items() if rh == h]
        if same:
            out["renamed"].append({"from": same[0], "to": n})
            removed.pop(same[0])
            added.pop(n)
    out["added"], out["removed"] = sorted(added), sorted(removed)
    out["modified"] = sorted(n for n in a if n in b and a[n] != b[n])
    observed = ({("added", n) for n in out["added"]} | {("removed", n) for n in out["removed"]}
                | {("modified", n) for n in out["modified"]} | {("renamed", r["to"]) for r in out["renamed"]})
    declared_keys = set()
    for d in declared or []:
        change, member = d.get("change"), d.get("member")
        if change not in ZIP_CHANGES or not member:
            f.fail("files", f"unreadable archive change declaration {d!r}")
            continue
        if not d.get("reason"):
            f.fail("files", f"{member}: archive change declared without a reason")
        key = (change, member)
        declared_keys.add(key)
        if key not in observed:
            f.fail("files", f"{member}: declared {change} in the archive, but that is not what changed")
            continue
        if change in ("added", "modified") and d.get("sha256") and d["sha256"] != b.get(member):
            f.fail("files", f"{member}: archive member does not match the declared hash")
        if change == "renamed" and d.get("from") and {"from": d["from"], "to": member} not in out["renamed"]:
            f.fail("files", f"{member}: declared rename from {d['from']}, the archive shows otherwise")
        out["explained"].append(f"{change} {member}")
        if change == "modified" or (change in ("removed", "added") and not member.endswith(".gbrjob")):
            f.unknown("files", f"{member}: declared manufacturing content change requires fresh CAM review")
    for key in sorted(observed - declared_keys):
        out["unexplained"].append(f"{key[0]} {key[1]}")
        f.fail("files", f"unexplained archive change: {key[0]} {key[1]}")
    return out


def read_cpl(data: bytes, name: str, f: _Findings) -> dict[str, dict] | None:
    text = data.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    cols = {c: _CPL_ALIASES.get(c.strip().lower()) for c in (reader.fieldnames or [])}
    if set(cols.values()) < {"ref", "x", "y", "layer", "rot"}:
        f.fail("cpl", f"{name}: needs Designator, Mid X, Mid Y, Layer and Rotation columns")
        return None
    rows: dict[str, dict] = {}
    for raw in reader:
        r = {cols[k]: (v or "").strip() for k, v in raw.items() if cols.get(k)}
        pose = {"x": _num(r["x"]), "y": _num(r["y"]), "rot": _num(r["rot"]),
                "layer": "bottom" if r["layer"].lower().startswith("b") else "top"}
        if None in pose.values():
            f.fail("cpl", f"{name}: {r['ref']}: unreadable numbers")
            continue
        if r["ref"] in rows:
            f.fail("cpl", f"{name}: {r['ref']} placed twice")
        rows[r["ref"]] = pose
    return rows


def _pose(d) -> dict | None:
    if not isinstance(d, dict):
        return None
    p = {k: _num(d.get(k)) for k in ("x", "y", "rot")}
    if None in p.values():
        return None
    return p | {"layer": d.get("layer")}


def _same(a: dict, b: dict) -> bool:
    return (abs(a["x"] - b["x"]) <= POS_TOL_MM and abs(a["y"] - b["y"]) <= POS_TOL_MM
            and abs((a["rot"] - b["rot"] + 180) % 360 - 180) <= ROT_TOL_DEG
            and (a.get("layer") is None or b.get("layer") is None or a["layer"] == b["layer"]))


def _twice(before: dict, after: dict) -> dict:
    return {"x": 2 * after["x"] - before["x"], "y": 2 * after["y"] - before["y"],
            "rot": (2 * after["rot"] - before["rot"]) % 360, "layer": after.get("layer")}


def check_cpl(original: bytes, uploaded: bytes, adjustments: dict | None, design: dict, f: _Findings,
              *, original_name: str = "original CPL", uploaded_name: str = "supplier CPL",
              recorded_sha: str | None = None) -> dict:
    """The supplier CPL must equal the original except for declared changes, each applied once to the
    row it was written for, on the same part."""
    adjustments = adjustments or {}
    changes = adjustments.get("changes") or []
    out = {"changed": [], "undeclared": [], "double_applied": [], "stale": [], "identity": [],
           "not_applied": [], "missing": [], "extra": []}
    orig_sha = _sha_bytes(original)
    if changes:
        declared = adjustments.get("original_sha256")
        if not declared:
            f.fail("cpl", "adjustments do not record the original CPL hash they were made against")
        elif declared != orig_sha:
            f.fail("cpl", "adjustments were made against a different original CPL (hash mismatch)")
    if recorded_sha and recorded_sha != orig_sha:
        f.fail("cpl", f"{original_name} differs from the hash in release.json")
    a = read_cpl(original, original_name, f)
    b = read_cpl(uploaded, uploaded_name, f)
    if a is None or b is None:
        return out
    parts = fitted_parts(design)
    by_ref: dict[str, dict] = {}
    for c in changes:
        ref = c.get("ref")
        if ref in by_ref:
            f.fail("cpl", f"{ref}: more than one adjustment declared; combine them into one")
        by_ref[ref] = c
    out["missing"] = sorted(set(a) - set(b))
    out["extra"] = sorted(set(b) - set(a))
    for ref in out["missing"]:
        f.fail("cpl", f"{ref}: in the original CPL but not in the supplier CPL")
    for ref in out["extra"]:
        f.fail("cpl", f"{ref}: in the supplier CPL but not in the original")
    for ref in sorted(set(a) & set(b)):
        orig, now = a[ref], b[ref]
        c = by_ref.get(ref)
        if c is None:
            if not _same(orig, now):
                out["undeclared"].append(ref)
                f.fail("cpl", f"{ref}: changed from {orig} to {now} without a declared adjustment")
            continue
        out["changed"].append(ref)
        part = parts.get(ref, {})
        if not part:
            f.fail("cpl", f"{ref}: adjustment for a reference that is not fitted in the design")
        side = part.get("side", "top") if part else None
        identity = {"lcsc": part.get("lcsc"), "mpn": part.get("mpn"),
                    "footprint": (part.get("footprint") or "").split(":")[-1] or None, "side": side}
        for k, want in identity.items():
            got = c.get(k)
            if k == "footprint" and got:
                got = str(got).split(":")[-1]
            if got is None:
                f.fail("cpl", f"{ref}: adjustment does not record the {k} it was made for")
                out["identity"].append(ref)
            elif want is not None and got != want:
                f.fail("cpl", f"{ref}: adjustment made for {k} {got!r}, the design now has {want!r}; "
                              "the part changed under the same reference, so re-derive the adjustment")
                out["identity"].append(ref)
        if side and orig["layer"] != side:
            f.fail("cpl", f"{ref}: original CPL layer {orig['layer']}, design side {side}")
        before, after = _pose(c.get("before")), _pose(c.get("after"))
        if before is None or after is None:
            f.fail("cpl", f"{ref}: adjustment needs numeric before and after x, y and rot")
            continue
        for p in (before, after):
            p["layer"] = p["layer"] or orig["layer"]
        if after["layer"] != before["layer"]:
            f.fail("cpl", f"{ref}: an adjustment cannot move a part to the other side")
        if not c.get("reason"):
            f.fail("cpl", f"{ref}: adjustment without a reason")
        if _same(before, orig):
            if _same(after, now):
                continue
            if _same(orig, now):
                out["not_applied"].append(ref)
                f.fail("cpl", f"{ref}: declared adjustment is not in the supplier CPL")
            elif _same(_twice(before, after), now):
                out["double_applied"].append(ref)
                f.fail("cpl", f"{ref}: adjustment applied twice ({now}, expected {after})")
            else:
                f.fail("cpl", f"{ref}: supplier CPL has {now}, the declared adjustment gives {after}")
        elif _same(after, orig):
            out["stale"].append(ref)
            if _same(now, orig):
                f.unknown("cpl", f"{ref}: the original export already contains this adjustment; drop the "
                                 "declaration")
            else:
                out["double_applied"].append(ref)
                f.fail("cpl", f"{ref}: the original export already contains this adjustment, and the supplier "
                              "CPL applies it again")
        else:
            out["stale"].append(ref)
            f.fail("cpl", f"{ref}: adjustment was written for {before}, the original CPL has {orig}")
    for ref in sorted(set(by_ref) - set(a) - set(b)):
        f.fail("cpl", f"{ref}: adjustment declared for a reference in neither CPL")
    return out


def check_bom_file(original: bytes, uploaded: bytes, f: _Findings) -> dict:
    def groups(data: bytes) -> dict[str, frozenset] | None:
        reader = csv.DictReader(io.StringIO(data.decode("utf-8-sig", errors="replace")))
        cols = {c.strip().lower(): c for c in reader.fieldnames or []}
        ref = cols.get("designator")
        key = cols.get("lcsc part #") or cols.get("lcsc") or cols.get("jlcpcb part #")
        if not ref:
            f.fail("files", "supplier BOM has no Designator column")
            return None
        out: dict[str, frozenset] = {}
        for r in reader:
            k = (r.get(key) or "").strip() if key else ""
            k = k or (r.get(cols.get("mpn", ""), "") or "").strip() or (r.get(cols.get("comment", ""), "") or "")
            out[k] = out.get(k, frozenset()) | frozenset(x.strip() for x in r[ref].split(",") if x.strip())
        return out
    if original == uploaded:
        return {"identical": True, "changes": []}
    a, b = groups(original), groups(uploaded)
    changes = []
    if a is not None and b is not None:
        for k in sorted(set(a) | set(b)):
            if a.get(k) != b.get(k):
                changes.append({"part": k, "original": sorted(a.get(k, ())), "supplier": sorted(b.get(k, ()))})
                f.fail("files", f"supplier BOM line {k}: {sorted(b.get(k, ()))}, original "
                                f"{sorted(a.get(k, ()))}")
        if not changes:
            f.note("files", "supplier BOM differs in bytes but lists the same parts and designators")
    return {"identical": False, "changes": changes}


def check_package(where: dict, release: dict | None, design: dict, qpath: Path, q: dict, f: _Findings) -> dict:
    pkg = q.get("package")
    if not pkg:
        f.unknown("files", "the quote does not list the files given to the supplier")
        return {"checked": False}
    out: dict = {"checked": True, "files": {}}
    paths = {}
    for role in ("gerbers", "bom", "cpl"):
        p, recorded = _package_file(qpath, pkg.get(role))
        if p is None:
            f.unknown("files", f"no supplier {role} file listed")
            continue
        if not p.is_file():
            f.fail("files", f"supplier {role} file {p} is missing")
            continue
        actual = _sha(p)
        out["files"][role] = {"path": str(p), "sha256": actual}
        if recorded and recorded != actual:
            f.fail("files", f"supplier {role} file changed since it was recorded at upload")
        elif not recorded:
            f.unknown("files", f"no upload-time hash recorded for the supplier {role} file")
        paths[role] = p
    originals = {"gerbers": _release_file(where, release, "-gerbers.zip"),
                 "bom": _release_file(where, release, "-bom.csv"),
                 "cpl": _release_file(where, release, "-cpl.csv")}
    hashes = (release or {}).get("file_hashes") or {}
    for role in paths:
        if originals[role] is None or not originals[role].is_file():
            f.unknown("files", f"no original {role} file in the release to compare with")
    if "gerbers" in paths and originals["gerbers"] and originals["gerbers"].is_file():
        out["gerbers"] = check_zip(originals["gerbers"], paths["gerbers"], pkg.get("zip_changes") or [], f,
                                   recorded=(release or {}).get("gerber_files"))
    if "bom" in paths and originals["bom"] and originals["bom"].is_file():
        out["bom"] = check_bom_file(originals["bom"].read_bytes(), paths["bom"].read_bytes(), f)
    if "cpl" in paths and originals["cpl"] and originals["cpl"].is_file():
        out["cpl"] = check_cpl(originals["cpl"].read_bytes(), paths["cpl"].read_bytes(),
                               pkg.get("cpl_adjustments"), design, f, original_name=originals["cpl"].name,
                               uploaded_name=paths["cpl"].name,
                               recorded_sha=(hashes.get(originals["cpl"].name) or {}).get("sha256"))
    elif (pkg.get("cpl_adjustments") or {}).get("changes"):
        f.unknown("cpl", "adjustments declared but the CPL pair could not be compared")
    return out


# ---------------------------------------------------------------------------------------------
# baseline

def compare_quotes(q: dict, base: dict, f: _Findings) -> dict:
    """Price change between two quotes, reported only when both state the same basis and exclusions."""
    diff = {k: {"baseline": base["basis"].get(k), "quote": q["basis"].get(k)}
            for k in BASIS_KEYS if base["basis"].get(k) != q["basis"].get(k)}
    ex_a, ex_b = base.get("excluded"), q.get("excluded")
    if not isinstance(ex_a, list) or not isinstance(ex_b, list) or sorted(ex_a) != sorted(ex_b):
        diff["excluded"] = {"baseline": ex_a, "quote": ex_b}
    missing = [k for k in BASIS_KEYS if q["basis"].get(k) in (None, "") or base["basis"].get(k) in (None, "")]
    out: dict = {"comparable": not diff and not missing, "basis_differences": diff, "missing_basis": missing,
                 "baseline_captured": base.get("captured"), "quote_captured": q.get("captured")}
    if not out["comparable"]:
        f.unknown("baseline", "the baseline quote has a different or incomplete basis "
                              f"({', '.join(list(diff) + missing)}); its prices are not comparable")
        return out
    ca, cb = base.get("costs") or {}, q.get("costs") or {}
    out["costs"] = {}
    for k in sorted(set(ca) | set(cb)):
        x, y = _num(ca.get(k)), _num(cb.get(k))
        if x != y:
            out["costs"][k] = {"baseline": x, "quote": y,
                               "change": round(y - x, 4) if x is not None and y is not None else None}

    def lines(doc):
        return {(x.get("lcsc") or x.get("mpn")): x for x in doc["lines"]
                if x.get("selected", True) is not False and (x.get("lcsc") or x.get("mpn"))}
    la, lb = lines(base), lines(q)
    out["lines"] = {"added": sorted(set(lb) - set(la)), "removed": sorted(set(la) - set(lb)), "changed": []}
    for k in sorted(set(la) & set(lb)):
        row = {"part": k}
        for field in ("unit_price", "order_qty", "qty_per_board", "tier", "stock_basis"):
            if la[k].get(field) != lb[k].get(field):
                row[field] = {"baseline": la[k].get(field), "quote": lb[k].get(field)}
        if sorted(_refs(la[k])) != sorted(_refs(lb[k])):
            row["designators"] = {"baseline": sorted(_refs(la[k])), "quote": sorted(_refs(lb[k]))}
        if len(row) > 1:
            out["lines"]["changed"].append(row)
    out["bom_changed"] = bool(out["lines"]["added"] or out["lines"]["removed"]
                              or any("designators" in r or "qty_per_board" in r for r in out["lines"]["changed"]))
    ta, tb = _num(ca.get("total")), _num(cb.get("total"))
    out["total_change"] = round(tb - ta, 2) if ta is not None and tb is not None else None
    if out["total_change"] is None:
        f.unknown("baseline", "one of the quotes has no total, so the price change is incomplete")
    return out


# ---------------------------------------------------------------------------------------------

def run(board: Path, quote: Path, *, baseline: Path | None = None) -> dict:
    """Compare a supplier quote snapshot (and optionally an earlier one) with the board's fitted design
    and original release package. Offline and read-only. See the module doc for the statuses."""
    board, quote = Path(board), Path(quote)
    where = locate(board)
    design_bytes = where["design"].read_bytes()
    design = json.loads(design_bytes)
    q = load_quote(quote)
    base = load_quote(baseline) if baseline else None
    release = json.loads((where["release_dir"] / "release.json").read_bytes()) if where["release_dir"] else None
    f = _Findings()
    if where["run"]:
        f.note("revision", f"checked against accepted run {where['run']}")
    if not q.get("captured"):
        f.unknown("quote", "no capture time recorded")
    if q.get("supplier") not in (None, "jlcpcb"):
        f.note("quote", f"supplier {q.get('supplier')!r}: checks follow the JLCPCB package layout")
    report = {
        "schema": REPORT_SCHEMA,
        "status": None,
        "authorization": {"order_approved": False, "why": NOT_AUTHORIZED},
        "board": str(board),
        "design": str(where["design"]),
        "design_sha256": _sha_bytes(design_bytes),
        "quote": str(quote),
        "quote_sha256": _sha(quote),
        "baseline": str(baseline) if baseline else None,
        "supplier": q.get("supplier"),
        "captured": q.get("captured"),
        "basis": check_basis(design, q, f),
        "bom": check_lines(design, q, f),
        "stock": check_stock(q, f),
        "cost": check_costs(q, f),
        "cached_vs_quote": compare_cached(release, q, f),
        "release": check_release(where, design_bytes, release, q, f),
    }
    report["package"] = check_package(where, release, design, quote, q, f)
    report["price_change"] = compare_quotes(q, base, f) if base else None
    report["status"] = "failed" if f.failed else ("unverified" if f.unverified else "passed")
    report.update(failures=f.failed, unverified=f.unverified, notes=f.notes)
    return report
