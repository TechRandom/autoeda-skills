"""Local review reports. Only board() invokes KiCad and generates images."""
from __future__ import annotations

import re
import subprocess
import sys
import tempfile
from pathlib import Path

from autoeda.project import read, catalog_stamp


def _json(p: Path):
    return read(p) if p.exists() else None


def _design(d: Path):
    return _json(d / "design.json") or {}


def spec(d: Path) -> dict:
    out = {}
    for name in ("spec.md", "brief.md"):
        p = d / name
        if p.exists():
            out[name.split(".")[0]] = p.read_text(encoding="utf-8")
    return out


def _concept_image(d: Path) -> str | None:
    for rel in ("out/concept.png", "concept.png"):
        if (d / rel).exists():
            return rel
    return None


def concept(d: Path) -> dict:
    design = _design(d)
    prod = design.get("product") or {}
    return {"image": _concept_image(d), "use": prod.get("use", ""), "front": prod.get("front"),
            "anchors": prod.get("anchors", []), "battery": prod.get("battery"), "cables": prod.get("cables", []),
            "internal": prod.get("internal", [])}


def _model(mpn: str) -> dict | None:
    from autoeda.checks.design_check import load_model
    try:
        return load_model(mpn) if mpn else None
    except (OSError, ValueError):
        return None


def _review_flags(model: dict | None) -> list[str]:
    """Every `"review": true` in a part model, with its note."""
    out: list[str] = []

    def walk(o, where):
        if isinstance(o, dict):
            if o.get("review") is True:
                out.append(f"{where}: {o.get('note') or o.get('review_note') or 'to review'}".strip(": "))
            for k, v in o.items():
                walk(v, f"{where}.{k}" if where else k)
        elif isinstance(o, list):
            for i, v in enumerate(o):
                walk(v, f"{where}[{i}]")
    walk(model or {}, "")
    return out


def parts(d: Path) -> dict:
    from autoeda.checks.design_check import _kind
    from autoeda.fab.jlc_order import PCBA_MIN_BOARDS, order_line, order_summary
    design = _design(d)
    boards = max((design.get("build") or {}).get("boards", PCBA_MIN_BOARDS), PCBA_MIN_BOARDS)
    groups: dict[tuple, dict] = {}
    for part in design.get("parts", []):
        if part.get("dnp"):
            continue
        key = (part.get("lcsc"), part.get("mpn") or part.get("value") or part["ref"], part.get("footprint", ""))
        g = groups.setdefault(key, {"refs": [], "value": part.get("value", ""), "mpn": part.get("mpn", ""),
                                    "manufacturer": part.get("manufacturer", ""), "lcsc": part.get("lcsc", ""),
                                    "footprint": part.get("footprint", "").split(":")[-1], "kind": _kind(part),
                                    "roles": []})
        g["refs"].append(part["ref"])
        if part.get("role") and part["role"] not in g["roles"]:
            g["roles"].append(part["role"])
    try:
        from autoeda.parts.catalog import Catalog
        cat = Catalog()
    except FileNotFoundError:
        cat = None
    lines = []
    rows = []
    for g in groups.values():
        model = _model(g["mpn"]) if g["kind"] not in ("resistor", "capacitor") else None
        row = {**g, "qty": len(g["refs"]), "model": bool(model) if g["kind"] not in ("resistor", "capacitor") else None,
               "review": _review_flags(model), "datasheet": None, "order": None, "description": ""}
        if cat is not None and g["lcsc"]:
            info = cat.get(g["lcsc"])
            if info is not None:
                line = order_line(info, len(g["refs"]), boards)
                lines.append(line)
                row["order"] = line.to_dict()
                row["description"] = getattr(info, "description", "") or ""
                row["datasheet"] = getattr(info, "datasheet", None)
        rows.append(row)
    if cat is not None:
        cat.close()
    rows.sort(key=lambda r: -((r["order"] or {}).get("total_usd") or 0))
    missing = [ref for r in rows if r["order"] is None for ref in r["refs"]]
    return {"boards": boards, "rows": rows, "summary": order_summary(lines, boards, missing),
            "catalogue": cat is not None, "catalog_snapshot": catalog_stamp(),
            "unpriced": [r["refs"] for r in rows if (r["order"] or {}).get("unit_usd") is None]}


