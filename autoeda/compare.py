"""Compare two explicit revisions of one board: a baseline and a candidate.

    from autoeda import compare
    report = compare.run(Path("boards/x/out/runs/<before>"), Path("boards/x/out/runs/<after>"),
                         expect="drills-only", protect=["USB_DP", "USB_DN"])

Each side is a board folder (design.json, optional out/<name>.kicad_pcb and out/release/) or a run
folder (manifest.json, resolved design.json, out/...). Reads only; never starts a job or edits a file.

Categories, each compared only from the same kind of evidence on both sides:

    parts       fitted references, DNP, footprint, MPN, LCSC, value, manufacturer
    nets        pad nets and no-connects (design.json, plus the PCB's own pads when both boards exist)
    poses       position, rotation and side (design.json, plus PCB footprints)
    copper      tracks, arcs, via lands, pad copper and zone outlines from the PCB (fills ignored)
    drills      Excellon files of a release bound to the same PCB, else plated and bare holes in the PCB
    outline     Edge.Cuts graphics in the PCB
    rules       net classes, routing, zones, net properties, intent assertions, .kicad_dru and .kicad_pro rules
    firmware    an explicit firmware.json pin map, else controller pads derived from the design
    mechanical  board geometry, mounting, product, enclosure and edge-facing parts; saved mechanical.json
    bom / cpl   release CSVs, only when release.json binds them to the same design and PCB

The status is "failed" when a locked or explicitly protected item changed or a change falls outside
the expectation, "unverified" when evidence needed for the claim is missing, one-sided, stale or
unreadable, and "passed" only when every requested check could be evaluated and held. A passed
comparison carries no approval: gates and orders stay with the user.
"""
from __future__ import annotations

import csv
import json
import math
import re
import zipfile
from collections import Counter, defaultdict
from pathlib import Path

from autoeda.fab.kicad_board import (Board, BoardFileError, _TOKEN, _child, _children, _footprint,
                                     _unquote)
from autoeda.fab.release_check import BOM_COLUMNS, CPL_COLUMNS, DESIGN_TOL_MM, design_vs_board
from autoeda.project import read, sha

EXPECTATIONS = {
    # Holes may change size or count. Anything that moves copper, parts or nets is an exception.
    "drills-only": {"categories": {"drills"}, "rule_paths": re.compile(r"drill|hole", re.I)},
}
CATEGORIES = ("parts", "nets", "poses", "copper", "drills", "outline", "rules", "firmware", "mechanical",
              "bom", "cpl")
DESIGN_CATEGORIES = ("parts", "nets", "poses", "rules", "firmware", "mechanical")
ROT_TOL = 0.01
ROUND = 3              # PCB geometry compared to 1 um
LIMIT = 400            # changes listed per category; the count stays exact

_PCB_NODES = {"layers", "footprint", "segment", "arc", "via", "zone", "gr_line", "gr_arc", "gr_circle",
              "gr_rect", "gr_poly", "gr_curve"}
_CONTROLLER = re.compile(r"\b(mcu|microcontroller|soc|processor|cpu|fpga|expander|firmware|"
                         r"esp32|stm32|rp2040|rp2350|nrf5\d|atmega|attiny|samd\d*|ch32|gd32|efr32|pic\d+)",
                         re.I)
_FW_MPN = re.compile(r"^(ESP32|ESP8266|STM32|RP2040|RP2350|NRF5|ATMEGA|ATTINY|ATSAM|CH32|GD32|EFR32|PIC|"
                     r"MSP430|LPC|MIMXRT|BL6|W80|"
                     r"TCA95|TCA64|PCA95|PCAL|MCP230|PCF857|SX150|AW95)", re.I)  # I/O expanders hold firmware state
_SUPPLY_NAME = re.compile(r"^([ADP]?GND|VSS|VDD|VCC|VBUS|VBAT|VSYS|\+)", re.I)
_ROLES_FALLBACK = (("Connector", "connector"), ("Button_Switch", "button"), ("LED", "led"),
                   ("RF_Module", "radio module"), ("Sensor", "sensor"))


# ---------------------------------------------------------------- small helpers

def _r(v, n=ROUND):
    return round(float(v), n) + 0.0  # + 0.0 folds -0.0


def _angle(a: float) -> float:
    return _r(float(a) % 360.0, 3) % 360.0


def _same_angle(a, b) -> bool:
    return abs((float(a) - float(b) + 180) % 360 - 180) <= ROT_TOL


def _flatten(obj, prefix="") -> dict:
    """JSON to {dotted.path: leaf}. Lists of dicts with an id/ref/name key are keyed by it."""
    out = {}
    if isinstance(obj, dict):
        for k in sorted(obj, key=str):
            out |= _flatten(obj[k], f"{prefix}.{k}" if prefix else str(k))
    elif isinstance(obj, list):
        keyed = all(isinstance(x, dict) for x in obj) and obj
        ident = next((k for k in ("id", "ref", "name", "net") if keyed and all(k in x for x in obj)
                      and len({json.dumps(x[k], sort_keys=True) for x in obj}) == len(obj)), None)
        if ident:
            for x in obj:
                out |= _flatten({k: v for k, v in x.items() if k != ident}, f"{prefix}[{x[ident]}]")
        elif obj and all(not isinstance(x, (dict, list)) for x in obj):
            out[prefix] = obj
        else:
            for i, x in enumerate(obj):
                out |= _flatten(x, f"{prefix}[{i}]")
            if not obj:
                out[prefix] = []
    else:
        out[prefix] = obj
    return out


def _equal(a, b) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(a - b) <= 1e-6
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_equal(x, y) for x, y in zip(a, b, strict=True))
    return a == b


def _tree_diff(before, after, category, prefix="", source="design.json") -> list[dict]:
    fa, fb = _flatten(before, prefix), _flatten(after, prefix)
    out = []
    for path in sorted(set(fa) | set(fb)):
        if path not in fb:
            out.append(_change(category, "removed", path, fa[path], None, source=source))
        elif path not in fa:
            out.append(_change(category, "added", path, None, fb[path], source=source))
        elif not _equal(fa[path], fb[path]):
            out.append(_change(category, "changed", path, fa[path], fb[path], source=source))
    return out


def _change(category, kind, item, before=None, after=None, **extra) -> dict:
    c = {"category": category, "kind": kind, "item": item}
    if before is not None or kind != "added":
        c["before"] = before
    if after is not None or kind != "removed":
        c["after"] = after
    return c | {k: v for k, v in extra.items() if v not in (None, [], set())}


def _natural(ref: str):
    m = re.match(r"([A-Za-z_#]*)(\d*)(.*)", str(ref))
    return (m.group(1), int(m.group(2) or 0), m.group(3)) if m else (str(ref), 0, "")


# ---------------------------------------------------------------- PCB reading

def _nodes(text: str, wanted: set[str]):
    """Top-level nodes of a KiCad s-expression whose head is in `wanted`, as nested lists."""
    depth, stack, building, pending = 0, [], False, False
    for m in _TOKEN.finditer(text):
        tok = m.group(0)
        if tok == "(":
            if building:
                node: list = []
                stack[-1].append(node)
                stack.append(node)
            else:
                pending = depth == 1
            depth += 1
        elif tok == ")":
            depth -= 1
            if building:
                done = stack.pop()
                if not stack:
                    building = False
                    yield done
            pending = False
        elif pending:
            pending = False
            if tok in wanted:
                building, stack = True, [[tok]]
        elif building:
            stack[-1].append(_unquote(tok))
    if depth:
        raise BoardFileError(f"unbalanced parentheses (depth {depth} at end of file)")


def _net(node) -> str:
    n = _child(node, "net")
    if n is None or len(n) < 2:
        return ""
    return n[-1] if len(n) > 2 else n[1]


def _locked(node) -> bool:
    if "locked" in [x for x in node[1:] if isinstance(x, str)]:
        return True
    lk = _child(node, "locked")
    return lk is not None and (len(lk) == 1 or lk[1] == "yes")


def _pt(node) -> tuple[float, float]:
    return (_r(node[1]), _r(node[2]))


