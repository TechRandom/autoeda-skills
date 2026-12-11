"""Local copy of the JLC/LCSC parts catalogue, from yaqwsx/jlcparts.

jlcparts publishes its SQLite cache nightly as a split zip (cache.zip + cache.z01..z0N,
50 MB per part) at https://yaqwsx.github.io/jlcparts/data/. The archive holds one member,
cache.sqlite3. Python's zipfile cannot read split archives, so `extract_split_zip` joins
the parts in order and stream-decompresses the single member itself.
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path
from typing import BinaryIO, Iterator

BASE_URL = "https://yaqwsx.github.io/jlcparts/data/"

_SPAN_SIG = 0x08074B50  # optional marker at the start of the first part of a split archive
_LOCAL_SIG = 0x04034B50
_CHUNK = 1 << 20


def split_parts(directory: Path, stem: str = "cache") -> list[Path]:
    """Return the archive parts in byte order: stem.z01, stem.z02, ..., stem.zip."""
    numbered = sorted(directory.glob(f"{stem}.z[0-9][0-9]"))
    final = directory / f"{stem}.zip"
    if not final.exists():
        raise FileNotFoundError(final)
    return [*numbered, final]


class _JoinedReader:
    """Read several files as one continuous byte stream."""

    def __init__(self, paths: list[Path]):
        self._paths = list(paths)
        self._fh: BinaryIO | None = None

    def _next(self) -> bool:
        if self._fh:
            self._fh.close()
        if not self._paths:
            self._fh = None
            return False
        self._fh = self._paths.pop(0).open("rb")
        return True

    def read(self, n: int) -> bytes:
        out = bytearray()
        while len(out) < n:
            if self._fh is None and not self._next():
                break
            assert self._fh is not None
            chunk = self._fh.read(n - len(out))
            if not chunk:
                if not self._next():
                    break
                continue
            out += chunk
        return bytes(out)

    def chunks(self) -> Iterator[bytes]:
        while chunk := self.read(_CHUNK):
            yield chunk

    def close(self) -> None:
        if self._fh:
            self._fh.close()


def extract_split_zip(parts: list[Path], dest: Path) -> str:
    """Extract the first member of a split zip to `dest`. Returns the member's name."""
    reader = _JoinedReader(parts)
    try:
        head = reader.read(4)
        (sig,) = struct.unpack("<I", head)
        if sig == _SPAN_SIG:
            head = reader.read(4)
            (sig,) = struct.unpack("<I", head)
        if sig != _LOCAL_SIG:
            raise ValueError(f"not a zip local file header: {sig:#x}")
        fixed = reader.read(26)
        (_ver, flags, method, _t, _d, crc, _csize, _usize, name_len, extra_len) = struct.unpack(
            "<HHHHHIIIHH", fixed
        )
        name = reader.read(name_len).decode("utf-8", "replace")
        reader.read(extra_len)
        if flags & 0x1:
            raise ValueError("encrypted archives are not supported")
        if method not in (0, 8):
            raise ValueError(f"unsupported compression method {method}")

        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".part")
        running_crc = 0
        with tmp.open("wb") as out:
            if method == 8:
                inflater = zlib.decompressobj(-15)
                for chunk in reader.chunks():
                    data = inflater.decompress(chunk)
                    running_crc = zlib.crc32(data, running_crc)
                    out.write(data)
                    if inflater.eof:
                        break
                tail = inflater.flush()
                running_crc = zlib.crc32(tail, running_crc)
                out.write(tail)
                if not inflater.eof:
                    raise ValueError("deflate stream ended early; archive incomplete")
            else:
                raise ValueError("stored (method 0) members need a known size; not expected here")
        # When bit 3 is set the CRC lives in a trailing data descriptor; only check it when present here.
        if not (flags & 0x8) and crc and running_crc != crc:
            tmp.unlink(missing_ok=True)
            raise ValueError(f"CRC mismatch: header {crc:#x}, data {running_crc:#x}")
        tmp.replace(dest)
        return name
    finally:
        reader.close()


if __name__ == "__main__":
    import sys

    src = Path(sys.argv[1])
    out = Path(sys.argv[2])
    member = extract_split_zip(split_parts(src), out)
    print(f"extracted {member} -> {out} ({out.stat().st_size / 1e6:.1f} MB)")
