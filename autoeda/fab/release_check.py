"""Cross-checks for a JLC release package: design.json, the board, the BOM, the CPL and the Gerbers
must describe the same thing. Every function returns a list of blocking problems (strings), empty
when the check passed. Used by `autoeda.fab.jlc.build_release`; pure Python, no KiCad needed.
"""

from __future__ import annotations

import csv
import re
import zipfile
from pathlib import Path

from autoeda.fab.kicad_board import Board

POS_TOL_MM = 0.01      # KiCad's position file prints micrometres
DESIGN_TOL_MM = 0.02   # design.json stores positions to 0.01 mm
POS_COLUMNS = ("Ref", "Val", "Package", "PosX", "PosY", "Rot", "Side")
CPL_COLUMNS = ["Designator", "Mid X", "Mid Y", "Layer", "Rotation"]
BOM_COLUMNS = ["Comment", "Designator", "Footprint", "LCSC Part #", "MPN", "Manufacturer"]


def fitted(part: dict) -> bool:
    return not part.get("dnp")


def design_vs_board(design: dict, board: Board) -> list[str]:
    """design.json and the board file must agree on which parts exist, what they are and where."""
    out: list[str] = []
    refs = [p.get("ref") for p in design.get("parts", [])]
    dups = sorted({r for r in refs if refs.count(r) > 1})
    if dups:
        out.append(f"design.json lists these references more than once: {', '.join(map(str, dups))}")
    if board.duplicate_refs:
        out.append(f"the board has these references more than once: {', '.join(board.duplicate_refs)}")
    want = design.get("board", {}).get("copper_layers")
    if want is not None and int(want) != len(board.copper_layers):
        out.append(f"design.json says {want} copper layers, the board has {len(board.copper_layers)} "
                   f"({', '.join(board.copper_layers)})")
    known = set()
    for p in design.get("parts", []):
        ref = p.get("ref")
        known.add(ref)
        fp = board.footprints.get(ref)
        if fp is None:
            if fitted(p):
                out.append(f"{ref}: in design.json but not on the board")
            continue
        if p.get("footprint") and p["footprint"] != fp.lib_id:
            out.append(f"{ref}: design footprint {p['footprint']} but the board has {fp.lib_id}")
        side = p.get("side", "top")
        if side != fp.side:
            out.append(f"{ref}: design side {side} but the board has it on the {fp.side}")
        # build_board flips left to right. KiCad includes a half turn in
        # bottom-side orientation, while the authored pose omits that turn.
        expected = p.get("rot_deg", 0) + (180 if side == "bottom" else 0)
        if abs((expected - fp.rot + 180) % 360 - 180) > 0.01:
            out.append(f"{ref}: expected KiCad rotation {expected % 360:g}, board has {fp.rot:g}")
        at = p.get("at_mm")
        if at and (abs(at[0] - fp.x) > DESIGN_TOL_MM or abs(at[1] - fp.y) > DESIGN_TOL_MM):
            out.append(f"{ref}: design position {at} but the board has ({fp.x}, {fp.y}): rebuild the board "
                       "or write its positions back")
        if fitted(p) and fp.dnp:
            out.append(f"{ref}: fitted in design.json but marked DNP on the board")
        if fitted(p) and "exclude_from_pos_files" in fp.attrs:
            out.append(f"{ref}: fitted in design.json but excluded from the board's position file")
        if not fitted(p) and fp.in_pos:
            out.append(f"{ref}: DNP in design.json but the board would have it placed")
    for ref, fp in sorted(board.footprints.items()):
        if ref not in known and (fp.in_bom or fp.in_pos):
            out.append(f"{ref}: on the board ({fp.lib_id}) but not in design.json, and not excluded from BOM "
                       "and placement")
    return out