def _pts(node) -> tuple:
    pts = _child(node, "pts")
    return tuple(_pt(xy) for xy in _children(pts, "xy")) if pts else ()


def _arc_length(a, m, b) -> float:
    (x1, y1), (x2, y2), (x3, y3) = a, m, b
    d = 2 * (x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2))
    if abs(d) < 1e-12:
        return math.dist(a, b)
    ux = ((x1 ** 2 + y1 ** 2) * (y2 - y3) + (x2 ** 2 + y2 ** 2) * (y3 - y1) + (x3 ** 2 + y3 ** 2) * (y1 - y2)) / d
    uy = ((x1 ** 2 + y1 ** 2) * (x3 - x2) + (x2 ** 2 + y2 ** 2) * (x1 - x3) + (x3 ** 2 + y3 ** 2) * (x2 - x1)) / d
    r = math.dist((ux, uy), a)
    t1, t2, t3 = (math.atan2(p[1] - uy, p[0] - ux) for p in (a, m, b))
    sweep = (t3 - t1) % (2 * math.pi)
    if not ((t2 - t1) % (2 * math.pi) <= sweep):
        sweep = 2 * math.pi - sweep
    return r * sweep


def _drill(node) -> tuple | None:
    d = _child(node, "drill")
    if d is None:
        return None
    vals = [x for x in d[1:] if isinstance(x, str)]
    if vals and vals[0] == "oval":
        nums = [_r(v) for v in vals[1:3]]
        return ("oval", *nums) if len(nums) == 2 else ("oval", nums[0], nums[0])
    return ("round", _r(vals[0])) if vals else None


def read_pcb(path: Path) -> dict:
    """Everything the comparison needs from one board, without pcbnew."""
    data = Path(path).read_bytes()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BoardFileError(f"{path}: not UTF-8 text") from exc
    if not text.lstrip().startswith("(kicad_pcb"):
        raise BoardFileError(f"{path}: not a KiCad board")
    copper, fps, fp_locked, dups = [], {}, {}, []
    pads, pad_copper, holes, tracks, vias, zones, outline = {}, Counter(), [], [], [], [], Counter()
    for node in _nodes(text, _PCB_NODES):
        head = node[0]
        if head == "layers":
            copper += [e[1] for e in node[1:] if isinstance(e, list) and len(e) >= 3 and str(e[1]).endswith(".Cu")]
        elif head == "footprint":
            ref, fp = _footprint(node)
            if ref in fps:
                dups.append(ref)
            fps[ref] = fp
            fp_locked[ref] = _locked(node)
            theta = math.radians(fp.rot)
            for pad in _children(node, "pad"):
                number = pad[1] if len(pad) > 1 and isinstance(pad[1], str) else ""
                kind = pad[2] if len(pad) > 2 and isinstance(pad[2], str) else ""
                shape = pad[3] if len(pad) > 3 and isinstance(pad[3], str) else ""
                at = _child(pad, "at") or ["at", 0, 0]
                px, py = float(at[1]), float(at[2])
                prot = _angle(at[3]) if len(at) > 3 else 0.0
                size = _child(pad, "size")
                layers = tuple(x for x in (_child(pad, "layers") or [])[1:] if isinstance(x, str))
                net = _net(pad)
                if number or net:
                    pads.setdefault((ref, number), set()).add(net)
                if any(layer.endswith(".Cu") for layer in layers):
                    pad_copper[(ref, number, kind, shape, (_r(px), _r(py)), prot,
                                tuple(_r(v) for v in (size or [])[1:3]), layers)] += 1
                hole = _drill(pad)
                if hole and kind in ("thru_hole", "np_thru_hole"):
                    ax = fp.x + px * math.cos(theta) + py * math.sin(theta)
                    ay = fp.y - px * math.sin(theta) + py * math.cos(theta)
                    holes.append({"plated": kind == "thru_hole", "hole": hole, "at": (_r(ax), _r(ay)),
                                  "owner": f"{ref}.{number}" if number else ref, "net": net})
        elif head in ("segment", "arc"):
            layer, width = _child(node, "layer"), _child(node, "width")
            start, end = _pt(_child(node, "start")), _pt(_child(node, "end"))
            if head == "arc":
                mid = _pt(_child(node, "mid"))
                ends = (start, end) if start <= end else (end, start)
                key = ("arc", layer[1], _r(width[1]), ends[0], mid, ends[1])
                length = _arc_length(start, mid, end)
            else:
                key = ("segment", layer[1], _r(width[1]), *sorted((start, end)))
                length = math.dist(start, end)
            tracks.append({"net": _net(node), "key": key, "locked": _locked(node), "length": length})
        elif head == "via":
            at, size = _pt(_child(node, "at")), _child(node, "size")
            layers = tuple(x for x in (_child(node, "layers") or [])[1:] if isinstance(x, str))
            net = _net(node)
            vias.append({"net": net, "key": ("via", at, _r(size[1]) if size else None, layers),
                         "locked": _locked(node)})
            hole = _drill(node)
            if hole:
                holes.append({"plated": True, "hole": hole, "at": at, "owner": "via", "net": net})
        elif head == "zone":
            layers = _child(node, "layers") or _child(node, "layer") or []
            keepout = _child(node, "keepout") is not None
            polys = tuple(_pts(p) for p in _children(node, "polygon"))
            zones.append({"net": "" if keepout else _net(node), "locked": _locked(node),
                          "key": ("keepout" if keepout else "zone",
                                  tuple(x for x in layers[1:] if isinstance(x, str)), polys)})
        elif head.startswith("gr_"):
            layer = _child(node, "layer")
            if layer is None or layer[1] != "Edge.Cuts":
                continue
            geom = tuple(_pt(c) for c in node[1:] if isinstance(c, list) and c and
                         c[0] in ("start", "mid", "end", "center"))
            outline[(head, geom or _pts(node))] += 1
    if not copper:
        raise BoardFileError(f"{path}: no copper layers declared")
    return {"sha256": sha(Path(path)), "copper_layers": copper, "footprints": fps, "fp_locked": fp_locked,
            "duplicates": sorted(set(dups)), "pads": pads, "pad_copper": pad_copper, "holes": holes,
            "tracks": tracks, "vias": vias, "zones": zones, "outline": outline}


# ---------------------------------------------------------------- Excellon reading

def read_excellon(text: str, plated: bool | None = None) -> list[dict]:
    """Holes and slots from an Excellon drill file with decimal coordinates."""
    scale, tools, tool, holes = 1.0, {}, None, []
    x = y = None
    route_start = None
    plunged = False
    fn = re.search(r"TF\.FileFunction,(NonPlated|Plated)", text)
    if fn:
        plated = fn.group(1) == "Plated"
    if plated is None:
        raise ValueError("cannot tell whether the drill file is plated")
    num = r"[-+]?\d*\.?\d+"
    for raw in text.splitlines():
        line = raw.split(";", 1)[0].strip()
        if not line:
            continue
        if line.startswith(("INCH", "M72")):
            scale = 25.4
            continue
        if line.startswith(("METRIC", "M71")):
            scale = 1.0
            continue
        m = re.fullmatch(r"T(\d+)(?:F\S*?)?(?:S\S*?)?C(" + num + r").*", line)
        if m:
            tools[int(m.group(1))] = float(m.group(2)) * scale
            continue
        m = re.fullmatch(r"T(\d+)", line)
        if m:
            tool = int(m.group(1))
            if tool and tool not in tools:
                raise ValueError(f"tool T{tool} selected before it was defined")
            continue
        if line in ("M15",):
            plunged, route_start = True, (x, y)
            continue
        if line in ("M16", "M17"):
            plunged = False
            continue
        coords = re.findall(r"([XY])(" + num + r")", line)
        if not coords:
            continue
        if any("." not in v for _, v in coords):
            raise ValueError("drill file uses implied decimal coordinates; not supported")
        if tool is None or tool == 0:
            raise ValueError("coordinates before a tool was selected")
        dia = _r(tools[tool])
        if "G85" in line:
            first, second = line.split("G85", 1)
            a = dict((k, float(v) * scale) for k, v in re.findall(r"([XY])(" + num + r")", first))
            b = dict((k, float(v) * scale) for k, v in re.findall(r"([XY])(" + num + r")", second))
            x0, y0 = a.get("X", x), a.get("Y", y)
            x1, y1 = b.get("X", x0), b.get("Y", y0)
            ends = sorted(((_r(x0), _r(y0)), (_r(x1), _r(y1))))
            holes.append({"plated": plated, "hole": ("slot", dia), "at": tuple(ends)})
            x, y = x1, y1
            continue
        vals = dict((k, float(v) * scale) for k, v in coords)
        x, y = vals.get("X", x), vals.get("Y", y)
        if line.startswith("G00"):
            route_start = (x, y)
            continue
        if line.startswith("G01") or (plunged and route_start):
            if route_start and plunged:
                ends = sorted(((_r(route_start[0]), _r(route_start[1])), (_r(x), _r(y))))
                holes.append({"plated": plated, "hole": ("slot", dia), "at": tuple(ends)})
                route_start = (x, y)
            continue
        holes.append({"plated": plated, "hole": ("round", dia), "at": (_r(x), _r(y))})
    return holes


