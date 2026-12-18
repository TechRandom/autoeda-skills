"""Supplier quote and file-set checks on a synthetic board (no KiCad, no catalogue, no network)."""

import copy
import csv
import hashlib
import io
import json
import re
import zipfile
from pathlib import Path

import pytest

from autoeda.fab import supplier

ROOT = Path(__file__).parents[1]
GERBERS = {"demo-F_Cu.gbr": b"%TF.FileFunction,Copper,L1,Top*%\nM02*\n",
           "demo-B_Cu.gbr": b"%TF.FileFunction,Copper,L2,Bot*%\nM02*\n",
           "demo-Edge_Cuts.gbr": b"%TF.FileFunction,Profile*%\nD01*\nM02*\n",
           "demo-PTH.drl": b"M48\nM30\n"}
DESIGN = {
    "name": "demo",
    "board": {"copper_layers": 2, "thickness_mm": 1.6, "size_mm": [30, 20]},
    "build": {"boards": 5},
    "parts": [
        {"ref": "R1", "footprint": "Resistor_SMD:R_0603_1608Metric", "value": "10k", "lcsc": "C25804",
         "mpn": "0603WAF1002T5E", "at_mm": [10, 10], "rot_deg": 0},
        {"ref": "R2", "footprint": "Resistor_SMD:R_0603_1608Metric", "value": "10k", "lcsc": "C25804",
         "mpn": "0603WAF1002T5E", "at_mm": [12, 10], "rot_deg": 90},
        {"ref": "U1", "footprint": "Package_TO_SOT_SMD:SOT-23-5", "value": "LDO", "lcsc": "C5446",
         "mpn": "XC6220B331MR-G", "at_mm": [20, 10], "rot_deg": 0},
        {"ref": "C1", "footprint": "Capacitor_SMD:C_0603_1608Metric", "value": "1u", "lcsc": "C15849",
         "mpn": "CL10A105KB8NNNC", "side": "bottom", "at_mm": [15, 12], "rot_deg": 0},
        {"ref": "R3", "footprint": "Resistor_SMD:R_0603_1608Metric", "value": "0", "lcsc": "C21189",
         "mpn": "0603WAF0000T5E", "dnp": True},
    ],
}
CPL = [("R1", "10.000000", "-10.000000", "Top", "0"), ("R2", "12.000000", "-10.000000", "Top", "90"),
       ("U1", "20.000000", "-10.000000", "Top", "180"), ("C1", "15.000000", "-12.000000", "Bottom", "180")]


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def write_cpl(path: Path, rows):
    buf = io.StringIO(newline="")
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["Designator", "Mid X", "Mid Y", "Layer", "Rotation"])
    w.writerows(rows)
    path.write_bytes(buf.getvalue().encode())
    return path


def write_zip(path: Path, members: dict):
    with zipfile.ZipFile(path, "w") as z:
        for n, b in members.items():
            z.writestr(n, b)
    return path


BOM = (b"Comment,Designator,Footprint,LCSC Part #,MPN,Manufacturer\n"
       b"10k,\"R1,R2\",R_0603_1608Metric,C25804,0603WAF1002T5E,\n"
       b"LDO,U1,SOT-23-5,C5446,XC6220B331MR-G,\n"
       b"1u,C1,C_0603_1608Metric,C15849,CL10A105KB8NNNC,\n")