def nets(d: Path) -> dict:
    design = _design(d)
    by_net: dict[str, list] = {}
    for part in design.get("parts", []):
        model = _model(part.get("mpn", "")) or {}
        names = model.get("pins", {})
        for pad, net in (part.get("pads") or {}).items():
            pin = names.get(pad, {}).get("name") if isinstance(names.get(pad), dict) else None
            by_net.setdefault(net, []).append({"ref": part["ref"], "pad": pad, "pin": pin, "value": part.get("value", "")})
    meta = design.get("nets", {})
    out = [{"net": n, "pins": sorted(v, key=lambda x: (x["ref"], x["pad"])), "meta": meta.get(n, {})}
           for n, v in by_net.items()]
    out.sort(key=lambda x: (-len(x["pins"]), x["net"]))
    findings = []
    try:
        from dataclasses import asdict

        from autoeda.checks import intent
        from autoeda.checks.design_check import check
        findings = [asdict(f) for f in check(design, None, intent.load(d / "design.json", design))]
        findings.sort(key=lambda f: ["error", "warning", "info"].index(f["severity"]))
    except Exception as exc:
        findings = [{"severity": "error", "check": "design_check", "message": f"the design check could not run: {exc}",
                     "refs": []}]
    return {"nets": out, "findings": findings}


def board(d: Path, kicad_cli: str | None = None) -> dict:
    """SVGs of both sides in board coordinates, every part's box, the DRC findings with positions."""
    name = _design(d)["name"]
    pcb = d / "out" / f"{name}.kicad_pcb"
    if not pcb.exists():
        return {"available": False}
    design = _design(d)
    ox, oy = design["board"]["origin_mm"]
    w, h = design["board"]["size_mm"]
    x0, y0, x1, y1 = ox, oy, ox + w, oy + h
    for t in design["board"].get("tabs", []):
        tx0, ty0, tx1, ty1 = t["rect_mm"]
        x0, y0, x1, y1 = min(x0, tx0), min(y0, ty0), max(x1, tx1), max(y1, ty1)
    boxes = []
    try:
        from autoeda.kicad.footprints import load, mirrored, placed_box
        for p in design.get("parts", []):
            if "at_mm" not in p:
                continue
            side = p.get("side", "top")
            fp = load(p["footprint"])
            bx = placed_box(mirrored(fp) if side == "bottom" else fp, tuple(p["at_mm"]), p.get("rot_deg", 0))
            boxes.append({"ref": p["ref"], "value": p.get("value", ""), "mpn": p.get("mpn", ""),
                          "box": [round(v, 3) for v in bx], "side": side})
        for hole in (design["board"].get("mounting") or {}).get("holes", []):
            hx, hy = hole["at_mm"]
            boxes.append({"ref": hole["ref"], "value": "mounting hole", "mpn": "", "box": [hx - 1.5, hy - 1.5, hx + 1.5, hy + 1.5],
                          "side": "both"})
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Cannot calculate part boxes: {exc}") from exc
    pad = 1.5
    view = [round(x0 - pad, 3), round(y0 - pad, 3), round(x1 - x0 + 2 * pad, 3), round(y1 - y0 + 2 * pad, 3)]
    svgs = {}
    for side, layers in (("front", "F.Cu,F.Mask,F.Silkscreen,Edge.Cuts"), ("back", "B.Cu,B.Mask,B.Silkscreen,Edge.Cuts")):
        out = d / "out" / "review" / f"{side}.svg"
        if not _export_svg(pcb, out, layers, view, kicad_cli):
            raise RuntimeError(f"KiCad export failed for {side}")
        svgs[side] = f"out/review/{side}.svg" if out.exists() else None
    drc = _json(d / "out" / f"{name}.drc.json") or {}
    marks = []
    for v in (drc.get("violations") or []) + (drc.get("unconnected_items") or []):
        items = v.get("items") or []
        pos = items[0].get("pos") if items else None
        if pos:
            marks.append({"severity": v.get("severity"), "type": v.get("type"), "text": v.get("description"),
                          "at": [pos["x"], pos["y"]], "items": [i.get("description") for i in items][:3]})
    return {"available": True, "view": view, "svg": svgs, "parts": boxes, "drc": marks,
            "size_mm": [w, h], "summary": {"errors": sum(m["severity"] == "error" for m in marks),
                                            "warnings": sum(m["severity"] == "warning" for m in marks)}}


