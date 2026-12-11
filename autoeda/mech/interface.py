"""Mechanical hand-off: everything an enclosure has to be modelled around.

    uv run python -m autoeda.mech.interface boards/x/design.json boards/x/out/x.kicad_pcb

Writes to <out>/mech/:
  <name>.step       the board with its component models (kicad-cli), for import into CAD
  mechanical.json   the same facts as numbers: outline and notches, mounting holes, connectors on
                    the edges, buttons, LEDs, and the antenna's keep-clear zone

Both use one frame: millimetres, origin at the lower-left corner of the outline seen from the top,
x to the right, y up. In the STEP file z = 0 is the bottom face of the board and the top-side parts
stand on z = thickness. mechanical.json is computed from design.json alone (no KiCad needed).
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

from autoeda.checks.design_check import load_model
from autoeda.kicad.footprints import load, placed_box
from autoeda.kicad.paths import kicad_cli
from autoeda.mech import mounting, product

# What a part means for an enclosure, from its footprint library.
ROLES = (("Connector", "connector"), ("Button_Switch", "button"), ("LED", "led"), ("RF_Module", "radio module"),
         ("Sensor", "sensor"))


def _role(part: dict) -> str | None:
    lib = part["footprint"].split(":", 1)[0]
    return next((role for prefix, role in ROLES if lib.startswith(prefix)), None)


def mechanical(design: dict) -> dict:
    b = design["board"]
    ox, oy = b["origin_mm"]
    w, h = b["size_mm"]
    clear = design.get("placement", {}).get("edge_clearance_mm", 0.5)

    def pt(x: float, y: float) -> list[float]:
        return [round(x - ox, 3), round(oy + h - y, 3)]

    def rect(x0: float, y0: float, x1: float, y1: float) -> list[float]:
        (ax, ay), (bx, by) = pt(x0, y1), pt(x1, y0)
        return [ax, ay, bx, by]

    out: dict = {
        "name": design["name"],
        "units": "mm",
        "frame": "origin at the lower-left corner of the outline seen from the top; x right, y up; "
                 "rectangles are [x0, y0, x1, y1]. Same frame as the STEP file, where z = 0 is the "
                 "bottom face of the board.",
        "board": {
            "size": [w, h], "thickness": b.get("thickness_mm", 1.6),
            "corner_radius": b.get("corner_radius_mm", 0),
            "cutouts": [{"rect": rect(max(c["rect_mm"][0], ox), max(c["rect_mm"][1], oy),
                                      min(c["rect_mm"][2], ox + w), min(c["rect_mm"][3], oy + h)),
                         "inner_corner_radius": b.get("inner_radius_mm", 0.5), "why": c.get("why", "")}
                        for c in b.get("cutouts", [])],
            "tabs": [{"rect": rect(*t["rect_mm"]), "why": t.get("why", "")} for t in b.get("tabs", [])],
        },
    }

    if b.get("shape") == "round":
        # A round board: the same frame (origin at the lower-left corner of the square around the
        # circle), its centre and diameter, and the edge as drawn: rim arcs, the tab, the notches.
        edge = b.get("outline") or {"lines": [], "arcs": []}
        out["board"] |= {
            "shape": "round", "diameter": b["diameter_mm"], "centre": pt(ox + w / 2, oy + h / 2),
            "outline": {"lines": [[pt(*p) for p in ln] for ln in edge["lines"]],
                        "arcs": [[pt(*p) for p in arc] for arc in edge["arcs"]],
                        "note": "arcs are [start, a point on the arc, end]"},
            "tabs": [{"clock": t["clock"], "width": t["width_mm"], "to_radius": t["to_radius_mm"], "why": t.get("why", "")}
                     for t in (b.get("features") or {}).get("tabs", [])],
            "notches": [{"clock": n["clock"], "width": n["width_mm"], "depth": n["depth_mm"], "for": n.get("cable") or n.get("to")}
                        for n in (b.get("features") or {}).get("notches", [])],
            "clock": "12 o'clock is +y (the back), 3 o'clock is +x",
        }

    mount = b.get("mounting")
    if mount:
        sp = mounting.spec({k: v for k, v in mount.items() if k != "clock"}, clear)
        out["mounting"] = {
            "screw": sp["screw"], "hole_diameter": sp["hole_mm"], "plated": False,
            "head_keepout_diameter": sp["keepout_mm"],
            "boss_diameter": sp["boss_mm"], "insert": {"diameter": sp["insert_mm"][0], "length": sp["insert_mm"][1]},
            "holes": [{"ref": x["ref"], "corner": x["corner"], "at": pt(*x["at_mm"])} for x in mount.get("holes", [])],
            "corners_without_a_hole": mount.get("skipped", []),
            "note": "No copper within the head keep-out on either side. A corner without a hole needs "
                    "a ledge or rib in the enclosure if the board must be supported there.",
        }

    prod = design.get("product")
    if prod:
        bat = prod.get("battery")
        box = product.battery_rect(design, ox, oy, w, h)
        out["product"] = {
            "use": prod.get("use", ""),
            "faces": {face: f"{edge} edge of the board in the top view" for face, edge in product.faces(design).items()},
            "placed_first": [{"refs": a["refs"], "face": a["face"], "why": a.get("why", "")}
                             for a in prod.get("anchors", [])],
            "cables": [{"name": c.get("name", ""), "from": c.get("from"), "to": c.get("to"), "route": c.get("route"),
                        "through": c.get("through"), "lead_length": (c.get("plan") or {}).get("lead_mm"),
                        "notch": rect(*c["plan"]["notch_mm"]) if (c.get("plan") or {}).get("notch_mm") else None,
                        "path": [pt(*q) for q in (c.get("plan") or {}).get("path_mm", [])], "why": c.get("why", "")}
                       for c in prod.get("cables", [])],
            "battery": None if not bat else {
                "name": bat.get("name", ""), "size": bat["size_mm"], "under_board": "under" in bat,
                "rect": rect(*box) if box else None, "why": bat.get("why", "")},
        }

    anchors = product.anchor_hints(design)
    clock_of = {r: a for a in (prod or {}).get("anchors", []) for r in a["refs"]} if b.get("shape") == "round" else {}
    features, keep_clear = [], []
    tallest = {"top": (0.0, None), "bottom": (0.0, None)}
    for p in design["parts"]:
        if "at_mm" not in p:
            continue
        fp = load(p["footprint"])
        at, rot = tuple(p["at_mm"]), p.get("rot_deg", 0)
        model = load_model(p.get("mpn", "")) or {}
        role = _role(p)
        anchor = anchors.get(p["ref"])
        edge = anchor["edge"] if anchor else p.get("place", {}).get("edge")
        side = "bottom" if p.get("side") == "bottom" else "top"
        mech_h = (model.get("mechanical") or {})
        known_h = (mech_h.get("body") or {}).get("height", mech_h.get("height_mm", (model.get("limits") or {}).get("height_mm")))
        if known_h is not None and not p.get("dnp") and known_h > tallest[side][0]:
            tallest[side] = (known_h, p["ref"])
        if role or edge or p["ref"] in clock_of:
            box = placed_box(fp, at, rot)
            f = {"ref": p["ref"], "what": p.get("value") or p.get("mpn") or p["footprint"].split(":", 1)[1],
                 "role": role or ("placed by the product concept" if p["ref"] in clock_of else "edge part"),
                 "at": pt(*at), "rot_deg": rot, "side": side,
                 "footprint_box": rect(*box)}
            if p["ref"] in clock_of:
                a = clock_of[p["ref"]]
                f |= {"face": a["face"], "clock": a["clock"]} | ({"knob_diameter": a["cap_mm"]} if a.get("cap_mm") else {})
            mech = model.get("mechanical", {})
            height = (mech.get("body") or {}).get("height", mech.get("height_mm"))
            if height is not None:
                f["height"] = height  # above the board surface, from the datasheet
            if anchor:
                f["face"] = anchor["face"]
            if edge:
                past = {"left": ox - box[0], "right": box[2] - (ox + w), "top": oy - box[1],
                        "bottom": box[3] - (oy + h)}[edge]
                f["edge"] = edge
                f["past_edge"] = round(max(0.0, past), 3)  # how far the footprint reaches beyond the outline
                if anchor and anchor.get("reach_mm"):
                    f["mouth_past_edge"] = anchor["reach_mm"]  # where the plug goes in, beyond the board's edge
                    body = mech.get("body") or {}
                    if body.get("width") and body.get("height"):
                        f["body"] = [body["width"], body["height"]]  # across the edge, above the board
            features.append(f)
        ant = model.get("mechanical", {}).get("antenna")
        if ant:
            keep_clear.append({
                "ref": p["ref"], "what": "PCB antenna",
                "rect": rect(*placed_box(fp, at, rot, local=tuple(ant["area_local"]))),
                "metal_clearance": ant.get("metal_clear_mm", ant["cutout"]["far_side_min_mm"]),
                "note": "No metal (screws, inserts, shielding, battery) within the clearance of this "
                        "rectangle in any direction, above and below the board included.",
            })
    out["features"] = features
    out["keep_clear"] = keep_clear
    out["heights"] = {
        "tallest_known": {s: {"height": h, "ref": r} for s, (h, r) in tallest.items() if r},
        "parts_under_the_board": sorted((p["ref"] for p in design["parts"] if p.get("side") == "bottom"),
                                        key=lambda r: (r.rstrip("0123456789"), len(r), r)),
        "note": "Heights are from part models that state one; parts without a stated height are not counted. "
                "Through-hole pins reach below the board as well.",
    }
    return out


def export_step(design: dict, pcb: Path, step: Path) -> list[str]:
    """Board plus component models, origin at the outline's lower-left corner (top view).

    Returns the parts that have no 3D model."""
    ox, oy = design["board"]["origin_mm"]
    h = design["board"]["size_mm"][1]
    proc = subprocess.run([str(kicad_cli()), "pcb", "export", "step", "--subst-models", "--no-dnp", "--force",
                           "--user-origin", f"{ox:g}x{oy + h:g}mm", "-o", str(step), str(pcb)],
                          capture_output=True, text=True)
    if proc.returncode != 0 or not step.exists():
        raise RuntimeError(f"kicad-cli STEP export failed:\n{proc.stdout[-2000:]}\n{proc.stderr[-2000:]}")
    # KiCad's library has no 3D model for some footprints; those parts are simply absent from the STEP.
    missing = set(re.findall(r"Could not add 3D model for (\S+?)\.", proc.stdout + proc.stderr))
    return sorted(missing | set(_no_model_named(pcb)), key=lambda r: (len(r), r))


def _no_model_named(pcb: Path) -> list[str]:
    """Parts whose footprint names no 3D model at all. KiCad says nothing about those (it only
    complains about a model file it cannot find), and our own footprints start out without one: the
    reference board's encoder, slide switches and headphone jack were bare pads in the render while
    this step reported nothing missing. Holes, test points and pads that are not parts are left out."""
    text = pcb.read_text(encoding="utf-8")
    out = []
    for block in re.split(r"\n\t\(footprint ", text)[1:]:
        ref = re.search(r'\(property "Reference" "([^"]*)"', block)
        name = block.split("\n", 1)[0]
        attr = re.search(r"\(attr ([^)]*)\)", block)
        not_a_part = attr and ("board_only" in attr.group(1) or "exclude_from_bom" in attr.group(1))
        if not ref or "(model " in block or not_a_part or re.search(r"MountingHole|TestPoint|Fiducial", name):
            continue
        out.append(ref.group(1))
    return out


def build_mechanical(design_path: Path, pcb: Path) -> dict:
    design = json.loads(design_path.read_text(encoding="utf-8"))
    out = pcb.parent / "mech"
    out.mkdir(parents=True, exist_ok=True)
    data = mechanical(design)
    json_path = out / "mechanical.json"
    step_path = out / f"{design['name']}.step"
    data["step_file"] = step_path.name
    missing = export_step(design, pcb, step_path)
    no_body = set(missing) - {p["ref"] for p in design["parts"] if p["footprint"].startswith("TestPoint:")}
    data["not_in_step"] = {
        "refs": sorted(no_body, key=lambda r: (len(r), r)),
        "note": "No 3D model for these parts (neither in KiCad's library nor a stand-in under "
                "autoeda/library/models3d), so the STEP file shows bare pads there.",
    }
    json_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    m = data.get("mounting", {})
    return {"files": [str(step_path), str(json_path)], "holes": [x["ref"] for x in m.get("holes", [])],
            "corners_without_a_hole": [x["corner"] for x in m.get("corners_without_a_hole", [])],
            "features": len(data["features"]), "no_3d_model": data["not_in_step"]["refs"]}


def main() -> int:
    print(json.dumps(build_mechanical(Path(sys.argv[1]), Path(sys.argv[2])), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