@pytest.fixture
def board(tmp_path):
    d = tmp_path / "demo"
    rel = d / "out" / "release"
    rel.mkdir(parents=True)
    design_bytes = json.dumps(DESIGN, indent=2).encode()
    (d / "design.json").write_bytes(design_bytes)
    write_zip(rel / "demo-gerbers.zip", GERBERS)
    (rel / "demo-bom.csv").write_bytes(BOM)
    write_cpl(rel / "demo-cpl.csv", CPL)
    files = {n: {"sha256": sha((rel / n).read_bytes())} for n in ("demo-gerbers.zip", "demo-bom.csv", "demo-cpl.csv")}
    release = {"status": "candidate", "date": "2026-12-01T00:00:00+00:00", "board_sha256": "b" * 64,
               "design_sha256": sha(design_bytes), "file_hashes": files,
               "gerber_files": {n: {"sha256": sha(b)} for n, b in GERBERS.items()},
               "order": {"lines": [
                   {"lcsc": "C25804", "tier": "basic", "unit_usd": 0.001, "stock": 900000},
                   {"lcsc": "C5446", "tier": "extended", "unit_usd": 0.20, "stock": 3000},
                   {"lcsc": "C15849", "tier": "basic", "unit_usd": 0.002, "stock": 500000}]}}
    (rel / "release.json").write_text(json.dumps(release))
    # the files as given to the supplier: an untouched copy plus a supplier-specific CPL
    up = d / "supplier"
    up.mkdir()
    write_zip(up / "demo-gerbers.zip", GERBERS)
    (up / "demo-bom.csv").write_bytes(BOM)
    write_cpl(up / "demo-cpl-jlc.csv", CPL)
    return d


def good_quote(d: Path) -> dict:
    up = d / "supplier"
    design_sha = sha((d / "design.json").read_bytes())
    return {
        "schema": supplier.SCHEMA,
        "supplier": "jlcpcb",
        "captured": "2026-12-17T10:00:00Z",
        "stock_basis": "live",
        "bound_to": {"design_sha256": design_sha, "board_sha256": "b" * 64},
        "basis": {"boards": 5, "pcb_qty": 5, "layers": 2, "thickness_mm": 1.6, "assembly_sides": "both",
                  "finish": "HASL lead-free", "process_tier": "economic", "via_option": "tented",
                  "review_options": {"confirm_production_file": True}, "currency": "USD"},
        "lines": [
            {"designators": ["R1", "R2"], "lcsc": "C25804", "mpn": "0603WAF1002T5E", "qty_per_board": 2, "selected": True,
             "order_qty": 20, "unit_price": 0.001, "ext_price": 0.02, "tier": "basic", "stock": 900000},
            {"designators": "U1", "lcsc": "C5446", "mpn": "XC6220B331MR-G", "qty_per_board": 1, "selected": True,
             "order_qty": 5, "unit_price": 0.20, "ext_price": 1.0, "tier": "extended", "stock": 3000},
            {"designators": ["C1"], "lcsc": "C15849", "qty_per_board": 1, "order_qty": 20, "selected": True,
             "unit_price": 0.002, "ext_price": 0.04, "tier": "basic", "stock": 500000},
        ],
        "costs": {"pcb": 4.0, "assembly": 16.0, "setup": 8.0, "stencil": 1.5, "components": 1.06,
                  "extended_fees": 3.0, "shipping": 9.0, "total": 33.56},
        "excluded": ["shipping", "tax", "customs"],
        "package": {
            "gerbers": {"path": "supplier/demo-gerbers.zip", "sha256": sha((up / "demo-gerbers.zip").read_bytes())},
            "bom": {"path": "supplier/demo-bom.csv", "sha256": sha((up / "demo-bom.csv").read_bytes())},
            "cpl": {"path": "supplier/demo-cpl-jlc.csv", "sha256": sha((up / "demo-cpl-jlc.csv").read_bytes())},
        },
    }


def save(d: Path, q: dict, name="quote.json") -> Path:
    p = d / name
    p.write_text(json.dumps(q))
    return p


def rehash(d: Path, q: dict) -> dict:
    for entry in q["package"].values():
        if isinstance(entry, dict) and "path" in entry:
            entry["sha256"] = sha((d / entry["path"]).read_bytes())
    return q


def has(items, text):
    return any(text in x for x in items)


# --- the clean case ------------------------------------------------------------------------------

def test_clean_quote_passes(board):
    r = supplier.run(board, save(board, good_quote(board)))
    assert r["status"] == "passed", r["failures"] + r["unverified"]
    assert r["authorization"]["order_approved"] is False
    assert r["bom"]["fitted_refs"] == 4 and not r["bom"]["missing"]
    assert r["package"]["gerbers"]["unexplained"] == [] and r["package"]["bom"]["identical"]
    assert r["cost"]["listed_total"] == 33.56 and r["cost"]["excluded"] == ["shipping", "tax", "customs"]


