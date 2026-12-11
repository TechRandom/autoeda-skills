"""Assembly instructions as Markdown with a picture per step: no browser, no Blender needed.

`autoeda.mech.assembly.write` calls `write()` after it has made assembly.json and the GLBs. Each step
gets a diagram (steps/step_NN_<short>.png, PyMuPDF): the parts already in place as outlines, the parts
this step fits filled in at their places with an arrow from the side they come from, in two views
(from the front and from above), drawn from the GLBs' own boxes, so a part in the wrong place or the
wrong way up shows. When Blender has rendered the steps (`autoeda.mech.render --steps`, files in
out/render/steps/ with a manifest naming the plan they were made from), the Markdown shows those
pictures as well, and only while the plan is unchanged.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path

COLOURS = [(0.85, 0.33, 0.10), (0.10, 0.45, 0.80), (0.20, 0.60, 0.25), (0.60, 0.25, 0.65), (0.80, 0.60, 0.05)]


def plan_hash(plan: dict) -> str:
    keep = {k: plan[k] for k in ("parts", "steps", "turn")}
    return hashlib.sha256(json.dumps(keep, sort_keys=True).encode("utf-8")).hexdigest()[:16]


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_") or "step"


def step_files(plan: dict) -> list[str]:
    return [f"step_{k + 1:02d}_{slug(s['short'])}.png" for k, s in enumerate(plan["steps"])]


def _pose(keys: list[dict], t: float) -> dict:
    if t <= keys[0]["t"]:
        return {"off": [0.0] * 3} | keys[0]
    for a, b in zip(keys, keys[1:]):
        if t < b["t"]:
            k = (t - a["t"]) / ((b["t"] - a["t"]) or 1.0)
            return {"off": [u + (v - u) * k for u, v in zip(a.get("off", [0.0] * 3), b.get("off", [0.0] * 3))],
                    "rx": a.get("rx", 0) + (b.get("rx", 0) - a.get("rx", 0)) * k}
    return {"off": [0.0] * 3} | keys[-1]


def _mech(b: tuple) -> list[float]:
    """glTF metres (x right, y up, z front) to the mechanical frame in mm (x right, y back, z up)."""
    x0, y0, z0, x1, y1, z1 = b
    return [x0 * 1000, -z1 * 1000, y0 * 1000, x1 * 1000, -z0 * 1000, y1 * 1000]


def node_boxes(folder: Path, names: list[str]) -> dict[str, list[list[float]]]:
    """Every mesh's box of every part, in the mechanical frame."""
    from autoeda.mech import glb
    out = {}
    for n in names:
        f = folder / f"{n}.glb"
        if f.exists():
            out[n] = [_mech(b) for _, b in glb.boxes(f)]
    return out


