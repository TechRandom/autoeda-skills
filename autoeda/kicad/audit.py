"""Routing audit: what the copper of a routed board actually does, measured from the board itself.

    uv run python -m autoeda.kicad.audit boards/x/design.json boards/x/out/x.kicad_pcb [--current VBUS=1.05 ...]

    from autoeda.kicad import audit
    report = audit.run(Path("boards/x/design.json"), Path("boards/x/out/x.kicad_pcb"))

Writes `audit.json` beside the board and returns the same dict. Status: `failed` (a finding of
severity error: copper below the fabricator's minimum, a net split in two, the board's pads
disagreeing with the design, a drop over a limit the design set), `unverified` (no error, but
something the audit could not judge: a current nobody gave, a path through a pour, a pair on a
layer with no impedance model, KiCad failing to load the board), else `passed`. Warnings never
change the status; they are what a reviewer should look at.

What it checks (docs/routing-audit.md has the detail and the limits):
- widths: every track against the fabricator's minimum (the mandatory rule file) and its net class;
- connectivity: every net's pads joined by its copper (tracks, vias, pours), dangling track ends,
  and every pad's net against the design (parity);
- power: resistance, drop, loss and IPC-2221 heating of each path that carries current
  (autoeda.kicad.audit_power);
- fast signals: pair gap and impedance along the route, skew, stubs, layer changes, the plane
  under the track, and converter switch nodes (autoeda.kicad.audit_pairs);
- bypass: the routed copper between each supply pin and its intended fitted capacitor, the return
  leg, and a ranked list of detours (autoeda.kicad.bypass, docs/bypass-audit.md).

The board is read by KiCad's own Python (autoeda.kicad.audit_dump) in a separate process, on a
copy in a temporary folder, with a timeout; nothing is written beside the board but audit.json.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from autoeda.fab import stacks as fab_stacks
from autoeda.kicad import audit_net, audit_pairs, audit_power, bypass
from autoeda.kicad.audit_geom import dist
from autoeda.kicad.paths import kicad_python

SCHEMA = "autoeda.routing_audit/1"
REPO = Path(__file__).resolve().parents[2]
FAB = REPO / "autoeda" / "fab"

DEFAULTS = {
    "sheet_resistance": True,  # cross-check eligible two-terminal paths with copper geometry
    "min_current_a": 0.3,     # a net with a known current of at least this gets a DC audit
    "max_drop_pct": 2.0,      # advisory drop limit, % of the net's voltage, unless the design sets one
    "temp_c": 60.0,           # copper temperature drops are judged at (sealed case, warm charger)
    "temp_rise_c": 10.0,      # IPC-2221 rise a current-carrying track may have
    "max_skew_mm": 1.25,      # intra-pair length difference (common USB 2.0 HS layout guidance: 50 mil)
    "max_stub_mm": 3.0,       # branch off a fast net's path
    "pair_tolerance": 0.15,   # impedance band, fraction of target
    "sample_mm": 0.25,        # step along a pair
    "switch_max_mm": 10.0,    # switch node track length
    "neck_mm": 1.0,           # a narrow piece this long or shorter, touching a pad, is a neck at a pin
}

# Dielectric thicknesses between copper layers, top to bottom, and inner copper (outer is 35 um
# after plating). From jlcpcb.com/impedance (read 2026-11-16), as in autoeda/checks/impedance.py.
STACK_GEOM = {
    "JLC06161H-3313": {"dielectric": [0.0994, 0.55, 0.1088, 0.55, 0.0994], "inner_cu": 0.0152},
    "JLC04161H-7628": {"dielectric": [0.2104, 1.065, 0.2104], "inner_cu": 0.0152},
    "JLC04161H-3313": {"dielectric": [0.0994, 1.265, 0.0994], "inner_cu": 0.0152},
    "two layers, 1.6 mm": {"dielectric": [1.53], "inner_cu": None},
}
OUTER_CU = 0.035
PLATING = 0.018              # via barrel copper, mm (assumed: JLC's usual plated-hole copper)


class AuditToolError(RuntimeError):
    pass


# ---- inputs ------------------------------------------------------------------------------------

def settings(design: dict) -> dict:
    given = dict(((design.get("routing") or {}).get("audit") or {}))
    cfg = {**DEFAULTS, **given}
    cfg["_given"] = set(given)
    return cfg


def stack_for(design: dict, copper: list[str]) -> audit_net.Stack:
    n = len(copper)
    st = (design.get("board") or {}).get("stack") or {}
    name = st.get("name") or (fab_stacks.STACKS.get(n) or {}).get("name")
    geom = STACK_GEOM.get(name or "")
    if "dielectric_mm" in st or "copper_mm" in st:
        gaps, metal = st.get("dielectric_mm", []), st.get("copper_mm", [])
        if (len(gaps) != n-1 or len(metal) != n or
                any(not isinstance(x, (int,float)) or not 0 < x < 20 for x in [*gaps, *metal])):
            raise ValueError("Provide positive dielectric_mm between layers and copper_mm per layer")
        return audit_net.Stack(layers=list(copper), thickness=dict(zip(copper, metal)),
            depth={l: sum(gaps[:i])+sum(metal[:i])+metal[i]/2 for i,l in enumerate(copper)},
            plating_mm=PLATING, name=st.get("name","custom"), source="design.board.stack, copper centre depths in mm")
    if geom and len(geom["dielectric"]) != n - 1:
        geom = None
    thick = {}
    for i, L in enumerate(copper):
        outer = i in (0, n - 1)
        thick[L] = OUTER_CU if outer else (geom or {}).get("inner_cu") or 0.0152
    depth = None
    source = ("stack-up from jlcpcb.com/impedance (as in autoeda/checks/impedance.py); outer copper 35 um, "
              "inner 0.5 oz (15.2 um); via plating 18 um assumed")
    if geom:
        depth, z = {}, 0.0
        for i, L in enumerate(copper):
            depth[L] = z + thick[L] / 2
            z += thick[L] + (geom["dielectric"][i] if i < n - 1 else 0.0)
    else:
        source = f"stack {name!r} not known to the audit: copper 35 um outside, 15.2 um inside, via barrels not counted"
    return audit_net.Stack(layers=list(copper), thickness=thick, depth=depth, plating_mm=PLATING, name=name, source=source)


def fab_min_width(layers: int) -> tuple[float | None, str]:
    path = FAB / ("jlc_rules_4layer.kicad_dru" if layers >= 4 else "jlc_rules.kicad_dru")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None, f"{path.name} not found"
    m = re.search(r"\(constraint\s+track_width\s+\(min\s+([0-9.]+)\s*mm\)", text)
    return (float(m.group(1)), path.name) if m else (None, f"no track_width rule in {path.name}")


def net_classes(design: dict) -> dict[str, tuple[str, dict]]:
    classes = design.get("netclasses") or {}
    out = {}
    for name, c in classes.items():
        for n in c.get("nets", []):
            out[n] = (name, c)
    default = classes.get("Default")
    out["__default__"] = ("Default", default) if default else (None, {})
    return out


# ---- KiCad -------------------------------------------------------------------------------------

def kicad_dump(pcb: Path, timeout_s: int = 300) -> dict:
    """Run autoeda.kicad.audit_dump on a copy of the board in a fresh folder, in KiCad's Python."""
    if not pcb.is_file():
        raise AuditToolError(f"board not found: {pcb}")
    with tempfile.TemporaryDirectory(prefix="autoeda_audit_") as tmp:
        tmp = Path(tmp)
        copy = tmp / pcb.name
        shutil.copy2(pcb, copy)
        for ext in (".kicad_pro", ".kicad_dru"):
            side = pcb.with_suffix(ext)
            if side.is_file():
                shutil.copy2(side, tmp / side.name)
        out = tmp / "dump.json"
        env = {**os.environ, "PYTHONPATH": str(REPO)}
        if sys.platform == "win32":
            import ctypes
            ctypes.windll.kernel32.SetErrorMode(0x0001 | 0x0002)   # a crash exits instead of a hidden dialog
        try:
            proc = subprocess.run([str(kicad_python()), "-m", "autoeda.kicad.audit_dump", str(copy), str(out)],
                                  cwd=REPO, env=env, capture_output=True, text=True, timeout=timeout_s)
        except subprocess.TimeoutExpired as e:
            raise AuditToolError(f"KiCad did not read the board in {timeout_s} s (crashed or hung)") from e
        except OSError as e:
            raise AuditToolError(f"KiCad's Python could not be started: {e}") from e
        if proc.returncode != 0 or not out.is_file():
            raise AuditToolError(f"audit_dump exited {proc.returncode}: {(proc.stderr or proc.stdout)[-1500:]}")
        try:
            data = json.loads(out.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            raise AuditToolError(f"audit_dump wrote unreadable JSON: {e}") from e
    for key in ("copper_layers", "tracks", "vias", "pads", "zones"):
        if key not in data:
            raise AuditToolError(f"audit_dump output has no {key!r}")
    return data


# ---- checks ------------------------------------------------------------------------------------

class Findings(list):
    def __call__(self, severity: str, check: str, message: str, **fields) -> None:
        item = {"severity": severity, "check": check, "message": message}
        item.update({k: v for k, v in fields.items() if v is not None})
        self.append(item)


def check_widths(design: dict, dump: dict, stack, cfg: dict, find, important: set[str] = frozenset()) -> dict:
    """`important`: nets whose narrowing gets a warning of its own (power and fast nets)."""
    fab_min, rule_src = fab_min_width(len(stack.layers))
    classes = net_classes(design)
    pads_by_layer: dict[str, list] = {}
    for p in dump["pads"]:
        for L in p["layers"]:
            pads_by_layer.setdefault(L, []).append(p)
    per_net: dict[str, dict] = {}
    below_class: dict[str, list] = {}
    for t in dump["tracks"]:
        length = audit_net.track_length(t)
        s = per_net.setdefault(t["net"], {"min_mm": t["w"], "max_mm": t["w"], "length_mm": 0.0, "per_layer_mm": {}})
        s["min_mm"], s["max_mm"] = min(s["min_mm"], t["w"]), max(s["max_mm"], t["w"])
        s["length_mm"] += length
        s["per_layer_mm"][t["layer"]] = s["per_layer_mm"].get(t["layer"], 0.0) + length
        at = [round(t["start"][0], 4), round(t["start"][1], 4)]
        if fab_min is not None and t["w"] < fab_min - 1e-6:
            find("error", "width", f"{t['net']}: {t['w']} mm track on {t['layer']} at {at}, {length:.3f} mm long, below "
                 f"the fabricator's {fab_min} mm ({rule_src})", net=t["net"], layer=t["layer"], at_mm=at,
                 measured=t["w"], limit=fab_min,
                 action="reroute this piece at the class width (the router narrowed it at a pin); "
                        "do not order until it is fixed")
        cls_name, cls = classes.get(t["net"], classes["__default__"])
        want = (cls or {}).get("track_mm")
        if want and t["w"] < want - 1e-6:
            touching = any(
                min(dist(t["start"], p["at"]), dist(t["end"], p["at"])) < 1.5 for p in pads_by_layer.get(t["layer"], [])
                if p["net"] == t["net"])
            neck = length <= cfg["neck_mm"] and touching
            below_class.setdefault(t["net"], []).append({"w": t["w"], "len": length, "neck": neck, "at": at,
                                                         "layer": t["layer"], "class": cls_name, "want": want})
    quiet = []
    for net, items in sorted(below_class.items()):
        runs = [i for i in items if not i["neck"]]
        s = per_net[net]
        s["necks_at_pins"] = sum(1 for i in items if i["neck"])
        s["below_class_mm"] = round(sum(i["len"] for i in runs), 3)
        if runs and net not in important:
            quiet.append((net, s["below_class_mm"], min(i["w"] for i in runs)))
        elif runs:
            w = min(runs, key=lambda i: i["w"])
            find("warning", "width", f"{net}: {s['below_class_mm']} mm of track narrower than its class {w['class']} "
                 f"({w['want']} mm) away from pins; narrowest {w['w']} mm on {w['layer']} at {w['at']}", net=net,
                 layer=w["layer"], at_mm=w["at"], measured=w["w"], limit=w["want"],
                 action="widen it (autoeda.kicad.widen) or reroute; a narrow run changes resistance and impedance")
    if quiet:
        quiet.sort(key=lambda q: -q[1])
        find("info", "width", f"{len(quiet)} other nets run narrower than their class away from pins (the router "
             f"necks tracks down between pins), {sum(q[1] for q in quiet):.1f} mm in all; most on "
             + ", ".join(f"{n} {mm} mm (min {w} mm)" for n, mm, w in quiet[:5]),
             measured=round(min(q[2] for q in quiet), 4))
    for s in per_net.values():
        s["length_mm"] = round(s["length_mm"], 3)
        s["per_layer_mm"] = {k: round(v, 3) for k, v in s["per_layer_mm"].items()}
    return {"fab_min_mm": fab_min, "rule_file": rule_src, "nets": per_net}


def check_connectivity(dump: dict, stack, find) -> dict:
    nets = sorted({p["net"] for p in dump["pads"] if p["net"] and not p["net"].startswith("unconnected-")})
    zone_nets = {z["net"] for z in dump["zones"] if not z.get("rule_area")}
    unfilled = sorted({z["net"] for z in dump["zones"] if not z.get("rule_area") and not z.get("filled")})
    for n in unfilled:
        find("unverified", "connectivity", f"{n}: a pour is not filled, so what it joins is unknown", net=n,
             action="refill zones (kicad-cli pcb drc --refill-zones) and save the board before auditing")
    split, dangling, idle_vias = [], [], []
    t0 = time.monotonic()
    for net in nets:
        pads = [p for p in dump["pads"] if p["net"] == net]
        if len(pads) < 2 and not any(t["net"] == net for t in dump["tracks"]):
            continue
        nc = audit_net.build(dump, net, stack, zones=net in zone_nets)
        pad_of = nc.pad_names()
        groups = []
        for comp in nc.components(with_zones=True):
            names = sorted({pad_of[x] for x in comp if x in pad_of})
            if names:
                groups.append(names)
        if len(groups) > 1:
            groups.sort(key=len, reverse=True)
            split.append({"net": net, "groups": groups})
            find("error", "connectivity", f"{net}: its pads are in {len(groups)} unjoined groups; "
                 f"{', '.join(groups[1][:6])} not joined to {', '.join(groups[0][:6])}", net=net,
                 refs=sorted({g.split('.')[0] for grp in groups[1:] for g in grp}),
                 action="route the missing connection (DRC's unconnected items should agree)")
        for tid, layer, p in nc.dangling:
            dangling.append({"net": net, "track": tid, "layer": layer, "at": [round(p[0], 4), round(p[1], 4)]})
        for vid, nodes in nc.via_nodes.items():
            ids = set(nodes.values())
            linked = any((e.u in ids) != (e.v in ids) for e in nc.edges)
            if not linked:
                v = next(v for v in nc.vias if v["id"] == vid)
                idle_vias.append({"net": net, "at": v["at"]})
    if dangling:
        find("warning", "connectivity", f"{len(dangling)} track ends join nothing (an antenna, or a connection the "
             f"router left half done); first on {dangling[0]['net']} at {dangling[0]['at']}",
             net=dangling[0]["net"], at_mm=dangling[0]["at"], measured=len(dangling),
             action="delete the dangling pieces or finish the connection")
    if idle_vias:
        find("warning", "connectivity", f"{len(idle_vias)} vias join nothing; first on {idle_vias[0]['net']} at "
             f"{idle_vias[0]['at']}", net=idle_vias[0]["net"], at_mm=idle_vias[0]["at"], measured=len(idle_vias),
             action="delete them")
    return {"nets_checked": len(nets), "split": split, "dangling_ends": dangling[:50], "dangling_count": len(dangling),
            "idle_vias": idle_vias[:50], "idle_via_count": len(idle_vias), "unfilled_pours": unfilled,
            "seconds": round(time.monotonic() - t0, 1)}


def check_parity(design: dict, dump: dict, find) -> dict:
    board: dict[str, dict[str, set]] = {}
    for p in dump["pads"]:
        net = "" if p["net"].startswith("unconnected-") else p["net"]
        board.setdefault(p["ref"], {}).setdefault(p["num"], set()).add(net)
    mismatches, missing, extra = [], [], []
    design_refs = set()
    for part in design.get("parts", []):
        ref = part["ref"]
        design_refs.add(ref)
        if part.get("dnp") and ref not in board:
            continue
        if ref not in board:
            missing.append(ref)
            continue
        for num, net in (part.get("pads") or {}).items():
            got = board[ref].get(str(num))
            if got is None:
                mismatches.append({"pad": f"{ref}.{num}", "design": net, "board": None})
            elif got != {net}:
                mismatches.append({"pad": f"{ref}.{num}", "design": net, "board": sorted(got)})
        for num, got in board[ref].items():
            if num not in (part.get("pads") or {}) and got - {""}:
                mismatches.append({"pad": f"{ref}.{num}", "design": None, "board": sorted(got)})
    for ref in board:
        if ref not in design_refs and not re.match(r"^(H|MH|REF\*|kibuzzard)", ref):
            extra.append(ref)
    if mismatches:
        m = mismatches[0]
        find("error", "parity", f"{len(mismatches)} pads carry another net on the board than in the design; first "
             f"{m['pad']}: design {m['design']}, board {m['board']}", refs=sorted({x['pad'].split('.')[0] for x in mismatches}),
             action="rebuild the board from the design (a stale board, or a pin swap nobody approved)")
    if missing:
        find("error", "parity", f"{len(missing)} parts of the design are not on the board: {', '.join(missing[:10])}",
             refs=missing, action="rebuild the board from the design")
    if extra:
        find("warning", "parity", f"{len(extra)} footprints on the board are not in the design: {', '.join(extra[:10])}",
             refs=extra)
    return {"mismatches": mismatches[:100], "mismatch_count": len(mismatches), "missing": missing, "extra": extra}


# ---- the report --------------------------------------------------------------------------------

def audit(design: dict, dump: dict, currents: dict | None = None, *, thermal_evidence=None, board_hash=None) -> dict:
    """The whole audit on already-read inputs (no files, no KiCad): what run() writes."""
    cfg = settings(design)
    find = Findings()
    stack = stack_for(design, dump["copper_layers"])
    from autoeda.kicad.via_rules import standard_drill
    if standard_drill(design):
        bad = [v for v in dump["vias"] if (v["drill"], v["d"]) != (0.30, 0.45)]
        if bad or len(dump["copper_layers"]) < 4:
            find("error", "via_profile", f"Expected multilayer 0.30/0.45 mm vias, found {len(bad)} mismatches",
                 sites=[v["at"] for v in bad[:10]])
    sections = {"stack": {"name": stack.name, "layers": stack.layers, "copper_mm": stack.thickness,
                          "depth_mm": stack.depth, "source": stack.source}}
    important = set(audit_power.candidates(design, cfg, audit_power.currents(design, cfg, currents)))
    important |= set(audit_pairs.fast_nets(design, cfg))
    sections["widths"] = check_widths(design, dump, stack, cfg, find, important)
    sections["connectivity"] = check_connectivity(dump, stack, find)
    sections["parity"] = check_parity(design, dump, find)
    sections["power"] = audit_power.audit(design, dump, stack, cfg, currents, find,
                                          evidence=thermal_evidence, board_hash=board_hash)
    sections["signals"] = audit_pairs.audit(design, dump, stack, cfg, find)
    sections["bypass"] = bypass.audit(design, dump, stack, find)
    if design.get("routing", {}).get("channels"):
        from autoeda.kicad.sections import analyze
        sections["signals"]["impedance"] = analyze(design, dump, stack, find)
    order = {"error": 0, "unverified": 1, "warning": 2, "info": 3}
    findings = sorted(find, key=lambda f: order.get(f["severity"], 9))
    counts = {k: sum(1 for f in findings if f["severity"] == k) for k in order}
    status = "failed" if counts["error"] else "unverified" if counts["unverified"] else "passed"
    actions = []
    for f in findings:
        if f.get("action") and f["severity"] in ("error", "unverified") and f["action"] not in actions:
            actions.append(f["action"])
    return {"schema": SCHEMA, "status": status, "counts": counts, "findings": findings, "next_actions": actions,
            "settings": {k: v for k, v in cfg.items() if not k.startswith("_")}, **sections,
            "limits": LIMITS}


LIMITS = [
    "The greater of the track and converged sheet resistances drives two-terminal drop, loss and "
    "axial heating. Local current shares and IPC widths still use the track network. Neither "
    "estimate bounds fabrication variation or contact resistance.",
    "Pours and planes are joined for connectivity but have no resistance: a path that needs one is unverified, "
    "and where a pour runs beside a track the track-only drop is an upper bound.",
    "The ground return of every power path is not modelled; drops are for the supply side only.",
    "Each load is given the whole current in turn, so a drop is the most that load can see, not a simulation of "
    "all loads at once.",
    "IPC-2221 ignores heat spreading. The axial scenario assumes equal fixed terminal temperatures and no "
    "lateral heat flow. Neither predicts absolute temperatures, nearby heating or burst maxima.",
    "The legacy pair screen uses surface microstrip only. Declared channels also get local "
    "quasi-static cross sections. These exclude discontinuities, etch, mask and fabrication tolerances.",
    "Two tracks of one net that cross without an end on each other are not joined by the audit.",
]


def _sha(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def run(design_path: Path, pcb: Path, currents: dict | None = None, timeout_s: int = 300, out: Path | None = None) -> dict:
    """Audit `pcb` against `design_path`; write `audit.json` beside the board (or to `out`) and return it."""
    design_path, pcb = Path(design_path), Path(pcb)
    started = time.monotonic()
    header = {"board": {"path": str(pcb), "sha256": _sha(pcb)},
              "design": {"path": str(design_path), "sha256": _sha(design_path)},
              "generated": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    try:
        design = json.loads(design_path.read_text(encoding="utf-8"))
        dump = kicad_dump(pcb, timeout_s)
        header["board"]["kicad"] = dump.get("kicad")
        readings = design_path.parent / "measurements.json"
        thermal = None
        if readings.is_file():
            try:
                contents = readings.read_bytes()
                data = json.loads(contents.decode("utf-8-sig"))
                if not isinstance(data, dict):
                    raise ValueError("measurements.json must contain an object")
                if "routing_thermal" in data:
                    thermal = data["routing_thermal"] or {}
                    header["measurements_sha256"] = hashlib.sha256(contents).hexdigest()
            except (OSError, ValueError):
                # Flag missing evidence without suppressing an independent electrical failure.
                thermal = {}
        if _sha(pcb) != header["board"]["sha256"]:
            raise AuditToolError("Board changed during the audit")
        report = audit(design, dump, currents, thermal_evidence=thermal, board_hash=header["board"]["sha256"])
    except (AuditToolError, OSError, json.JSONDecodeError) as e:
        report = {"schema": SCHEMA, "status": "unverified", "counts": {"error": 0, "unverified": 1, "warning": 0, "info": 0},
                  "findings": [{"severity": "unverified", "check": "tool", "message": f"the audit could not read its inputs: {e}",
                                "action": "fix the inputs or the KiCad install (autoeda.kicad.paths) and run the audit again"}],
                  "next_actions": ["fix the inputs or the KiCad install and run the audit again"], "limits": LIMITS}
    report = {**report, **header, "seconds": round(time.monotonic() - started, 1)}
    if currents:
        report["currents_given"] = currents
    target = out or pcb.parent / "audit.json"
    tmp = target.with_name(target.name + ".tmp")
    report = _clean(report)
    tmp.write_bytes(json.dumps(report, indent=1, allow_nan=False).encode("utf-8"))
    os.replace(tmp, target)
    return report


def _clean(o):
    """JSON-safe: sets as sorted lists, tuples as lists, infinite or NaN numbers as null."""
    if isinstance(o, dict):
        return {str(k): _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    if isinstance(o, set):
        return [_clean(v) for v in sorted(o)]
    if isinstance(o, float) and (o != o or o in (float("inf"), float("-inf"))):
        return None
    return o


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("design", type=Path)
    ap.add_argument("pcb", type=Path)
    ap.add_argument("--current", action="append", default=[], metavar="NET=AMPS",
                    help="current a net must carry (overrides the design)")
    ap.add_argument("--out", type=Path, help="write the report here instead of beside the board")
    ap.add_argument("--timeout", type=int, default=300)
    a = ap.parse_args()
    given = {c.rsplit("=", 1)[0]: float(c.rsplit("=", 1)[1]) for c in a.current} or None
    r = run(a.design, a.pcb, given, a.timeout, a.out)
    print(json.dumps({"status": r["status"], "counts": r["counts"], "report": str(a.out or a.pcb.parent / "audit.json"),
                      "findings": [f"{f['severity']}: {f['message']}" for f in r["findings"][:40]]}, indent=1))
    return {"passed": 0, "unverified": 3, "failed": 1}[r["status"]]


if __name__ == "__main__":
    sys.exit(main())
