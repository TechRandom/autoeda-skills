"""File-only project libraries. Workers and their KiCad subprocesses share a staged root."""
from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path

KEY = "AUTOEDA_PROJECT_LIBRARY"


def _leaf(name: str) -> bool:
    return name not in ("", ".", "..") and not any(c in name for c in "/\\:\0")


def _local(base: Path, rel: Path) -> Path | None:
    candidate = base / rel
    if not candidate.is_file():
        return None
    if not candidate.resolve().is_relative_to(base.resolve()):
        raise ValueError(f"Project library entry escapes its directory: {rel}")
    return candidate


def local_file(*names: str) -> Path | None:
    root = os.environ.get(KEY)
    if root and all(map(_leaf, names)):
        return _local(Path(root), Path(*names))
    return None


def used(board: Path, design: dict) -> dict[str, Path]:
    """Copy only referenced models and footprints. Never scan a project for runnable code."""
    base = board / "library"
    if not base.is_dir():
        return {}
    if not base.resolve().is_relative_to(board.resolve()):
        raise ValueError("Project library must be inside the project")
    found = {}
    for p in design.get("parts", []):
        mpn = p.get("mpn")
        if mpn and _leaf(mpn):
            if file := _local(base, Path("models", mpn + ".json")):
                found[file.relative_to(base).as_posix()] = file
        lib, _, name = p.get("footprint", "").partition(":")
        if _leaf(lib) and _leaf(name):
            if file := _local(base, Path("footprints", lib + ".pretty", name + ".kicad_mod")):
                found[file.relative_to(base).as_posix()] = file
    return found


@contextmanager
def scope(board: Path):
    """Set the library for a single CLI operation, including subprocesses."""
    from autoeda.kicad.footprints import load
    load.cache_clear()
    previous = os.environ.get(KEY)
    base = board / "library"
    if not base.resolve().is_relative_to(board.resolve()):
        raise ValueError("Project library must be inside the project")
    os.environ[KEY] = str(base.resolve())
    try:
        yield
    finally:
        load.cache_clear()
        if previous is None:
            os.environ.pop(KEY, None)
        else:
            os.environ[KEY] = previous