def test_run_folder_and_accepted_run_resolve(board):
    run = board / "out" / "runs" / "20261201T000000-abcdef01"
    run.parent.mkdir(parents=True)
    import shutil
    shutil.copytree(board, run, ignore=shutil.ignore_patterns("runs", "supplier"))
    (board / "accepted.json").write_text(json.dumps({"run": run.name}))
    q = good_quote(board)
    r = supplier.run(board, save(board, q))
    assert r["release"]["run"] == run.name and r["status"] == "passed"
    r = supplier.run(run, save(board, q))
    assert r["release"]["run"] is None and r["status"] == "passed"


# --- BOM lines and quantities --------------------------------------------------------------------

def test_omitted_unselected_and_wrong_lines_fail(board):
    q = good_quote(board)
    q["lines"][0]["designators"] = ["R1"]          # R2 omitted
    q["lines"][0]["qty_per_board"] = 1
    q["lines"][1]["selected"] = False              # supplier left U1 unchecked
    q["lines"][2]["lcsc"] = "C1525"                # wrong capacitor
    r = supplier.run(board, save(board, q))
    assert r["status"] == "failed"
    assert r["bom"]["missing"] == ["R2"]
    assert r["bom"]["unselected"] == ["U1"]
    assert r["bom"]["wrong_part"] == ["C1"]
    assert has(r["failures"], "will not be placed: U1")


def test_quantity_dnp_and_duplicates_fail(board):
    q = good_quote(board)
    q["lines"][0]["qty_per_board"] = 3
    q["lines"][1]["order_qty"] = 4                 # 5 boards need 5
    q["lines"].append({"designators": ["R3", "C1"], "lcsc": "C21189", "qty_per_board": 2, "order_qty": 10,
                       "ext_price": 0.01, "stock": 10000})
    r = supplier.run(board, save(board, q))
    assert r["status"] == "failed"
    assert r["bom"]["dnp"] == ["R3"] and r["bom"]["duplicate"] == ["C1"]
    assert has(r["failures"], "quote quantity per board 3") and has(r["failures"], "orders 4")


def test_zero_quantity_counts_as_unselected(board):
    q = good_quote(board)
    q["lines"][2]["qty_per_board"] = 0
    r = supplier.run(board, save(board, q))
    assert r["bom"]["unselected"] == ["C1"] and r["status"] == "failed"


# --- basis, stock and costs ----------------------------------------------------------------------

def test_basis_mismatch(board):
    q = good_quote(board)
    q["basis"].update(layers=4, assembly_sides="top", thickness_mm=1.0)
    r = supplier.run(board, save(board, q))
    assert r["status"] == "failed"
    for text in ("4 layers", "assembles top", "1.0 mm"):
        assert has(r["failures"], text)


def test_cached_and_preorder_stock_is_unverified(board):
    q = good_quote(board)
    q["lines"][0]["stock_basis"] = "cached"
    q["lines"][1]["stock_basis"] = "preorder"
    q["lines"][1]["stock"] = 0
    q["lines"][2]["stock_basis"] = "account"
    r = supplier.run(board, save(board, q))
    assert r["status"] == "unverified", r["failures"]
    assert r["stock"]["by_basis"] == {"account": ["C15849"], "cached": ["C25804"], "preorder": ["C5446"]}
    assert has(r["unverified"], "cached availability") and has(r["unverified"], "preorder stock 0 < 5")
    assert has(r["notes"], "account inventory")


def test_live_shortage_fails(board):
    q = good_quote(board)
    q["lines"][1]["stock"] = 3
    r = supplier.run(board, save(board, q))
    assert r["status"] == "failed" and r["stock"]["short"] == ["C5446"]


def test_costs_need_exclusions_total_and_prices(board):
    q = good_quote(board)
    del q["excluded"]
    q["lines"][1].pop("ext_price")
    q["lines"][1].pop("unit_price")
    r = supplier.run(board, save(board, q))
    assert r["status"] == "unverified"
    assert has(r["unverified"], "which costs are excluded")
    assert has(r["unverified"], "no price on selected lines: C5446")
    q = good_quote(board)
    q["costs"]["total"] = 40
    r = supplier.run(board, save(board, q))
    assert has(r["unverified"], "sum to 33.56")


