"""Product renders of the assembly in Blender (Cycles): hero stills, an exploded view, and the assembly video.

    uv run python -m autoeda.mech.render boards/x/design.json                 # stills -> out/render/*.png
    uv run python -m autoeda.mech.render boards/x/design.json --video         # plus out/render/assembly.mp4
    uv run python -m autoeda.mech.render boards/x/design.json --quick         # small and fast, to check a scene
    uv run python -m autoeda.mech.render boards/x/design.json --steps         # a picture of every assembly step

Needs `autoeda.mech.assembly` to have run (it writes assembly.json and the case's GLBs) and Blender in
tools/ (`uv run python -m autoeda.setup_tools`). The scene itself is `blender_scene.py`, which plays
assembly.json, so stills, step pictures and video show the same assembly as the instructions. Step
pictures go to out/render/steps/ with steps.json naming the plan they show; assembly.md is written
again so it shows them (and stops showing them once the plan changes). The board is exported again
for Blender with its tracks and pours (assembly leaves them out of a big board to stay small;
Blender does not mind 30 MB, and without `--fuse-shapes` KiCad's export succeeds). The case's fine
meshes (`enclosure --meshes fine|both`) are used when they are newer than the case's light ones.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

from autoeda.kicad.paths import kicad_cli
from autoeda.setup_tools import TOOLS, blender_exe

SCENE = Path(__file__).with_name("blender_scene.py")
ASSETS = TOOLS / "render_assets"

# Shots, as the page's camera: azimuth 0 looks at the product's front, elevation up from the table.
SHOTS = [
    {"name": "hero", "az": 35, "el": 24},
    {"name": "exploded", "az": 35, "el": 16, "explode": True, "margin": 1.08},
    {"name": "top", "az": 20, "el": 62},
    {"name": "back", "az": 215, "el": 22},
]


def explode(plan: dict, gap_mm: float = 11.0) -> dict:
    """The exploded view's order: the base stays put, parts that arrive from above stack upwards in the
    order they are fitted, parts that come from below go downwards. Parts fitted in one move (inserts
    in the lid) go in the order they were first shown, so the inserts sit under the lid. Blender lifts
    each one until its bounding box clears the one before by `gap_mm`."""
    parts = plan["parts"]
    anchor = next((p for p in parts if p["name"] == "base"), parts[0])["name"]
    order = sorted(parts, key=lambda p: (p["keys"][-1]["t"], -p["keys"][0]["t"]))
    up, down = [], []
    for p in order:
        if p["name"] == anchor:
            continue
        came = p["keys"][-2]["off"][1] if len(p["keys"]) > 1 else 1.0
        (down if came < 0 else up).append(p["name"])
    return {"anchor": anchor, "up": up, "down": down, "gap_mm": gap_mm}


def board_glb(design_path: Path, design: dict, dest: Path) -> Path | None:
    pcb = design_path.parent / "out" / f"{design['name']}.kicad_pcb"
    if dest.exists() and dest.stat().st_mtime > pcb.stat().st_mtime:
        return dest
    ox, oy = design["board"]["origin_mm"]
    hgt = design["board"]["size_mm"][1]
    proc = subprocess.run([str(kicad_cli()), "pcb", "export", "glb", "--subst-models", "--no-dnp", "--force",
                           "--include-tracks", "--include-pads", "--include-zones", "--include-silkscreen",
                           "--include-soldermask", "--user-origin", f"{ox:g}x{oy + hgt:g}mm", "-o", str(dest), str(pcb)],
                          capture_output=True, text=True, timeout=600)
    return dest if proc.returncode == 0 and dest.exists() else None


def step_shots(plan: dict, folder: Path, az: float = 35.0, el: float = 24.0) -> list[dict]:
    """A still at the end of every step (the parts of the step just settled), framed on the parts in
    place; the device is shown turned over where the plan turns it."""
    from autoeda.mech.instructions import step_files
    return [{"name": name[:-4], "t": round(s["end"] - 0.05, 3), "az": az, "el": el, "frame": "settled", "margin": 1.2,
             "file": str(folder / name)} for s, name in zip(plan["steps"], step_files(plan))]


def render(design_path: Path, video: bool = False, quick: bool = False, shots: list[str] | None = None,
           samples: int | None = None, check: list[float] | None = None, resume: bool = False,
           frame_range: list[int] | None = None, steps: bool = False, refresh_instructions: bool = True) -> dict:
    exe = blender_exe()
    if not exe.exists():
        raise RuntimeError("Blender not installed: uv run python -m autoeda.setup_tools")
    design_path = design_path.resolve()          # Blender reads relative output paths against its own folder
    design = json.loads(design_path.read_text(encoding="utf-8"))
    board_out = design_path.parent / "out"
    asm, out = board_out / "assembly", board_out / "render"
    if not (asm / "assembly.json").exists():
        raise RuntimeError(f"no {asm / 'assembly.json'}: run autoeda.mech.assembly first")
    out.mkdir(parents=True, exist_ok=True)
    plan = json.loads((asm / "assembly.json").read_text(encoding="utf-8"))
    files = {p["name"]: str(asm / p["file"]) for p in plan["parts"]}
    fine = board_out / "enclosure" / "fine"           # the case finely tessellated, when enclosure wrote it
    for name in files:
        light = board_out / "enclosure" / f"{name}.glb"
        if (fine / f"{name}.glb").exists() and (not light.exists() or (fine / f"{name}.glb").stat().st_mtime >= light.stat().st_mtime - 1):
            files[name] = str(fine / f"{name}.glb")       # not a fine copy left from an older case
    full = board_glb(design_path, design, out / "pcb_full.glb") if "pcb" in files else None
    if full:
        files["pcb"] = str(full)
    chosen = SHOTS if shots is None else [s for s in SHOTS if s["name"] in shots]
    assets = ASSETS if ASSETS.exists() else None     # scans for wood and cloth; without them those parts render as plastic
    step_dir = out / "steps"
    extra = []
    if steps:
        step_dir.mkdir(exist_ok=True)
        extra = step_shots(plan, step_dir)
    job = {
        "plan": plan, "files": files, "explode": explode(plan), "assets": str(assets) if assets else None,
        "shots": [{**s, "file": str(out / f"{s['name']}.png")} for s in chosen] + extra,
        "size": [960, 640] if quick else [2400, 1600],
        "samples": samples or (48 if quick else 512),
        # A 90 mm lens 0.3 m away: f/11 left most of a 80 mm pebble soft. f/32 keeps it sharp and only
        # softens the backdrop and the far end of the exploded stack.
        "fstop": 0 if quick else 32, "lens_mm": 90,
    }
    frames = out / "frames"
    if video:
        frames.mkdir(exist_ok=True)               # emptied, not removed: a shell may be standing in it
        for old in frames.glob("*.png"):
            if not resume or old.stat().st_size == 0:   # 0 bytes: a placeholder of a frame never finished
                old.unlink()
        job["video"] = {"fps": 30, "size": [960, 540] if quick else [1920, 1080], "samples": 16 if quick else 64,
                        "frames": str(frames), "az0": 22, "az1": 48, "el": 26,
                        "distance": 1.12}    # the page's distance cuts off parts arriving from far above
        if check:
            job["video"]["check"] = check
        if frame_range:
            job["video"]["range"] = frame_range
    job_path = out / "job.json"
    job_path.write_text(json.dumps(job, indent=1), encoding="utf-8")
    t0 = time.time()
    proc = subprocess.run([str(exe), "--background", "--factory-startup", "--python", str(SCENE), "--", str(job_path)],
                          capture_output=True, text=True, encoding="utf-8", errors="replace")
    (out / "blender.log").write_text(proc.stdout + "\n" + proc.stderr, encoding="utf-8")
    line = next((ln for ln in proc.stdout.splitlines() if ln.startswith("AUTOEDA-RENDER ")), None)
    if proc.returncode != 0 or line is None:
        raise RuntimeError(f"Blender failed (log: {out / 'blender.log'}):\n{proc.stdout[-2000:]}\n{proc.stderr[-2000:]}")
    report = json.loads(line[len("AUTOEDA-RENDER "):])
    report["seconds"] = round(time.time() - t0)
    report["board"] = "with tracks and pours" if full else "pads only (full export failed)"
    if video and not check and not frame_range:
        report["video"] = str(encode(frames, out / "assembly.mp4", job["video"]["fps"]))
    if steps:
        from autoeda.mech.instructions import plan_hash
        made = [Path(s["file"]).name for s in extra if Path(s["file"]).exists()]
        (step_dir / "steps.json").write_text(json.dumps({"plan": plan_hash(plan), "files": made}, indent=1) + "\n",
                                             encoding="utf-8")
        report["steps"] = [str(step_dir / n) for n in made]
    (out / "render.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if refresh_instructions and (steps or video) and (asm / "assembly.md").exists():
        from autoeda.mech.assembly import write_instructions
        write_instructions(design_path, renderer="Blender")
    return report


def encode(frames: Path, mp4: Path, fps: int) -> Path:
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise RuntimeError(f"ffmpeg not found; frames are in {frames}")
    subprocess.run([ffmpeg, "-y", "-framerate", str(fps), "-i", str(frames / "f%04d.png"), "-c:v", "libx264",
                    "-pix_fmt", "yuv420p", "-crf", "18", "-preset", "slow", "-movflags", "+faststart", str(mp4)],
                   check=True, capture_output=True)
    return mp4


def main(argv: list[str]) -> int:
    if not argv or argv[0].startswith("-"):
        print(__doc__)
        return 2
    shots = None
    if "--shots" in argv:
        shots = argv[argv.index("--shots") + 1].split(",")
    samples = int(argv[argv.index("--samples") + 1]) if "--samples" in argv else None
    # --check 9,19.5,24: render only those moments of the video (seconds), to look at the motion
    check = [float(v) for v in argv[argv.index("--check") + 1].split(",")] if "--check" in argv else None
    # --frames 0-40: render only those video frames (to time a change); --resume: keep frames already made
    frame_range = [int(v) for v in argv[argv.index("--frames") + 1].split("-")] if "--frames" in argv else None
    steps = "--steps" in argv
    print(json.dumps(render(Path(argv[0]), video="--video" in argv or bool(check) or bool(frame_range),
                            quick="--quick" in argv,
                            shots=shots if shots is not None else ([] if check or frame_range or steps else None),
                            samples=samples, check=check, resume="--resume" in argv, frame_range=frame_range,
                            steps=steps), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
