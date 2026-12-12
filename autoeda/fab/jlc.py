"""Build a JLCPCB *candidate* package from a routed board, after checking it from scratch.

    python -m autoeda.fab.jlc spike/usb_ldo/design.json spike/usb_ldo/out/usb_ldo.kicad_pcb

Every call, whoever makes it, goes through the same policy:

1. A fresh DRC under `autoeda.kicad.check` (project, fabrication and advisory passes) on the exact
   board bytes being packaged. Errors or open connections block.
2. design.json against the board: same references, footprints, sides, positions, DNP marks and
   copper layer count.
3. Gerbers and drill files exported into a staging folder and checked: one file per layer, complete
   Gerber X2 files, copper numbered L1..Ln for the board's real stack, an outline, complete
   Excellon files; the zip read back and compared byte for byte.
4. BOM from design.json, CPL from KiCad's position export; BOM against CPL, position export against
   the board, CPL against the board.
5. The board and design.json hashed again: a file that changed during the build blocks.

Only then does the staging folder replace `<out>/release/` (the package it replaces is kept as
`<out>/release.previous/`). A blocked run also replaces it, with a `release.json` saying why and no
package files, so an old package never looks like the result of this run.

`release.json` says `"status": "candidate"` or `"blocked"`. A candidate is NOT approval to order:
`authorization.order_approved` is always false here. The order gate, JLC's placement preview of
every part in `rotation_unverified` (bottom parts always among them) and the quote stay with the user.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from autoeda.fab import release_check as rc
from autoeda.fab.drc_rules import rules_for
from autoeda.fab.jlc_order import PCBA_MIN_BOARDS, order_line, order_summary
from autoeda.fab.kicad_board import BoardFileError, read_board, sha256_file

ROTATIONS = Path(__file__).with_name("jlc_rotations.csv")
GERBER_LAYERS = "F.Cu,B.Cu,F.Paste,B.Paste,F.Silkscreen,B.Silkscreen,F.Mask,B.Mask,Edge.Cuts"
EXPORT_TIMEOUT_S = 600
NOT_AUTHORIZED = ("A candidate package is files that passed AutoEDA's automatic checks. It is not approval "
                  "to order: the order gate, JLC's placement preview of every part in rotation_unverified "
                  "and the quote stay with the user.")


class ReleaseError(RuntimeError):
    """The package could not be built or published (not a design problem: see `blockers`)."""


def _cli_cmd() -> list[str]:
    """The kicad-cli command line prefix (a seam for tests)."""
    from autoeda.kicad.paths import kicad_cli
    return [str(kicad_cli())]


def _run(*args: str) -> None:
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        proc = subprocess.run([*_cli_cmd(), *args], capture_output=True, text=True,
                              timeout=EXPORT_TIMEOUT_S, creationflags=flags)
    except subprocess.TimeoutExpired as exc:
        raise ReleaseError(f"kicad-cli {' '.join(args[:3])} did not finish in {EXPORT_TIMEOUT_S} s") from exc
    if proc.returncode != 0:
        raise ReleaseError(f"kicad-cli {' '.join(args[:3])} failed ({proc.returncode}):\n{proc.stdout}\n{proc.stderr}")


def load_rotations(path: Path = ROTATIONS) -> list[dict]:
    lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln and not ln.startswith("#")]
    return list(csv.DictReader(lines))


def rotation_for(lcsc: str, footprint: str, table: list[dict]) -> tuple[float, dict | None]:
    for row in table:  # exact LCSC match wins
        if row["key"].upper() == (lcsc or "").upper():
            return float(row["rotation_deg"]), row
    for row in table:
        if not row["key"].upper().startswith("C") and re.search(row["key"], footprint):
            return float(row["rotation_deg"]), row
    return 0.0, None


def cpl_rotation(kicad_rot: float, bottom: bool, correction: float) -> float:
    """The angle for JLC's placement file: KiCad's, mirrored for a part on the bottom, plus the
    part's correction."""
    return ((180.0 - kicad_rot if bottom else kicad_rot) + correction) % 360


