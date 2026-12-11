"""Download and unpack the jlcparts catalogue into data/jlcparts/cache.sqlite3.

    uv run python -m autoeda.parts.fetch_db

About 300 MB download, 2.6 GB unpacked; jlcparts rebuilds it nightly.
"""

from __future__ import annotations

import shutil
import urllib.error
import urllib.request
from pathlib import Path

from autoeda.parts.jlcparts_db import BASE_URL, extract_split_zip, split_parts

DATA = Path(__file__).resolve().parents[2] / "data" / "jlcparts"


def fetch(max_parts: int = 30) -> Path:
    dl = DATA / "download"
    dl.mkdir(parents=True, exist_ok=True)
    for old in dl.iterdir():
        old.unlink()
    names = [f"cache.z{i:02d}" for i in range(1, max_parts)] + ["cache.zip"]
    for name in names:
        try:
            req = urllib.request.Request(BASE_URL + name, headers={"User-Agent": "AutoEDA"})
            with urllib.request.urlopen(req, timeout=300) as r, (dl / name).open("wb") as f:
                shutil.copyfileobj(r, f)
            print("got", name)
        except urllib.error.HTTPError as e:
            if e.code == 404 and name != "cache.zip":
                continue  # fewer numbered parts than max_parts
            raise
    dest = DATA / "cache.sqlite3"
    extract_split_zip(split_parts(dl), dest)
    return dest


if __name__ == "__main__":
    print("catalogue:", fetch())
