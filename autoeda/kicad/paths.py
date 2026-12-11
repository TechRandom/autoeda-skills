"""Locate the KiCad 10 install. Override with AUTOEDA_KICAD_ROOT (the folder holding bin/ and share/)."""

from __future__ import annotations

import os
from pathlib import Path

_CANDIDATES = [
    Path(r"C:\Program Files\KiCad\10.0"),
    Path("/usr"),
]


def kicad_root() -> Path:
    env = os.environ.get("AUTOEDA_KICAD_ROOT")
    if env:
        return Path(env)
    for c in _CANDIDATES:
        if (c / "bin" / ("kicad-cli.exe" if os.name == "nt" else "kicad-cli")).exists():
            return c
    raise FileNotFoundError("KiCad 10 not found; set AUTOEDA_KICAD_ROOT")


def kicad_cli() -> Path:
    return kicad_root() / "bin" / ("kicad-cli.exe" if os.name == "nt" else "kicad-cli")


def kicad_python() -> Path:
    return kicad_root() / "bin" / ("python.exe" if os.name == "nt" else "python3")


def footprint_dir() -> Path:
    return kicad_root() / "share" / "kicad" / "footprints"


LOCAL_FOOTPRINTS = Path(__file__).resolve().parents[1] / "library" / "footprints"


def footprint_lib(lib: str) -> Path:
    """The `.pretty` folder of a footprint library: our own (autoeda/library/footprints/<lib>.pretty,
    for parts KiCad's library does not have) before KiCad's."""
    local = LOCAL_FOOTPRINTS / f"{lib}.pretty"
    return local if local.is_dir() else footprint_dir() / f"{lib}.pretty"
