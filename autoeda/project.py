"""Shared board state. Reads never start jobs or modify a project."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from contextlib import contextmanager
from functools import lru_cache
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROFILE = ROOT / "autoeda" / "defaults.json"
VERSION = 1
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,100}")
KINDS = ("spec", "concept", "parts", "schematic", "layout", "enclosure", "order", "approval")
GENERATOR_FIELDS = ("parts", "nets", "netclasses", "zones", "routing", "placement")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read(path: Path):
    return json.loads(path.read_bytes())


def write_bytes(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def save(path: Path, obj):
    write_bytes(path, (json.dumps(obj, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode())


def digest(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def sha(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def check_name(name):
    if not isinstance(name, str) or not IDENTIFIER.fullmatch(name):
        raise ValueError(f"Invalid project or run identifier {name!r}")
    return name


def validate(design: dict):
    if design.get("schema_version", 1) != VERSION:
        raise ValueError("Unsupported design schema_version")
    check_name(design.get("name"))
    if not isinstance(design.get("board"), dict) or not isinstance(design.get("parts"), list):
        raise ValueError("Design requires a board object and a parts array")
    seen = set()
    for part in design["parts"]:
        ref = part.get("ref")
        if not ref or ref in seen:
            raise ValueError(f"Missing or duplicate reference {ref!r}")
        seen.add(ref)
        if not part.get("footprint") or not isinstance(part.get("pads"), dict):
            raise ValueError(f"{ref} needs a footprint and pad mapping")
    if design["board"].get("shape", "rect") not in ("rect", "rectangle", "round", "rectangular"):
        raise ValueError("Unsupported board shape")
    if "channels" in design.get("routing", {}):
        from autoeda.kicad.pair_config import channels
        from autoeda.sim.touchstone import filename
        import math
        specs = design["routing"]["channels"]
        if not isinstance(specs, list) or not all(isinstance(ch, dict) for ch in specs):
            raise ValueError("routing.channels must be a list of objects")
        for ch in specs:
            legs = ch.get("legs")
            if not isinstance(legs, list) or not all(isinstance(l, dict) for l in legs):
                raise ValueError("Channel legs must be a list of objects")
            if not isinstance(ch.get("orientations", {}), dict) or type(ch.get("route", True)) is not bool:
                raise ValueError("Expected a channel orientations object and a boolean route flag")
            for key in ("speed_mbps", "target_ohm", "max_uncoupled_mm", "weight"):
                value = ch.get(key, 1)
                if type(value) not in (float, int) or not math.isfinite(value) or value <= 0:
                    raise ValueError(f"Expected a positive {key} for the channel")
        channels(design)
        for ch in specs:
            config = ch.get("si", {})
            if not isinstance(config, dict):
                raise ValueError("Channel si must be an object")
            links = config.get("switches", [config["switch"]] if "switch" in config else [])
            if not isinstance(links, list) or not all(isinstance(link, dict) for link in links):
                raise ValueError("Each channel switch must be an object")
            if "switches" in config and "switch" in config:
                raise ValueError("Use switch or switches, never both")
            if ("switch" in config or "switches" in config) and len(links) != len(ch["legs"])-1:
                raise ValueError("Declare one switch per junction between legs")
            for link in links:
                if "file" in link:
                    filename(link["file"])
    return design


@lru_cache(maxsize=4)
def _snapshot_hash(path, size, modified, created):
    """Cache a potentially large explicit inventory snapshot for this invocation."""
    return sha(path)


def catalog_stamp():
    from autoeda.parts.catalog import DEFAULT_DB
    if not DEFAULT_DB.is_file():
        return None
    stat = DEFAULT_DB.stat()
    stamp = {"modified": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
             "bytes": stat.st_size}
    if os.environ.get("AUTOEDA_CATALOG_DB"):
        stamp["sha256"] = _snapshot_hash(DEFAULT_DB, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    return stamp


def fingerprints(d: Path) -> dict:
    """Hash engineering inputs separately so changing a note cannot stale copper."""
    design = read(d / "design.json") if (d / "design.json").exists() else {}
    design = {k: v for k, v in design.items() if k not in ("stage", "description", "title")}
    parts = design.get("parts", [])
    library = ROOT / "autoeda/library"
    mpns = {p.get("mpn") for p in parts}
    product = design.get("product") or {}
    mpns.update(p.get("mpn") for p in product.get("fitted", []))
    mpns.add((product.get("battery") or {}).get("mpn"))
    files = [p for sub in ("models", "offboard") for p in (library / sub).glob("*.json") if p.stem in mpns]
    configured = {p["ref"]: p["resistor_setting"] for p in parts if "resistor_setting" in p}
    if configured:
        selected = {p.get("mpn") for p in parts if p["ref"] in configured}
        files += [p for p in (library / "settings").glob("*.json") if p.stem in selected]
    fps = {p.get("footprint", "").split(":")[-1] for p in parts}
    files += [f for f in (library / "footprints").rglob("*.kicad_mod") if f.stem in fps]
    models = {str(p.relative_to(library).as_posix()): sha(p) for p in files}
    from autoeda.project_library import used
    for name, path in used(d, design).items():
        models.pop(name, None)
        models["project/" + name] = sha(path)
    gen = d / "netlist.py"
    spec = digest([sha(d / f) if (d / f).exists() else None for f in ("brief.md", "spec.md")])
    profile = read(PROFILE) | design.get("profile", {})
    board = design.get("board", {})
    concept_inputs = [spec, profile, product, design.get("enclosure"), board.get("shape")]
    fixed = [c for c in board.get("cutouts", []) if c.get("fixed") is True]
    if fixed:
        concept_inputs.append([board.get("origin_mm"), board.get("size_mm"), fixed])
    concept = digest(concept_inputs)
    bom = [{k: p.get(k) for k in ("ref", "value", "mpn", "lcsc", "footprint", "dnp")} for p in parts]
    sourcing = digest([spec, bom, models, product.get("fitted"), product.get("battery"), design.get("build")])
    if configured:
        sourcing = digest([sourcing, configured])
    intent = d / "intent.json"
    circuit = digest([sourcing, design.get("nets"), design.get("intent"), sha(intent) if intent.exists() else None,
                      [(p.get("pads"), p.get("no_connect")) for p in parts]])
    if "firmware" in design:
        circuit = digest([circuit, design["firmware"]])
    rules = {p.name: sha(p) for p in (ROOT / "autoeda/fab").glob("*.kicad_dru")}
    layout = digest([concept, circuit, design, rules, sha(gen) if gen.exists() else None])
    if design.get("routing", {}).get("channels"):
        from autoeda.sim.touchstone import sources
        layout = digest([layout, {p.name: sha(p) if p.is_file() else None for p in sources(d, design)}])
    enclosure = digest([layout, {p.name: sha(p) for p in (library / "models3d").glob("*.step")}])
    case = [d / f"case-study.{ext}" for ext in ("json", "step")]
    if any(f.exists() for f in case):
        enclosure = digest([enclosure, [sha(f) if f.is_file() else None for f in case]])
    measured = d / "measurements.json"
    order = digest([enclosure, sha(ROOT / "autoeda/fab/jlc_rotations.csv"), catalog_stamp(),
                    sha(measured) if measured.exists() else None, sha(ROOT / "autoeda/sim/library.json")])
    return dict(spec=spec, concept=concept, parts=sourcing, schematic=circuit,
                layout=layout, enclosure=enclosure, order=order, approval=layout)


def run_dir(d: Path, rid: str) -> Path:
    p = d / "out/runs" / check_name(rid)
    if not p.resolve().is_relative_to(d.resolve()):
        raise ValueError("Run must be inside project")
    return p


@contextmanager
def board_lock(d: Path):
    """OS byte lock released even after abrupt exit. Keep the inode between runs."""
    if not d.is_dir():
        raise FileNotFoundError(d)
    path = d / "out/.writer.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as f:
        f.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError(f"Another writer is working on {d}") from exc
        yield
