"""Assembly: the enclosure, battery, board and fasteners going together, step by step.

    uv run python -m autoeda.mech.assembly boards/x/design.json             # plan, models, instructions
    uv run python -m autoeda.mech.assembly boards/x/design.json --pictures  # plus Blender step pictures
    uv run python -m autoeda.mech.assembly boards/x/design.json --video     # plus the Blender video
    uv run python -m autoeda.mech.assembly boards/x/design.json --quick     # Blender at preview quality

Needs the enclosure first (autoeda.mech.enclosure) and the routed board. Writes to
<board>/out/assembly/:
  *.glb          the board (kicad-cli, with copper and silkscreen) and each moving group of the enclosure
  assembly.json  the plan: parts, where each starts from, the steps and their captions, and `checks`
                 (order, approach and orientation, from the models' boxes: autoeda.mech.fitcheck)
  assembly.md    the instructions: what you need, every step with its picture, checks, assumptions
  steps/*.png    a diagram per step (PyMuPDF; no browser, no Blender)
Blender (autoeda.mech.render) is optional: `--pictures` renders a picture of every step into
out/render/steps/ and the Markdown shows them; `--video` makes out/render/assembly.mp4. Without
Blender both are skipped with the reason in the result and in the Markdown; nothing else changes.

The steps are derived from what exists: no battery, no battery step. Model coordinates are glTF's:
metres, y up, x to the right, and the board's front edge towards +z.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

from autoeda.kicad.paths import kicad_cli
from autoeda.mech.interface import mechanical


HOLD = 0.5      # seconds a part rests in place before the next step starts
AWAY = 95.0     # mm above the device: out of the picture


def plan(design: dict, enclosure: dict, have: set[str]) -> dict:
    """Steps with captions, and for every part the poses it moves between.

    A part's `keys` are {t, off, rx, tilt}: at time t it sits `off` mm from its place (model axes: x
    right, y up, z towards the front), turned rx degrees about the left-right axis through its `pivot`
    and tilted about the front-back one. `turn` does the same for the whole device, about `turn_about`:
    it is turned over for screws that go in from the bottom."""
    mech = mechanical(design)
    w, h = mech["board"]["size"]
    z = enclosure["levels_mm"]
    out = enclosure["outside_mm"]
    mount = mech.get("mounting") or {}
    bat = (mech.get("product") or {}).get("battery") or {}
    lead = next((c for c in (mech.get("product") or {}).get("cables", []) if c.get("from") == "battery"), {})
    n = len(mount.get("holes", []))
    sc = enclosure["screws"]
    say = enclosure.get("captions") or {}      # a case of another kind words its own steps (the pebble)
    round_case = enclosure.get("shape") == "round"
    size = f"{out[0]:g} mm across, {out[2]:g} mm tall" if round_case else f"{out[0]:g} x {out[1]:g} x {out[2]:g} mm"
    board_size = f"{mech['board'].get('diameter', w):g} mm round board" if round_case else f"board {w:g} x {h:g} mm"
    steps, keys, t = [], {}, 0.0
    turn = [{"t": 0.0, "rx": 0.0}]

    def step(short, title, note, seconds, moves):
        nonlocal t
        steps.append({"short": short, "title": title, "note": note, "start": round(t, 2), "end": round(t + seconds, 2),
                      "moves": [m for m in moves if m in have]})
        t += seconds
        return t - seconds, t

    def key(name, when, off=(0.0, 0.0, 0.0), rx=0.0, tilt=0.0):
        if name in have:
            keys.setdefault(name, []).append({"t": round(when, 2), "off": [float(v) for v in off], "rx": rx, "tilt": tilt})

    def arrive(name, span, off, **pose):
        key(name, span[0], off, **pose)
        key(name, span[1] - HOLD, rx=pose.get("rx", 0.0))

    # Inserts in the lid: the lid is prepared first, inside up, and set aside until the case is closed.
    lid_first = {"lid", "inserts"} <= have and sc.get("inserts_in") == "lid"
    if lid_first:
        step("Lid", say.get("lid_title", "Printed lid, inside up"), say.get("lid", "A post over each board screw, a tongue over each button, a loose "
                                                              "lip that locates it in the base."), 2.2, ["lid"])
        key("lid", 0.0, rx=180.0)
        ins = sc["insert_mm"]
        span = step("Inserts", f"{n} heat-set inserts", f"{mount.get('screw')} brass inserts, {ins[0]:g} mm across, pressed into "
                                                         "the lid's posts with a soldering iron.", 2.8, ["inserts"])
        arrive("inserts", span, (0, 24, 0), rx=180.0)
    span = step("Base", say.get("base_title", "Printed base"), say.get("base", f"{out[0]:g} x {out[1]:g} mm outside. A post under each board screw, "
                                                         "ribs for the cell."), 2.6 if lid_first else 2.0, ["base"])
    if lid_first:
        for name in ("lid", "inserts"):
            key(name, span[0], rx=180.0)
            key(name, span[0] + 1.3, (0, AWAY, 0), rx=180.0)
        key("base", span[0] + 0.3, (0, -75, 0))
        key("base", span[1] - HOLD)
    else:
        key("base", 0.0)
    if "cloth" in have:                        # a band of cloth round the base's neck, on before the lid covers its edge
        span = step("Cloth", "Acoustic cloth", say.get("cloth", "A band of cloth round the neck of the base."), 2.6, ["cloth"])
        arrive("cloth", span, (0, 40, 0))
    if "battery" in have:
        span = step("Battery", bat.get("name", "Battery"), f"{bat['size'][0]:g} x {bat['size'][1]:g} x {bat['size'][2]:g} mm cell "
                                                           "between the ribs" + (", lead end towards its plug." if lead.get("notch")
                                                                                 else "."), 3.4, ["battery"])
        arrive("battery", span, (0, 45, 0))
    if "deck" in have:                         # a plate with the speaker (and a motor) under it, between cell and board
        span = step("Deck", "Speaker deck", say.get("deck", "The speaker is fixed under the deck; it drops onto the posts."),
                    3.4, ["deck", "speaker", "motor"])
        for name in ("speaker", "motor", "deck"):
            arrive(name, span, (0, 55, 0))
    span = step("Board", "The board", say.get("board", f"{w:g} x {h:g} mm, lowered onto the posts" + (
        "; the battery lead comes up through the notch." if lead.get("notch") else ".")), 4.0, ["pcb"])
    arrive("pcb", span, (0, 70, 0))
    if "slider" in have:                       # a cap on a slide switch worked from above: on before the lid, which holds it
        span = step("Slider", "Switch slider", say.get("slider", "Sits on the slide switch; the lid's slot holds it."), 2.6, ["slider"])
        arrive("slider", span, (0, 30, 0))
    pivots = {}
    if "plug" in have and lead.get("notch"):
        nx0, ny0, nx1, ny1 = lead["notch"]
        pivots["plug"] = [nx0, z["board_top"] + 2.5, -(ny0 + ny1) / 2]
        span = step("Plug", "Battery plug", f"Angled into the side-entry header. Lead needed from the cell: about "
                                            f"{lead.get('lead_length', 0):g} mm.", 2.6, ["plug"])
        arrive("plug", span, (5.0, 11.0, 0), tilt=28.0)
    else:
        key("plug", t)
    if "lid" in have:
        pivots["lid"] = pivots["inserts"] = [w / 2, (z["rim_top"] + z["top"]) / 2, -h / 2]
        if lid_first:
            span = step("Close", say.get("close_title", "Lid on"), say.get("close", "Turned over and lowered: its posts land on the board, its lip drops "
                                                            "inside the base's rim."), 4.4, ["lid", "inserts"])
            for name in ("lid", "inserts"):
                key(name, span[0], (0, AWAY, 0), rx=180.0)
                key(name, span[0] + 1.7, (0, 46, 0))
                key(name, span[1] - HOLD)
        else:
            span = step("Close", "Lid on", "Tongues over the buttons, holes over the lights, vents over the sensor.", 4.0, ["lid"])
            arrive("lid", span, (0, 60, 0))
    if "screws" in have:
        no_screw = (f" None at the {mount['corners_without_a_hole'][0]['corner'].replace('top', 'back').replace('bottom', 'front')}"
                    " corner: metal would sit too near the antenna." if mount.get("corners_without_a_hole") else "")
        span = step("Screws", f"{n} countersunk screws", f"Turned over. {sc['thread']} x {sc['length_mm']:g} mm, up through the base "
                                                         "and the board into the lid's inserts: they hold the board and "
                                                         "close the case." + no_screw, 4.8, ["screws"])
        turn += [{"t": round(span[0], 2), "rx": 0.0}, {"t": round(span[0] + 1.6, 2), "rx": 180.0}]
        key("screws", span[0] + 1.3, (0, -38, 0))
        key("screws", span[1] - HOLD)
    if "knob" in have:                         # last, from above: the device is turned back first
        span = step("Knob", "Knob", say.get("knob", "Pressed onto the encoder's shaft."), 4.2 if turn[-1]["rx"] else 2.8, ["knob"])
        back = 0.0
        if turn[-1]["rx"]:
            turn += [{"t": round(span[0], 2), "rx": 180.0}, {"t": round(span[0] + 1.6, 2), "rx": 360.0}]
            back = 1.6
        key("knob", span[0] + back, (0, 40, 0))
        key("knob", span[1] - HOLD)
    span = step("Done", "Assembled", size + (" without the knob." if "knob" in have else "."), 3.6, [])
    if turn[-1]["rx"] == 180.0:
        turn += [{"t": round(span[0], 2), "rx": 180.0}, {"t": round(span[0] + 1.6, 2), "rx": 360.0}]
    # speaker and motor before the deck they hang under: the exploded view stacks parts in this order
    order = ["base", "cloth", "battery", "speaker", "motor", "deck", "pcb", "plug", "slider", "lid", "inserts", "screws", "knob"]
    parts = [{"name": name, "file": f"{name}.glb", "keys": keys[name]} | ({"pivot": pivots[name]} if name in pivots else {})
             for name in order if name in keys]
    return {
        "title": (design.get("title") or design["name"].replace("_", " ")) + " Assembly",
        "spec": f"{size} · {board_size} · {n} x {mount.get('screw', '')} screws",
        "centre": [w / 2, (z["top"] + z["floor_out"]) / 2 + 4, -h / 2],
        "turn_about": [w / 2, (z["top"] + z["floor_out"]) / 2, -h / 2], "turn": turn, "turn_lift": 6,
        "view_distance": round(max(out) * 2.55),
        "parts": parts, "steps": steps,
        # what each part of the case is made of, for the renders (autoeda.mech.render); None: printed plastic
        "materials": enclosure.get("materials"), "look": enclosure.get("look"),
    }


def board_glb(design: dict, pcb: Path, dest: Path) -> None:
    """The board as glTF in the mechanical frame. A small board is shown with its tracks and pours; a
    big one (a 170-part design: 27 MB that way, and KiCad's fusing of the copper fails) with its pads,
    mask and silkscreen only."""
    ox, oy = design["board"]["origin_mm"]
    hgt = design["board"]["size_mm"][1]
    copper = (["--include-pads"] if pcb.stat().st_size > 1_500_000 else
              ["--include-tracks", "--include-pads", "--include-zones", "--fuse-shapes"])
    proc = subprocess.run([str(kicad_cli()), "pcb", "export", "glb", "--subst-models", "--no-dnp", "--force",
                           *copper, "--include-silkscreen", "--include-soldermask", "--user-origin", f"{ox:g}x{oy + hgt:g}mm",
                           "-o", str(dest), str(pcb)], capture_output=True, text=True)
    if proc.returncode != 0 or not dest.exists():
        raise RuntimeError(f"kicad-cli GLB export failed:\n{proc.stdout[-1500:]}\n{proc.stderr[-1500:]}")


def write(design_path: Path, pictures: bool = False, video: bool = False, quick: bool = False) -> dict:
    """Plan, models, checks and instructions; Blender pictures and video only when asked for."""
    from autoeda.mech import fitcheck, instructions
    from autoeda.mech.interface import _no_model_named

    design_path = Path(design_path)
    design = json.loads(design_path.read_text(encoding="utf-8"))
    board_out = design_path.parent / "out"
    enc_dir, out = board_out / "enclosure", board_out / "assembly"
    out.mkdir(parents=True, exist_ok=True)
    enclosure = json.loads((enc_dir / "enclosure.json").read_text(encoding="utf-8"))
    if enclosure.get("built") is False:
        raise RuntimeError("the enclosure was not built: " + "; ".join(f["message"] for f in enclosure.get("unsupported", [])))
    have = set()
    for glb_file in enc_dir.glob("*.glb"):
        shutil.copyfile(glb_file, out / glb_file.name)
        have.add(glb_file.stem)
    pcb = board_out / f"{design['name']}.kicad_pcb"
    board_glb(design, pcb, out / "pcb.glb")
    have.add("pcb")
    mech = mechanical(design)
    p = plan(design, enclosure, have)
    names = [x["name"] for x in p["parts"]]
    boxes = fitcheck.gltf_boxes(out, names)
    maps = fitcheck.height_maps(out, names)          # None without numpy: the approach is judged by boxes
    found = fitcheck.assembly(p, boxes, enclosure, mech, maps)
    p["checks"] = fitcheck.summarise(found)
    p["plan_hash"] = instructions.plan_hash(p)
    p["no_3d_model"] = _no_model_named(pcb)      # bare pads in every picture: say so next to them
    (out / "assembly.json").write_text(json.dumps(p, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    res = {"dir": str(out), "steps": [s["short"] for s in p["steps"]], "seconds": p["steps"][-1]["end"],
           "files": {f.name: f.stat().st_size for f in sorted(out.glob("*.glb"))},
           "checks": p["checks"]["counts"], "checks_ok": p["checks"]["ok"],
           "no_3d_model": p["no_3d_model"]}
    images = instructions.diagrams(out, p, instructions.node_boxes(out, names))
    res["images"] = [str(f) for f in images]
    renderer = "not asked for"
    if pictures or video:
        from autoeda.mech import render
        try:
            rep = render.render(design_path, video=video, quick=quick, shots=[], steps=pictures, refresh_instructions=False)
            renderer = "Blender"
            res["render"] = {k: rep[k] for k in ("steps", "video") if k in rep}
        except RuntimeError as e:
            renderer = f"Blender unavailable or failed: {str(e).splitlines()[0]}"
    res["renderer"] = renderer
    res["instructions"] = str(write_instructions(design_path, p, enclosure, boxes_found=found, renderer=renderer,
                                                 diagrams=bool(images), no_model=res["no_3d_model"]))
    return res


def write_instructions(design_path: Path, p: dict | None = None, enclosure: dict | None = None,
                       boxes_found: list[dict] | None = None, renderer: str = "not asked for", diagrams: bool = True,
                       no_model: list[str] | None = None) -> Path:
    """(Re)write out/assembly/assembly.md from what is on disk; autoeda.mech.render calls this after
    rendering step pictures, so the Markdown picks them up."""
    from autoeda.mech import instructions

    design_path = Path(design_path)
    design = json.loads(design_path.read_text(encoding="utf-8"))
    out = design_path.parent / "out" / "assembly"
    p = p or json.loads((out / "assembly.json").read_text(encoding="utf-8"))
    enclosure = enclosure or json.loads((design_path.parent / "out" / "enclosure" / "enclosure.json").read_text(encoding="utf-8"))
    found = (boxes_found if boxes_found is not None else (p.get("checks") or {}).get("findings", [])) \
        + (enclosure.get("checks") or {}).get("findings", [])
    renders = instructions.blender_steps(design_path.parent, p)
    video = design_path.parent / "out" / "render" / "assembly.mp4"
    try:
        rel = design_path.resolve().relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        rel = design_path.as_posix()
    from autoeda.mech.enclosure import settings
    md = instructions.markdown(design, p, enclosure, found, p.get("no_3d_model", []) if no_model is None else no_model, renders,
                               {"diagrams": diagrams, "renderer": renderer, "design_rel": rel, "tool": settings(design)["tool"],
                                "video": "../render/assembly.mp4" if video.exists() else None})
    path = out / "assembly.md"
    path.write_text(md, encoding="utf-8")
    return path


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[1].startswith("-"):
        print(__doc__)
        return 2
    res = write(Path(argv[1]), pictures="--pictures" in argv, video="--video" in argv, quick="--quick" in argv)
    print(json.dumps(res, indent=2))
    return 0 if res["checks_ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
