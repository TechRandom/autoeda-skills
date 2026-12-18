"""Read-only checks before placement. No netlist generator, router or supplier calls."""
from collections import Counter
from pathlib import Path

from autoeda import reports, stages
from autoeda.project import read, validate


def repeated_blockers(board: Path) -> list[dict]:
    """Group stable findings once per trial, ignoring generic review reminders."""
    counts = Counter()
    for file in (board / "out" / "runs").glob("*/manifest.json"):
        try:
            m = read(file)
        except (ValueError, OSError):
            continue
        if not isinstance(m, dict) or m.get("status") not in ("failed", "rejected"):
            continue
        seen = set()
        for item in m.get("blockers", []):
            if isinstance(item, str):
                if item.startswith("Review "):
                    continue
                item = {"message": item.splitlines()[0] if item else ""}
            if not isinstance(item, dict):
                continue
            message = item.get("message") or item.get("description") or item.get("id")
            if message:
                key = item.get("check") or item.get("type") or item.get("rule")
                seen.add((m.get("stage"), key, str(message), tuple(sorted(item.get("refs") or []))))
        counts.update(seen)
    return [{"stage": stage, "check": check, "message": msg, "refs": refs, "runs": count}
            for (stage, check, msg, refs), count in counts.most_common() if count > 1]


def run(board: Path, *, baseline: Path | None = None) -> dict:
    design = validate(read(board / "design.json"))
    findings = stages.design_findings(design, board / "design.json")
    if not design["parts"]:
        findings.append({"severity": "error", "check": "empty", "message": "Add parts before placing"})
    parts = reports.parts(board)
    process = design.get("build", {})
    sides = Counter(p.get("side", "top") for p in design["parts"] if not p.get("dnp"))
    checks = {}
    if "firmware" in design or baseline:
        from autoeda import firmware
        checks["firmware"] = firmware.run(board, baseline=baseline)
    if "motion" in design:
        from autoeda.mech import motion
        checks["motion"] = motion.run(board)
    gap = [name for name in ("firmware", "motion") if name not in design]
    diagnostic = design.get("routing", {}).get("diagnostic_route") is True
    failed = any(f["severity"] == "error" for f in findings) or any(
        item["status"] == "failed" for item in checks.values())
    uncertain = (diagnostic or any(f["severity"] == "warning" for f in findings)
                 or any(item["status"] != "passed" for item in checks.values()))
    return {
        "status": "failed" if failed else "unverified" if uncertain else "passed",
        "findings": findings, "checks": checks, "undeclared": gap,
        "repeat_blockers": repeated_blockers(board), "diagnostic_only": diagnostic,
        "manufacturing": {"requested_boards": process.get("boards"), "fitted_by_side": sides,
                          "copper_layers": design["board"].get("copper_layers"),
                          "catalog": parts["catalog_snapshot"], "parts_estimate": parts["summary"],
                          "unpriced": parts["unpriced"],
                          "review": ["Confirm assembly tier for both sides"] if len(sides) > 1 else []},
        "not_checked": ["Actual copper and returns", "Supplier availability and quote", "Physical assembly"],
    }