def bom_groups(design: dict) -> tuple[dict[str, dict], list[str]]:
    """BOM lines grouped by LCSC number (or MPN without one), and the problems that block a BOM."""
    groups: dict[str, dict] = {}
    out: list[str] = []
    for p in design.get("parts", []):
        if not fitted(p):
            continue
        ref = p.get("ref")
        key = p.get("lcsc") or p.get("mpn")
        if not key:
            out.append(f"{ref}: no LCSC number or MPN; cannot be sourced")
            continue
        fpname = (p.get("footprint") or "").split(":", 1)[-1]
        if not fpname:
            out.append(f"{ref}: no footprint")
            continue
        line = {"Comment": p.get("value", ""), "Footprint": fpname, "LCSC Part #": p.get("lcsc", ""),
                "MPN": p.get("mpn", ""), "Manufacturer": p.get("manufacturer", "")}
        g = groups.setdefault(key, line | {"Designator": []})
        for col in ("Footprint", "LCSC Part #", "MPN"):
            if g[col] != line[col]:
                out.append(f"{ref}: {col} {line[col]!r} differs from {g['Designator'][0]}'s {g[col]!r} on the "
                           f"same BOM line ({key})")
        g["Designator"].append(ref)
    by_mpn: dict[str, set] = {}
    for g in groups.values():
        if g["MPN"]:
            by_mpn.setdefault(g["MPN"], set()).add(g["LCSC Part #"])
    for mpn, lcscs in sorted(by_mpn.items()):
        if len(lcscs) > 1:
            out.append(f"MPN {mpn} maps to more than one LCSC number: {', '.join(sorted(lcscs))}")
    return groups, out