def gerber_layers(copper: list[str]) -> list[str]:
    """The layers to plot for a board with these copper layers (the board's own, not design.json's)."""
    inner = [c for c in copper if c not in ("F.Cu", "B.Cu")]
    base = GERBER_LAYERS.split(",")
    if "B.Cu" not in copper:  # one-layer board
        base = [n for n in base if n != "B.Cu"]
    return base[:1] + inner + base[1:]


# --------------------------------------------------------------------------------------------- DRC

# --------------------------------------------------------------------------------------- publishing

def _swap_in(rel: Path, staged: Path) -> None:
    prev = rel.with_name(rel.name + ".previous")
    try:
        if rel.exists():
            if prev.exists():
                shutil.rmtree(prev)
            os.replace(rel, prev)
        os.replace(staged, rel)
    except OSError as exc:
        raise ReleaseError(f"could not publish {rel} (a file in it may be open): {exc}") from exc


def _write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _file_entry(path: Path) -> dict:
    return {"sha256": sha256_file(path), "bytes": path.stat().st_size}


def build_release(design_path: Path, pcb: Path, *, drc: dict | None = None,
                  timeout_s: float | None = None) -> dict:
    """Check and package; returns what `release.json` says (see the module doc).

    The optional legacy drc argument is ignored. Export always rechecks the
    board, project settings and current rules. Raises DrcError when DRC
    could not run at all, ReleaseError when an export or the publication failed."""
    design_path, pcb = Path(design_path).resolve(), Path(pcb).resolve()
    design_bytes = design_path.read_bytes()
    design = json.loads(design_bytes)
    name = design["name"]
    rel = pcb.parent / "release"
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    report: dict = {
        "status": "blocked",
        "authorization": {"order_approved": False, "why": NOT_AUTHORIZED},
        "date": stamp,
        "board": str(pcb),
        "board_sha256": None,
        "design": str(design_path),
        "design_sha256": hashlib.sha256(design_bytes).hexdigest(),
        "drc": None,
        "files": [],
        "file_hashes": {},
        "bom_lines": 0,
        "placed_parts": 0,
        "blockers": [],
        "problems": [],
        "order": None,
        "rotation_unverified": [],
        "rotation_summary": None,
    }
    staging = pcb.parent / f".release-staging-{uuid.uuid4().hex[:12]}"

    def blocked(reasons: list[str], **extra) -> dict:
        report.update(extra)
        report["status"] = "blocked"
        report["blockers"] = list(reasons)
        report["problems"] = list(reasons) + [p for p in report["problems"] if p not in reasons]
        report["files"], report["file_hashes"] = [], {}
        report["next_step"] = ("Fix the blockers and build again. Nothing in release/ is a package to "
                               "upload; the previous one, if any, is in release.previous/.")
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir()
        _write_json(staging / "release.json", report)
        _swap_in(rel, staging)
        return report

    # 1. the board itself
    try:
        pcb_bytes = pcb.read_bytes()
        board = read_board(pcb, pcb_bytes)
    except (OSError, BoardFileError) as exc:
        return blocked([f"cannot read the board: {exc}"])
    report["board_sha256"] = board.sha256
    report["copper_layers"] = board.copper_layers

    # 2. fresh DRC on exactly these bytes (DrcError: no verdict; report it as blocked, then raise)
    from autoeda.kicad.check import DrcError, condense, run_drc
    try:
        summary = condense(run_drc(pcb, timeout_s=timeout_s))
    except DrcError as exc:
        blocked([f"DRC did not complete, so the board is unchecked: {exc}"], tool_failure=True)
        raise
    report["drc"] = {k: summary.get(k) for k in ("ok", "policy", "board_sha256", "copper_layers", "errors",
                                                 "warnings", "advisory", "unconnected", "by_type", "passes", "rules")}
    report["drc"].update(run_here=True, project_sha256=summary["project_sha256"])
    blockers: list[str] = []
    if design.get("routing", {}).get("diagnostic_route"):
        blockers.append("Diagnostic routing is enabled. This board cannot be released.")
    if summary["board_sha256"] != board.sha256:
        blockers.append("Board changed between export preparation and DRC")
    if not summary.get("ok"):
        first = [f"{v['type']}: {v.get('message')}" for v in summary.get("violations", []) if v["severity"] == "error"][:5]
        blockers.append(f"DRC: {summary.get('errors')} error(s), {summary.get('unconnected')} open connection(s)"
                        + (f"; first: {' | '.join(first)}" if first else ""))

    # 3. design.json against the board
    blockers += rc.design_vs_board(design, board)
    groups, bom_problems = rc.bom_groups(design)
    blockers += bom_problems
    if blockers:
        return blocked(blockers)

    # 4. export into staging and check what came out
    try:
        staging.mkdir()
        gerb = staging / "gerbers"
        gerb.mkdir()
        layers = gerber_layers(board.copper_layers)
        _run("pcb", "export", "gerbers", "--layers", ",".join(layers), "--subtract-soldermask",
             "--check-zones", "-o", str(gerb), str(pcb))
        _run("pcb", "export", "drill", "--format", "excellon", "--excellon-separate-th",
             "-u", "mm", "-o", str(gerb) + os.sep, str(pcb))
        blockers += rc.gerber_set(gerb, pcb.stem, layers, len(board.copper_layers))
        zpath = staging / f"{name}-gerbers.zip"
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
            for f in sorted(gerb.iterdir()):
                z.write(f, f.name)
        blockers += rc.zip_matches(zpath, gerb)

        bom_path = staging / f"{name}-bom.csv"
        with bom_path.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=rc.BOM_COLUMNS)
            w.writeheader()
            for g in groups.values():
                w.writerow(g | {"Designator": ",".join(g["Designator"])})

        pos_csv = staging / "kicad-pos.csv"
        _run("pcb", "export", "pos", "--format", "csv", "--units", "mm", "--side", "both",
             "--exclude-dnp", "-o", str(pos_csv), str(pcb))
        pos_rows, bad = rc.read_csv(pos_csv, rc.POS_COLUMNS)
        blockers += bad + rc.pos_vs_board(pos_rows, board)
        pos_csv.unlink()

        parts = {p["ref"]: p for p in design["parts"]}
        table = load_rotations()
        unverified: list[dict] = []
        cpl_path = staging / f"{name}-cpl.csv"
        with cpl_path.open("w", newline="", encoding="utf-8") as fout:
            w = csv.writer(fout)
            w.writerow(rc.CPL_COLUMNS)
            for row in pos_rows:
                ref = row["Ref"]
                part = parts.get(ref, {})
                fp = part.get("footprint", row.get("Package", "")).split(":")[-1]
                delta, rule = rotation_for(part.get("lcsc", ""), fp, table)
                layer = "Bottom" if row["Side"].strip().lower().startswith("b") else "Top"
                # KiCad gives a bottom part's angle as seen from the top, through the board; JLC wants it
                # as seen from the bottom: 180 - angle, then the part's correction. (KiBot's JLCPCB
                # template: mirror_bottom, "(180 - component rot + angle)"; kibot.readthedocs.io, notes on
                # the position file, read 2026-11-17. Not checked in JLC's preview yet: until the first
                # two-sided order is, every bottom part stays on the unverified list.) Unmirrored, a
                # bottom part lying at 0 or 180 degrees, the processor among them, was half a turn out.
                kicad_rot = float(row["Rot"])
                rot = cpl_rotation(kicad_rot, layer == "Bottom", delta)
                w.writerow([ref, row["PosX"], row["PosY"], layer, f"{rot:g}"])
                if layer == "Bottom" or rule is None or rule["verified"].strip().lower() != "yes":
                    unverified.append({"ref": ref, "lcsc": part.get("lcsc", ""), "footprint": fp,
                                       "side": layer.lower(), "kicad_rot": kicad_rot, "jlc_rot": rot,
                                       "rule": rule["key"] if rule else None})

        bom_rows, bad_bom = rc.read_csv(bom_path, rc.BOM_COLUMNS)
        cpl_rows, bad_cpl = rc.read_csv(cpl_path, rc.CPL_COLUMNS)
        blockers += bad_bom + bad_cpl + rc.bom_vs_cpl(bom_rows, cpl_rows) + rc.cpl_vs_board(cpl_rows, board)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise

    # 5. nothing moved underneath us
    try:
        if pcb.read_bytes() != pcb_bytes:
            blockers.append(f"{pcb.name} changed while the package was built")
        if design_path.read_bytes() != design_bytes:
            blockers.append(f"{design_path.name} changed while the package was built")
        if hashlib.sha256(pcb.with_suffix(".kicad_pro").read_bytes()).hexdigest() != summary["project_sha256"]:
            blockers.append("KiCad project changed after DRC")
        if rules_for(len(board.copper_layers)).describe() != summary["rules"]:
            blockers.append("Rule files changed after DRC")
    except (OSError, ValueError) as exc:
        blockers.append(f"an input disappeared while the package was built: {exc}")
    if blockers:
        return blocked(blockers)

    # What the order buys and costs at the build quantity (parts only; JLC quotes the rest).
    problems: list[str] = []
    boards = max(design.get("build", {}).get("boards", PCBA_MIN_BOARDS), PCBA_MIN_BOARDS)
    order = {"boards": boards, "lines": [], "summary": None, "not_in_catalogue": []}
    try:
        from autoeda.parts.catalog import Catalog
        cat = Catalog()
    except FileNotFoundError:
        cat = None
        problems.append("no local JLC catalogue: stock and cost not checked")
    if cat is not None:
        try:
            lines = []
            for g in groups.values():
                info = cat.get(g["LCSC Part #"]) if g["LCSC Part #"] else None
                if info is None:
                    order["not_in_catalogue"].append(g["LCSC Part #"] or g["MPN"])
                    continue
                line = order_line(info, len(g["Designator"]), boards)
                lines.append(line)
                if not line.in_stock:
                    problems.append(f"{line.lcsc}: stock {line.stock} < {line.buy} needed for {boards} boards")
            order["lines"] = [x.to_dict() for x in lines]
            order["summary"] = order_summary(lines, boards, order["not_in_catalogue"])
            if order["summary"]["unpriced"]:
                problems.append("No unit price for " + ", ".join(order["summary"]["unpriced"]))
            if order["not_in_catalogue"]:
                problems.append("not in the local catalogue, so stock and price are unchecked (and not in the "
                                f"cost summary): {', '.join(order['not_in_catalogue'])}")
        finally:
            cat.close()

    final = {"zip": rel / zpath.name, "bom": rel / bom_path.name, "cpl": rel / cpl_path.name}
    report.update({
        "status": "candidate",
        "files": [str(final["zip"]), str(final["bom"]), str(final["cpl"])],
        "file_hashes": {p.name: _file_entry(p) for p in (zpath, bom_path, cpl_path)},
        "gerber_files": {p.name: _file_entry(p) for p in sorted(gerb.iterdir())},
        "bom_lines": len(bom_rows),
        "placed_parts": len(cpl_rows),
        "blockers": [],
        "problems": problems,
        "order": order,
        "rotation_unverified": unverified,
        "rotation_summary": {"placed": len(cpl_rows), "unverified": len(unverified),
                             "verified": len(cpl_rows) - len(unverified)},
        "cross_check": {"design_vs_board": "ok", "bom_vs_cpl": "ok", "pos_vs_board": "ok",
                        "cpl_vs_board": "ok", "gerbers": "ok", "zip": "ok"},
        "next_step": "Candidate only. Review it at the order gate; upload to JLC, then check each part listed "
                     "in rotation_unverified in the placement preview before paying, and record results "
                     "in jlc_rotations.csv.",
    })
    _write_json(staging / "release.json", report)
    _swap_in(rel, staging)
    return report


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 2:
        print("usage: python -m autoeda.fab.jlc design.json board.kicad_pcb", file=sys.stderr)
        return 2
    from autoeda.kicad.check import DrcError
    try:
        rep = build_release(Path(argv[0]), Path(argv[1]))
    except (DrcError, ReleaseError) as exc:
        print(json.dumps({"status": "blocked", "error": str(exc)}, indent=2))
        return 2
    print(json.dumps({k: rep.get(k) for k in ("status", "files", "bom_lines", "placed_parts", "blockers", "problems")}
                     | {"order_approved": rep["authorization"]["order_approved"],
                        "rotation_unverified": [u["ref"] for u in rep["rotation_unverified"]]}, indent=2))
    return 0 if rep["status"] == "candidate" and not rep["problems"] else 1


if __name__ == "__main__":
    sys.exit(main())