def test_cached_snapshot_comparison(board):
    q = good_quote(board)
    q["lines"][1].update(unit_price=0.25, tier="basic")
    r = supplier.run(board, save(board, q))
    change = r["cached_vs_quote"]["changes"][0]
    assert change["lcsc"] == "C5446" and change["unit_price"] == {"cached": 0.20, "quote": 0.25}
    assert has(r["notes"], "tier extended in the catalogue snapshot")


def test_unbound_quote_and_other_revision(board):
    q = good_quote(board)
    q.pop("bound_to")
    assert supplier.run(board, save(board, q))["status"] == "unverified"
    q["bound_to"] = {"design_sha256": "0" * 64}
    r = supplier.run(board, save(board, q))
    assert r["status"] == "failed" and has(r["failures"], "different design.json")


def test_release_from_other_design_and_changed_original(board):
    d = json.loads((board / "design.json").read_text())
    d["title"] = "edited after export"
    (board / "design.json").write_text(json.dumps(d))
    q = good_quote(board)
    r = supplier.run(board, save(board, q))
    assert has(r["failures"], "release package was built from a different design.json")
    (board / "out/release/demo-bom.csv").write_bytes(BOM + b"x,R9,R_0603,C1,,\n")
    r = supplier.run(board, save(board, q))
    assert has(r["failures"], "original demo-bom.csv changed since export")


# --- the supplier file set -----------------------------------------------------------------------

def test_missing_package_is_unverified(board):
    q = good_quote(board)
    q.pop("package")
    r = supplier.run(board, save(board, q))
    assert r["status"] == "unverified" and has(r["unverified"], "files given to the supplier")


def test_zip_member_changes_must_be_declared(board):
    members = dict(GERBERS)
    members.pop("demo-PTH.drl")
    members["demo-F_Cu.gbr"] = b"%TF.FileFunction,Copper,L1,Top*%\nG04 edited*\nM02*\n"
    members["gerbers/demo-B_Cu.gbr"] = members.pop("demo-B_Cu.gbr")
    members["demo-F_Silkscreen.gbr"] = b"%TF.FileFunction,Legend,Top*%\nM02*\n"
    write_zip(board / "supplier/demo-gerbers.zip", members)
    q = rehash(board, good_quote(board))
    r = supplier.run(board, save(board, q))
    z = r["package"]["gerbers"]
    assert z["removed"] == ["demo-PTH.drl"] and z["modified"] == ["demo-F_Cu.gbr"]
    assert z["added"] == ["demo-F_Silkscreen.gbr"]
    assert z["renamed"] == [{"from": "demo-B_Cu.gbr", "to": "gerbers/demo-B_Cu.gbr"}]
    assert len(z["unexplained"]) == 4 and r["status"] == "failed"
    q["package"]["zip_changes"] = [
        {"member": "demo-PTH.drl", "change": "removed", "reason": "supplier merges drills"},
        {"member": "demo-F_Cu.gbr", "change": "modified", "reason": "comment",
         "sha256": sha(members["demo-F_Cu.gbr"])},
        {"member": "gerbers/demo-B_Cu.gbr", "change": "renamed", "from": "demo-B_Cu.gbr", "reason": "folder"},
        {"member": "demo-F_Silkscreen.gbr", "change": "added", "reason": "legend added by request"},
    ]
    r = supplier.run(board, save(board, q))
    assert r["package"]["gerbers"]["unexplained"] == [] and r["status"] == "unverified", r["failures"]
    assert has(r["unverified"], "fresh CAM review")
    q["package"]["zip_changes"].append({"member": "demo-NPTH.drl", "change": "removed", "reason": "stale"})
    r = supplier.run(board, save(board, q))
    assert has(r["failures"], "demo-NPTH.drl: declared removed")