def diagrams(out: Path, plan: dict, boxes: dict[str, list[list[float]]], size=(1200, 620)) -> list[Path]:
    """One PNG per step in out/steps/."""
    import pymupdf

    folder = out / "steps"
    folder.mkdir(exist_ok=True)
    allb = [b for bs in boxes.values() for b in bs]
    if not allb:
        return []
    lo = [min(b[i] for b in allb) for i in range(3)]
    hi = [max(b[i + 3] for b in allb) for i in range(3)]
    W, H = size
    head = 92
    pane_w = (W - 60) / 2
    pane_h = H - head - 40
    span_x = hi[0] - lo[0]
    s = min(pane_w / (span_x + 30), pane_h / (hi[2] - lo[2] + 30), pane_h / (hi[1] - lo[1] + 30))
    files = []
    parts = {p["name"]: p for p in plan["parts"]}
    for k, (step, name) in enumerate(zip(plan["steps"], step_files(plan))):
        t = step["end"] - 0.01
        doc = pymupdf.open()
        page = doc.new_page(width=W, height=H)
        page.draw_rect(page.rect, color=None, fill=(1, 1, 1))
        page.insert_text((20, 34), f"Step {k + 1}: {step['title']}", fontsize=22, color=(0.1, 0.1, 0.1))
        page.insert_textbox(pymupdf.Rect(20, 44, W - 20, head), step["note"], fontsize=12, color=(0.25, 0.25, 0.25))
        turned = abs(_pose(plan.get("turn") or [{"t": 0, "rx": 0}], t).get("rx", 0)) % 360 > 90
        views = [("from the front", 0, 2, 20), ("from above", 0, 1, 40 + pane_w)]
        moving = [m for m in step["moves"] if m in boxes]
        for title, ia, ib, x_left in views:
            cx = x_left + pane_w / 2
            cy = head + 20 + pane_h / 2
            mid_a, mid_b = (lo[ia] + hi[ia]) / 2, (lo[ib] + hi[ib]) / 2

            def P(a, b):
                return (cx + (a - mid_a) * s, cy - (b - mid_b) * s)
            page.insert_text((x_left, head + 14), title + (" (device turned over for this step: drawn the right way up)"
                                                           if turned and ia == 0 and ib == 2 else ""), fontsize=11,
                             color=(0.4, 0.4, 0.4))
            sh = page.new_shape()
            for pname, p in parts.items():
                if pname not in boxes or p["keys"][0]["t"] > t or pname in moving:
                    continue
                pose = _pose(p["keys"], t)
                if any(abs(v) > 0.5 for v in pose["off"]):
                    continue                          # set aside for now
                flip = abs(pose.get("rx", 0)) % 360 > 90
                for b in boxes[pname]:
                    a0, b0, a1, b1 = b[ia], b[ib], b[ia + 3], b[ib + 3]
                    if flip and ib == 2:              # inside up: mirrored about the part's own middle
                        pz = (min(x[2] for x in boxes[pname]) + max(x[5] for x in boxes[pname])) / 2
                        b0, b1 = 2 * pz - b1, 2 * pz - b0
                    r = pymupdf.Rect(*P(a0, b1), *P(a1, b0))
                    sh.draw_rect(r)
                    sh.finish(color=(0.55, 0.55, 0.55), fill=(0.93, 0.93, 0.93), fill_opacity=0.35, width=0.8)
            for j, m in enumerate(moving):
                col = COLOURS[j % len(COLOURS)]
                keys = parts[m]["keys"]
                start = next((kk for kk in keys if kk["t"] >= step["start"] - 1e-6), keys[0])
                off = start["off"]
                d = [off[0], -off[2], off[1]]       # glTF offset to the mechanical frame
                flip = abs(_pose(keys, t).get("rx", 0)) % 360 > 90
                for b in boxes[m]:
                    a0, b0, a1, b1 = b[ia], b[ib], b[ia + 3], b[ib + 3]
                    if flip and ib == 2:
                        pz = (min(x[2] for x in boxes[m]) + max(x[5] for x in boxes[m])) / 2
                        b0, b1 = 2 * pz - b1, 2 * pz - b0
                    sh.draw_rect(pymupdf.Rect(*P(a0, b1), *P(a1, b0)))
                    sh.finish(color=col, fill=col, fill_opacity=0.45, width=1.2)
                n = math.hypot(d[ia], d[ib])
                if n > 0.5:
                    bs = boxes[m]
                    ca = (min(x[ia] for x in bs) + max(x[ia + 3] for x in bs)) / 2
                    cb = (min(x[ib] for x in bs) + max(x[ib + 3] for x in bs)) / 2
                    reach = 18.0
                    tail = P(ca + d[ia] / n * (reach + 12), cb + d[ib] / n * (reach + 12))
                    tip = P(ca + d[ia] / n * 4, cb + d[ib] / n * 4)
                    sh.draw_line(tail, tip)
                    ang = math.atan2(tip[1] - tail[1], tip[0] - tail[0])
                    for side in (-1, 1):
                        sh.draw_line(tip, (tip[0] - 12 * math.cos(ang + side * 0.45), tip[1] - 12 * math.sin(ang + side * 0.45)))
                    sh.finish(color=col, width=3)
            sh.commit()
            if ia == 0:
                y = head + 20 + pane_h + 12
                for j, m in enumerate(moving):
                    page.insert_text((x_left + j * 140, y), m, fontsize=12, color=COLOURS[j % len(COLOURS)])
        path = folder / name
        page.get_pixmap(alpha=False).save(str(path))
        doc.close()
        files.append(path)
    return files


