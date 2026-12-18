"""Build an indexed, private review bundle from a single intact candidate."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import zipfile
from pathlib import Path

from autoeda.project import check_name, fingerprints, read, run_dir, save, sha


def _inside(base: Path, name: str) -> Path:
    path = (base / name).resolve()
    if not path.is_relative_to(base.resolve()) or not path.is_file():
        raise ValueError(f"Missing or external file: {name}")
    return path


def _outputs(board: Path) -> Path:
    path = board / "out/handoff"
    if not path.resolve().is_relative_to(board.resolve()):
        raise ValueError("Handoff must stay inside the project")
    return path


def current(board: Path, inputs: dict) -> dict | None:
    """Report a prior bundle independently of layout approval and order state."""
    directory = _outputs(board)
    if not (directory / "index.json").is_file():
        return None
    try:
        index = read(_inside(directory, "index.json"))
        archive = _inside(directory, index["archive"])
        return {"run": index["run"], "archive": str(archive), "intact": sha(archive) == index["sha256"],
                "inputs_current": inputs == index["inputs"], "order_authorized": False}
    except (ValueError, KeyError, OSError, TypeError) as error:
        return {"intact": False, "error": str(error), "order_authorized": False}


def package(board: Path, rid: str, attachments: Path | None = None) -> dict:
    """Caller holds the board lock. No writes to a selected run or its raw release."""
    root = run_dir(board, rid)
    m = read(_inside(root, "manifest.json"))
    results = m["results"]
    if (m["run"] != rid or m["status"] != "completed" or results.get("release") != "candidate"
            or results.get("verify") not in {"passed", "unverified"}):
        raise ValueError("Require a completed, verified candidate run")
    inputs = fingerprints(board)
    changed = sorted(k for k in inputs.keys() | m["inputs"].keys() if m["inputs"].get(k) != inputs.get(k))
    if changed:
        raise ValueError("Stale inputs: " + ", ".join(changed))
    artifacts = m["artifacts"]
    if not {"release.json", "verify.json", "design.json"} <= artifacts.keys():
        raise ValueError("Missing recorded verification or release")
    for name, expected in artifacts.items():
        if sha(_inside(root, name)) != expected:
            raise ValueError(f"Run artifact changed: {name}")
    design = read(root / "design.json")
    stem = check_name(design["name"])
    pcb = f"out/{stem}.kicad_pcb"
    release = read(root / "release.json")
    board_hash = artifacts[pcb]
    verify = read(root / "verify.json")
    if (release["status"] != "candidate" or release.get("blockers")
            or release["board_sha256"] != board_hash or release["design_sha256"] != artifacts["design.json"]
            or verify.get("status") != results["verify"] or not verify["drc"].get("ok")
            or verify.get("audit", {}).get("board", {}).get("sha256") != board_hash
            or verify["drc"]["board_sha256"] != board_hash):
        raise ValueError("Candidate does not match the verified board and design")
    required = {stem + ext for ext in ("-gerbers.zip", "-bom.csv", "-cpl.csv")}
    if set(release["file_hashes"]) != required:
        raise ValueError("Incomplete fabrication set")
    files = {}
    for name in sorted(required):
        rel = "out/release/" + name
        if artifacts[rel] != release["file_hashes"][name]["sha256"]:
            raise ValueError(f"Release file mismatch: {name}")
        files[rel] = (root / rel, artifacts[rel])
    folders = ["out/sim/", "out/schematic/"]
    if "firmware" in design:
        folders.append("out/firmware/")
    if "enclosure" in m["completed"]:
        folders.append("out/enclosure/")
    if "assembly" in m["completed"]:
        folders.extend(["out/assembly/", "out/render/steps/"])
    reports = {"design.json", "verify.json", "release.json", "firmware.json", "motion.json",
               "out/thermal.md", "out/audit.json", "case-study.step", "case-study.json"}
    for name, h in artifacts.items():
        if name in reports or (name.startswith(tuple(folders))
                               and Path(name).suffix.lower() in {".md", ".pdf", ".json", ".stl", ".step", ".png", ".svg", ".h"}):
            if "\\" in name or ".." in Path(name).parts:
                raise ValueError("Unsafe archive entry")
            files[name] = (root / name, h)

    # Optional evidence is kept distinct from the immutable raw manufacturing set.
    variants = {}
    if attachments:
        spec = read(attachments)
        if spec["board_sha256"] != board_hash:
            raise ValueError("Attachment board hash differs")
        for group, entry in spec["groups"].items():
            if group not in {"mechanical", "firmware", "supplier", "evidence"}:
                raise ValueError(f"Unknown attachment group {group}")
            variants[group] = check_name(entry["variant"])
            if not entry["files"]:
                raise ValueError("Empty attachment group")
            for rel, expected in entry["files"].items():
                path = _inside(board, rel)
                dest = f"additional/{group}/{path.name}"
                if dest in files or "\\" in path.name:
                    raise ValueError(f"Ambiguous attachment name: {path.name}")
                files[dest] = (path, expected)
    index = {"run": rid, "inputs": m["inputs"], "board_sha256": board_hash, "results": results,
             "review": m.get("review", {}), "variants": variants, "order_authorized": False,
             "status": "candidate", "files": {k: h for k, (_, h) in files.items()},
             "limits": ["Private review bundle. Keep supplier corrections separate from raw exports.",
                        "Additional files are hash-bound, their compatibility needs review."]}
    directory = _outputs(board)
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory) as temp:
        path = Path(temp) / "review.zip"
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            for name, (file, _) in files.items():
                z.write(file, name)
            z.writestr("index.json", json.dumps(index, indent=2, allow_nan=False))
        with zipfile.ZipFile(path) as z:
            for name, (_, expected) in files.items():
                with z.open(name) as member:
                    if hashlib.file_digest(member, "sha256").hexdigest() != expected:
                        raise ValueError(f"File changed or mismatched: {name}")
        checksum = sha(path)
        archive = directory / f"{rid}-{checksum[:12]}.zip"
        os.replace(path, archive)
    save(directory / "index.json", index | {"archive": archive.name, "sha256": checksum})
    return {"status": "candidate", "run": rid, "archive": str(archive), "sha256": checksum,
            "files": len(files), "results": results, "variants": variants, "order_authorized": False}
