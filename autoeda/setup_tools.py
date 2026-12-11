"""Fetch the external tools AutoEDA needs into tools/ (not committed), verifying checksums.

    uv run python -m autoeda.setup_tools
    uv run --with py7zr python -m autoeda.setup_tools simulation
    uv run python -m autoeda.setup_tools render

- Freerouting 2.5.0 JAR (the 2.5.0 native CLI hangs: freerouting issue #957)
- Portable Eclipse Temurin 25 JRE for Windows x64 (Freerouting needs Java 25)
- Portable Blender 5.2 LTS for product renders (`autoeda.mech.render`); from a download.blender.org
  mirror, since the main site answers scripts with a bot check

KiCad 10.0.x itself is installed separately: winget install --id KiCad.KiCad --version 10.0.8
"""

from __future__ import annotations

import hashlib
import json
import shutil
import urllib.request
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TOOLS = REPO / "tools"
FREEROUTING_VERSION = "2.5.0"
NGSPICE_URL = "https://downloads.sourceforge.net/project/ngspice/ng-spice-rework/47/ngspice-47_64.7z"
NGSPICE_SHA256 = "59225971bd68cdd1199443649aa4615a9e6d684933f205ab49006a3942518f5a"
FREEROUTING_SHA256 = "f6f51bb02245e8e717f9359bd260cc9c5c0b1bc0acc8b7cb2cd5b8ffeb5de3c7"
JRE_API = "https://api.adoptium.net/v3/assets/latest/25/hotspot?os=windows&architecture=x64&image_type=jre"
BLENDER_VERSION = "5.2.4"
BLENDER_SHA256 = "bbd78f8931dc940444da4ff2983374930f9f5c092ae0e330588e9760bb9d967c"
BLENDER_MIRROR = "https://ftp.nluug.nl/pub/graphics/blender/release"


def _download(url: str, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": "AutoEDA setup"})
    with urllib.request.urlopen(req, timeout=300) as r, dest.open("wb") as f:
        shutil.copyfileobj(r, f)
    return dest


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def freerouting() -> Path:
    jar = TOOLS / "freerouting" / f"freerouting-{FREEROUTING_VERSION}.jar"
    if jar.exists() and _sha256(jar) == FREEROUTING_SHA256:
        return jar
    url = (f"https://github.com/freerouting/freerouting/releases/download/v{FREEROUTING_VERSION}/"
           f"freerouting-{FREEROUTING_VERSION}.jar")
    _download(url, jar)
    if _sha256(jar) != FREEROUTING_SHA256:
        jar.unlink()
        raise ValueError("Freerouting JAR checksum mismatch")
    return jar


def jre() -> Path:
    existing = list((TOOLS / "jre").glob("*/bin/java.exe"))
    if existing:
        return existing[0]
    with urllib.request.urlopen(JRE_API, timeout=60) as r:
        pkg = json.load(r)[0]["binary"]["package"]
    zpath = _download(pkg["link"], TOOLS / "jre" / pkg["name"])
    if _sha256(zpath) != pkg["checksum"]:
        zpath.unlink()
        raise ValueError("JRE checksum mismatch")
    with zipfile.ZipFile(zpath) as z:
        z.extractall(TOOLS / "jre")
    zpath.unlink()
    return next((TOOLS / "jre").glob("*/bin/java.exe"))


def blender_exe() -> Path:
    """Where the pinned Blender lives (it may not be installed yet)."""
    return TOOLS / "blender" / f"blender-{BLENDER_VERSION}-windows-x64" / "blender.exe"


def ngspice() -> Path:
    """Install the console build locally. A system installation also works."""
    import sys
    if sys.platform != "win32":
        raise RuntimeError("Install ngspice on PATH or set AUTOEDA_NGSPICE")
    dest = TOOLS / "ngspice"
    exe = dest / "Spice64/bin/ngspice_con.exe"
    if exe.exists():
        return exe
    try:
        import py7zr
    except ImportError as exc:
        raise RuntimeError("Use uv run --with py7zr python -m autoeda.setup_tools simulation") from exc
    archive = _download(NGSPICE_URL, dest / "ngspice-47_64.7z")
    if _sha256(archive) != NGSPICE_SHA256:
        raise ValueError("ngspice archive checksum mismatch")
    with py7zr.SevenZipFile(archive) as z:
        z.extractall(dest)
    if not exe.is_file():
        raise FileNotFoundError(exe)
    archive.unlink()
    return exe


def blender() -> Path:
    exe = blender_exe()
    if exe.exists():
        return exe
    major_minor = ".".join(BLENDER_VERSION.split(".")[:2])
    name = f"blender-{BLENDER_VERSION}-windows-x64.zip"
    zpath = _download(f"{BLENDER_MIRROR}/Blender{major_minor}/{name}", TOOLS / "blender" / name)
    if _sha256(zpath) != BLENDER_SHA256:
        zpath.unlink()
        raise ValueError("Blender checksum mismatch")
    with zipfile.ZipFile(zpath) as z:
        z.extractall(TOOLS / "blender")
    zpath.unlink()
    # A "portable" folder beside blender.exe keeps its settings there, not in %APPDATA% on C:
    (exe.parent / "portable").mkdir(exist_ok=True)
    return exe


# Scanned materials and a lighting map for the renders, all CC0: ambientCG (2K JPG sets) and Poly Haven.
# Neither site publishes checksums; the asset ids pin what is fetched.
MATERIALS = ["Wood027", "Wood049", "Fabric039", "Fabric061"]
HDRI = "studio_small_08_2k.hdr"


def render_assets() -> Path:
    root = TOOLS / "render_assets"
    for name in MATERIALS:
        folder = root / "ambientcg" / name
        if not list(folder.glob("*_Color.jpg")):
            zpath = _download(f"https://ambientcg.com/get?file={name}_2K-JPG.zip", root / "ambientcg" / f"{name}.zip")
            with zipfile.ZipFile(zpath) as z:
                z.extractall(folder)
            zpath.unlink()
    hdr = root / "hdri" / HDRI
    if not hdr.exists():
        _download(f"https://dl.polyhaven.org/file/ph-assets/HDRIs/hdr/2k/{HDRI}", hdr)
    return root


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Install local tool groups independently")
    parser.add_argument("group", nargs="?", choices=("routing", "render", "simulation", "all"), default="routing")
    group = parser.parse_args().group
    if group in ("routing", "all"):
        print("freerouting:", freerouting())
        print("java:", jre())
    if group in ("render", "all"):
        print("blender:", blender())
        print("render assets:", render_assets())
    if group in ("simulation", "all"):
        print("ngspice:", ngspice())
