"""One writer per project. Each candidate has a durable record and isolated outputs."""
from __future__ import annotations

import difflib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from autoeda.project import (ROOT, VERSION, board_lock, catalog_stamp, check_name, digest, fingerprints,
                             now, read, run_dir, save, sha, validate, write_bytes)
from autoeda.stages import EXTRA, sequence
from autoeda import project_library


def environment() -> dict:
    from autoeda.sim import ngspice
    from autoeda.kicad.paths import kicad_cli, kicad_python
    from autoeda.setup_tools import FREEROUTING_VERSION, TOOLS, blender_exe
    from importlib.util import find_spec

    spice = ngspice.find()
    info = {"python": sys.version.split()[0], "catalog": catalog_stamp(),
            "build123d": find_spec("build123d") is not None, "ffmpeg": shutil.which("ffmpeg"),
            "blender": blender_exe().is_file(),
            "ngspice": str(spice) if spice else None, "ngspice_version": ngspice.version(spice) if spice else None,
            "freerouting": FREEROUTING_VERSION if (TOOLS / f"freerouting/freerouting-{FREEROUTING_VERSION}.jar").exists() else None,
            "java": next((str(p) for p in (TOOLS / "jre").glob("*/bin/java.exe")), None)}
    try:
        from autoeda.kicad.paths import footprint_dir
        info["footprints"] = footprint_dir().is_dir()
        info["kicad"] = subprocess.check_output([kicad_cli(), "version"], text=True, timeout=20).strip()
        info["binding"] = subprocess.check_output(
            [kicad_python(), "-c", "import pcbnew; print(pcbnew.GetBuildVersion())"],
            stderr=subprocess.STDOUT, text=True, timeout=20).strip().splitlines()[-1]
    except (OSError, subprocess.SubprocessError, IndexError) as e:
        info["kicad_error"] = str(e)
    if info["java"]:
        try:
            info["java_version"] = subprocess.check_output([info["java"], "-version"], text=True,
                                                            stderr=subprocess.STDOUT, timeout=15).splitlines()[0]
        except (OSError, subprocess.SubprocessError) as e:
            info["java_error"] = str(e)
    return info


def source_version():
    files = [*(ROOT / "autoeda").rglob("*.py"), ROOT / "autoeda/sim/library.json", ROOT / "uv.lock"]
    return digest({p.relative_to(ROOT).as_posix(): sha(p) for p in files})


def _stop(proc):
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/pid", str(proc.pid), "/T", "/F"], capture_output=True, timeout=20)
    else:
        os.killpg(proc.pid, signal.SIGKILL)
    proc.wait(timeout=20)


def worker(root: Path, stage: str, deadline: float):
    result = root / (stage + ".json")
    result.unlink(missing_ok=True)
    with (root / "events.log").open("ab") as log:
        log.write(f"\n{now()} {stage}\n".encode())
        log.flush()
        proc = subprocess.Popen([sys.executable, "-u", "-m", "autoeda.stages", str(root), stage],
                                cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, start_new_session=os.name != "nt",
                                env={**os.environ, "PYTHONUTF8": "1", project_library.KEY: str(root / "library")})
        try:
            while proc.poll() is None:
                if (root / "cancel.request").exists():
                    raise InterruptedError("Cancelled by request")
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Time budget exhausted during {stage}")
                time.sleep(0.2)
        finally:
            _stop(proc)
    if proc.returncode or not result.exists():
        with (root / "events.log").open("rb") as f:
            f.seek(max(0, f.seek(0, 2) - 1400))
            raise RuntimeError(f"{stage} failed ({proc.returncode})\n{f.read().decode('utf8', 'replace')}")
    return read(result)


