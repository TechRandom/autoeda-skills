"""A bounded continuation on an existing, staged board with protected channels."""

import os
import shutil
import tempfile
from pathlib import Path


def connection_count(drc):
    """KiCad may identify different ends of one island in independent passes."""
    passes = drc.get("passes", {})
    return max(
        (passes[t]["unconnected"] for t in ("project", "fabrication") if t in passes),
        default=drc["unconnected"],
    )


def reroute(design, pcb):
    from autoeda.pipeline import _kicad_step
    from autoeda.kicad.channels import routed_report
    from autoeda.kicad.check import condense, run_drc

    cfg = design.get("routing", {})
    protected = {
        n
        for ch in cfg.get("channels", [])
        if ch.get("route", True)
        for leg in ch["legs"]
        for n in leg["nets"]
    }
    if cfg.get("diagnostic_route") is not True or not protected:
        raise ValueError(
            "Rerouting requires diagnostic_route and declared protected channels"
        )
    retry = cfg.get("retry_nets", [])
    if (
        not isinstance(retry, list)
        or any(not isinstance(n, str) or not n for n in retry)
        or set(retry) & (protected | {z["net"] for z in design.get("zones", [])})
    ):
        raise ValueError("retry_nets must list unprotected, non-plane nets")
    measured = routed_report(design, pcb)
    if measured["status"] != "passed":
        return {"status": "failed", "problems": measured["problems"]}
    folder = Path(tempfile.mkdtemp(dir=pcb.parent, prefix="retry-"))
    trial = folder / pcb.name
    for ext in (".kicad_pcb", ".kicad_pro", ".kicad_dru"):
        source = pcb.with_suffix(ext)
        if source.exists():
            shutil.copy2(source, trial.with_suffix(ext))
    before = condense(run_drc(pcb))
    classes = [
        k for k, v in design.get("netclasses", {}).items() if v.get("layers") == "outer"
    ]
    result = _kicad_step(
        "autoeda.kicad.route",
        str(trial),
        "--done",
        ",".join(sorted(protected)),
        "--tries",
        "1",
        "--keep-log",
        "--timeout",
        str(cfg.get("timeout_s", 150)),
        "--passes",
        str(cfg.get("passes", 20)),
        "--outer-classes",
        ",".join(classes),
        *(arg for n in retry for arg in ("--retry-net", n)),
    )
    after = condense(run_drc(trial))
    final = routed_report(design, trial)
    unchanged = measured["protected_sha256"] == final.get("protected_sha256")
    better = (
        unchanged
        and final["status"] == "passed"
        and after["errors"] <= before["errors"]
        and connection_count(after) < connection_count(before)
    )
    if better:
        os.replace(trial, pcb)
        os.replace(trial.with_suffix(".drc.json"), pcb.with_suffix(".drc.json"))
    return {
        "status": "unverified",
        "adopted": better,
        "retry_nets": retry,
        "protected_unchanged": unchanged,
        "route": result,
        "pair_audit": final,
        "trial_dir": str(folder),
        "before": {k: before[k] for k in ("errors", "unconnected", "board_sha256")}
        | {"open_connections": connection_count(before)},
        "after": {k: after[k] for k in ("errors", "unconnected", "board_sha256")}
        | {"open_connections": connection_count(after)},
    }