# ---------------------------------------------------------------- loading one side

def _find_pcb(out: Path, name: str | None) -> Path | None:
    if name and (out / f"{name}.kicad_pcb").is_file():
        return out / f"{name}.kicad_pcb"
    found = sorted(out.glob("*.kicad_pcb")) if out.is_dir() else []
    return found[0] if len(found) == 1 else None


def _drill_files(release: Path) -> dict[str, str]:
    files = {}
    gerbers = release / "gerbers"
    if gerbers.is_dir():
        for p in sorted(gerbers.glob("*.drl")):
            files[p.name] = p.read_text(encoding="ascii", errors="replace")
    if not files:
        for z in sorted(release.glob("*gerbers*.zip")):
            with zipfile.ZipFile(z) as archive:
                for n in archive.namelist():
                    if n.lower().endswith(".drl"):
                        files[n] = archive.read(n).decode("ascii", "replace")
            break
    return files


def _csv_rows(path: Path, columns) -> list[dict]:
    with path.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    header = list(rows[0]) if rows else []
    missing = [c for c in columns if c not in header]
    if missing or not rows:
        raise ValueError(f"{path.name}: " + (f"lacks columns {missing}" if rows else "has no rows"))
    return rows


def load(path: Path) -> dict:
    """Read one side. Raises ValueError when the folder is not a board or run."""
    path = Path(path).resolve()
    if not path.is_dir():
        raise ValueError(f"{path}: expected a board or run directory")
    side = {"path": str(path), "notes": [], "problems": [], "errors": {}}
    manifest = path / "manifest.json"
    if manifest.is_file():
        side["kind"] = "run"
        try:
            m = read(manifest)
        except (OSError, ValueError) as exc:
            raise ValueError(f"{manifest}: unreadable ({exc})") from exc
        side |= {"run": m.get("run"), "run_status": m.get("status"), "completed": m.get("completed", [])}
        if m.get("status") != "completed":
            side["notes"].append(f"run status is {m.get('status')}")
        if isinstance(m.get("artifacts"), dict):
            from autoeda.runs import intact
            if not intact(path, m):
                side["problems"].append("run artifacts changed or went missing since the manifest recorded them")
        if not (path / "design.json").is_file() and (path / "source.json").is_file():
            side["problems"].append("run has no resolved design.json; using source.json")
    else:
        side["kind"] = "board"
    design_path = path / "design.json"
    if not design_path.is_file() and side["kind"] == "run":
        design_path = path / "source.json"
    if not design_path.is_file():
        raise ValueError(f"{path}: no design.json, so this is not a board or run directory")
    try:
        side["design"] = read(design_path)
    except (OSError, ValueError) as exc:
        raise ValueError(f"{design_path}: unreadable ({exc})") from exc
    if not isinstance(side["design"], dict) or not isinstance(side["design"].get("parts", []), list):
        raise ValueError(f"{design_path}: not an AutoEDA design")
    side["design_sha256"] = sha(design_path)
    name = side["design"].get("name")
    out = path / "out"

    for fname in ("intent.json", "firmware.json"):
        p = path / fname
        if p.is_file():
            try:
                side[fname.split(".")[0]] = read(p)
            except (OSError, ValueError) as exc:
                side["errors"][fname] = str(exc)
    if "firmware" not in side and isinstance(side["design"].get("firmware"), dict):
        side["firmware"] = side["design"]["firmware"]

    pcb = _find_pcb(out, name)
    side["pcb_path"] = str(pcb) if pcb else None
    if pcb:
        try:
            side["pcb"] = read_pcb(pcb)
            board = Board(path=pcb, sha256=side["pcb"]["sha256"], copper_layers=side["pcb"]["copper_layers"],
                          footprints=side["pcb"]["footprints"], duplicate_refs=side["pcb"]["duplicates"])
            mismatch = design_vs_board(side["design"], board)
            if mismatch:
                side["problems"].append(f"design.json and {pcb.name} disagree ({len(mismatch)}): "
                                        + "; ".join(mismatch[:6]))
        except (OSError, BoardFileError, ValueError, KeyError, IndexError, TypeError) as exc:
            side["errors"]["pcb"] = f"{pcb.name}: {exc}"
        for ext in (".kicad_dru", ".kicad_pro"):
            p = pcb.with_suffix(ext)
            if p.is_file():
                side[ext[1:]] = p.read_text(encoding="utf-8", errors="replace")

    release = out / "release"
    side["release"] = None
    if release.is_dir():
        rel = {"path": str(release), "bound": None}
        rj = release / "release.json"
        if not rj.is_file() and (path / "release.json").is_file():
            rj = path / "release.json"
        if rj.is_file():
            try:
                info = read(rj)
                rel["status"] = info.get("status")
                stale = []
                if info.get("design_sha256") and info["design_sha256"] != side["design_sha256"]:
                    stale.append("design.json changed after the release was built")
                pcb_sha = (side.get("pcb") or {}).get("sha256")
                if info.get("board_sha256") and pcb_sha and info["board_sha256"] != pcb_sha:
                    stale.append("PCB changed after the release was built")
                if info.get("board_sha256") and not pcb_sha:
                    stale.append("the PCB the release was built from is not readable here")
                rel["bound"] = not stale
                rel["stale"] = stale
            except (OSError, ValueError) as exc:
                rel["bound"], rel["stale"] = False, [f"release.json unreadable ({exc})"]
        else:
            rel["bound"], rel["stale"] = False, ["no release.json binds these files to a design and PCB"]
        for key, suffix, columns in (("bom", "-bom.csv", BOM_COLUMNS), ("cpl", "-cpl.csv", CPL_COLUMNS)):
            hits = sorted(release.glob(f"*{suffix}"))
            if name and (release / f"{name}{suffix}").is_file():
                hits = [release / f"{name}{suffix}"]
            if len(hits) == 1:
                try:
                    rel[key] = _csv_rows(hits[0], columns)
                except (OSError, ValueError) as exc:
                    side["errors"][key] = str(exc)
            elif len(hits) > 1:
                side["errors"][key] = f"{len(hits)} candidate {suffix} files"
        try:
            files = _drill_files(release)
            if files:
                holes = []
                for fname, text in files.items():
                    hint = False if "NPTH" in fname.upper() else True if "PTH" in fname.upper() else None
                    holes += read_excellon(text, hint)
                rel["drills"] = holes
                rel["drill_files"] = sorted(files)
        except (OSError, ValueError, zipfile.BadZipFile) as exc:
            side["errors"]["drill files"] = str(exc)
        side["release"] = rel
    mech = out / "mech" / "mechanical.json"
    if mech.is_file():
        try:
            side["mechanical_json"] = read(mech)
        except (OSError, ValueError) as exc:
            side["errors"]["mechanical.json"] = str(exc)
    return side


# ---------------------------------------------------------------- category comparisons

def _parts(design) -> dict:
    return {p.get("ref"): p for p in design.get("parts", []) if p.get("ref")}


PART_FIELDS = ("footprint", "mpn", "lcsc", "value", "manufacturer", "resistor_setting")


