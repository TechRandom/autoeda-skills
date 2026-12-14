"""Isolated copper trials on a staged PCB. Never touch the supplied source."""

import json
import math
import os
import shutil
import subprocess
from collections import Counter

from autoeda.kicad.audit import kicad_dump
from autoeda.kicad.check import condense, run_drc
from autoeda.kicad.paths import kicad_python
from autoeda.kicad.retry import connection_count


def optimize(design, dump, raw):
    from autoeda.kicad.copper import Field, silk_plan, stitches, widen

    cfg = design.get("routing", {})
    targets = cfg.get("widen_mm", {})
    if any(not 0 < w <= 10 or n not in dump["nets"] for n, w in targets.items()):
        raise ValueError("Check widen_mm targets and net names")
    field = Field(design, dump)
    silk = silk_plan(field, raw)
    from autoeda.kicad.spacing import spread

    moved = spread(field, set(targets) | {z["net"] for z in dump["zones"]})
    if moved:
        field = Field(
            design, dump | {"tracks": [moved.get(t["id"], t) for t in dump["tracks"]]}
        )
    extra = (
        stitches(field, design, min(1.0, cfg["return_vias_mm"]))
        if cfg.get("return_vias_mm")
        else []
    )
    changes = widen(field, targets)
    edits = {key: [value.copy()] for key, value in moved.items()}
    edits.update({e["old"]["id"]: e["new"] for e in changes})
    for key, parts in edits.items():
        parts[0]["reuse"] = key
    return dict(
        silk=silk,
        remove=[t for t in dump["tracks"] if t["id"] in edits],
        add=extra + [t for group in edits.values() for t in group],
        details={
            "widened": dict(Counter(e["old"]["net"] for e in changes)),
            "ground_stitches": extra,
            "clipped_graphics": len(silk),
            "shifted_runs": len(moved) // 3,
        },
    )


def summary(raw):
    result = condense(raw)
    return {
        "errors": result["errors"],
        "opens": connection_count(result),
        "sha256": result["board_sha256"],
        "warnings": result["warnings"],
        "by_type": result["by_type"],
    }


def unchanged(dump, after, pairs):
    def canonical(q):
        def records(items):
            return sorted(
                json.dumps({k: v for k, v in t.items() if k != "id"}, sort_keys=True)
                for t in items
            )

        return (
            q["outline"],
            q["copper_layers"],
            set(q["nets"]),
            records(q["pads"]),
            records(
                t for t in q["tracks"] + q["vias"] if t["locked"] or t["net"] in pairs
            ),
        )

    return canonical(dump) == canonical(after)


def coverage(design, dump):
    """Count copper directly, independent of any limit on DRC report entries."""
    from autoeda.kicad.copper import Field

    field = Field(design, dump)
    narrow = [t for t in dump["tracks"] if t["w"] < 0.127]
    gaps = Counter()
    for t, g, r, ls in field.items:
        if "id" not in t:
            continue
        for other, h, s, layers in field.nearby(g, r + 0.13):
            if (
                ("id" in other and other["id"] <= t["id"])
                or other["net"] == t["net"]
                or not layers & ls
                or other.get("rule_area")
            ):
                continue
            radius = 0 if "ref" in other else s
            if g.distance(h) - r - radius < 0.127 - 1e-6:
                a = "track" if "w" in t else "via"
                b = "pad" if "ref" in other else ("track" if "w" in other else "via")
                gaps[a + "_" + b] += 1
    return {
        "below_0_127": len(narrow),
        "narrow_mm": round(sum(math.dist(t["start"], t["end"]) for t in narrow), 3),
        "estimated_close_pairs": sum(gaps.values()),
        "by_item": dict(gaps),
    }


