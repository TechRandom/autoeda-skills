"""Targeted circuit simulation with evidence (docs/simulation.md).

    from autoeda.sim import run
    result = run(Path("spike/usb_ldo/design.json"))          # spice="auto": use ngspice if found
    result["status"]      # "passed" | "failed" | "unverified"

Writes everything under <design folder>/out/sim/ (cleared first, so no stale evidence survives):
sim.json (this result), requirements.json, cases/<id>.json, spice/<id>/<corner>.cir|.log|.data,
plots/*.svg, bench.md, bench.json, report.md, measurements.template.json. Readings recorded by hand
go in <design folder>/measurements.json, which a run reads and never writes.
"""

from __future__ import annotations

import datetime as _dt
import json
import platform
import shutil
from pathlib import Path

from autoeda.sim import blocks, engine, ngspice, report
from autoeda.sim.circuit import LIBRARY_PATH, Circuit, sha256

__all__ = ["run", "SPICE_MODES"]
SPICE_MODES = ("auto", "off", "require")


def _measurements(board_dir: Path) -> tuple[dict, str | None]:
    p = board_dir / "measurements.json"
    if not p.exists():
        return {}, None
    data = json.loads(p.read_text(encoding="utf-8"))
    return data.get("measurements", data), str(p)


def run(design_path: Path | str, *, spice: str = "auto", ngspice_path: Path | str | None = None,
        out_dir: Path | str | None = None, design: dict | None = None) -> dict:
    """Simulate a design's supported blocks and write the evidence.

    spice: "auto" (use ngspice when found; its absence leaves simulated = not_run), "off", or
    "require" (absence makes every SPICE-backed requirement unverified). `ngspice_path` overrides the
    search. `design` lets a caller pass an already loaded (or modified) design; it is still recorded
    against `design_path`. Returns the summary also written to out/sim/sim.json.
    """
    if spice not in SPICE_MODES:
        raise ValueError(f"spice must be one of {SPICE_MODES}")
    design_path = Path(design_path)
    on_disk = json.loads(design_path.read_bytes().decode("utf-8"))
    modified = design is not None and design != on_disk
    design = on_disk if design is None else design
    out = Path(out_dir) if out_dir else design_path.parent / "out" / "sim"
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    started = _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")

    exe = Path(ngspice_path) if ngspice_path else (ngspice.find() if spice != "off" else None)
    if exe is not None and not exe.exists():
        exe = None
    ng = {"status": "off" if spice == "off" else ("found" if exe else "not found"),
          "path": str(exe) if exe else None, "mode": spice,
          "version": ngspice.version(exe) if exe else None}

    circuit = Circuit(design)
    cases = blocks.generate(circuit)
    gaps = blocks.gaps(circuit)
    measurements, meas_path = _measurements(design_path.parent)
    evidence = [engine.evaluate(c, spice_mode=spice, exe=exe, out_dir=out, measurements=measurements)
                for c in cases]

    counts = {k: 0 for k in ("passed", "failed", "unverified", "info")}
    for ev in evidence:
        counts[ev["status"]] += 1
    rcounts = {k: 0 for k in ("passed", "failed", "unverified")}
    for ev in evidence:
        for r in ev["requirements"]:
            rcounts[r["status"]] += 1
    status = ("failed" if counts["failed"] else "unverified" if counts["unverified"] or not rcounts["passed"]
              else "passed")
    lib = json.loads(LIBRARY_PATH.read_text(encoding="utf-8"))
    summary = {
        "status": status,
        "design": {"path": str(design_path), "name": design.get("name", design_path.parent.name),
                   "sha256": sha256(design_path)},
        "out_dir": str(out),
        "counts": counts,
        "requirement_counts": rcounts,
        "cases": [{"id": ev["case"]["id"], "block": ev["case"].get("block"), "title": ev["case"].get("title", ""),
                   "status": ev["status"], "problems": ev["problems"],
                   "requirements": {r["id"]: r["status"] for r in ev["requirements"]}} for ev in evidence],
        "requirements": [{k: r[k] for k in ("id", "status", "text", "limit_text")} |
                         {"calculated": r["calculated"]["status"], "simulated": r["simulated"]["status"],
                          "measured": r["measured"]["status"]} for ev in evidence for r in ev["requirements"]],
        "gaps": gaps,
        "ngspice": ng,
        "provenance": {
            "started_utc": started,
            "design_sha256": sha256(design_path),
            "design_modified_in_memory": modified,
            "library": {"path": str(LIBRARY_PATH), "sha256": sha256(LIBRARY_PATH), "revision": lib.get("_revision"),
                        "entries_used": {m: lib[m].get("vout_source") or lib[m].get("source") or "see library"
                                         for m in sorted(circuit.used_lib)}},
            "part_models": circuit.used_models,
            "measurements": meas_path,
            "python": platform.python_version(),
            "corners": "every combination of range ends (one-at-a-time above "
                       f"{10} ranged inputs); SPICE at nominal and each requirement's worst corner",
            "agree_rel": engine.AGREE_REL,
        },
    }
    return report.write(out, summary, evidence, gaps, summary["design"]["name"])