def cmp_parts(a, b) -> list[dict]:
    pa, pb = _parts(a), _parts(b)
    out = []
    for ref in sorted(set(pa) | set(pb), key=_natural):
        x, y = pa.get(ref), pb.get(ref)
        if x is None:
            out.append(_change("parts", "added", ref, None, {k: y.get(k) for k in ("mpn", "footprint")}
                               | {"fitted": not y.get("dnp")}, refs=[ref]))
            continue
        if y is None:
            out.append(_change("parts", "removed", ref, {k: x.get(k) for k in ("mpn", "footprint")}
                               | {"fitted": not x.get("dnp")}, None, refs=[ref]))
            continue
        if bool(x.get("dnp")) != bool(y.get("dnp")):
            out.append(_change("parts", "changed", f"{ref}.fitted", not x.get("dnp"), not y.get("dnp"),
                               refs=[ref], field="fitted"))
        for f in PART_FIELDS:
            if (x.get(f) or None) != (y.get(f) or None):
                out.append(_change("parts", "changed", f"{ref}.{f}", x.get(f), y.get(f), refs=[ref], field=f))
    return out


def _pad_map(design) -> dict:
    return {(ref, str(pad)): net for ref, p in _parts(design).items()
            for pad, net in (p.get("pads") or {}).items()}


def cmp_nets(a, b, pcb_a=None, pcb_b=None) -> list[dict]:
    out = []
    ma, mb = _pad_map(a), _pad_map(b)
    pa, pb = _parts(a), _parts(b)
    both = set(pa) & set(pb)
    for key in sorted(set(ma) | set(mb), key=lambda k: (_natural(k[0]), k[1])):
        ref = key[0]
        if ref not in both:
            continue  # added and removed parts are reported under parts; nets they touch below
        x, y = ma.get(key), mb.get(key)
        if x != y:
            out.append(_change("nets", "changed" if x and y else "added" if y else "removed",
                               f"{ref}.{key[1]}", x, y, refs=[ref], nets=sorted({n for n in (x, y) if n})))
    for ref in sorted(both, key=_natural):
        na, nb = set(map(str, pa[ref].get("no_connect") or [])), set(map(str, pb[ref].get("no_connect") or []))
        for pad in sorted(na ^ nb):
            out.append(_change("nets", "changed", f"{ref}.{pad}.no_connect", pad in na, pad in nb, refs=[ref]))
    for ref in sorted(set(pa) ^ set(pb), key=_natural):
        side = pa.get(ref) or pb.get(ref)
        nets = sorted({n for n in (side.get("pads") or {}).values() if n})
        if nets:
            out.append(_change("nets", "added" if ref in pb else "removed", f"{ref} pads",
                               None if ref in pb else nets, nets if ref in pb else None, refs=[ref], nets=nets))
    if pcb_a and pcb_b:
        seen = {(c["item"], c.get("before"), c.get("after")) for c in out if c["item"].count(".") == 1
                and not isinstance(c.get("before"), list) and not isinstance(c.get("after"), list)}
        fa, fb = pcb_a["pads"], pcb_b["pads"]
        common = set(pcb_a["footprints"]) & set(pcb_b["footprints"])
        for key in sorted(set(fa) | set(fb), key=lambda k: (_natural(k[0]), k[1])):
            if key[0] not in common:
                continue
            x = ",".join(sorted(fa.get(key, set()))) or None
            y = ",".join(sorted(fb.get(key, set()))) or None
            item = f"{key[0]}.{key[1]}"
            if x != y and (item, x, y) not in seen:
                out.append(_change("nets", "changed", item, x, y, refs=[key[0]], source="pcb",
                                   nets=sorted({n for v in (x, y) if v for n in v.split(",")})))
    return out


def cmp_poses(a, b, pcb_a=None, pcb_b=None) -> list[dict]:
    out = []
    pa, pb = _parts(a), _parts(b)
    for ref in sorted(set(pa) & set(pb), key=_natural):
        x, y = pa[ref], pb[ref]
        ax, bx = x.get("at_mm"), y.get("at_mm")
        if (ax is None) != (bx is None):
            out.append(_change("poses", "changed", f"{ref}.at_mm", ax, bx, refs=[ref]))
        elif ax and (abs(ax[0] - bx[0]) > DESIGN_TOL_MM or abs(ax[1] - bx[1]) > DESIGN_TOL_MM):
            out.append(_change("poses", "changed", f"{ref}.at_mm", ax, bx, refs=[ref],
                               moved_mm=_r(math.dist(ax, bx), 3)))
        if not _same_angle(x.get("rot_deg", 0), y.get("rot_deg", 0)):
            out.append(_change("poses", "changed", f"{ref}.rot_deg", x.get("rot_deg", 0), y.get("rot_deg", 0),
                               refs=[ref]))
        if x.get("side", "top") != y.get("side", "top"):
            out.append(_change("poses", "changed", f"{ref}.side", x.get("side", "top"), y.get("side", "top"),
                               refs=[ref]))
    if pcb_a and pcb_b:
        seen = {c["refs"][0] for c in out}
        fa, fb = pcb_a["footprints"], pcb_b["footprints"]
        for ref in sorted(set(fa) | set(fb), key=_natural):
            x, y = fa.get(ref), fb.get(ref)
            if ref in seen:
                continue
            if x is None or y is None:
                explained = (ref in pb and ref not in pa) if x is None else (ref in pa and ref not in pb)
                if not explained:
                    out.append(_change("poses", "added" if x is None else "removed", f"{ref} footprint",
                                       x and x.lib_id, y and y.lib_id, refs=[ref], source="pcb"))
                continue
            if x.lib_id != y.lib_id:
                out.append(_change("poses", "changed", f"{ref}.footprint", x.lib_id, y.lib_id, refs=[ref],
                                   source="pcb"))
            if abs(x.x - y.x) > 1e-3 or abs(x.y - y.y) > 1e-3:
                out.append(_change("poses", "changed", f"{ref}.at", [x.x, x.y], [y.x, y.y], refs=[ref],
                                   source="pcb", moved_mm=_r(math.dist((x.x, x.y), (y.x, y.y)), 3)))
            if not _same_angle(x.rot, y.rot):
                out.append(_change("poses", "changed", f"{ref}.rot", x.rot, y.rot, refs=[ref], source="pcb"))
            if x.side != y.side:
                out.append(_change("poses", "changed", f"{ref}.side", x.side, y.side, refs=[ref], source="pcb"))
            if set(x.attrs) != set(y.attrs):
                out.append(_change("poses", "changed", f"{ref}.attrs", sorted(x.attrs), sorted(y.attrs),
                                   refs=[ref], source="pcb"))
    return out


def _multiset_by_net(items) -> dict:
    by = defaultdict(Counter)
    for it in items:
        by[it["net"]][it["key"]] += 1
    return by


