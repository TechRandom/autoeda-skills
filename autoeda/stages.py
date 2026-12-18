"""A single bounded stage, run in its own process by the local runner."""
from __future__ import annotations

import json
import sys
from dataclasses import asdict
from pathlib import Path

from autoeda.project import read, save, validate

STAGES = ("check", "place", "route", "verify", "enclosure", "assembly", "render", "release")
EXTRA = ("simulate", "schematic", "audit", "concept", "fit", "si", "reroute", "optimize", "repair")


def sequence(target: str, existing: bool = False) -> list[str]:
    if existing and target in ("place", "route"):
        raise ValueError("Omit --from-pcb to place or route a new board")
    if not existing and target in ("audit", "fit", "si", "reroute", "optimize", "repair"):
        raise ValueError(f"{target} requires --from-pcb")
    if target in EXTRA:
        return [target]
    order = list(STAGES[:STAGES.index(target) + 1])
    if target == "release":
        order = ["check", "place", "route", "verify", "release"]
    if existing:
        order = [s for s in order if s not in ("place", "route")]
    return order


def design_findings(design, path):
    from autoeda.checks import intent
    from autoeda.checks.design_check import check
    from autoeda.parts.catalog import Catalog
    try:
        catalog = Catalog()
    except FileNotFoundError:
        catalog = None
    try:
        findings = [asdict(f) for f in check(design, catalog, intent.load(path, design))]
    finally:
        if catalog:
            catalog.close()
    if not catalog:
        findings.append({"severity": "warning", "check": "catalog", "message": "No stock or price verification"})
    return findings


def board_problems(design, pcb):
    from autoeda.fab.kicad_board import read_board
    from autoeda.fab.release_check import design_vs_board
    return [{"severity": "error", "check": "board", "message": problem}
            for problem in design_vs_board(design, read_board(pcb))]


def simulation_design(design, audit):
    """Use the audited feed for each pulse load. Never treat a plane as zero ohms."""
    paths = {}
    for net in audit.get("power", {}).get("paths", []):
        if len(net.get("sources", [])) != 1:
            continue
        for load in net.get("loads_measured", []):
            value = load.get("r_mohm_at_60c")
            if value is None or load.get("pour_in_parallel") or load.get("from") != net["sources"][0]:
                continue
            key = f"{net['net']}:{load['from']}:{load['to']}"
            paths[key] = {"ohm": value / 1000,
                          "source": f"audit.json {key}, 60 C feed only, PCB {audit['board']['sha256']}"}
    if not paths:
        return design
    return design | {"sim": design.get("sim", {}) | {"routed_paths": paths}}