def test_file_edited_after_upload_and_bom_change(board):
    q = good_quote(board)
    (board / "supplier/demo-bom.csv").write_bytes(BOM.replace(b"\"R1,R2\"", b"R1"))
    r = supplier.run(board, save(board, q))
    assert has(r["failures"], "supplier bom file changed since it was recorded")
    assert r["package"]["bom"]["changes"] == [{"part": "C25804", "original": ["R1", "R2"], "supplier": ["R1"]}]
    q["package"]["bom"].pop("sha256")
    r = supplier.run(board, save(board, q))
    assert has(r["unverified"], "no upload-time hash")


# --- supplier CPL adjustments --------------------------------------------------------------------

def adjust(board, rows, changes, original=None):
    write_cpl(board / "supplier/demo-cpl-jlc.csv", rows)
    q = rehash(board, good_quote(board))
    q["package"]["cpl_adjustments"] = {
        "original_sha256": original or sha((board / "out/release/demo-cpl.csv").read_bytes()),
        "changes": changes}
    return supplier.run(board, save(board, q))


U1_CHANGE = {"ref": "U1", "lcsc": "C5446", "mpn": "XC6220B331MR-G", "footprint": "SOT-23-5", "side": "top",
             "before": {"x": 20, "y": -10, "rot": 180}, "after": {"x": 20, "y": -10, "rot": 270},
             "reason": "supplier model origin rotated a quarter turn"}


def rows_with(ref, x, y, rot):
    return [(r, f"{x}", f"{y}", layer, f"{rot}") if r == ref else (r, mx, my, layer, rt)
            for r, mx, my, layer, rt in CPL]


def test_declared_adjustment_passes(board):
    r = adjust(board, rows_with("U1", 20, -10, 270), [U1_CHANGE])
    assert r["status"] == "passed", r["failures"] + r["unverified"]
    assert r["package"]["cpl"]["changed"] == ["U1"]


def test_undeclared_cpl_change_fails(board):
    r = adjust(board, rows_with("R2", 12.2, -10, 90), [])
    assert r["package"]["cpl"]["undeclared"] == ["R2"] and r["status"] == "failed"


def test_adjustment_applied_twice_fails(board):
    r = adjust(board, rows_with("U1", 20, -10, 0), [U1_CHANGE])      # 180 -> 270 -> 360
    assert r["package"]["cpl"]["double_applied"] == ["U1"]
    moved = dict(U1_CHANGE, before={"x": 20, "y": -10, "rot": 180}, after={"x": 20.3, "y": -10.1, "rot": 180})
    r = adjust(board, rows_with("U1", 20.6, -10.2, 180), [moved])
    assert r["package"]["cpl"]["double_applied"] == ["U1"]


def test_adjustment_already_in_original_export(board):
    # the rotation table now carries the correction, so the export already says 270
    write_cpl(board / "out/release/demo-cpl.csv", rows_with("U1", 20, -10, 270))
    rel = json.loads((board / "out/release/release.json").read_text())
    rel["file_hashes"]["demo-cpl.csv"]["sha256"] = sha((board / "out/release/demo-cpl.csv").read_bytes())
    (board / "out/release/release.json").write_text(json.dumps(rel))
    r = adjust(board, rows_with("U1", 20, -10, 0), [U1_CHANGE])
    assert r["status"] == "failed" and r["package"]["cpl"]["double_applied"] == ["U1"]
    r = adjust(board, rows_with("U1", 20, -10, 270), [U1_CHANGE])
    assert r["status"] == "unverified" and has(r["unverified"], "already contains this adjustment")


def test_adjustment_identity_and_original_hash(board):
    stale = dict(U1_CHANGE, footprint="SOT-23-6")                       # footprint changed under U1
    r = adjust(board, rows_with("U1", 20, -10, 270), [stale])
    assert r["package"]["cpl"]["identity"] == ["U1"] and has(r["failures"], "part changed under the same reference")
    r = adjust(board, rows_with("U1", 20, -10, 270), [U1_CHANGE], original="f" * 64)
    assert has(r["failures"], "different original CPL")
    other = dict(U1_CHANGE, before={"x": 19, "y": -10, "rot": 180})
    r = adjust(board, rows_with("U1", 20, -10, 270), [other])
    assert r["package"]["cpl"]["stale"] == ["U1"] and r["status"] == "failed"