def cmp_copper(pa, pb) -> tuple[list[dict], list[dict]]:
    """Per-net copper changes and the locked items they disturb."""
    out, locked = [], []
    lengths = [defaultdict(float), defaultdict(float)]
    for i, pcb in enumerate((pa, pb)):
        for t in pcb["tracks"]:
            lengths[i][t["net"]] += t["length"]
    for group in ("tracks", "vias", "zones"):
        ba, bb = _multiset_by_net(pa[group]), _multiset_by_net(pb[group])
        for net in sorted(set(ba) | set(bb)):
            added = bb.get(net, Counter()) - ba.get(net, Counter())
            removed = ba.get(net, Counter()) - bb.get(net, Counter())
            if not added and not removed:
                continue
            c = _change("copper", "changed", f"{group} {net or '(no net)'}", sum(removed.values()),
                        sum(added.values()), nets=[net] if net else None, group=group,
                        detail="before = items only in the baseline, after = items only in the candidate")
            if group == "tracks":
                c["length_mm"] = [_r(lengths[0].get(net, 0), 2), _r(lengths[1].get(net, 0), 2)]
                c["layers"] = sorted({k[1] for k in list(added) + list(removed)})
            if group == "vias":
                c["at"] = sorted({k[1] for k in list(added) + list(removed)})[:12]
            out.append(c)
            for it in pa[group]:
                if it["net"] == net and it["locked"] and removed.get(it["key"]):
                    locked.append(_change("copper", "changed", f"locked {group[:-1]} on {net or '(no net)'}",
                                          list(it["key"][1:]), "moved, resized or removed", nets=[net] if net else None,
                                          reason="locked in the baseline"))
    ca, cb = pa["pad_copper"], pb["pad_copper"]
    refs = defaultdict(lambda: [0, 0])
    for key, n in (ca - cb).items():
        refs[key[0]][0] += n
    for key, n in (cb - ca).items():
        refs[key[0]][1] += n
    common = set(pa["footprints"]) & set(pb["footprints"])
    for ref, (gone, new) in sorted(refs.items(), key=lambda kv: _natural(kv[0])):
        if ref in common:
            out.append(_change("copper", "changed", f"pads {ref}", gone, new, refs=[ref], group="pads",
                               detail="pad copper (shape, size, layers or local position) differs"))
    for ref in sorted(common, key=_natural):
        fa, fb = pa["footprints"][ref], pb["footprints"][ref]
        if pa["fp_locked"].get(ref) and ((fa.x, fa.y, fa.side, fa.lib_id) != (fb.x, fb.y, fb.side, fb.lib_id)
                                         or not _same_angle(fa.rot, fb.rot)):
            locked.append(_change("poses", "changed", f"locked footprint {ref}", [fa.x, fa.y, fa.rot, fa.side],
                                  [fb.x, fb.y, fb.rot, fb.side], refs=[ref], reason="locked in the baseline"))
    for ref in sorted(set(pa["footprints"]) - set(pb["footprints"]), key=_natural):
        if pa["fp_locked"].get(ref):
            locked.append(_change("poses", "removed", f"locked footprint {ref}", ref, None, refs=[ref],
                                  reason="locked in the baseline"))
    return out, locked


def _hole_key(h) -> tuple:
    return (h["plated"], h["hole"], h["at"])


def cmp_holes(ha: list[dict], hb: list[dict], source: str) -> list[dict]:
    ca, cb = Counter(map(_hole_key, ha)), Counter(map(_hole_key, hb))
    removed, added = ca - cb, cb - ca
    meta = {}
    for h in ha + hb:
        meta.setdefault(_hole_key(h), h)
    out = []
    # A hole at the same place with a different size is a resize, not an add and a remove.
    by_place_removed = defaultdict(list)
    for k, n in removed.items():
        by_place_removed[(k[0], k[2])] += [k] * n
    for k, n in sorted(added.items(), key=str):
        for _ in range(n):
            twin = by_place_removed.get((k[0], k[2]))
            h = meta[k]
            extra = {"plated": k[0], "at": list(k[2]), "source": source,
                     "nets": [h["net"]] if h.get("net") else None, "owner": h.get("owner")}
            if twin:
                old = twin.pop()
                removed[old] -= 1
                out.append(_change("drills", "changed", f"hole at {list(k[2])}", list(old[1]), list(k[1]), **extra))
            else:
                out.append(_change("drills", "added", f"hole at {list(k[2])}", None, list(k[1]), **extra))
    for k, n in sorted(removed.items(), key=str):
        h = meta[k]
        for _ in range(max(0, n)):
            out.append(_change("drills", "removed", f"hole at {list(k[2])}", list(k[1]), None, plated=k[0],
                               at=list(k[2]), source=source, nets=[h["net"]] if h.get("net") else None,
                               owner=h.get("owner")))
    return out


def cmp_outline(pa, pb) -> list[dict]:
    out = []
    for key, n in sorted((pa["outline"] - pb["outline"]).items(), key=str):
        out.append(_change("outline", "removed", key[0], [list(p) for p in key[1]], None, count=n))
    for key, n in sorted((pb["outline"] - pa["outline"]).items(), key=str):
        out.append(_change("outline", "added", key[0], None, [list(p) for p in key[1]], count=n))
    return out


RULE_KEYS = ("netclasses", "routing", "zones", "nets", "profile")
BOARD_RULE_KEYS = ("copper_layers", "thickness_mm", "stack", "copper_keepouts", "via_profile")


def _dru_lines(text: str) -> list[str]:
    lines = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            lines.append(re.sub(r"\s+", " ", line))
    return lines


def cmp_rules(sa, sb) -> tuple[list[dict], list[str]]:
    a, b = sa["design"], sb["design"]
    out, unknown = [], []
    pick = lambda d: {k: d.get(k) for k in RULE_KEYS if k in d} | {
        "board": {k: d.get("board", {}).get(k) for k in BOARD_RULE_KEYS if k in d.get("board", {})},
        "placement": {k: v for k, v in (d.get("placement") or {}).items() if k != "channels"} or None}
    out += _tree_diff(pick(a), pick(b), "rules")
    ia, ib = sa.get("intent"), sb.get("intent")
    if ia is not None or ib is not None:
        if ia is None or ib is None:
            unknown.append("intent.json exists on one side only")
            out.append(_change("rules", "added" if ia is None else "removed", "intent.json",
                               None if ia is None else "present", None if ib is None else "present",
                               source="intent.json"))
        else:
            as_list = lambda i: i.get("assertions", []) if isinstance(i, dict) else i
            out += _tree_diff({"assertions": as_list(ia)}, {"assertions": as_list(ib)}, "rules", "intent",
                              source="intent.json")
    for ext in ("kicad_dru", "kicad_pro"):
        ta, tb = sa.get(ext), sb.get(ext)
        if ta is None and tb is None:
            continue
        if (ta is None) != (tb is None):
            if sa.get("pcb_path") and sb.get("pcb_path"):
                out.append(_change("rules", "added" if ta is None else "removed", f".{ext}",
                                   None if ta is None else "present", None if tb is None else "present", source=ext))
            continue
        if ext == "kicad_dru":
            la, lb = Counter(_dru_lines(ta)), Counter(_dru_lines(tb))
            for line in sorted(la - lb):
                out.append(_change("rules", "removed", line, line, None, source=".kicad_dru"))
            for line in sorted(lb - la):
                out.append(_change("rules", "added", line, None, line, source=".kicad_dru"))
        else:
            try:
                ja, jb = json.loads(ta), json.loads(tb)
            except ValueError:
                unknown.append(".kicad_pro is not readable JSON")
                continue
            sel = lambda j: {"rules": ((j.get("board") or {}).get("design_settings") or {}).get("rules"),
                             "net_settings": j.get("net_settings")}
            out += _tree_diff(sel(ja), sel(jb), "rules", "kicad_pro", source=".kicad_pro")
    return out, unknown


def _controllers(design) -> set[str]:
    """Programmable parts: integrated circuits or modules named as controllers by role, value or MPN."""
    refs = set((design.get("firmware") or {}).get("controllers", []))
    for ref, p in _parts(design).items():
        if not p.get("firmware") and not re.match(r"(U|IC|MOD|M|A)\d", ref):
            continue  # a capacitor "for the ESP32" is not a controller
        text = " ".join(str(p.get(k, "")) for k in ("role", "value"))
        if (p.get("firmware") or _CONTROLLER.search(text) or _FW_MPN.match(str(p.get("mpn", "")))
                or str(p.get("footprint", "")).startswith("RF_Module:")):
            refs.add(ref)
    return refs


def _fw_pins(fw: dict) -> dict:
    if "firmware_map" in fw and "pin_map" in fw:
        return {f"{ref}.{row['pad']}": row["net"]
                for ref, ctrl in fw["pin_map"].items() for row in ctrl["pads"] if row.get("net")}
    pins = fw.get("pins", fw)
    return {str(k): v for k, v in pins.items() if isinstance(v, (str, int, float))} if isinstance(pins, dict) else {}