def artifacts(root):
    files = list((root / "out").rglob("*")) + list(root.glob("*.json")) + list(root.glob("*.md"))
    files += list((root / "si-models").glob("*"))
    files += list(root.glob("case-study.step"))
    files += list((root / "library").rglob("*"))
    return {f.relative_to(root).as_posix(): sha(f) for f in files if f.is_file()
            and f not in (root / "manifest.json", root / "receipt.json") and f.suffix not in (".lck", ".kicad_prl", ".log", ".ses", ".dsn")}


def intact(root, manifest):
    # A newly added override can change a resumed run even when all old files match.
    for f in (root / "library").rglob("*"):
        if f.is_file() and f.relative_to(root).as_posix() not in manifest["artifacts"]:
            return False
    return all((root / name).is_file() and sha(root / name) == value for name, value in manifest["artifacts"].items())


def cancel(d, rid):
    root = run_dir(d, rid)
    m = read(root / "manifest.json")
    if m["status"] != "running":
        raise ValueError("Run is not active")
    write_bytes(root / "cancel.request", b"cancel\n")
    return {"run": rid, "status": "cancellation_requested"}


def stage_models(pcb: Path, out: Path) -> dict:
    """Keep project-relative models usable when the candidate moves to a run folder."""
    text = (out / pcb.name).read_text(encoding="utf-8")
    names = set(re.findall(r'\$\{KIPRJMOD\}/models3d/([^"/\\]+)', text))
    sources = {}
    for name in sorted(names):
        if Path(name).suffix.lower() not in (".step", ".stp", ".wrl") or ":" in name:
            continue
        local = pcb.parent / "models3d" / name
        library = ROOT / "autoeda/library/models3d" / name
        source = local if local.is_file() else library
        if not source.is_file():
            sources[name] = "missing"
            continue
        (out / "models3d").mkdir(exist_ok=True)
        shutil.copyfile(source, out / "models3d" / name)
        sources[name] = "library stand-in" if library.is_file() and sha(source) == sha(library) else "project"
    return sources


def _prepare(d, target, pcb):
    rid = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:8]
    root = run_dir(d, rid)
    design = read(d / "design.json")
    if target != "concept":
        validate(design)
    else:
        check_name(design.get("name"))
    sequence(target, pcb is not None)
    if pcb and (pcb.stem != design["name"] or pcb.suffix != ".kicad_pcb"):
        raise ValueError("PCB must match the design name")
    if pcb and not (pcb.is_file() and pcb.with_suffix(".kicad_pro").is_file()):
        raise ValueError("Require both a KiCad board and its matching project")
    inputs = fingerprints(d)
    (root / "out").mkdir(parents=True)
    shutil.copyfile(d / "design.json", root / "source.json")
    shutil.copyfile(root / "source.json", root / "design.json")
    for name in ("intent.json", "measurements.json", "spec.md", "brief.md", "case-study.json", "case-study.step"):
        if (d / name).is_file():
            shutil.copyfile(d / name, root / name)
    for name, file in project_library.used(d, design).items():
        dest = root / "library" / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(file, dest)
    if fingerprints(root)["parts"] != inputs["parts"]:
        raise ValueError("Library or design changed during staging")
    external, si_models = {}, {}
    from autoeda.sim.touchstone import sources
    for model in set(sources(d, design)):
        if model.is_file():
            dest = root / "si-models" / model.name
            dest.parent.mkdir(exist_ok=True)
            shutil.copyfile(model, dest)
            si_models[model.name] = sha(dest)
    if pcb:
        for ext in (".kicad_pcb", ".kicad_pro", ".kicad_dru"):
            source = pcb.with_suffix(ext)
            if ext == ".kicad_dru" and not source.exists():
                continue
            dest = root / "out" / source.name
            shutil.copyfile(source, dest)
            external[source.name] = sha(dest)
        table = pcb.with_name("fp-lib-table")
        if table.is_file():
            dest = root / "out" / table.name
            shutil.copyfile(table, dest)
            external[table.name] = sha(dest)
    m = {"version": VERSION, "run": rid, "started": now(), "target": target, "inputs": inputs,
         "models3d": stage_models(pcb, root / "out") if pcb else {},
         "external": external, "si_models": si_models, "source_version": source_version(), "tools": environment(),
         "completed": [], "artifacts": artifacts(root), "status": "starting", "stage": None, "blockers": []}
    return root, m


