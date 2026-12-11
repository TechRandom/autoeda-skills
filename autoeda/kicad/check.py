"""Run KiCad DRC under AutoEDA's release policy and condense the result for the agent.

Runs on ordinary Python (no pcbnew):
    python -m autoeda.kicad.check board.kicad_pcb [--full] [--schematic-parity] [--timeout 900]

One call is three kicad-cli DRC runs on copies of the same board bytes, each in its own fresh
directory, at the same time:

  project      the board's .kicad_pro (setup minimums, net classes), custom rules = `(version 1)`
  fabrication  the same project plus JLC's mandatory limits for the board's real copper count
  advisory     the original project plus JLC's preferences (all warnings; never blocks)

Errors and open connections of the first two are merged; the advisory pass only adds warnings it
alone found. A separate audit reads every track's width from the board file and adds any below the
fabrication floor that KiCad did not report. In the project and fabrication passes the checks that
decide whether a board can be made (`drc_rules.CRITICAL_CHECKS`) are forced to "error" and the
project's DRC exclusions are dropped, so a project setting cannot wave a defect through.

Fail closed: the old `<stem>.drc.json` is deleted first; a missing board, a kicad-cli exit other than
0, a timeout, a missing or malformed report, a report for another file, another KiCad major version,
or a board that changed while being checked raises `DrcError` and writes no report. Only a complete
run writes `<stem>.drc.json` (atomically): KiCad's report shape (`violations`, `unconnected_items`,
`schematic_parity`) plus an `autoeda` block with the board's SHA-256, the rule files and their
hashes, each pass's counts, the width audit and diagnostics.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from autoeda.fab import drc_rules
from autoeda.fab.kicad_board import BoardFileError, read_board

DEFAULT_TIMEOUT_S = 900
KICAD_MAJOR = "10."
SEVERITIES = {"error", "warning", "exclusion", "info", "ignore"}
_RANK = {"error": 3, "exclusion": 3, "warning": 2, "info": 1, "ignore": 0}
PASSES = ("project", "fabrication", "advisory")
MANDATORY = ("project", "fabrication")


class DrcError(RuntimeError):
    """DRC could not be completed; there is no verdict (and no report on disk)."""

    def __init__(self, message: str, *, failures: dict | None = None):
        super().__init__(message)
        self.failures = failures or {}


def _cli_cmd() -> list[str]:
    """The kicad-cli command line prefix (a seam for tests)."""
    from autoeda.kicad.paths import kicad_cli
    return [str(kicad_cli())]


def report_path(pcb: Path) -> Path:
    return pcb.with_name(pcb.stem + ".drc.json")


def _timeout(timeout_s: float | None) -> float:
    if timeout_s is not None:
        return float(timeout_s)
    return float(os.environ.get("AUTOEDA_DRC_TIMEOUT_S", DEFAULT_TIMEOUT_S))


# ---------------------------------------------------------------------------------------- project

def _project_text(pro_text: str, *, mandatory: bool) -> str:
    pro = json.loads(pro_text)
    if not isinstance(pro, dict):
        raise ValueError("project file is not a JSON object")
    if mandatory:
        ds = pro.setdefault("board", {}).setdefault("design_settings", {})
        sev = ds.get("rule_severities")
        sev = dict(sev) if isinstance(sev, dict) else {}
        for k in drc_rules.CRITICAL_CHECKS:
            sev[k] = "error"
        ds["rule_severities"] = sev
        ds["drc_exclusions"] = []
    return json.dumps(pro, indent=2)


def _project_notes(pro_text: str) -> list[dict]:
    pro = json.loads(pro_text)
    ds = (pro.get("board") or {}).get("design_settings") or {}
    sev = ds.get("rule_severities") or {}
    notes = []
    relaxed = sorted(k for k in drc_rules.CRITICAL_CHECKS if k in sev and sev[k] != "error")
    if relaxed:
        notes.append({"level": "info", "message": "the project relaxes critical checks "
                      f"({', '.join(f'{k}={sev[k]}' for k in relaxed)}); the mandatory passes check them as errors"})
    excl = ds.get("drc_exclusions") or []
    if excl:
        notes.append({"level": "warning", "message": f"{len(excl)} DRC exclusion(s) in the project are not "
                      "honoured by the mandatory passes; record an approved exception instead"})
    return notes


# ------------------------------------------------------------------------------------------ passes

def _start_pass(name: str, root: Path, stem: str, pcb_bytes: bytes, pro_text: str | None,
                dru_text: str, extra: list[Path], parity: bool) -> dict:
    wd = root / name
    wd.mkdir()
    board = wd / f"{stem}.kicad_pcb"
    board.write_bytes(pcb_bytes)
    if pro_text is not None:
        (wd / f"{stem}.kicad_pro").write_text(pro_text, encoding="utf-8")
    (wd / f"{stem}.kicad_dru").write_text(dru_text, encoding="utf-8")
    for src in extra:
        shutil.copy2(src, wd / src.name)
    out = wd / f"drc-{name}-{uuid.uuid4().hex}.json"
    cmd = [*_cli_cmd(), "pcb", "drc", "--format", "json", "--units", "mm", "--severity-all",
           "--refill-zones", "-o", str(out), str(board)]
    if parity:
        cmd.insert(cmd.index("drc") + 1, "--schematic-parity")
    log = (wd / "kicad-cli.log").open("w", encoding="utf-8", errors="replace")
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    proc = subprocess.Popen(cmd, cwd=wd, stdout=log, stderr=subprocess.STDOUT, text=True, creationflags=flags)
    return {"name": name, "proc": proc, "log": log, "log_path": wd / "kicad-cli.log", "out": out,
            "parity": parity, "t0": time.time()}


def _tail(path: Path, n: int = 1500) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[-n:]
    except OSError:
        return ""


def _load_report(p: dict, stem: str) -> dict:
    """Read and validate one pass's report; raise ValueError with the reason."""
    rc = p["rc"]
    if rc != 0:
        raise ValueError(f"kicad-cli exited {rc}")
    out: Path = p["out"]
    if not out.exists():
        raise ValueError("kicad-cli wrote no report")
    if out.stat().st_mtime < p["t0"] - 2:
        raise ValueError("report predates this run")
    try:
        raw = json.loads(out.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError(f"report is not valid JSON ({exc})") from exc
    if not isinstance(raw, dict):
        raise ValueError("report is not a JSON object")
    for key in ("violations", "unconnected_items"):
        if not isinstance(raw.get(key), list):
            raise ValueError(f"report has no '{key}' list")
    if p["parity"] and not isinstance(raw.get("schematic_parity"), list):
        raise ValueError("schematic parity was asked for but the report has no 'schematic_parity' list")
    if raw.get("source") != f"{stem}.kicad_pcb":
        raise ValueError(f"report is for {raw.get('source')!r}, not {stem}.kicad_pcb")
    if raw.get("coordinate_units") != "mm":
        raise ValueError(f"report units {raw.get('coordinate_units')!r}, expected mm")
    ver = str(raw.get("kicad_version", ""))
    if not ver.startswith(KICAD_MAJOR):
        raise ValueError(f"report from KiCad {ver or '?'}; AutoEDA is pinned to KiCad {KICAD_MAJOR}x")
    for key in ("violations", "unconnected_items", "schematic_parity"):
        for v in raw.get(key) or []:
            if (not isinstance(v, dict) or not isinstance(v.get("type"), str)
                    or v.get("severity") not in SEVERITIES or not isinstance(v.get("items"), list)
                    or not all(isinstance(i, dict) for i in v["items"])):
                raise ValueError(f"malformed entry in '{key}': {str(v)[:200]}")
    return raw


def _run_passes(specs: list[tuple], timeout_s: float, stem: str) -> dict[str, dict]:
    with tempfile.TemporaryDirectory(prefix="autoeda-drc-") as tmp:
        root = Path(tmp)
        started: list[dict] = []
        failures: dict[str, str] = {}
        try:
            for spec in specs:
                started.append(_start_pass(spec[0], root, stem, *spec[1:]))
            deadline = time.time() + timeout_s
            for p in started:
                try:
                    p["rc"] = p["proc"].wait(timeout=max(0.1, deadline - time.time()))
                except subprocess.TimeoutExpired:
                    p["rc"] = None
                    failures[p["name"]] = f"timed out after {timeout_s:.0f} s"
        finally:
            for p in started:
                if p["proc"].poll() is None:
                    p["proc"].kill()
                    try:
                        p["proc"].wait(timeout=30)
                    except subprocess.TimeoutExpired:
                        pass
                p["log"].close()
        reports: dict[str, dict] = {}
        for p in started:
            if p["name"] in failures:
                continue
            try:
                reports[p["name"]] = _load_report(p, stem)
                reports[p["name"]]["_seconds"] = round(time.time() - p["t0"], 1)
            except ValueError as exc:
                failures[p["name"]] = f"{exc}\n{_tail(p['log_path'])}".strip()
        if failures:
            raise DrcError("DRC did not complete: " + "; ".join(f"{k}: {v.splitlines()[0]}" for k, v in failures.items()),
                           failures=failures)
        return reports


# ------------------------------------------------------------------------------------------- merge

def _key(v: dict) -> tuple:
    items = v.get("items") or []
    uuids = tuple(sorted(str(i.get("uuid", "")) for i in items))
    if items and all(uuids):
        return (v.get("type"), uuids)
    return (v.get("type"), v.get("description"),
            tuple((i.get("description"), json.dumps(i.get("pos"), sort_keys=True)) for i in items))


def _merge_into(merged: dict, order: list, v: dict, tier: str, *, severity: str | None = None) -> None:
    k = _key(v)
    sev = severity or ("error" if v["severity"] == "exclusion" else v["severity"])
    if k not in merged:
        e = {kk: vv for kk, vv in v.items()} | {"severity": sev, "tier": [tier]}
        merged[k] = e
        order.append(k)
        return
    e = merged[k]
    if tier not in e["tier"]:
        e["tier"].append(tier)
    if _RANK[sev] > _RANK[e["severity"]]:
        e["severity"] = sev
    if v.get("description") != e.get("description"):
        descs = e.setdefault("descriptions", [e.get("description")])
        if v.get("description") not in descs:
            descs.append(v.get("description"))


def _merge(reports: dict[str, dict], board, rules: drc_rules.RuleSet, parity: bool) -> tuple[dict, list, list]:
    merged: dict = {}
    order: list = []
    for tier in MANDATORY:
        for v in reports[tier]["violations"]:
            _merge_into(merged, order, v, tier)
    adv: dict = {}
    adv_order: list = []
    for v in reports["advisory"]["violations"]:
        if _key(v) not in merged:
            _merge_into(adv, adv_order, v | {"kicad_severity": v["severity"]}, "advisory", severity="warning")
    # Width audit: every track below the floor, straight from the board file.
    floor = rules.track_min_mm
    narrow = [t for t in board.tracks if t.width < floor - 1e-9]
    reported = {str(i.get("uuid")) for v in merged.values() if v.get("type") == "track_width"
                and v["severity"] == "error" for i in v.get("items", [])}
    audit = []
    for t in sorted(narrow, key=lambda t: (t.width, t.net, t.layer)):
        audit.append({"net": t.net, "layer": t.layer, "width_mm": t.width, "kind": t.kind,
                      "start": list(t.start), "end": list(t.end), "uuid": t.uuid,
                      "reported_by_kicad": t.uuid in reported})
        if t.uuid not in reported:
            v = {"type": "track_width", "severity": "error",
                 "description": f"Track width (AutoEDA audit: fabrication floor {floor:.4f} mm; actual {t.width:.4f} mm)",
                 "items": [{"description": f"Track [{t.net}] on {t.layer}",
                            "pos": {"x": t.start[0], "y": t.start[1]}, "uuid": t.uuid}]}
            _merge_into(merged, order, v, "audit")
    parity_list = []
    if parity:
        for v in reports["project"].get("schematic_parity") or []:
            parity_list.append(v)
            _merge_into(merged, order, v, "parity")
    unconnected: dict = {}
    u_order: list = []
    for tier in MANDATORY:
        for v in reports[tier]["unconnected_items"]:
            _merge_into(unconnected, u_order, v, tier, severity="error")
    return ([merged[k] for k in order] + [adv[k] for k in adv_order], [unconnected[k] for k in u_order],
            [audit, parity_list])


# --------------------------------------------------------------------------------------------- run

def run_drc(pcb: Path, *, schematic_parity: bool = False, timeout_s: float | None = None) -> dict:
    """Check `pcb` under the release policy; write and return `<stem>.drc.json` (see the module doc).

    Raises DrcError when there is no trustworthy verdict. A returned report can still fail: look
    at `condense(report)["ok"]` (no errors and no open connections)."""
    pcb = Path(pcb).resolve()
    report = report_path(pcb)
    report.unlink(missing_ok=True)   # never let yesterday's verdict stand in for today's
    stem = pcb.stem
    try:
        data = pcb.read_bytes()
    except OSError as exc:
        raise DrcError(f"cannot read board {pcb}: {exc}") from exc
    try:
        board = read_board(pcb, data)
    except BoardFileError as exc:
        raise DrcError(f"cannot read board {pcb}: {exc}") from exc
    try:
        rules = drc_rules.rules_for(len(board.copper_layers))
    except drc_rules.RulesError as exc:
        raise DrcError(str(exc)) from exc

    diagnostics: list[dict] = []
    policy_violations: list[dict] = []
    pro = pcb.with_suffix(".kicad_pro")
    project_hash = None
    if pro.exists():
        try:
            project_bytes = pro.read_bytes()
            pro_text = project_bytes.decode("utf-8")
            project_hash = hashlib.sha256(project_bytes).hexdigest()
            mand_pro = _project_text(pro_text, mandatory=True)
            adv_pro = _project_text(pro_text, mandatory=False)
            diagnostics += _project_notes(pro_text)
        except (ValueError, OSError) as exc:
            raise DrcError(f"cannot read project {pro}: {exc}") from exc
    else:
        mand_pro = adv_pro = None
        policy_violations.append({
            "type": "autoeda_project_missing", "severity": "error", "tier": ["policy"],
            "description": f"No {pro.name} beside the board: its net classes and setup minimums cannot be checked",
            "items": []})
    own = pcb.with_suffix(".kicad_dru")
    if own.exists() and own.read_bytes() != rules.mandatory.read_bytes():
        diagnostics.append({"level": "info", "message": f"{own.name} beside the board is not used: the passes use "
                            f"the canonical {rules.mandatory.name} and {rules.advisory.name}"})
    if board.duplicate_refs:
        policy_violations.append({
            "type": "autoeda_duplicate_reference", "severity": "error", "tier": ["policy"],
            "description": f"Duplicate references on the board: {', '.join(board.duplicate_refs)}", "items": []})

    extra = [p for p in (pcb.with_name("fp-lib-table"),) if p.exists()]
    parity_extra: list[Path] = []
    if schematic_parity:
        sch = pcb.with_suffix(".kicad_sch")
        if not sch.exists():
            raise DrcError(f"schematic parity asked for, but there is no {sch.name} beside the board")
        parity_extra = sorted(pcb.parent.glob("*.kicad_sch")) + [p for p in (pcb.with_name("sym-lib-table"),) if p.exists()]

    rule_hashes = rules.describe()
    specs = [
        ("project", data, mand_pro, "(version 1)\n", extra + parity_extra, schematic_parity),
        ("fabrication", data, mand_pro, rules.mandatory.read_text(encoding="utf-8"), extra, False),
        ("advisory", data, adv_pro, rules.advisory.read_text(encoding="utf-8"), extra, False),
    ]
    t0 = time.time()
    reports = _run_passes(specs, _timeout(timeout_s), stem)
    try:
        after = pcb.read_bytes()
    except OSError as exc:
        raise DrcError(f"board disappeared while being checked: {exc}") from exc
    if after != data:
        raise DrcError(f"{pcb.name} changed while DRC ran; run it again on a board nobody is writing")
    try:
        if (hashlib.sha256(pro.read_bytes()).hexdigest() if pro.exists() else None) != project_hash:
            raise DrcError("Project changed while DRC ran")
        if rule_hashes != rules.describe():
            raise DrcError("Rules changed while DRC ran")
    except OSError as exc:
        raise DrcError(f"Cannot recheck DRC inputs: {exc}") from exc

    violations, unconnected, (audit, parity_list) = _merge(reports, board, rules, schematic_parity)
    violations = policy_violations + violations
    passes = {name: {"errors": sum(v["severity"] in ("error", "exclusion") for v in r["violations"]),
                     "warnings": sum(v["severity"] == "warning" for v in r["violations"]),
                     "unconnected": len(r["unconnected_items"]), "seconds": r["_seconds"]}
              for name, r in reports.items()}
    errors = sum(v["severity"] == "error" for v in violations)
    first = reports["project"]
    merged = {
        "$schema": first.get("$schema"),
        "coordinate_units": "mm",
        "date": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "kicad_version": first.get("kicad_version"),
        "source": pcb.name,
        "violations": violations,
        "unconnected_items": unconnected,
        "schematic_parity": parity_list,
        "autoeda": {
            "policy": drc_rules.POLICY_VERSION,
            "board": str(pcb),
            "board_sha256": board.sha256,
            "copper_layers": len(board.copper_layers),
            "project_sha256": project_hash,
            "rules": rule_hashes,
            "schematic_parity": schematic_parity,
            "passes": passes,
            "seconds": round(time.time() - t0, 1),
            "width_audit": audit,
            "diagnostics": diagnostics,
            "ok": errors == 0 and not unconnected,
        },
    }
    tmp = report.with_name(f".{report.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(merged, indent=2), encoding="utf-8")
    os.replace(tmp, report)
    return merged


# ---------------------------------------------------------------------------------------- condense

_NET = re.compile(r"\[([^\]]+)\]")
_LAYER = re.compile(r"\bon ([A-Za-z0-9_.]+\.(?:Cu|Cuts|Mask|Paste|Silkscreen|SilkS|CrtYd|Courtyard|Fab))\b")
_REFD = re.compile(r"\bof ([A-Z]+[0-9]+)\b")
_RULE = re.compile(r"\((.*)\)\s*$")

HINTS = {
    "track_width": "Track narrower than the limit: reroute or widen it on {where}; if its net class is "
                   "below the limit, change the class too.",
    "clearance": "Copper too close on {where}: move or reroute locally, and check the net classes' clearance.",
    "copper_edge_clearance": "Copper too near the board edge on {where}: move it inwards or move the outline.",
    "hole_clearance": "A hole is too close to copper on {where}: move the via or track.",
    "hole_to_hole": "Two holes are too close: move one of the vias or pads.",
    "annular_width": "Via or pad ring too thin: use a bigger via (diameter at least hole + twice the ring).",
    "drill_out_of_range": "Hole size out of range: change the via or pad drill.",
    "unconnected_items": "Connection still open: route it (more routing rounds) or look for fenced pins "
                         "(autoeda.kicad.escape).",
    "shorting_items": "Two nets touch: reroute the copper involved.",
    "tracks_crossing": "Tracks of different nets cross: reroute one of them.",
    "courtyards_overlap": "Parts overlap: move one (placer --repair keeps the rest).",
    "autoeda_project_missing": "Rebuild the board (build_board writes the project) or restore the .kicad_pro.",
}


def _enrich(v: dict) -> dict:
    texts = [i.get("description") or "" for i in v.get("items", [])]
    nets = sorted({n for t in texts for n in _NET.findall(t)})
    layers = sorted({m for t in texts for m in _LAYER.findall(t)})
    refs = sorted({m for t in texts for m in _REFD.findall(t)})
    rule = _RULE.search(v.get("description") or "")
    where = "; ".join(filter(None, [("net " if len(nets) == 1 else "nets ") + ", ".join(nets) if nets else "",
                                    ", ".join(layers), ("at " + ", ".join(refs)) if refs else ""])) or "the marked items"
    out = {"nets": nets, "layers": layers, "refs": refs}
    if rule:
        out["rule"] = rule.group(1).strip()
    if v.get("type") in HINTS:
        out["hint"] = HINTS[v["type"]].format(where=where)
    return out


def condense(raw: dict) -> dict:
    """Group a DRC report for the agent. Fails closed: a report without both violation lists raises."""
    if not isinstance(raw, dict):
        raise ValueError("DRC report is not a JSON object")
    for key in ("violations", "unconnected_items"):
        if not isinstance(raw.get(key), list):
            raise ValueError(f"DRC report has no '{key}' list: not a complete report")

    def items(v: dict) -> list[dict]:
        return [{"what": i.get("description"), "at": i.get("pos")} for i in v.get("items", [])]

    violations = []
    for v in raw["violations"]:
        sev = "error" if v.get("severity") == "exclusion" and "advisory" not in (v.get("tier") or []) else v.get("severity")
        e = {"type": v.get("type"), "severity": sev, "message": v.get("description"), "items": items(v)}
        if v.get("tier"):
            e["tier"] = v["tier"]
        if v.get("descriptions"):
            e["messages"] = v["descriptions"]
        violations.append(e | _enrich(v))
    unconnected = [{"message": v.get("description"), "items": items(v)} | _enrich(v | {"type": "unconnected_items"})
                   for v in raw["unconnected_items"]]
    errors = [v for v in violations if v["severity"] == "error"]
    meta = raw.get("autoeda") or {}
    policy = meta.get("policy")
    tiers = Counter(t for v in violations for t in (v.get("tier") or ["kicad"]))
    return {
        "ok": policy is not None and not errors and not unconnected,
        "policy": policy,
        "board_sha256": meta.get("board_sha256"),
        "project_sha256": meta.get("project_sha256"),
        "copper_layers": meta.get("copper_layers"),
        "errors": len(errors),
        "warnings": len(violations) - len(errors),
        "advisory": sum("advisory" in (v.get("tier") or []) for v in violations),
        "unconnected": len(unconnected),
        "by_type": dict(Counter(f"{v['severity']}:{v['type']}" for v in violations)),
        "by_tier": dict(tiers),
        "violations": violations,
        "unconnected_items": unconnected,
        "width_audit": meta.get("width_audit", []),
        "diagnostics": meta.get("diagnostics", []),
        "passes": meta.get("passes", {}),
        "rules": meta.get("rules"),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("board", type=Path)
    ap.add_argument("--full", action="store_true", help="print every violation, not just the summary")
    ap.add_argument("--schematic-parity", action="store_true")
    ap.add_argument("--timeout", type=float, default=None, help=f"seconds for all passes (default {DEFAULT_TIMEOUT_S})")
    a = ap.parse_args(argv)
    try:
        summary = condense(run_drc(a.board, schematic_parity=a.schematic_parity, timeout_s=a.timeout))
    except DrcError as exc:
        print(json.dumps({"ok": False, "error": str(exc), "failures": exc.failures}, indent=2))
        return 2
    if not a.full:
        blocking = [v for v in summary["violations"] if v["severity"] == "error"]
        summary = {k: summary[k] for k in ("ok", "errors", "warnings", "advisory", "unconnected", "by_type",
                                           "by_tier", "diagnostics", "passes")} | {
            "first_errors": blocking[:8], "first_unconnected": summary["unconnected_items"][:8],
            "narrow_tracks": summary["width_audit"][:8]}
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