def cmp_firmware(sa, sb) -> tuple[list[dict], dict, list[str]]:
    a, b = sa["design"], sb["design"]
    out, unknown = [], []
    out.extend(_tree_diff(a.get("firmware", {}), b.get("firmware", {}), "firmware"))
    fa, fb = sa.get("firmware"), sb.get("firmware")
    info = {"map": "firmware.json" if fa and fb else "derived",
            "controllers": sorted(_controllers(a) | _controllers(b), key=_natural)}
    for label, side in (("before", sa), ("after", sb)):
        fw = side.get("firmware")
        if not fw:
            continue
        pads = _pad_map(side["design"])
        for pin, net in sorted(_fw_pins(fw).items()):
            if "." not in pin:
                continue
            ref, pad = pin.split(".", 1)
            actual = pads.get((ref, pad))
            if actual != net:
                out.append(_change("firmware", "changed", f"{label}: {pin} firmware map vs design", net, actual,
                                   refs=[ref], nets=[n for n in (net, actual) if n], side=label,
                                   reason="firmware map disagrees with the same side's pad net"))
    if fa and fb:
        if fa.get("target") != fb.get("target"):
            out.append(_change("firmware", "changed", "target", fa.get("target"), fb.get("target")))
        pa, pb = _fw_pins(fa), _fw_pins(fb)
        for pin in sorted(set(pa) | set(pb)):
            if pa.get(pin) != pb.get(pin):
                out.append(_change("firmware", "changed", pin, pa.get(pin), pb.get(pin),
                                   refs=[pin.split(".", 1)[0]] if "." in pin else None))
    elif fa or fb:
        unknown.append("firmware.json exists on one side only; comparing derived controller pads")
    # Derived: every controller pad, the devices sharing its net and the parts behind them.
    ma, mb = _pad_map(a), _pad_map(b)
    members = []
    for m in (ma, mb):
        by = defaultdict(set)
        for (ref, pad), net in m.items():
            if net:
                by[net].add(f"{ref}.{pad}")
        members.append(by)
    parts_a, parts_b = _parts(a), _parts(b)
    supplies = _power_nets(a) | _power_nets(b)
    for ref in info["controllers"]:
        keys = {k for k in set(ma) | set(mb) if k[0] == ref}
        for key in sorted(keys, key=lambda k: _natural(k[1])):
            x, y = ma.get(key), mb.get(key)
            item = f"{ref}.{key[1]}"
            if x != y:
                out.append(_change("firmware", "changed", item, x, y, refs=[ref], nets=[n for n in (x, y) if n],
                                   reason="controller pad assignment changed"))
            elif x and x not in supplies and not _SUPPLY_NAME.match(x):
                others_a = {p for p in members[0][x] if not p.startswith(f"{ref}.")}
                others_b = {p for p in members[1][x] if not p.startswith(f"{ref}.")}
                swapped = sorted({p.split(".")[0] for p in others_a & others_b
                                  if (parts_a.get(p.split(".")[0], {}).get("mpn") or None)
                                  != (parts_b.get(p.split(".")[0], {}).get("mpn") or None)})
                if others_a != others_b or swapped:
                    out.append(_change("firmware", "changed", f"{item} ({x}) bus", sorted(others_a - others_b),
                                       sorted(others_b - others_a), refs=[ref, *swapped], nets=[x],
                                       reason="same pin, different devices or parts on its net"
                                       + (f"; part changed on {', '.join(swapped)}" if swapped else "")))
    out.extend(shared_device_changes(a, b, set(info["controllers"])))
    if not info["controllers"] and not (fa or fb):
        info["note"] = "no controller recognised and no firmware.json; firmware impact not assessed"
    return out, info, unknown


def shared_device_changes(a, b, controllers: set[str]) -> list[dict]:
    """Find peripheral changes on shared nets, including nets behind buffers."""
    parts_a, parts_b = _parts(a), _parts(b)
    supplies = _power_nets(a) | _power_nets(b)
    ma, mb = _pad_map(a), _pad_map(b)
    members = []
    for pads in (ma, mb):
        by = defaultdict(set)
        for (ref, pad), net in pads.items():
            if net:
                by[net].add(f"{ref}.{pad}")
        members.append(by)
    out = []
    # A device added, removed or replaced on a signal net shared with another IC can need firmware
    # (a new slot, address or protocol) even when no controller pad changed, e.g. behind a buffer.
    active = re.compile(r"(U|IC|MOD)\d")
    for ref in sorted(set(parts_a) | set(parts_b), key=_natural):
        if not active.match(ref) or ref in controllers:
            continue
        x, y = parts_a.get(ref), parts_b.get(ref)
        if x and y and (x.get("mpn") or None) == (y.get("mpn") or None) and bool(x.get("dnp")) == bool(y.get("dnp")):
            continue
        what = "added" if not x or (x.get("dnp") and y and not y.get("dnp")) else \
            "removed" if not y or (y.get("dnp") and not x.get("dnp")) else "replaced"
        shared = set()
        for side, m, by in ((x, ma, members[0]), (y, mb, members[1])):
            if not side:
                continue
            for (r, _), net in m.items():
                if r != ref or not net or net in supplies or _SUPPLY_NAME.match(net):
                    continue
                if any(active.match(p.split(".")[0]) and not p.startswith(f"{ref}.") for p in by[net]):
                    shared.add(net)
        if shared:
            out.append(_change("firmware", "changed", f"{ref} {what} on shared signal nets",
                               (x or {}).get("mpn"), (y or {}).get("mpn"), refs=[ref], nets=sorted(shared),
                               reason="device change on a bus shared with another IC; check slot, address, "
                                      "protocol and drive ownership in firmware"))
    return out


def _mech_view(design) -> dict:
    try:
        from autoeda.mech.interface import ROLES
    except Exception:
        ROLES = _ROLES_FALLBACK
    b = design.get("board", {})
    anchors = {r for a in (design.get("product") or {}).get("anchors", []) for r in a.get("refs", [])}
    parts = {}
    for ref, p in _parts(design).items():
        lib = str(p.get("footprint", "")).split(":", 1)[0]
        role = next((r for prefix, r in ROLES if lib.startswith(prefix)), None)
        edge = (p.get("place") or {}).get("edge")
        if role or edge or ref in anchors:
            parts[ref] = {"role": role, "edge": edge, "fitted": not p.get("dnp"), "footprint": p.get("footprint"),
                          "mpn": p.get("mpn"), "at_mm": p.get("at_mm"), "rot_deg": p.get("rot_deg", 0),
                          "side": p.get("side", "top")}
    return {"board": {k: b.get(k) for k in ("shape", "origin_mm", "size_mm", "diameter_mm", "thickness_mm",
                                            "corner_radius_mm", "inner_radius_mm", "cutouts", "tabs", "features",
                                            "outline", "mounting") if k in b},
            "motion": design.get("motion"), "product": design.get("product"), "enclosure": design.get("enclosure"), "interface_parts": parts}


def cmp_mechanical(sa, sb) -> tuple[list[dict], list[str]]:
    out = _tree_diff(_mech_view(sa["design"]), _mech_view(sb["design"]), "mechanical")
    notes = []
    ja, jb = sa.get("mechanical_json"), sb.get("mechanical_json")
    if ja is not None and jb is not None:
        drop = lambda j: {k: v for k, v in j.items() if k not in ("frame", "name")}
        out += _tree_diff(drop(ja), drop(jb), "mechanical", "mechanical.json", source="out/mech/mechanical.json")
    elif ja is not None or jb is not None:
        notes.append("saved mechanical.json exists on one side only; compared design-level interfaces")
    for c in out:
        m = re.match(r"interface_parts\.([^.\[]+)", c["item"])
        if m:
            c["refs"] = [m.group(1)]
    return out, notes


def cmp_bom(ra, rb) -> list[dict]:
    def lines(rows):
        out = {}
        for r in rows:
            for ref in [x.strip() for x in r["Designator"].split(",") if x.strip()]:
                out[ref] = {k: (r.get(k) or "").strip() for k in BOM_COLUMNS if k != "Designator"}
        return out
    la, lb = lines(ra), lines(rb)
    out = []
    for ref in sorted(set(la) | set(lb), key=_natural):
        x, y = la.get(ref), lb.get(ref)
        if x != y:
            kind = "added" if x is None else "removed" if y is None else "changed"
            fields = sorted(k for k in (x or y) if (x or {}).get(k) != (y or {}).get(k)) if x and y else None
            out.append(_change("bom", kind, ref, x, y, refs=[ref], fields=fields))
    return out