def rejection(stage, result):
    reasons = list(result.get("problems", []))
    steps = result.get("steps") if stage == "route" else {}
    if (steps or {}).get("diagnostic"):
        reasons.append("Diagnostic route only. Review the paired copper, return paths and DRC.")
    for name, step in (steps or {}).items():
        if name.startswith("pair_audit"):
            reasons.extend(step.get("problems", []))
        if name.startswith("pairs") and step.get("status") in ("blocked", "unverified"):
            if step.get("error"):
                reasons.append(str(step["error"])[:400])
            for channel in step.get("channels", []):
                if channel.get("status") in ("blocked", "unverified"):
                    reasons.extend(f"{channel['name']}: {problem[:400]}" for problem in channel.get("problems", []))
    for key in ("", "drc", "audit", "schematic", "simulate", "si", "checks", "enclosure", "assembly", "firmware", "motion"):
        report = result.get(key, {}) if key else result
        for case in report.get("cases", []):
            if isinstance(case, dict) and case.get("status") == "failed" and case.get("reason"):
                reasons.append(f"{case.get('name', key)} {case.get('orientation', '')}: {case['reason']}")
        reasons.extend(r for r in report.get("requirements", []) if r.get("status") == "failed")
        for item in report.get("findings", []) + report.get("violations", []) + report.get("unconnected_items", []):
            if item.get("severity", "error") == "error":
                reasons.append(item)
        if key and report.get("status") == "failed":
            reasons.append(f"{key} failed")
    return reasons[:12] + [f"Review {stage}.json"]


def run(d: Path, target=None, *, rid=None, pcb=None, timeout=7200):
    d = d.resolve()
    with board_lock(d):
        # The lock covers every runner for this project. A machine restart may
        # have left a manifest saying "running" after its owner disappeared.
        for previous in (d / "out/runs").glob("*/manifest.json"):
            try:
                old = read(previous)
            except (OSError, ValueError):
                continue
            if isinstance(old, dict) and old.get("status") == "running":
                old.update(status="interrupted", updated=now(), blockers=["Writer exited before recording a result"])
                save(previous, old)
        if rid:
            root = run_dir(d, rid)
            m = read(root / "manifest.json")
            if (root / "receipt.json").exists():
                raise ValueError("A selected run is immutable. Start a new run from its PCB")
            if m["inputs"] != fingerprints(d) or m["source_version"] != source_version():
                raise ValueError("Inputs or engine changed. Start a new run")
            if not intact(root, m):
                # A killed placer/router can leave only its scratch design modified.
                previous = root / "checkpoint"
                if (m["status"] != "completed" and previous.is_file()
                        and sha(previous) == m["artifacts"]["design.json"]):
                    shutil.copyfile(previous, root / "design.json")
                if not intact(root, m):
                    raise ValueError("Checkpoint artifacts changed. Start a new run")
            target = target or m["target"]
            if target != m["target"] and (target in EXTRA or m["target"] in EXTRA):
                raise ValueError("Standalone analyses require a separate run")
            if target in m["completed"] and target != m["target"]:
                raise ValueError("Target already completed")
            sequence(target, bool(m["external"]))
            (root / "cancel.request").unlink(missing_ok=True)
        else:
            root, m = _prepare(d, target, pcb)
        manifest = root / "manifest.json"
        m.update(status="running", target=target, blockers=[])
        deadline = time.monotonic() + timeout
        save(manifest, m)
        try:
            for stage in sequence(target, bool(m["external"])):
                if stage in m["completed"]:
                    continue
                m.update(stage=stage, updated=now())
                save(manifest, m)
                print(f"{m['run']} {stage}", file=sys.stderr, flush=True)
                shutil.copyfile(root / "design.json", root / "checkpoint")
                result = worker(root, stage, deadline)
                if result["status"] == "failed":
                    m.update(status="rejected", blockers=rejection(stage, result))
                    break
                if result["status"] not in ("passed", "unverified", "candidate"):
                    raise ValueError(f"Unexpected {stage} result {result['status']}")
                if m["inputs"] != fingerprints(d):
                    raise ValueError("Board inputs changed during this run")
                m["completed"].append(stage)
                m.setdefault("results", {})[stage] = result["status"]
                m["artifacts"] = artifacts(root)
                m["review"] = review_summary(root, m)
                save(manifest, m)
            else:
                m["status"] = "completed"
        except (KeyboardInterrupt, InterruptedError):
            m.update(status="cancelled", blockers=["Interrupted. Resume from the last successful stage"])
        except Exception as exc:
            m.update(status="failed", blockers=[str(exc)])
        finally:
            m["updated"] = now()
            save(manifest, m)
        return {k: m[k] for k in ("run", "target", "status", "stage", "completed", "blockers")} | {
            "results": m.get("results", {}), "directory": str(root), "manifest": str(manifest),
            "artifacts": list(m["artifacts"]), "authorization": "none",
            "review": m.get("review", {}),
            "models3d": m.get("models3d", {}),
            "next": "review" if m["status"] == "completed" else "inspect events.log and stage report"}


