"""Compile an AutoEDA design.json into a KiCad 10 board (.kicad_pcb + .kicad_pro).

Must run under KiCad's bundled Python (it imports pcbnew):
    "<KiCad>/bin/python.exe" -m autoeda.kicad.build_board spike/usb_ldo/design.json out/

KiCad 11 removes these SWIG bindings; keep all pcbnew use inside autoeda/kicad/.
"""

from __future__ import annotations

import json
import math
import shutil
import sys
from pathlib import Path

import pcbnew

from autoeda.checks.design_check import load_model
from autoeda.kicad.footprints import load as load_footprint, mirrored, place_point
from autoeda.kicad.paths import footprint_dir, footprint_lib
from autoeda.kicad.pours import ROUTED
from autoeda.kicad.silk import place_labels
from autoeda.kicad import via_rules
from autoeda.mech import mounting

MM = pcbnew.FromMM
STANDINS = Path(__file__).resolve().parents[1] / "library" / "models3d"


def attach_model(fp, spec: dict, out_dir: Path) -> None:
    """Replace a footprint's 3D model with the one its part model names (mechanical.model3d).

    {"file": ...} is a stand-in from autoeda/library/models3d, copied next to the board so the
    output folder stays self-contained; {"kicad": ...} is another model from KiCad's own library."""
    if "kicad" in spec:
        name = "${KICAD10_3DMODEL_DIR}/" + spec["kicad"]
    else:
        (out_dir / "models3d").mkdir(parents=True, exist_ok=True)
        shutil.copyfile(STANDINS / spec["file"], out_dir / "models3d" / spec["file"])
        name = "${KIPRJMOD}/models3d/" + spec["file"]
    models = fp.Models()
    models.clear()
    model = pcbnew.FP_3DMODEL()
    model.m_Filename = name
    models.push_back(model)


def _v(x_mm: float, y_mm: float) -> "pcbnew.VECTOR2I":
    return pcbnew.VECTOR2I(MM(x_mm), MM(y_mm))


def write_project(design: dict, pro_path: Path) -> None:
    """Write a minimal .kicad_pro carrying net classes and their net assignments."""
    multilayer = design["board"].get("copper_layers", 2) >= 4
    classes = []
    patterns = []
    for name, nc in design.get("netclasses", {}).items():
        classes.append({
            "name": name,
            "clearance": nc["clearance_mm"],
            "track_width": nc["track_mm"],
            "via_diameter": nc["via_mm"],
            "via_drill": nc["via_drill_mm"],
            "microvia_diameter": 0.3,
            "microvia_drill": 0.1,
            "diff_pair_gap": 0.25,
            "diff_pair_width": 0.2,
            "diff_pair_via_gap": 0.25,
            "wire_width": 6,
            "bus_width": 12,
            "line_style": 0,
            "schematic_color": "rgba(0, 0, 0, 0.000)",
            "pcb_color": "rgba(0, 0, 0, 0.000)",
            "priority": 2147483647 if name == "Default" else len(classes),
        })
        for net in nc.get("nets", []):
            patterns.append({"netclass": name, "pattern": net})
    project = {
        "meta": {"filename": pro_path.name, "version": 3},
        "net_settings": {
            "classes": classes,
            "meta": {"version": 4},
            "netclass_assignments": None,
            "netclass_patterns": patterns,
        },
        "board": {"design_settings": {"rules": {
            # 4 layers and more: JLC's multilayer limits (autoeda/fab/jlc_rules_4layer.kicad_dru)
            "min_clearance": 0.09 if multilayer else 0.15,
            "min_track_width": 0.09 if multilayer else 0.15,
            "min_via_diameter": 0.45,
            "min_through_hole_diameter": 0.2,
            "min_via_annular_width": 0.1 if multilayer else 0.13,
            "min_copper_edge_clearance": 0.3,
            "min_hole_to_hole": 0.2 if multilayer else 0.5,
            "min_hole_clearance": 0.2 if multilayer else 0.25,  # JLC multilayer: via hole to track 0.2 mm
            "min_silk_clearance": 0.0,
            # One thermal spoke is enough electrically; two often cannot fit around a through-hole
            # ground pin on a dense board. Costs a little solderability when hand-soldering that pin.
            "min_resolved_spokes": 1,
        }}},
    }
    if via_rules.standard_drill(design):
        project["board"]["design_settings"]["rules"].update(via_rules.RULES)
    pro_path.write_text(json.dumps(project, indent=2), encoding="utf-8")