def execute(root: Path, stage: str) -> dict:
    path = root / "design.json"
    design = read(path)
    out = root / "out"
    out.mkdir(exist_ok=True)
    if stage == "concept":
        from autoeda.mech.concept import draw
        return draw(design, out / "concept.png")
    validate(design)
    pcb = out / (design["name"] + ".kicad_pcb")
    if stage in ("optimize", "repair"):
        from autoeda.kicad.finish import trial
        if issues := board_problems(design, pcb):
            return {"status": "failed", "findings": issues}
        return trial(design, pcb, stage)
    if stage == "reroute":
        from autoeda.kicad.retry import reroute
        if issues := board_problems(design, pcb):
            return {"status": "failed", "findings": issues}
        return reroute(design, pcb)
    if stage == "check":
        findings = design_findings(design, path)
        if not design["parts"]:
            findings.append({"severity": "error", "check": "empty", "message": "Add parts before circuit checks"})
        status = "unverified" if design.get("routing", {}).get("diagnostic_route") is True else "passed"
        checks = {}
        if "firmware" in design:
            from autoeda import firmware
            result = firmware.run(root)
            save(root / "firmware.json", result)
            checks["firmware"] = result
            if result["status"] != "passed":
                status = result["status"]
        return checks | {"findings": findings, "status": "failed" if any(f["severity"] == "error" for f in findings) else status}
    if stage in ("place", "route"):
        from autoeda.pipeline import run
        log = run(path, through=stage)
        status = "unverified" if log.get("diagnostic") else "passed"
        return {"status": status if stage + "d" in log else "failed", "steps": log}
    if stage == "simulate":
        from autoeda.sim import run
        return run(path)
    if stage == "si":
        from autoeda.sim.si import run
        if not design.get("routing", {}).get("channels"):
            return {"status": "unverified", "reason": "Declare routing.channels to simulate a routed channel"}
        audit = execute(root, "audit")
        result = run(root, design, pcb, audit)
        if audit["status"] == "failed":
            return result | {"status": "failed", "findings": audit["findings"]}
        return result
    if stage == "schematic":
        from autoeda.schematic import run
        return run(path, pcb if pcb.exists() else None)
    if stage == "audit":
        from autoeda.checks.intent import load
        from autoeda.kicad.audit import run
        from autoeda.kicad.thermal_report import write
        intent = load(path, design) or {}
        result = run(path, pcb, currents=intent.get("currents_a"))
        write(out, result)
        return result
    if stage == "fit":
        from autoeda.mech.interface import build_mechanical
        if issues := board_problems(design, pcb):
            return {"status": "failed", "findings": issues}
        result = {"mechanical": build_mechanical(path, pcb), "enclosure": execute(root, "enclosure")}
        if result["enclosure"].get("built", True):
            result["assembly"] = execute(root, "assembly")
        outcomes = {r.get("status") for r in result.values()}
        incomplete = result["mechanical"].get("no_3d_model") or "unverified" in outcomes
        result["status"] = "failed" if "failed" in outcomes else "unverified" if incomplete else "passed"
        return result
    if stage == "verify":
        from autoeda.kicad.check import condense, run_drc
        from autoeda.mech.interface import build_mechanical
        from autoeda import reports
        drc = condense(run_drc(pcb))
        checks = {"drc": drc, "findings": design_findings(design, path) + board_problems(design, pcb)}
        if not drc["ok"] or any(f["severity"] == "error" for f in checks["findings"]):
            return checks | {"status": "failed"}
        checks["mechanical"] = build_mechanical(path, pcb)
        if design.get("board", {}).get("mounting"):
            from autoeda.mech.supports import report
            checks["supports"] = report(design)
        checks["board"] = reports.board(root)
        for key in ("audit", "schematic"):
            checks[key] = execute(root, key)
        from autoeda.sim import run as simulate
        checks["simulate"] = simulate(path, design=simulation_design(design, checks["audit"]))
        states = {checks[k].get("status") for k in ("audit", "schematic", "simulate")}
        if "firmware" in design:
            from autoeda import firmware
            checks["firmware"] = firmware.run(root, out=out / "firmware")
            save(root / "firmware.json", checks["firmware"])
            states.add(checks["firmware"]["status"])
        if "motion" in design:
            from autoeda.mech import motion
            checks["motion"] = motion.run(root)
            save(root / "motion.json", checks["motion"])
            states.add(checks["motion"]["status"])
        if design.get("routing", {}).get("channels"):
            from autoeda.sim.si import run as simulate_si
            checks["si"] = simulate_si(root, design, pcb, checks["audit"])
            states.add(checks["si"]["status"])
        if checks["mechanical"].get("no_3d_model") or any(
                f.get("severity") == "warning" for f in checks["findings"]):
            states.add("unverified")
        checks["status"] = "failed" if "failed" in states else "passed" if states == {"passed"} else "unverified"
        return checks
    if stage == "enclosure":
        if any((root / f"case-study.{ext}").exists() for ext in ("json", "step")):
            from autoeda.mech.case_study import evaluate
            return evaluate(root, pcb)
        from autoeda.mech.enclosure import write
        result = write(path)
        if result["interference"] or not result.get("built", True) or not result["checks"]["ok"]:
            result["status"] = "failed"
        elif result["checks"]["counts"]["warning"]:
            result["status"] = "unverified"
        return result
    if stage == "assembly":
        if (root / "case-study.json").exists() or (root / "case-study.step").exists():
            return {"status": "unverified", "built": False,
                    "not_checked": ["Imported case studies need a separate assembly path review."]}
        from autoeda.mech.assembly import write
        result = write(path)
        if not result["checks_ok"]:
            result["status"] = "failed"
        elif result["checks"]["warning"] or result["no_3d_model"]:
            result["status"] = "unverified"
        return result
    if stage == "render":
        if (root / "case-study.json").exists() or (root / "case-study.step").exists():
            return {"status": "unverified", "built": False,
                    "not_checked": ["Render the imported case STEP in its mechanical frame."]}
        from autoeda.mech.render import render
        return render(path, quick=True)
    if stage == "release":
        from autoeda.fab.jlc import build_release
        from autoeda.project import sha
        verification = read(root / "verify.json")
        if (verification["status"] not in ("passed", "unverified") or
                verification["audit"]["board"]["sha256"] != sha(pcb) or
                verification["drc"]["board_sha256"] != sha(pcb)):
            raise ValueError("Release requires verification of the exact routed PCB")
        result = build_release(path, pcb)
        if result["status"] != "candidate":
            return result | {"status": "failed"}
        return result
    raise ValueError(stage)


if __name__ == "__main__":
    directory, name = Path(sys.argv[1]), sys.argv[2]
    result = execute(directory, name)
    result.setdefault("status", "passed")
    save(directory / (name + ".json"), result)
    print(json.dumps({"stage": name, "status": result["status"]}), flush=True)