def replace_segments(design, dump, request, sha):
    """Replace exact segments in an identified board, retaining net and layer."""
    from autoeda.kicad.copper import protected

    if request["board_sha256"] != sha:
        raise ValueError("Track repair was specified for another board")
    blocked = protected(design)
    removed, added = [], []
    for change in request["segments"]:
        net, layer = change["net"], change["layer"]
        start, end, width = change["before"]
        matches = [t for t in dump["tracks"] if t["net"] == net and t["layer"] == layer
                   and t["start"] == start and t["end"] == end and t["w"] == width]
        if (len(matches) != 1 or matches[0] in removed or matches[0]["locked"]
                or "mid" in matches[0] or net in blocked):
            raise ValueError("Ambiguous, locked, protected or missing segment")
        removed.append(matches[0])
        a, b, w = change["after"]
        if not 0.09 <= w <= 10 or a == b:
            raise ValueError("Invalid replacement segment")
        added.append(dict(net=net, layer=layer, start=a, end=b, w=w, reuse=matches[0]["id"]))
    return dict(remove=removed, add=added, silk=[],
                details={"replaced": dict(Counter(t["net"] for t in removed))})


def trial(design, pcb, stage):
    from autoeda.kicad.copper import protected

    raw = run_drc(pcb)
    before = summary(raw)
    edits = design.get("routing", {}).get("track_repair") if stage == "repair" else None
    if stage == "repair" and not before["opens"] and not (edits and before["errors"]):
        return {
            "status": "unverified",
            "adopted": False,
            "before": before,
            "reason": "No opens to repair",
        }
    if (before["errors"] and not edits) or (stage == "optimize" and before["opens"]):
        return {
            "status": "failed",
            "adopted": False,
            "before": before,
            "reason": "Resolve DRC errors and repair opens before optimizing",
        }
    dump = kicad_dump(pcb)
    if edits:
        plan = replace_segments(design, dump, edits, before["sha256"])
    elif stage == "repair":
        from autoeda.kicad.local_route import plan_repair

        plan = plan_repair(design, dump)
    else:
        plan = optimize(design, dump, raw)
    folder = pcb.parent / (stage + "-trial")
    folder.mkdir(exist_ok=True)
    work = folder / pcb.name
    (folder / "edits.json").write_text(json.dumps(plan, indent=1), encoding="utf8")
    report = {
        "status": "unverified",
        "adopted": False,
        "before": before,
        "details": plan["details"],
    }
    if not (plan["add"] or plan["silk"]):
        return report | {"reason": "No eligible changes"}
    for ext in [".kicad_pcb", ".kicad_pro", ".kicad_dru"]:
        if (src := pcb.with_suffix(ext)).is_file():
            shutil.copy2(src, folder)
    for kind, changes in [
        (
            "copper",
            dict(
                remove=plan["remove"],
                add=plan["add"],
                silk=[],
                width_only=stage == "optimize" or bool(edits),
            ),
        ),
        ("silk", dict(remove=[], add=[], silk=plan["silk"])),
    ]:
        if not (changes["add"] or changes["silk"]):
            continue
        spec = folder / (kind + ".json")
        spec.write_text(json.dumps(changes), encoding="utf8")
        subprocess.run(
            [
                str(kicad_python()),
                "-m",
                "autoeda.kicad.finish_board",
                str(work.resolve()),
                str(spec.resolve()),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            timeout=120,
        )
    if (
        work.with_suffix(".kicad_pro").read_bytes()
        != pcb.with_suffix(".kicad_pro").read_bytes()
    ):
        raise ValueError("Project changed during trial")
    trial_raw = run_drc(work)
    after = summary(trial_raw)
    final = kicad_dump(work)
    same = unchanged(dump, final, protected(design))
    if stage == "optimize":
        before["geometry"] = coverage(design, dump)
        after["geometry"] = coverage(design, final)

    def open_nets(result):
        return {
            net for row in condense(result)["unconnected_items"] for net in row["nets"]
        }

    adopt = (
        same
        and after["errors"] == 0
        and open_nets(trial_raw) <= open_nets(raw)
        and all(
            after["by_type"].get(k, 0) <= before["by_type"].get(k, 0)
            for k in ("warning:via_dangling", "warning:track_dangling")
        )
        and (
            (after["opens"] == 0 if edits else after["opens"] < before["opens"])
            if stage == "repair"
            else after["opens"] == 0 and after["warnings"] <= before["warnings"]
        )
    )
    if adopt:
        os.replace(work, pcb)
        os.replace(work.with_suffix(".drc.json"), pcb.with_suffix(".drc.json"))
    return report | {"adopted": adopt, "after": after, "protected_unchanged": same}