def _export_svg(pcb: Path, out: Path, layers: str, view: list[float], kicad_cli: str | None) -> bool:
    """kicad-cli's SVG on the full page keeps KiCad's own coordinates (mm); the viewBox is then cut to the board."""
    if kicad_cli is None:
        from autoeda.kicad.paths import kicad_cli as find
        kicad_cli = str(find())
    out.parent.mkdir(parents=True, exist_ok=True)
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    with tempfile.TemporaryDirectory() as folder:
        tmp = Path(folder) / out.name
        r = subprocess.run([kicad_cli, "pcb", "export", "svg", str(pcb), "-o", str(tmp), "--mode-single",
                            "--exclude-drawing-sheet", "-l", layers], capture_output=True, text=True, creationflags=flags,
                           timeout=120)
        if r.returncode != 0 or not tmp.is_file():
            return False
        s = tmp.read_text(encoding="utf-8")
        if "<svg" not in s:
            return False
    # KiCad's layer colours (red/blue copper, violet/cyan mask openings) read as an editor, not a board:
    # copper under green mask, gold where the mask is open, white silkscreen, dark drill holes.
    for old, new in (("#C83434", "#2f8a55"), ("#4D7FC4", "#2f8a55"), ("#D864FF", "#d9b45a"), ("#02FFEE", "#d9b45a"),
                     ("#F2EDA1", "#f3f4f0"), ("#E8B2A7", "#f3f4f0"), ("#FFFFFF", "#0b1220")):
        s = s.replace(old, new).replace(old.lower(), new)
    s = s.replace("fill-opacity:0.4000", "fill-opacity:1.0000")
    vb = " ".join(f"{v:.3f}" for v in view)
    s = re.sub(r'width="[^"]*mm"\s+height="[^"]*mm"\s+viewBox="[^"]*"', f'viewBox="{vb}" preserveAspectRatio="xMidYMid meet"', s, count=1)
    from autoeda.project import write_bytes
    write_bytes(out, s.encode("utf-8"))
    return True


def release(d: Path) -> dict:
    r = _json(d / "out/release/release.json")
    if not r:
        return {"available": False}
    renders = [rel for rel in ("out/render3d.png", "out/F.png", "out/B.png", "out/iso.png") if (d / rel).exists()]
    files = [f"out/release/{Path(f).name}" for f in r.get("files", [])]
    return {"available": True, "candidate_status": r.get("status", "legacy"), "order_authorized": False,
            **{k: r.get(k) for k in ("date", "bom_lines", "placed_parts", "problems", "order",
                                                          "rotation_unverified", "next_step")},
            "files": [f for f in files if (d / f).exists()], "renders": renders}


def enclosure(d: Path) -> dict:
    e = _json(d / "out/enclosure/enclosure.json")
    if not e:
        return {"available": False}
    stills = sorted(p.relative_to(d).as_posix() for folder in ("out/assembly/steps", "out/render")
                    for p in (d / folder).glob("*.png"))
    plan = _json(d / "out/assembly/assembly.json") or {}
    return {"available": True, **{k: e.get(k) for k in ("outside_mm", "screws", "openings", "notes", "assumptions",
                                                          "interference", "checks", "built", "unsupported")},
            "assembly_checks": plan.get("checks"),
            "assembly": [str(f.relative_to(d)) for f in (d / "out/assembly").glob("*.md")],
            "stills": stills, "video": "out/render/assembly.mp4" if (d / "out/render/assembly.mp4").exists() else None}
