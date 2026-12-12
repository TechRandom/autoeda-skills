"""Compare legal paired copper variants using routed PRBS eye screens."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import math
import os
import shutil
import tempfile
from pathlib import Path


def score(channels, screen):
    """Maximize the weakest normalized eye across required switch paths and plugs."""
    wanted = {
        (ch.get("name") or f"channel{i}", orientation)
        for i, ch in enumerate(channels, 1)
        if ch.get("route", True)
        for orientation in ch.get("orientations") or ["default"]
    }
    eyes = []
    for case in screen.get("cases", []):
        key = case["name"], case["orientation"]
        if key not in wanted:
            continue
        wanted.remove(key)
        if case.get("status") == "failed" or not case.get("metrics"):
            raise ValueError(f"Unusable eye for {key}")
        m = case["metrics"]
        h, w = m["height_v"], m["width_ui"]
        swing, fallback = case["swing_v"], case["fallback_mm"]
        if (
            not all(math.isfinite(v) for v in (h, w, swing, fallback))
            or min(h, w, swing) <= 0
            or w > 1
            or fallback < 0
        ):
            raise ValueError(f"Invalid eye metrics for {key}")
        eyes.append(
            dict(
                name=key[0],
                orientation=key[1],
                height_v=h,
                width_ui=w,
                opening=round(h / (2 * swing) * w, 7),
                fallback_mm=fallback,
            )
        )
    if wanted or not eyes:
        raise ValueError("Missing required eye measurements")
    return {
        "worst_opening": min(e["opening"] for e in eyes),
        "max_fallback_mm": max(e["fallback_mm"] for e in eyes),
        "eyes": eyes,
    }


def optimize(design_path, pcb, design, route):
    from autoeda.kicad import audit
    from autoeda.kicad.channels import routed_report
    from autoeda.sim import si

    settings = design["routing"]
    count = settings["eye_trials"]
    if type(count) is not int or not 2 <= count <= 4:
        raise ValueError("eye_trials must be an integer from 2 to 4")
    root = pcb.parent / "pair_trials"
    root.mkdir(exist_ok=True)
    folder = Path(tempfile.mkdtemp(dir=root, prefix="search-"))
    digest = hashlib.sha256(pcb.read_bytes()).hexdigest()
    required = {
        n
        for ch in settings["channels"]
        if ch.get("route", True)
        for leg in ch["legs"]
        for n in leg["nets"]
    }

    def trial(i):
        work = folder / str(i)
        work.mkdir()
        board = work / pcb.name
        for ext in (".kicad_pcb", ".kicad_pro", ".kicad_dru"):
            source = pcb.with_suffix(ext)
            if source.exists():
                shutil.copy2(source, board.with_suffix(ext))
        row = {"variant": i, "folder": str(work), "eligible": False}
        try:
            result = route(board, i)
            (work / "pairs.json").write_text(
                json.dumps(result, indent=2), encoding="utf8"
            )
            if (
                result.get("status") not in ("routed", "unverified")
                or not result.get("changed")
                or set(result.get("protected", [])) != required
            ):
                raise ValueError("Pair route incomplete")
            measured = routed_report(design, board)
            if measured["status"] != "passed":
                raise ValueError("Channel audit: " + str(measured["problems"])[:400])
            report = audit.run(design_path, board)
            screen = si.run(
                design_path.parent, design, board, report, output_dir=work / "si"
            )
            row.update(score(settings["channels"], screen))
            row.update(
                eligible=True,
                board_sha256=screen["board_sha256"],
                missing_returns=result.get("returns", {}).get("missing", 0),
            )
            return row, result, board
        except (ValueError, OSError, RuntimeError, KeyError) as e:
            row["reason"] = str(e)
            return row, None, board

    with ThreadPoolExecutor(max_workers=2) as pool:
        trials = list(pool.map(trial, range(count)))
    report = {"status": "unverified", "variants": [row for row, _, _ in trials]}
    valid = [t for t in trials if t[0]["eligible"]]
    if not valid:
        return {
            "status": "blocked",
            "changed": False,
            "protected": [],
            "channels": [],
            "error": "No complete routed eye trial. Inspect eye_search.",
            "eye_search": report,
        }
    winner, result, selected = min(
        valid,
        key=lambda t: (
            t[1]["status"] != "routed",
            t[0]["missing_returns"],
            -t[0]["worst_opening"],
            t[0]["max_fallback_mm"],
            t[0]["variant"],
        ),
    )
    if hashlib.sha256(pcb.read_bytes()).hexdigest() != digest:
        raise RuntimeError("Board changed during paired routing")
    candidate = folder / "selected.kicad_pcb"
    shutil.copy2(selected, candidate)
    if hashlib.sha256(candidate.read_bytes()).hexdigest() != winner["board_sha256"]:
        raise RuntimeError("Selected PCB differs from the eye simulation")
    os.replace(candidate, pcb)
    report["selected"] = winner["variant"]
    return result | {"board": str(pcb), "eye_search": report}
