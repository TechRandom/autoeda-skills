"""Read what release checks need straight from a `.kicad_pcb` file, on ordinary Python (no pcbnew).

Only the top-level `layers`, `footprint`, `segment` and `arc` nodes are built; everything else is
skipped token by token, so a 3 MB board reads in about a second.

    board = read_board(Path("x.kicad_pcb"))
    board.copper_layers      # ["F.Cu", "In1.Cu", ..., "B.Cu"]
    board.footprints["U1"]   # Footprint(ref, lib_id, side, x, y, rot, attrs)
    board.tracks             # every segment and arc: net, layer, width, start, end, uuid
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path

_TOKEN = re.compile(r'\(|\)|"(?:[^"\\]|\\.)*"|[^\s()"]+')
_WANTED = {"layers", "footprint", "segment", "arc"}


class BoardFileError(ValueError):
    """The file is not a KiCad board this module can read."""


@dataclass
class Footprint:
    ref: str
    lib_id: str
    side: str            # "top" or "bottom"
    x: float
    y: float
    rot: float
    attrs: tuple[str, ...]
    uuid: str = ""

    @property
    def dnp(self) -> bool:
        return "dnp" in self.attrs

    @property
    def in_bom(self) -> bool:
        return "exclude_from_bom" not in self.attrs and not self.dnp

    @property
    def in_pos(self) -> bool:
        return "exclude_from_pos_files" not in self.attrs and not self.dnp


@dataclass
class Track:
    kind: str            # "segment" or "arc"
    net: str
    layer: str
    width: float
    start: tuple[float, float]
    end: tuple[float, float]
    uuid: str


@dataclass
class Board:
    path: Path
    sha256: str
    copper_layers: list[str]
    footprints: dict[str, Footprint]
    duplicate_refs: list[str] = field(default_factory=list)
    tracks: list[Track] = field(default_factory=list)


def _unquote(tok: str) -> str:
    if tok.startswith('"'):
        return re.sub(r"\\(.)", r"\1", tok[1:-1])
    return tok


def _top_nodes(text: str):
    """Yield the wanted top-level nodes as nested lists of strings."""
    depth = 0
    stack: list[list] = []
    building = False
    pending_open = False
    for m in _TOKEN.finditer(text):
        tok = m.group(0)
        if tok == "(":
            if building:
                node: list = []
                stack[-1].append(node)
                stack.append(node)
            else:
                pending_open = depth == 1
            depth += 1
            continue
        if tok == ")":
            depth -= 1
            if building:
                done = stack.pop()
                if not stack:
                    building = False
                    yield done
            pending_open = False
            continue
        if pending_open:
            pending_open = False
            if tok in _WANTED:
                building = True
                stack = [[tok]]
            continue
        if building:
            stack[-1].append(_unquote(tok))
    if depth != 0:
        raise BoardFileError(f"unbalanced parentheses (depth {depth} at end of file)")


def _child(node: list, head: str) -> list | None:
    for c in node[1:]:
        if isinstance(c, list) and c and c[0] == head:
            return c
    return None


def _children(node: list, head: str) -> list[list]:
    return [c for c in node[1:] if isinstance(c, list) and c and c[0] == head]


def _xy(node: list | None) -> tuple[float, float]:
    if node is None or len(node) < 3:
        raise BoardFileError(f"missing coordinates in {node!r}")
    return float(node[1]), float(node[2])


def _footprint(node: list) -> tuple[str, Footprint]:
    lib_id = node[1] if len(node) > 1 and isinstance(node[1], str) else ""
    layer = _child(node, "layer")
    at = _child(node, "at")
    if at is None:
        raise BoardFileError(f"footprint {lib_id} has no position")
    ref = ""
    for prop in _children(node, "property"):
        if len(prop) > 2 and prop[1] == "Reference":
            ref = prop[2]
    if not ref:  # KiCad 6 style
        for t in _children(node, "fp_text"):
            if len(t) > 2 and t[1] == "reference":
                ref = t[2]
    attr = _child(node, "attr")
    attrs = tuple(a for a in (attr[1:] if attr else []) if isinstance(a, str))
    # KiCad also writes a separate (dnp yes) on newer formats; fold it into attrs
    dnp = _child(node, "dnp")
    if dnp is not None and (len(dnp) == 1 or dnp[1] == "yes") and "dnp" not in attrs:
        attrs += ("dnp",)
    uid = _child(node, "uuid")
    side = "bottom" if layer and len(layer) > 1 and layer[1] == "B.Cu" else "top"
    return ref, Footprint(ref=ref, lib_id=lib_id, side=side, x=float(at[1]), y=float(at[2]),
                          rot=float(at[3]) if len(at) > 3 else 0.0, attrs=attrs,
                          uuid=uid[1] if uid and len(uid) > 1 else "")


def _track(node: list) -> Track:
    net = _child(node, "net")
    netname = ""
    if net is not None and len(net) > 1:
        netname = net[-1] if len(net) > 2 else net[1]  # KiCad 10: (net "NAME"); older: (net 3 "NAME")
    layer = _child(node, "layer")
    width = _child(node, "width")
    uid = _child(node, "uuid")
    if width is None or layer is None:
        raise BoardFileError(f"{node[0]} without width or layer")
    return Track(kind=node[0], net=netname, layer=layer[1], width=float(width[1]),
                 start=_xy(_child(node, "start")), end=_xy(_child(node, "end")),
                 uuid=uid[1] if uid and len(uid) > 1 else "")


def read_board(path: Path, data: bytes | None = None) -> Board:
    """Parse a board. Pass `data` to parse exactly the bytes that were hashed or copied elsewhere."""
    if data is None:
        data = Path(path).read_bytes()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BoardFileError(f"{path}: not UTF-8 text") from exc
    if not text.lstrip().startswith("(kicad_pcb"):
        raise BoardFileError(f"{path}: not a KiCad board (no kicad_pcb header)")
    copper: list[str] = []
    fps: dict[str, Footprint] = {}
    dups: list[str] = []
    tracks: list[Track] = []
    seen_layers = False
    for node in _top_nodes(text):
        head = node[0]
        if head == "layers":
            seen_layers = True
            for entry in node[1:]:
                if isinstance(entry, list) and len(entry) >= 3 and str(entry[1]).endswith(".Cu"):
                    copper.append(entry[1])
        elif head == "footprint":
            ref, fp = _footprint(node)
            if ref in fps:
                dups.append(ref)
            fps[ref] = fp
        else:
            tracks.append(_track(node))
    if not seen_layers or not copper:
        raise BoardFileError(f"{path}: no copper layers declared")
    order = {"F.Cu": -1, "B.Cu": 10 ** 6}
    copper.sort(key=lambda n: order.get(n, int(re.sub(r"\D", "", n) or 0)))
    return Board(path=Path(path), sha256=hashlib.sha256(data).hexdigest(), copper_layers=copper,
                 footprints=fps, duplicate_refs=sorted(set(dups)), tracks=tracks)


def copper_layer_count(path: Path, data: bytes | None = None) -> int:
    return len(read_board(path, data).copper_layers)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()