def read_csv(path: Path, columns) -> tuple[list[dict], list[str]]:
    with path.open(encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
        header = list(rows[0].keys()) if rows else []
    if not rows:
        return [], [f"{path.name} has no rows"]
    missing = [c for c in columns if c not in header]
    return rows, ([f"{path.name} lacks columns {missing}"] if missing else [])


def pos_vs_board(rows: list[dict], board: Board) -> list[str]:
    """KiCad's own position export against the board file it came from."""
    out: list[str] = []
    seen: set[str] = set()
    for r in rows:
        ref = r["Ref"]
        if ref in seen:
            out.append(f"{ref}: twice in KiCad's position file")
        seen.add(ref)
        fp = board.footprints.get(ref)
        if fp is None:
            out.append(f"{ref}: in KiCad's position file but not on the board")
            continue
        side = "bottom" if r["Side"].strip().lower().startswith("b") else "top"
        if side != fp.side:
            out.append(f"{ref}: position file side {side}, board {fp.side}")
        try:
            x, y, rot = float(r["PosX"]), float(r["PosY"]), float(r["Rot"])
        except ValueError:
            out.append(f"{ref}: unreadable numbers in the position file: {r}")
            continue
        if abs(x - fp.x) > POS_TOL_MM or abs(-y - fp.y) > POS_TOL_MM:
            out.append(f"{ref}: position file at ({x}, {y}), board at ({fp.x}, {-fp.y})")
        if abs((rot - fp.rot + 180) % 360 - 180) > 0.01:
            out.append(f"{ref}: position file rotation {rot}, board {fp.rot}")
    expected = {ref for ref, fp in board.footprints.items() if fp.in_pos}
    for ref in sorted(expected - seen):
        out.append(f"{ref}: on the board for placement but missing from KiCad's position file")
    return out


def bom_vs_cpl(bom_rows: list[dict], cpl_rows: list[dict]) -> list[str]:
    """Every BOM designator placed exactly once in the CPL, and nothing placed that is not bought."""
    out: list[str] = []
    bom_refs: list[str] = [d.strip() for r in bom_rows for d in r["Designator"].split(",") if d.strip()]
    cpl_refs = [r["Designator"] for r in cpl_rows]
    for name, refs in (("BOM", bom_refs), ("CPL", cpl_refs)):
        dup = sorted({r for r in refs if refs.count(r) > 1})
        if dup:
            out.append(f"{name} lists {', '.join(dup)} more than once")
    b, c = set(bom_refs), set(cpl_refs)
    if b - c:
        out.append(f"in the BOM but not placed by the CPL: {', '.join(sorted(b - c))}")
    if c - b:
        out.append(f"placed by the CPL but not bought in the BOM: {', '.join(sorted(c - b))}")
    for r in cpl_rows:
        if r["Layer"] not in ("Top", "Bottom"):
            out.append(f"{r['Designator']}: CPL layer {r['Layer']!r}")
        try:
            float(r["Mid X"]), float(r["Mid Y"]), float(r["Rotation"])
        except ValueError:
            out.append(f"{r['Designator']}: unreadable CPL numbers")
    return out


def cpl_vs_board(cpl_rows: list[dict], board: Board) -> list[str]:
    out: list[str] = []
    for r in cpl_rows:
        fp = board.footprints.get(r["Designator"])
        if fp is None:
            out.append(f"{r['Designator']}: in the CPL but not on the board")
            continue
        if (r["Layer"] == "Bottom") != (fp.side == "bottom"):
            out.append(f"{r['Designator']}: CPL layer {r['Layer']}, board side {fp.side}")
        if abs(float(r["Mid X"]) - fp.x) > POS_TOL_MM or abs(-float(r["Mid Y"]) - fp.y) > POS_TOL_MM:
            out.append(f"{r['Designator']}: CPL at ({r['Mid X']}, {r['Mid Y']}), board at ({fp.x}, {-fp.y})")
    return out


_FUNCTION = re.compile(r"%TF\.FileFunction,([^*]*)\*%")


def gerber_set(folder: Path, stem: str, layers: list[str], copper_layers: int) -> list[str]:
    """Every requested layer present once, a complete Gerber (X2 header, M02 end), the copper
    functions numbered L1..Ln, an outline with drawn segments, and both Excellon files complete."""
    out: list[str] = []
    files = sorted(p for p in folder.iterdir() if p.is_file())
    copper_numbers: list[int] = []
    for layer in layers:
        tag = f"{stem}-{layer.replace('.', '_')}."
        hits = [p for p in files if p.name.startswith(tag)]
        if len(hits) != 1:
            out.append(f"Gerber for {layer}: {len(hits)} files")
            continue
        text = hits[0].read_text(encoding="ascii", errors="replace")
        if not text.startswith("%TF.") and not text.startswith("G04"):
            out.append(f"{hits[0].name}: not a Gerber file")
            continue
        if not text.rstrip().endswith("M02*"):
            out.append(f"{hits[0].name}: incomplete (no M02 at the end)")
        fn = _FUNCTION.search(text)
        if layer.endswith(".Cu"):
            m = re.match(r"Copper,L(\d+),", fn.group(1)) if fn else None
            if not m:
                out.append(f"{hits[0].name}: no copper file function")
            else:
                copper_numbers.append(int(m.group(1)))
        if layer == "Edge.Cuts" and "D01*" not in text:
            out.append(f"{hits[0].name}: the board outline has no drawn segments")
    if sorted(copper_numbers) != list(range(1, copper_layers + 1)):
        out.append(f"copper Gerbers number {sorted(copper_numbers)}, expected L1..L{copper_layers}")
    for kind in ("PTH", "NPTH"):
        p = folder / f"{stem}-{kind}.drl"
        if not p.exists():
            out.append(f"drill file {p.name} missing")
            continue
        text = p.read_text(encoding="ascii", errors="replace")
        if not text.startswith("M48") or not text.rstrip().endswith("M30"):
            out.append(f"{p.name}: incomplete Excellon file")
    return out


def zip_matches(zpath: Path, folder: Path) -> list[str]:
    """The archive holds exactly the files of `folder`, byte for byte."""
    out: list[str] = []
    files = {p.name: p for p in folder.iterdir() if p.is_file()}
    try:
        with zipfile.ZipFile(zpath) as z:
            bad = z.testzip()
            if bad:
                out.append(f"{zpath.name}: {bad} is corrupt")
            names = z.namelist()
            if sorted(names) != sorted(files):
                out.append(f"{zpath.name}: holds {sorted(names)}, expected {sorted(files)}")
            for n in names:
                if n in files and z.read(n) != files[n].read_bytes():
                    out.append(f"{zpath.name}: {n} differs from the exported file")
    except zipfile.BadZipFile as exc:
        out.append(f"{zpath.name}: {exc}")
    return out