def cmp_cpl(ra, rb) -> list[dict]:
    def rows(rs):
        return {r["Designator"].strip(): r for r in rs}
    la, lb = rows(ra), rows(rb)
    out = []
    for ref in sorted(set(la) | set(lb), key=_natural):
        x, y = la.get(ref), lb.get(ref)
        if x is None or y is None:
            out.append(_change("cpl", "added" if x is None else "removed", ref,
                               x and {k: x[k] for k in CPL_COLUMNS[1:]}, y and {k: y[k] for k in CPL_COLUMNS[1:]},
                               refs=[ref]))
            continue
        try:
            moved = math.dist((float(x["Mid X"]), float(x["Mid Y"])), (float(y["Mid X"]), float(y["Mid Y"])))
            turned = not _same_angle(float(x["Rotation"]), float(y["Rotation"]))
        except ValueError:
            moved, turned = float("inf"), True
        if moved > 0.01 or turned or x["Layer"].strip() != y["Layer"].strip():
            out.append(_change("cpl", "changed", ref, {k: x[k] for k in CPL_COLUMNS[1:]},
                               {k: y[k] for k in CPL_COLUMNS[1:]}, refs=[ref]))
    return out


# ---------------------------------------------------------------- recommendations

def _power_nets(design) -> set[str]:
    nets = design.get("nets") or {}
    return {n for n, v in nets.items() if isinstance(v, dict) and ("voltage" in v or "load_a" in v)}


def recommend(cats: dict, sa, sb, design_protected: set[str]) -> list[dict]:
    recs = []

    def add(check, why, refs=(), nets=(), command=None, priority=2):
        recs.append({"check": check, "why": why, "priority": priority,
                     **({"refs": sorted(set(refs), key=_natural)[:40]} if refs else {}),
                     **({"nets": sorted(set(nets))[:40]} if nets else {}),
                     **({"command": command} if command else {})})

    def collect(name, key):
        return {v for c in cats[name]["changes"] for v in c.get(key, [])}

    changes = {k: v["changes"] for k, v in cats.items()}
    if changes["parts"]:
        swapped = {c["refs"][0] for c in changes["parts"] if c.get("field") in ("mpn", "lcsc", "footprint")
                   or c["kind"] != "changed"}
        if swapped:
            add("parts and pin map", "A changed or new part needs its exact drawing, pin order, footprint, stock and "
                "assembly rotation confirmed before reuse of any earlier evidence.", swapped, priority=1)
        fitted = {c["refs"][0] for c in changes["parts"] if c.get("field") == "fitted"}
        if fitted:
            add("fitted set", "Fitted or DNP status changed: recheck BOM, CPL and selected quantities.", fitted)
    if changes["nets"]:
        add("connectivity and intent", "Pad nets changed: rerun the design check and intent assertions for the "
            "affected nets before layout evidence is reused.", collect("nets", "refs"), collect("nets", "nets"),
            "uv run python -m autoeda run <board> --through check", priority=1)
    if changes["firmware"]:
        add("firmware pin map and behaviour", "Controller pads or the devices on their nets changed. Update the "
            "firmware pin map, straps, reset and wake states, and bus protocol; an unchanged pin can still need a "
            "firmware change.", collect("firmware", "refs"), collect("firmware", "nets"), priority=1)
    if changes["poses"]:
        add("placement, DRC and fit", "Parts moved, turned or changed side: rerun DRC and courtyard checks, and "
            "recheck assembly rotation for moved bottom-side parts.", collect("poses", "refs"),
            command="uv run python -m autoeda run <board> --from-pcb <pcb> --through verify")
    copper_nets = collect("copper", "nets")
    if changes["copper"]:
        add("DRC and routing audit", "Copper changed on these nets. A clean DRC alone does not establish bypass "
            "or return-path quality.", collect("copper", "refs"), copper_nets,
            "uv run --group cad python -m autoeda run <board> --from-pcb <pcb> --through audit", priority=1)
        power = copper_nets & (_power_nets(sa["design"]) | _power_nets(sb["design"]))
        if power:
            add("current paths and bypass loops", "Power copper changed: compare routed bypass length, via count "
                "and peak drop against the baseline.", nets=power, priority=1)
        fast = copper_nets & design_protected
        if fast:
            add("signal integrity", "Copper on declared channel or impedance nets changed: rerun the SI screen.",
                nets=fast, command="uv run --group cad python -m autoeda run <board> --from-pcb <pcb> --through si",
                priority=1)
    if changes["drills"]:
        add("drill rules and fabrication tier", "Holes were added, removed or resized: check minimum drill, "
            "annular ring, hole-to-copper clearance, the fabrication drill class and cost, and the release drill "
            "files.", nets=collect("drills", "nets"),
            command="uv run python -m autoeda run <board> --from-pcb <pcb> --through verify")
    if changes["outline"]:
        add("outline and enclosure fit", "The board edge changed: recheck edge clearances, mounting, connector "
            "reach and the enclosure.", priority=1)
    if changes["rules"]:
        add("full DRC with the new rules", "Design rules, net classes, intent or KiCad rule files changed: rerun "
            "verification against the candidate rules.", command="uv run python -m autoeda run <board> --from-pcb "
            "<pcb> --through verify")
    if changes["mechanical"]:
        add("enclosure and assembly", "A mechanical interface changed: recheck ports, mounting, cable paths and "
            "the assembly sequence with the real parts.", collect("mechanical", "refs"),
            command="uv run python -m autoeda resume <board> --run <id> --through enclosure", priority=1)
    if changes["bom"] or changes["cpl"]:
        add("supplier package", "BOM or placement rows changed: reconcile every fitted designator, MPN and "
            "selected quantity, and inspect both faces of the supplier preview for changed rotations.",
            collect("bom", "refs") | collect("cpl", "refs"))
    if any(changes.values()):
        add("full independent verification", "Targeted checks come first for speed; a release still needs the "
            "full verify and release checks on the candidate run.", priority=3)
    return sorted(recs, key=lambda r: r["priority"])


# ---------------------------------------------------------------- entry point

def _side_summary(s) -> dict:
    rel = s.get("release") or {}
    return {k: v for k, v in {
        "path": s["path"], "kind": s["kind"], "run": s.get("run"), "run_status": s.get("run_status"),
        "design_sha256": s["design_sha256"], "pcb": s.get("pcb_path"),
        "fitted": sum(1 for p in s["design"].get("parts", []) if not p.get("dnp")),
        "dnp": sum(1 for p in s["design"].get("parts", []) if p.get("dnp")),
        "pcb_sha256": (s.get("pcb") or {}).get("sha256"),
        "release": rel.get("path"), "release_bound": rel.get("bound") if rel else None,
        "drill_files": rel.get("drill_files"), "firmware_map": bool(s.get("firmware")),
        "notes": s["notes"] or None, "problems": s["problems"] or None, "errors": s["errors"] or None,
    }.items() if v is not None}