def test_adjustment_not_applied_side_flip_and_missing_rows(board):
    r = adjust(board, list(CPL), [U1_CHANGE])
    assert r["package"]["cpl"]["not_applied"] == ["U1"]
    flip = dict(U1_CHANGE, after={"x": 20, "y": -10, "rot": 270, "layer": "bottom"})
    r = adjust(board, rows_with("U1", 20, -10, 270), [flip])
    assert has(r["failures"], "other side")
    r = adjust(board, [row for row in CPL if row[0] != "R1"] + [("R9", "1", "1", "Top", "0")], [])
    assert r["package"]["cpl"]["missing"] == ["R1"] and r["package"]["cpl"]["extra"] == ["R9"]


def test_supplier_cpl_header_aliases_and_units(board):
    text = "Designator,Mid X,Mid Y,Layer,Rotation\n" + "".join(
        f"{r},{x}mm,{y}mm,{layer},{rot}\n" for r, x, y, layer, rot in CPL)
    (board / "supplier/demo-cpl-jlc.csv").write_bytes(text.encode("utf-8-sig"))
    r = supplier.run(board, save(board, rehash(board, good_quote(board))))
    assert r["status"] == "passed", r["failures"]


# --- baseline comparison -------------------------------------------------------------------------

def test_baseline_price_change(board):
    base = good_quote(board)
    q = copy.deepcopy(base)
    q["lines"][1].update(unit_price=0.25, ext_price=1.25)
    q["costs"].update(components=1.31, total=33.81)
    r = supplier.run(board, save(board, q), baseline=save(board, base, "base.json"))
    pc = r["price_change"]
    assert pc["comparable"] and pc["total_change"] == 0.25 and not pc["bom_changed"]
    assert pc["costs"]["components"]["change"] == 0.25
    assert pc["lines"]["changed"] == [{"part": "C5446", "unit_price": {"baseline": 0.20, "quote": 0.25}}]
    assert r["status"] == "passed"


def test_baseline_with_other_basis_is_not_comparable(board):
    base = good_quote(board)
    base["basis"]["finish"] = "ENIG"
    base["excluded"] = ["tax"]
    r = supplier.run(board, save(board, good_quote(board)), baseline=save(board, base, "base.json"))
    pc = r["price_change"]
    assert not pc["comparable"] and set(pc["basis_differences"]) == {"finish", "excluded"}
    assert "costs" not in pc and r["status"] == "unverified"


def test_missing_identity_or_selection_is_not_a_confirmation(board):
    q = good_quote(board)
    del q["bound_to"]["board_sha256"]
    del q["lines"][0]["selected"]
    result = supplier.run(board, save(board, q))
    assert result["status"] == "unverified"
    assert has(result["unverified"], "selection not recorded")
    assert has(result["unverified"], "both the design and board")
    q["lines"][0]["selected"] = "false"
    assert supplier.run(board, save(board, q))["status"] == "failed"


def test_bad_quote_file_raises(board):
    p = board / "bad.json"
    p.write_text(json.dumps({"schema": "other"}))
    with pytest.raises(supplier.QuoteError):
        supplier.run(board, p)
    with pytest.raises(FileNotFoundError):
        supplier.run(board / "nowhere", save(board, good_quote(board)))


# --- documentation -------------------------------------------------------------------------------

def test_documented_example_is_a_valid_quote(tmp_path):
    text = (ROOT / "docs/supplier.md").read_text(encoding="utf-8")
    block = re.search(r"```json\n(.*?)```", text, re.S).group(1)
    q = json.loads(block)
    p = tmp_path / "quote.json"
    p.write_text(block)
    loaded = supplier.load_quote(p)
    assert loaded["schema"] == supplier.SCHEMA
    assert set(q["basis"]) >= set(supplier.REQUIRED_BASIS)
    assert set(q["costs"]) - {"total"} <= set(supplier.COST_KEYS)