def outline_points(ox: float, oy: float, w: float, h: float, cutouts: list[dict],
                   tabs: list[dict] = ()) -> list[tuple[float, float]]:
    """Corner points (mm, clockwise on screen) of the board rectangle minus edge notches, plus tabs."""
    poly = pcbnew.SHAPE_POLY_SET()
    poly.NewOutline()
    for x, y in ((ox, oy), (ox + w, oy), (ox + w, oy + h), (ox, oy + h)):
        poly.Append(MM(x), MM(y))
    for c in cutouts:
        x0, y0, x1, y1 = c["rect_mm"]
        # a notch that reaches an edge is extended past it, so no sliver of board is left behind
        x0, y0 = (ox - 1 if x0 <= ox + 1e-6 else x0), (oy - 1 if y0 <= oy + 1e-6 else y0)
        x1, y1 = (ox + w + 1 if x1 >= ox + w - 1e-6 else x1), (oy + h + 1 if y1 >= oy + h - 1e-6 else y1)
        hole = pcbnew.SHAPE_POLY_SET()
        hole.NewOutline()
        for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)):
            hole.Append(MM(x), MM(y))
        poly.BooleanSubtract(hole)
    for t in tabs:
        x0, y0, x1, y1 = t["rect_mm"]
        # a tab starts on an edge; begin it a little inside, so the two join into one outline
        x0, y0 = (x0 - 0.1 if abs(x0 - (ox + w)) < 1e-6 else x0), (y0 - 0.1 if abs(y0 - (oy + h)) < 1e-6 else y0)
        x1, y1 = (x1 + 0.1 if abs(x1 - ox) < 1e-6 else x1), (y1 + 0.1 if abs(y1 - oy) < 1e-6 else y1)
        tab = pcbnew.SHAPE_POLY_SET()
        tab.NewOutline()
        for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)):
            tab.Append(MM(x), MM(y))
        poly.BooleanAdd(tab)
    poly.Simplify()
    if poly.OutlineCount() != 1:
        raise ValueError(f"board outline split into {poly.OutlineCount()} pieces by its cut-outs")
    o = poly.Outline(0)
    pts = [(pcbnew.ToMM(o.CPoint(k).x), pcbnew.ToMM(o.CPoint(k).y)) for k in range(o.PointCount())]
    area = sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(pts, pts[1:] + pts[:1]))
    return pts if area > 0 else pts[::-1]


def _draw_outline(board, pts: list[tuple[float, float]], r_out: float, r_in: float) -> None:
    """Edge.Cuts lines through `pts` with outer corners rounded to r_out and inner (notch) corners
    to r_in, the radius a router bit leaves anyway."""
    n = len(pts)
    corners = []
    for k in range(n):
        p0, p, p1 = pts[k - 1], pts[k], pts[(k + 1) % n]
        ux, uy = p0[0] - p[0], p0[1] - p[1]
        vx, vy = p1[0] - p[0], p1[1] - p[1]
        la, lb = (ux * ux + uy * uy) ** 0.5, (vx * vx + vy * vy) ** 0.5
        convex = (p[0] - p0[0]) * (p1[1] - p[1]) - (p[1] - p0[1]) * (p1[0] - p[0]) > 0
        r = min(r_out if convex else r_in, la / 2, lb / 2)
        t1 = (p[0] + ux / la * r, p[1] + uy / la * r)
        t2 = (p[0] + vx / lb * r, p[1] + vy / lb * r)
        corners.append((p, r, t1, t2, (ux / la, uy / la), (vx / lb, vy / lb)))

    def add(shape):
        shape.SetLayer(pcbnew.Edge_Cuts)
        shape.SetWidth(MM(0.1))
        board.Add(shape)

    for k, (p, r, t1, t2, u, v) in enumerate(corners):
        if r > 1e-6:
            cx, cy = p[0] + (u[0] + v[0]) * r, p[1] + (u[1] + v[1]) * r
            dx, dy = p[0] - cx, p[1] - cy
            d = (dx * dx + dy * dy) ** 0.5
            mid = (cx + dx / d * r, cy + dy / d * r)
            arc = pcbnew.PCB_SHAPE(board)
            arc.SetShape(pcbnew.SHAPE_T_ARC)
            arc.SetArcGeometry(_v(*t1), _v(*mid), _v(*t2))
            add(arc)
        nxt = corners[(k + 1) % n]
        seg = pcbnew.PCB_SHAPE(board)
        seg.SetShape(pcbnew.SHAPE_T_SEGMENT)
        seg.SetStart(_v(*t2))
        seg.SetEnd(_v(*nxt[2]))
        add(seg)