def run(before: Path, after: Path, *, expect: str | None = None, protect: list[str] | None = None) -> dict:
    if expect is not None and expect not in EXPECTATIONS:
        raise ValueError(f"Unknown expectation {expect!r}; choose from {', '.join(EXPECTATIONS)}")
    before, after = Path(before).resolve(), Path(after).resolve()
    if before == after:
        raise ValueError("Compare two different revisions")
    sa, sb = load(before), load(after)
    protect = sorted({n.strip() for n in (protect or []) if n and n.strip()})
    cats: dict[str, dict] = {}
    unknown: list[str] = []

    def put(name, status, changes=(), source=None, notes=None):
        changes = list(changes)
        cats[name] = {"status": status, "count": len(changes), "changes": changes,
                      **({"truncated": len(changes) - LIMIT} if len(changes) > LIMIT else {}),
                      **({"source": source} if source else {}), **({"notes": notes} if notes else {})}

    for label, s in (("before", sa), ("after", sb)):
        unknown += [f"{label}: {p}" for p in s["problems"]]
        unknown += [f"{label}: {k} unreadable ({v})" for k, v in s["errors"].items()]

    da, db = sa["design"], sb["design"]
    pa, pb = sa.get("pcb"), sb.get("pcb")
    both_pcb = bool(pa and pb)
    put("parts", "compared", cmp_parts(da, db), "design.json")
    put("nets", "compared", cmp_nets(da, db, pa, pb), "design.json" + (" + pcb pads" if both_pcb else ""))
    put("poses", "compared", cmp_poses(da, db, pa, pb), "design.json" + (" + pcb footprints" if both_pcb else ""))
    rules, rule_unknown = cmp_rules(sa, sb)
    put("rules", "compared", rules, "design.json, intent.json, KiCad rule files", rule_unknown or None)
    fw, fw_info, fw_unknown = cmp_firmware(sa, sb)
    put("firmware", "compared", fw, fw_info["map"], [fw_info.get("note")] if fw_info.get("note") else None)
    cats["firmware"]["controllers"] = fw_info["controllers"]
    unknown += fw_unknown
    mech, mech_notes = cmp_mechanical(sa, sb)
    put("mechanical", "compared", mech, "design.json" + (" + mechanical.json" if sa.get("mechanical_json") is not None
                                                          and sb.get("mechanical_json") is not None else ""),
        mech_notes or None)

    def presence(a, b):
        if a and b:
            return "compared"
        if not a and not b:
            return "unavailable"
        return "one-sided"

    locked = []
    status = presence(pa, pb)
    if status == "compared":
        copper, locked = cmp_copper(pa, pb)
        put("copper", status, copper, "pcb (tracks, arcs, via lands, pads, zone outlines; fills ignored)")
        put("outline", status, cmp_outline(pa, pb), "pcb Edge.Cuts")
    else:
        why = {"unavailable": "no readable PCB on either side",
               "one-sided": f"readable PCB only in the {'baseline' if pa else 'candidate'}"}[status]
        put("copper", status, notes=[why])
        put("outline", status, notes=[why])

    # Drills: release files bound to the same PCB on both sides beat holes read from the boards.
    ra, rb = sa.get("release") or {}, sb.get("release") or {}
    files_a = ra.get("drills") if ra.get("bound") else None
    files_b = rb.get("drills") if rb.get("bound") else None
    if files_a is not None and files_b is not None:
        put("drills", "compared", cmp_holes(files_a, files_b, "drill files"), "release Excellon files")
    elif both_pcb:
        note = None
        if ra.get("drills") is not None or rb.get("drills") is not None:
            note = ["release drill files not bound to the same PCB on both sides; used holes read from the PCBs"]
        put("drills", "compared", cmp_holes(pa["holes"], pb["holes"], "pcb"), "pcb pads and vias", note)
    else:
        have = [bool(pa or ra.get("drills") is not None), bool(pb or rb.get("drills") is not None)]
        unbound = ra.get("drills") is not None and rb.get("drills") is not None
        st = ("unavailable" if not any(have) else "one-sided" if have[0] != have[1]
              else "stale" if unbound else "mismatched")
        put("drills", st, notes=["no current drill evidence of the same kind on both sides"])

    for key, fn in (("bom", cmp_bom), ("cpl", cmp_cpl)):
        xa, xb = ra.get(key), rb.get(key)
        if xa is None and xb is None:
            put(key, "unavailable")
            continue
        if xa is None or xb is None:
            put(key, "one-sided", notes=[f"release {key.upper()} only in the {'baseline' if xa else 'candidate'}"])
            continue
        stale = [f"{lab}: {s}" for lab, r in (("before", ra), ("after", rb)) for s in r.get("stale") or []]
        put(key, "stale" if stale else "compared", fn(xa, xb), "release CSV", stale or None)

    # Protection: explicit nets and locked items must not change.
    violations = list(locked)
    design_protected = set()
    try:
        from autoeda.kicad.copper import protected as design_rules_protected
        design_protected = set(design_rules_protected(da)) | set(design_rules_protected(db))
    except Exception:
        pass
    if protect:
        if not both_pcb:
            unknown.append(f"protected nets {', '.join(protect)} need a readable PCB on both sides")
        known_a = {n for n in _pad_map(da).values() if n} | set(da.get("nets") or {})
        if pa:
            known_a |= {n for v in pa["pads"].values() for n in v} | {t["net"] for t in pa["tracks"]}
        known_b = {n for n in _pad_map(db).values() if n} | set(db.get("nets") or {})
        if pb:
            known_b |= {n for v in pb["pads"].values() for n in v} | {t["net"] for t in pb["tracks"]}
        for net in protect:
            if net not in known_a:
                unknown.append(f"protected net {net} does not exist in the baseline")
            elif net not in known_b:
                violations.append(_change("nets", "removed", f"protected net {net}", net, None, nets=[net],
                                          reason="protected net missing or renamed in the candidate"))
        for name in ("nets", "copper", "drills"):
            for c in cats[name]["changes"]:
                hit = sorted(set(c.get("nets", [])) & set(protect))
                if hit:
                    violations.append(c | {"reason": f"protected net {', '.join(hit)}"})
        touching = defaultdict(set)
        for (r, _), n in list(_pad_map(da).items()) + list(_pad_map(db).items()):
            touching[r].add(n)
        for c in cats["poses"]["changes"]:
            for ref in c.get("refs", []):
                hit = sorted(touching[ref] & set(protect))
                if hit:
                    violations.append(c | {"reason": f"moved part on protected net {', '.join(hit)}"})
        for c in cats["parts"]["changes"]:
            ref = c["refs"][0]
            touched = touching[ref]
            hit = sorted(touched & set(protect))
            if hit and (c["kind"] != "changed" or c.get("field") in ("fitted", "footprint", "mpn", "lcsc")):
                violations.append(c | {"reason": f"part on protected net {', '.join(hit)}"})

    for cat in cats.values():
        if design_protected:
            for c in cat["changes"]:
                hit = sorted(set(c.get("nets", [])) & design_protected)
                if hit:
                    c["design_protected"] = hit

    # Expectation scope.
    exceptions, required = [], set(DESIGN_CATEGORIES)
    if expect:
        scope = EXPECTATIONS[expect]
        required |= {"copper", "drills", "outline"}
        for name, cat in cats.items():
            for c in cat["changes"]:
                if name in scope["categories"]:
                    continue
                if name == "rules" and scope["rule_paths"].search(str(c["item"])):
                    continue
                exceptions.append(c)
        if not cats["drills"]["count"] and cats["drills"]["status"] == "compared":
            cats["drills"].setdefault("notes", []).append("expected drill changes but found none; check the folders")
    if protect:
        required |= {"copper"}
    for name, cat in cats.items():
        if cat["status"] in ("one-sided", "stale", "mismatched"):
            unknown.append(f"{name}: {cat['status']}" + (f" ({'; '.join(cat.get('notes') or [])})"
                                                          if cat.get("notes") else ""))
        elif cat["status"] == "unavailable" and name in required:
            unknown.append(f"{name}: unavailable but needed for this comparison")
    unknown += [f"rules: {u}" for u in rule_unknown]

    seen, unique = set(), []
    for v in violations:
        k = json.dumps(v, sort_keys=True, default=str)
        if k not in seen:
            seen.add(k)
            unique.append(v)
    violations = unique
    status = "failed" if violations or exceptions else "unverified" if unknown else "passed"
    counts = {k: v["count"] for k, v in cats.items() if v["count"]}
    summary = (f"{status}: " + (", ".join(f"{n} {k}" for k, n in counts.items()) or "no differences")
               + (f"; {len(exceptions)} outside {expect}" if expect else "")
               + (f"; {len(violations)} protected or locked" if violations else "")
               + (f"; {len(unknown)} unverified items" if unknown else ""))
    recommendations = recommend(cats, sa, sb, design_protected)
    # Truncate only for presentation. A protected item may be the very last change.
    for cat in cats.values():
        cat["changes"] = cat["changes"][:LIMIT]
    return {
        "status": status, "changed": bool(counts), "summary": summary, "expect": expect, "protect": protect,
        "design_protected_nets": sorted(design_protected),
        "before": _side_summary(sa), "after": _side_summary(sb),
        "categories": cats, "exceptions": exceptions[:LIMIT], "exception_count": len(exceptions),
        "violations": violations[:LIMIT], "violation_count": len(violations),
        "unknown": unknown,
        "unavailable": sorted(k for k, v in cats.items() if v["status"] == "unavailable"),
        "recommendations": recommendations,
        "authorization": "none",
    }