def blender_steps(design_dir: Path, plan: dict) -> dict[str, str]:
    """Blender's step pictures for this very plan: {diagram file name: path relative to out/assembly}."""
    folder = design_dir / "out" / "render" / "steps"
    man = folder / "steps.json"
    if not man.exists():
        return {}
    try:
        m = json.loads(man.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if m.get("plan") != plan_hash(plan):
        return {}
    return {n: f"../render/steps/{n}" for n in m.get("files", []) if (folder / n).exists()}


def markdown(design: dict, plan: dict, enclosure: dict, checks: list[dict], no_model: list[str],
             renders: dict[str, str], extras: dict) -> str:
    """The instructions as Markdown. Paths are relative to out/assembly/."""
    sc = enclosure.get("screws") or {}
    lines = [f"# {plan['title']}", "", plan["spec"], ""]
    lines += ["Generated by `autoeda.mech.assembly` from `assembly.json`; edit the design, not this file.", ""]
    # what you need
    lines += ["## What you need", "", "| Item | Qty | Notes |", "| --- | --- | --- |"]
    for name in enclosure.get("print", ["base", "lid"]):
        lines.append(f"| {name} (printed) | 1 | `../enclosure/{name}.stl`, `../enclosure/{name}.step` |")
    if sc.get("count"):
        lines.append(f"| screw, {sc.get('thread')} x {sc.get('length_mm', 0):g} mm countersunk | {sc['count']} | "
                     f"in from the bottom; {sc.get('thread_in_insert_mm', 0):g} mm of thread in the insert |")
        ins = sc.get("insert_mm") or []
        if ins:
            lines.append(f"| heat-set insert, {sc.get('thread')} ({ins[0]:g} x {ins[1]:g} mm) | {sc['count']} | pressed into the "
                         f"{sc.get('inserts_in', 'lid')}'s posts |")
    have = {p["name"] for p in plan["parts"]}
    if "battery" in have:
        lines.append("| cell | 1 | with its lead and plug |")
    for f in (design.get("product") or {}).get("fitted", []):
        lines.append(f"| {f.get('ref', '')} {f.get('mpn', '')} | 1 | off the board: {f.get('to') and 'plugs into ' + f['to'] or 'fitted in the case'} |")
    lines.append(f"| the assembled board | 1 | `{design['name']}.kicad_pcb` |")
    tools = [f"{(extras.get('tool') or {}).get('bit', 'PH0')} screwdriver"]
    if sc.get("inserts_in"):
        tools.append("soldering iron with an insert tip, for the heat-set inserts")
    lines += ["", "Tools: " + ", ".join(tools) + ".", ""]
    # steps
    lines += ["## Steps", ""]
    diag = step_files(plan)
    for k, s in enumerate(plan["steps"]):
        lines += [f"### {k + 1}. {s['title']}", "", s["note"], ""]
        if extras.get("diagrams"):
            lines.append(f"![Step {k + 1} diagram](steps/{diag[k]})")
        if diag[k] in renders:
            lines.append(f"![Step {k + 1} render]({renders[diag[k]]})")
        lines.append("")
    # checks
    bad = [f for f in checks if f["severity"] in ("error", "warning")]
    lines += ["## Checks", ""]
    if not bad:
        lines += ["Nothing found: every check passed (details in `assembly.json` and `../enclosure/enclosure.json`).", ""]
    else:
        lines += ["| Severity | Check | Finding |", "| --- | --- | --- |"]
        lines += [f"| {f['severity']} | {f['check']} | {f['message']} |" for f in bad]
        lines.append("")
    if no_model:
        lines += [f"Parts with no 3D model (bare pads in every picture and in the board's STEP): {', '.join(no_model)}.", ""]
    if not renders:
        lines += ["Rendered step pictures: none for this plan (" + extras.get("renderer", "not asked for") + "). "
                  f"Make them with `uv run python -m autoeda.mech.render {extras.get('design_rel', 'boards/x/design.json')} --steps`.", ""]
    # assumptions and files
    if enclosure.get("assumptions"):
        lines += ["## Assumptions", ""] + [f"- {a}" for a in enclosure["assumptions"]] + [""]
    lines += ["## Files", "", "- `assembly.json`: the plan (parts, poses, steps), read by the Blender renders",
              "- " + ", ".join(f"`{p['file']}`" for p in plan["parts"]) + ": each moving group, glTF in the mechanical frame "
              "(metres, y up)", "- `../enclosure/enclosure.step`: the whole case for CAD; `../mech/` the board's STEP"]
    if extras.get("video"):
        lines.append(f"- `{extras['video']}`: the assembly video (Blender)")
    lines.append("")
    return "\n".join(lines)
