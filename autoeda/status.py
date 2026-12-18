"""Reconstruct handoff state from files. No subprocess or filesystem writes."""
from __future__ import annotations

import re
from pathlib import Path

from autoeda import gates
from autoeda.project import PROFILE, catalog_stamp, check_name, fingerprints, read, run_dir
from autoeda.runs import intact


def _cached_drc(d, design):
    path = d / "out" / (check_name(design["name"]) + ".drc.json")
    if not path.exists():
        return None
    raw = read(path)
    errors = [v for v in raw["violations"] if v["severity"] == "error"]
    floor = 0.09 if design["board"].get("copper_layers", 2) >= 4 else 0.10
    hidden = []
    for v in raw["violations"]:
        if v.get("type") not in ("track_width", "clearance"):
            continue
        match = re.search(r"actual ([0-9.]+) mm", v["description"])
        if match and float(match[1]) < floor:
            hidden.append({"check": v["type"], "actual_mm": float(match[1]), "minimum_mm": floor,
                           "items": [i.get("description") for i in v.get("items", [])]})
    return {"evidence": "historical", "errors": len(errors), "opens": len(raw["unconnected_items"]),
            "below_fabrication_minimum": hidden}


def status(d: Path) -> dict:
    from autoeda.handoff import current as handoff
    inputs = fingerprints(d)
    design = read(d / "design.json") if (d / "design.json").exists() else {}
    profile = read(PROFILE) | design.get("profile", {})
    records, blockers, approved = [], [], {}
    latest = {}
    for g in gates.list_gates(d):
        current = gates.currency(d, g, inputs)
        kind = g["kind"]
        records.append({k: g[k] for k in ("id", "kind", "status", "question", "run", "error") if k in g}
                       | {"currency": current})
        if g["status"] == "superseded":
            continue
        if g["status"] in ("open", "corrupt"):
            blockers.append(f"{g['id']} is {g['status']}")
        if kind != "approval":
            latest[kind] = g
            approved[kind] = g if current == "current" and g["status"] == "approved" else None
    for g in latest.values():
        if g["status"] == "changes":
            blockers.append(f"{g['id']} has requested changes")
    pending = [g["id"] for g in records if g["status"] == "open"]
    if any(g.endswith("-order") for g in pending) and len(pending) > 1:
        blockers.append("Resolve upstream decisions before reopening order review")
    items = []
    for f in sorted((d / "out/runs").glob("*/manifest.json"), reverse=True):
        try:
            m = read(f)
            items.append({k: m.get(k) for k in ("run", "status", "stage", "updated", "blockers", "results")} |
                         {"inputs_current": inputs == m["inputs"], "path": str(f),
                          "review": m.get("review", {})})
        except (KeyError, OSError, ValueError):
            blockers.append(f"Unreadable run record {f}")
    accepted = read(d / "accepted.json") if (d / "accepted.json").exists() else {}
    selected = accepted.get("run")
    current = False
    if selected:
        current = inputs == accepted["inputs"] and intact(run_dir(d, selected), accepted)
        if not current:
            blockers.append("Accepted run has missing or changed inputs or outputs")
    else:
        blockers.append("No reviewed run selected")
    legacy = _cached_drc(d, design) if design else None
    if legacy and not current:
        if legacy["below_fabrication_minimum"]:
            blockers.append("Legacy package has copper below fabrication limits")
        if legacy["errors"] or legacy["opens"]:
            blockers.append("Historical DRC reports errors or unconnected items")
    release_dir = run_dir(d, selected) if current else d
    release = release_dir / "out/release/release.json"
    package = read(release) if release.is_file() else None
    rotations = len(package.get("rotation_unverified", [])) if package else None
    if rotations:
        blockers.append(f"{rotations} unverified placements")
    if not (current and package and package.get("status") == "candidate" and
            accepted.get("results", {}).get("release") == "candidate"):
        blockers.append("No current candidate package")
    if package:
        blockers.extend(package.get("problems", []))
    if current:
        if accepted["results"].get("verify") != "passed":
            blockers.append("Verification has incomplete evidence")
        if any(accepted["results"].get(s) == "unverified" for s in ("enclosure", "assembly")):
            blockers.append("Mechanical fit or assembly has unresolved findings")
        for kind in ("layout", "enclosure", "order"):
            if approved.get(kind) and approved[kind].get("run") != selected:
                blockers.append(f"{kind} review belongs to another run")
    missing = [k for k in profile["approval"] if not approved.get(k)]
    if missing:
        blockers.append("Missing current reviews for " + ", ".join(missing))
    files = [str(d / f) for f in ("brief.md", "spec.md", "decisions.md", "design.json", "netlist.py", "accepted.json")
             if (d / f).exists()]
    return {"board": design.get("name", d.name), "files": files, "catalog": catalog_stamp(),
            "handoff": handoff(d, inputs),
            "gates": records, "open": pending, "runs": items, "accepted": selected,
            "legacy_drc": legacy, "unverified_placements": rotations, "blockers": blockers,
            "status": "blocked" if blockers else "reviewed", "order_authorized": False,
            "next": pending[-1] if pending else missing[0] if missing else "review evidence"}