def review_summary(root, m):
    result = {"unverified_stages": [s for s, status in m.get("results", {}).items() if status == "unverified"]}
    if "verify" in m["completed"]:
        report = read(root / "verify.json") if (root / "verify.json").is_file() else {}
        for key in ("audit", "schematic", "simulate", "si", "firmware", "motion"):
            if key in report:
                result[key] = report[key].get("status")
        result["drc_warnings"] = report.get("drc", {}).get("warnings")
    if "release" in m["completed"]:
        package = read(root / "release.json")
        result.update(unverified_placements=len(package["rotation_unverified"]), problems=package["problems"])
    return result


def diff(root):
    return "".join(difflib.unified_diff(
        (json.dumps(read(root / "source.json"), indent=2) + "\n").splitlines(True),
        (json.dumps(read(root / "design.json"), indent=2) + "\n").splitlines(True),
        fromfile="source", tofile="resolved"))


def promote(d, rid, *, restore=False):
    """Select the reviewed run by pointer. Authored files never need to be overwritten."""
    from autoeda.gates import list_gates, currency
    with board_lock(d):
        root = run_dir(d, rid)
        path = d / "accepted.json"
        current = read(path) if path.exists() else {}
        if restore:
            receipt = read(root / "receipt.json")
            if digest(current) != receipt["after"] or current.get("run") != rid:
                raise ValueError("Accepted revision changed since this selection")
            if receipt["before"]:
                save(path, receipt["before"])
            else:
                path.unlink()
            return {"restored": receipt["before"].get("run")}
        m = read(root / "manifest.json")
        if current.get("run") == rid:
            raise ValueError("Run already selected")
        inputs = fingerprints(d)
        if (m["inputs"] != inputs or m["status"] != "completed" or "verify" not in m["completed"]
                or not intact(root, m)):
            raise ValueError("Require a current, verified, intact candidate")
        approvals = [g for g in list_gates(d) if g["kind"] == "layout" and g["status"] != "superseded"]
        if not approvals or approvals[-1].get("run") != rid or approvals[-1]["status"] != "approved" or (
                currency(d, approvals[-1], inputs) != "current"):
            raise ValueError("Record the user's layout approval for this run first")
        record = {key: m[key] for key in ("run", "inputs", "artifacts", "tools", "results", "source_version")}
        record.update(selected=now(), gate=approvals[-1]["id"], order_authorized=False)
        save(root / "receipt.json", {"before": current, "after": digest(record)})
        save(path, record)
        return record