def build(design: dict, out_dir: Path) -> tuple[Path, list[str]]:
    out_dir.mkdir(parents=True, exist_ok=True)
    name = design["name"]
    pcb_path = out_dir / f"{name}.kicad_pcb"
    write_project(design, out_dir / f"{name}.kicad_pro")

    problems: list[str] = []
    problems_info: list[str] = []
    board = pcbnew.BOARD()
    board.SetCopperLayerCount(design["board"].get("copper_layers", 2))
    # A layer named as a plane ("planes": ["In1.Cu"]) is marked as a power layer: the DSN export says
    # so and Freerouting leaves it to the pour.
    for layer_name in design["board"].get("planes", []):
        board.SetLayerType(board.GetLayerID(layer_name), pcbnew.LT_POWER)
    board.GetDesignSettings().SetBoardThickness(MM(design["board"].get("thickness_mm", 1.6)))

    # Nets
    net_names = sorted({n for p in design["parts"] for n in p.get("pads", {}).values()})
    nets: dict[str, pcbnew.NETINFO_ITEM] = {}
    for n in net_names:
        item = pcbnew.NETINFO_ITEM(board, n)
        board.Add(item)
        nets[n] = item

    # Footprints
    fp_root = footprint_dir()
    pad_count: dict[str, int] = {n: 0 for n in net_names}
    for part in design["parts"]:
        lib, fp_name = part["footprint"].split(":", 1)
        fp = pcbnew.FootprintLoad(str(footprint_lib(lib)), fp_name)
        if fp is None:
            problems.append(f"{part['ref']}: footprint {part['footprint']} not found")
            continue
        fp.SetFPID(pcbnew.LIB_ID(lib, fp_name))
        fp.SetReference(part["ref"])
        fp.SetValue(part.get("value", ""))
        for field in ("manufacturer", "mpn", "lcsc"):
            if part.get(field):
                fp.SetField({"manufacturer": "Manufacturer", "mpn": "MPN", "lcsc": "LCSC"}[field],
                            part[field])
        # Only the reference designator belongs on silkscreen; data fields and value stay hidden.
        for f in fp.GetFields():
            if f.GetName() != "Reference":
                f.SetVisible(False)
        board.Add(fp)
        fp.SetPosition(_v(*part["at_mm"]))
        if part.get("side") == "bottom":
            # Left-right flip about the part's own position, then turn: the placer's picture of a
            # bottom part (footprints.mirrored) is exactly this. Checked below against one pad.
            try:
                fp.Flip(_v(*part["at_mm"]), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)
            except (AttributeError, TypeError):
                fp.Flip(_v(*part["at_mm"]), True)
        # KiCad's left-right flip is a top-bottom mirror plus a half turn, and it counts that half turn
        # in the orientation: a flipped part at "0" already reads 180. So the placer's angle goes in
        # half a turn on.
        fp.SetOrientationDegrees((part.get("rot_deg", 0) + 180) % 360 if part.get("side") == "bottom"
                                 else part.get("rot_deg", 0))
        if part.get("side") == "bottom":
            model_fp = mirrored(load_footprint(part["footprint"]))
            far = max((pd for pd in model_fp.pads if pd.number), key=lambda pd: abs(pd.x) + abs(pd.y), default=None)
            if far is not None and abs(far.x) > 0.05:
                want = place_point(far.x, far.y, tuple(part["at_mm"]), part.get("rot_deg", 0))
                got = [(pcbnew.ToMM(pd.GetPosition().x), pcbnew.ToMM(pd.GetPosition().y)) for pd in fp.Pads()
                       if pd.GetNumber() == far.number]
                if not any(abs(g[0] - want[0]) < 0.01 and abs(g[1] - want[1]) < 0.01 for g in got):
                    problems.append(f"{part['ref']}: bottom-side pad {far.number} is at {got}, the placer expects "
                                    f"({want[0]:.3f}, {want[1]:.3f})")
        if part.get("dnp"):
            fp.SetDNP(True)
            fp.SetExcludedFromBOM(True)
            fp.SetExcludedFromPosFiles(True)

        assigned = part.get("pads", {})
        no_connect = set(part.get("no_connect", []))
        # Pins the part model marks optional (spare GPIOs, unused modem lines) may stay unconnected,
        # matching design_check.
        model = load_model(part.get("mpn", "")) or {}
        model3d = (model.get("mechanical") or {}).get("model3d")
        if model3d:  # KiCad's library has no 3D model for this footprint
            attach_model(fp, model3d, out_dir)
        optional = {k for k, v in model.get("pins", {}).items() if v.get("optional")}
        spare = sorted(optional - set(assigned) - no_connect, key=lambda s: (len(s), s))
        if spare:
            problems_info.append(f"{part['ref']}: unused optional pins {', '.join(spare)}")
        no_connect |= optional
        seen = set()
        for pad in fp.Pads():
            num = pad.GetNumber()
            if num in assigned:
                pad.SetNet(nets[assigned[num]])
                pad_count[assigned[num]] += 1
                seen.add(num)
            elif num and num not in no_connect and pad.GetAttribute() != pcbnew.PAD_ATTRIB_NPTH:
                problems.append(f"{part['ref']}: pad {num} has no net and is not marked no_connect")
        for num in set(assigned) - seen:
            problems.append(f"{part['ref']}: design assigns pad {num}, footprint has no such pad")

    for n, count in pad_count.items():
        if count < 2:
            problems.append(f"net {n} connects only {count} pad(s)")

    # Mounting holes (positions chosen by the placer): unplated, no label, and no copper under the
    # screw head on either side, so a metal screw or standoff can never touch a track or the pour.
    mount = design["board"].get("mounting") or {}
    if mount.get("holes"):
        sp = mounting.spec(mount, design.get("placement", {}).get("edge_clearance_mm", 0.5))
        lib, fp_name = sp["footprint"].split(":", 1)
        for hole in mount["holes"]:
            fp = pcbnew.FootprintLoad(str(footprint_lib(lib)), fp_name)
            fp.SetFPID(pcbnew.LIB_ID(lib, fp_name))
            fp.SetReference(hole["ref"])
            fp.SetValue(f"{sp['screw']} mounting hole")
            for f in fp.GetFields():
                f.SetVisible(False)
            fp.SetExcludedFromBOM(True)
            fp.SetExcludedFromPosFiles(True)
            board.Add(fp)
            fp.SetPosition(_v(*hole["at_mm"]))
            keep = pcbnew.ZONE(board)
            keep.SetIsRuleArea(True)
            keep.SetDoNotAllowTracks(True)
            keep.SetDoNotAllowVias(True)
            keep.SetDoNotAllowZoneFills(True)
            keep.SetDoNotAllowPads(False)
            keep.SetDoNotAllowFootprints(False)
            keep.SetLayerSet(pcbnew.LSET.AllCuMask(board.GetCopperLayerCount()))
            keep.SetZoneName(f"{hole['ref']} screw head")
            ring = keep.Outline()
            ring.NewOutline()
            r = sp["keepout_mm"] / 2 / math.cos(math.pi / 32)  # 32-gon drawn around the circle
            for k in range(32):
                ring.Append(MM(hole["at_mm"][0] + r * math.cos(2 * math.pi * k / 32)),
                            MM(hole["at_mm"][1] + r * math.sin(2 * math.pi * k / 32)))
            board.Add(keep)

    # Board outline
    ox, oy = design["board"]["origin_mm"]
    w, h = design["board"]["size_mm"]
    tabs = design["board"].get("tabs", [])
    cutouts = design["board"].get("cutouts", []) or tabs
    drawn = design["board"].get("outline")  # a round board: the placer hands over arcs and lines
    extent = [ox, oy, ox + w, oy + h]
    if drawn:
        def edge(shape):
            shape.SetLayer(pcbnew.Edge_Cuts)
            shape.SetWidth(MM(0.1))
            board.Add(shape)
        for a, b in drawn["lines"]:
            seg = pcbnew.PCB_SHAPE(board)
            seg.SetShape(pcbnew.SHAPE_T_SEGMENT)
            seg.SetStart(_v(*a))
            seg.SetEnd(_v(*b))
            edge(seg)
        for a, m, b in drawn["arcs"]:
            arc = pcbnew.PCB_SHAPE(board)
            arc.SetShape(pcbnew.SHAPE_T_ARC)
            arc.SetArcGeometry(_v(*a), _v(*m), _v(*b))
            edge(arc)
        pts = [p for ln in drawn["lines"] for p in ln]
        extent = [min([ox] + [p[0] for p in pts]), min([oy] + [p[1] for p in pts]),
                  max([ox + w] + [p[0] for p in pts]), max([oy + h] + [p[1] for p in pts])]
        cutouts = True  # the rectangle below is not the outline
    elif cutouts:  # e.g. the notch around a module's PCB antenna, the tab under a connector that reaches out
        _draw_outline(board, outline_points(ox, oy, w, h, design["board"].get("cutouts", []), tabs),
                      design["board"].get("corner_radius_mm", 0), design["board"].get("inner_radius_mm", 0.5))
    rect = pcbnew.PCB_SHAPE(board)
    rect.SetShape(pcbnew.SHAPE_T_RECTANGLE)
    rect.SetStart(_v(ox, oy))
    rect.SetEnd(_v(ox + w, oy + h))
    rect.SetLayer(pcbnew.Edge_Cuts)
    rect.SetWidth(MM(0.1))
    r = design["board"].get("corner_radius_mm", 0)
    if r and hasattr(rect, "SetCornerRadius"):
        rect.SetCornerRadius(MM(r))
    if not cutouts:
        board.Add(rect)

    for region in design["board"].get("copper_keepouts", []):
        x0, y0, x1, y1 = region["rect_mm"]
        if not (x0 < x1 and y0 < y1):
            raise ValueError("Copper keepout requires positive width and height")
        keep = pcbnew.ZONE(board)
        keep.SetIsRuleArea(True)
        keep.SetZoneName(region.get("name", "Copper clearance"))
        keep.SetDoNotAllowTracks(True)
        keep.SetDoNotAllowVias(True)
        keep.SetDoNotAllowPads(True)
        keep.SetDoNotAllowZoneFills(True)
        keep.SetDoNotAllowFootprints(False)
        keep.SetLayerSet(pcbnew.LSET.AllCuMask(board.GetCopperLayerCount()))
        outline = keep.Outline()
        outline.NewOutline()
        for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)):
            outline.Append(MM(x), MM(y))
        board.Add(keep)

    # Copper zones
    inset = 0.3
    for z in design.get("zones", []):
        for layer_name in z["layers"]:
            zone = pcbnew.ZONE(board)
            zone.SetLayer(board.GetLayerID(layer_name))
            zone.SetNet(nets[z["net"]])
            if z.get("routed"):   # the router wires this net; the pour only adds copper (autoeda.kicad.pours)
                zone.SetZoneName(ROUTED)
            zone.SetLocalClearance(MM(z.get("clearance_mm", 0.3)))
            zone.SetMinThickness(MM(z.get("min_width_mm", 0.25)))
            # Solid to SMD pads (fine for reflow), thermal reliefs only on through-hole pads.
            zone.SetPadConnection(pcbnew.ZONE_CONNECTION_THT_THERMAL)
            outline = zone.Outline()
            outline.NewOutline()
            # the pour's own outline is the box around the board, tabs included: KiCad keeps the fill
            # inside Edge.Cuts
            zx0 = min([extent[0]] + [t["rect_mm"][0] for t in tabs]) + inset
            zy0 = min([extent[1]] + [t["rect_mm"][1] for t in tabs]) + inset
            zx1 = max([extent[2]] + [t["rect_mm"][2] for t in tabs]) - inset
            zy1 = max([extent[3]] + [t["rect_mm"][3] for t in tabs]) - inset
            for x, y in [(zx0, zy0), (zx1, zy0), (zx1, zy1), (zx0, zy1)]:
                outline.Append(MM(x), MM(y))
            board.Add(zone)

    if design.get("placement", {}).get("labels") == "none":
        # A board too full for labels (or with parts on both faces): none on silkscreen; the
        # references stay on the fabrication layers.
        for fp in board.GetFootprints():
            fp.Reference().SetVisible(False)
        silk = {"labels_hidden": []}
    else:
        silk = place_labels(board)
    if silk["labels_hidden"]:
        problems_info.append(f"reference labels hidden (no clear spot): {', '.join(silk['labels_hidden'])}")

    # JLC design rules travel with the board; kicad-cli picks up <name>.kicad_dru automatically.
    multilayer = design["board"].get("copper_layers", 2) >= 4  # JLC's limits differ: see each file's header
    rules = Path(__file__).resolve().parents[1] / "fab" / ("jlc_rules_4layer.kicad_dru" if multilayer else "jlc_rules.kicad_dru")
    (out_dir / f"{name}.kicad_dru").write_text(rules.read_text(encoding="utf-8"), encoding="utf-8")

    pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    board.SetFileName(str(pcb_path))
    pcbnew.SaveBoard(str(pcb_path), board)
    return pcb_path, problems, problems_info


def main(argv: list[str]) -> int:
    design_path, out_dir = Path(argv[1]), Path(argv[2])
    design = json.loads(design_path.read_text(encoding="utf-8"))
    pcb, problems, notes = build(design, out_dir)
    print(json.dumps({"board": str(pcb), "problems": problems, "notes": notes}, indent=2))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
