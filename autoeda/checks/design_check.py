"""Semantic checks on a design file, before any layout. KiCad's ERC cannot see these.

    uv run python -m autoeda.checks.design_check spike/usb_ldo/design.json

Uses part models in autoeda/library/models/<MPN>.json (pins, limits, datasheet requirements)
and the local JLC catalogue (ratings, stock). Every finding names the parts involved and,
where it comes from a datasheet, cites the source.

Checks:
  parts      every placed part has an MPN or LCSC number; stock covers the build; tier and fees
  models     active parts have a pin model; every model pin is wired or deliberately unconnected
  power      power inputs have a source; ground pins sit on a 0 V net; one driver per rail
  voltage    pin and net voltages within limits; capacitors derated to >= 1.5x working voltage
  requires   datasheet requirements, e.g. decoupling capacitor within N mm, CC pull-downs
             (distances pad to pad, rotations and bottom-side mirroring applied: autoeda.checks.pads)
  led        polarity and forward current through the series resistor
  design     duplicate refs, pads both wired and no_connect, pads the footprint does not have,
             conflicting supplier numbers, model pins and requirements that cannot be checked
  intent     assertions from the spec (intent.json beside the design; autoeda.checks.intent)

An IC or module with no pin model (`needs_model`) is an error unless the part says why none is
needed (`"no_model": "<reason>"`, then a warning): a skipped pin check must be a decision, not a
gap. Other parts without a model (connectors, switches) stay warnings.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

from autoeda.parts.catalog import Catalog
from autoeda.fab.jlc_order import PCBA_MIN_BOARDS, order_line, order_summary
from autoeda.mech import mounting, product
from autoeda.parts.units import parse

MODELS = Path(__file__).resolve().parents[1] / "library" / "models"
CAP_DERATE = 1.5
PIN_TYPES = {"bidir", "passive", "ground", "input", "power_in", "analog", "nc", "power_out", "output",
             "open_drain", "tri_state", "shield", "cathode", "anode"}
# requirement kind -> pin fields that must name model pins, other required fields
REQ_KINDS = {
    "cap_to_ground": (("pin",), ("min_f",)),
    "resistor_to_ground": (("pin",), ()),
    "resistor_to_net": (("pin", "to_pin"), ()),
    "same_net": (("pin", "as_pin"), ()),
    "must_float": (("pin",), ()),
    "no_pullup": (("pin",), ()),
}


@dataclass
class Finding:
    severity: str  # error | warning | info
    check: str
    message: str
    refs: list[str] = field(default_factory=list)
    source: str | None = None


def _kind(part: dict) -> str:
    lib, fp = part["footprint"].split(":", 1)
    if fp.startswith("R_"):
        return "resistor"
    if fp.startswith("C_") or fp.startswith("CP_"):
        return "capacitor"
    if lib == "TestPoint":
        return "testpoint"
    return "other"


ACTIVE_LIBS = ("Package_", "RF_", "Module", "Sensor", "Converter_", "Regulator", "Power_", "Interface_",
               "MCU_", "Memory", "Amplifier", "Audio", "Driver_", "Battery_Management")


def needs_model(part: dict) -> bool:
    """An integrated circuit or module (ref U..., or an IC/module footprint library): pin types,
    supply pins and limits matter, so a missing pin model is an error, not a skipped check.
    Connectors, switches and other passive-pin parts keep a warning."""
    lib = part.get("footprint", ":").split(":", 1)[0]
    return part["ref"].startswith("U") or lib.startswith(ACTIVE_LIBS)


def model_path(mpn: str) -> Path:
    from autoeda.project_library import local_file
    name = f"{mpn}.json"
    return local_file("models", name) or MODELS / name


def load_model(mpn: str) -> dict | None:
    if not mpn:
        return None
    path = model_path(mpn)
    if not path.is_file():
        return None
    model = json.loads(path.read_text(encoding="utf-8"))
    if path.parent != MODELS and model.get("mpn") != mpn:
        raise ValueError(f"Local model MPN does not match {mpn}")
    return model


def configured_resistor(part: dict, model: dict) -> str | None:
    """Select a documented programming resistor without changing the default model."""
    setting = part.get("resistor_setting")
    if setting is None:
        return None
    mpn = model.get("mpn", "")
    path = MODELS.parent / "settings" / f"{mpn}.json"
    options = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    option = options.get(setting) if isinstance(setting, str) else None
    if not option:
        return f"unknown programming resistor setting {setting!r} for {mpn}"
    matches = [r for r in model.get("requires", []) if r["kind"] == "resistor_to_ground"
               and r["pin"] == option["pin"]]
    if len(matches) != 1:
        return f"no unique programming resistor requirement for {mpn} pin {option['pin']}"
    matches[0].update(ohms=option["ohms"], source=option["source"], exclusive=True)
    return None


def requirement_problem(model: dict, req: dict) -> str | None:
    """Why a datasheet requirement in a part model cannot be checked, or None."""
    kind = req.get("kind")
    if kind not in REQ_KINDS:
        return f"unknown requirement kind {kind!r} (known: {', '.join(REQ_KINDS)})"
    pin_fields, other = REQ_KINDS[kind]
    pins = model.get("pins", {})
    for k in (*pin_fields, *other):
        if k not in req:
            return f"{kind} requirement has no {k!r}"
    for k in pin_fields:
        if str(req[k]) not in pins:
            return f"{kind} requirement names pin {req[k]!r}, which the model does not have"
    if kind == "resistor_to_ground" and "ohms" not in req and "ohms_min" not in req and "ohms_max" not in req:
        return "resistor_to_ground requirement gives neither ohms nor ohms_min/ohms_max"
    for k in ("min_f", "ohms", "ohms_min", "ohms_max", "max_dist_mm", "tolerance"):
        if k in req and not (isinstance(req[k], (int, float)) and req[k] >= 0):
            return f"{kind} requirement field {k} is {req[k]!r}, not a non-negative number"
    if "ohms_min" in req and "ohms_max" in req and req["ohms_min"] > req["ohms_max"]:
        return f"{kind} requirement has ohms_min > ohms_max"
    return None


def _design_findings(parts: list[dict], models: dict) -> list[Finding]:
    """Mappings the rest of the check would trust silently."""
    from autoeda.checks import pads as padgeo
    f: list[Finding] = []
    seen: dict[str, int] = {}
    for p in parts:
        seen[p["ref"]] = seen.get(p["ref"], 0) + 1
    for ref, n in sorted(seen.items()):
        if n > 1:
            f.append(Finding("error", "design", f"reference {ref} is used by {n} parts", [ref]))
    by_lcsc: dict[str, set] = {}
    by_mpn: dict[str, set] = {}
    for p in parts:
        if p.get("dnp"):
            continue
        if p.get("lcsc") and p.get("mpn"):
            by_lcsc.setdefault(p["lcsc"], set()).add(p["mpn"])
            by_mpn.setdefault(p["mpn"], set()).add(p["lcsc"])
    for lcsc, mpns in sorted(by_lcsc.items()):
        if len(mpns) > 1:
            f.append(Finding("error", "design", f"{lcsc} is given as {len(mpns)} different MPNs: {', '.join(sorted(mpns))}",
                             [p["ref"] for p in parts if p.get("lcsc") == lcsc]))
    for mpn, codes in sorted(by_mpn.items()):
        if len(codes) > 1:
            f.append(Finding("error", "design", f"{mpn} is ordered under {len(codes)} LCSC numbers: "
                                                f"{', '.join(sorted(codes))}", [p["ref"] for p in parts if p.get("mpn") == mpn]))
    for p in parts:
        ref = p["ref"]
        wired, nc = set(p.get("pads", {})), set(p.get("no_connect", []))
        for pad in sorted(wired & nc):
            f.append(Finding("error", "design", f"pad {pad} is both wired ({p['pads'][pad]}) and marked no_connect", [ref]))
        m = models.get(ref)
        fp_pads = padgeo.footprint_pads(p["footprint"]) if p.get("footprint") else None
        if fp_pads is not None:
            for pad in sorted((wired | nc) - fp_pads):
                f.append(Finding("error", "design", f"pad {pad} is in the design but footprint {p['footprint']} "
                                                    f"has no such pad", [ref]))
            if m:
                for pad in sorted(set(m.get("pins", {})) - fp_pads):
                    f.append(Finding("error", "models", f"model {m.get('mpn')} pin {pad} is not a pad of "
                                                        f"{p['footprint']} (model keys are footprint pad numbers)", [ref]))
                for pad in sorted(fp_pads - set(m.get("pins", {})) - wired - nc):
                    f.append(Finding("warning", "models", f"footprint pad {pad} is in neither the model of "
                                                          f"{m.get('mpn')} nor the design", [ref]))
        if not m:
            continue
        if m.get("footprint") and p.get("footprint") and m["footprint"] != p["footprint"]:
            f.append(Finding("warning", "models", f"model {m.get('mpn')} was written for {m['footprint']}, the part "
                                                  f"uses {p['footprint']}: pad numbers may differ", [ref]))
        codes = {c for c in (m.get("lcsc") or [])} | {a.get("lcsc") for a in m.get("alternates", []) if a.get("lcsc")}
        if p.get("lcsc") and codes and p["lcsc"] not in codes and not p.get("dnp"):
            f.append(Finding("warning", "parts", f"{p['lcsc']} is not among the LCSC numbers of model "
                                                 f"{m.get('mpn')} ({', '.join(sorted(codes))})", [ref]))
        for pin, spec in m.get("pins", {}).items():
            if spec.get("type") not in PIN_TYPES:
                f.append(Finding("error", "models", f"model {m.get('mpn')} pin {pin} has unknown type "
                                                    f"{spec.get('type')!r}", [ref]))
        for req in m.get("requires", []):
            why = requirement_problem(m, req)
            if why:
                f.append(Finding("error", "models", f"model {m.get('mpn')}: {why}", [ref], req.get("source")))
    return f


def check(design: dict, catalog: Catalog | None = None, intent: dict | list | None = None) -> list[Finding]:
    """All findings for a design. `intent` is the spec's assertions (autoeda.checks.intent.load);
    when None, `design["intent"]` is used if present."""
    f: list[Finding] = []
    parts = [p for p in design["parts"]]
    placed = [p for p in parts if not p.get("dnp")]
    nets_meta: dict = design.get("nets", {})
    boards = design.get("build", {}).get("boards", PCBA_MIN_BOARDS)
    if boards < PCBA_MIN_BOARDS:
        f.append(Finding("error", "order", f"build.boards is {boards}; JLC assembles at least "
                                           f"{PCBA_MIN_BOARDS} boards per PCBA order"))
        boards = PCBA_MIN_BOARDS
    mount = design.get("board", {}).get("mounting")
    if mount:
        try:
            sp = mounting.spec(mount, design.get("placement", {}).get("edge_clearance_mm", 0.5))
            f.append(Finding("info", "mounting",
                             f"{sp['screw']} mounting holes in the free corners: {sp['hole_mm']} mm unplated, "
                             f"centre {sp['edge_mm']:g} mm from the edges, {sp['keepout_mm']:g} mm head keep-out"))
        except ValueError as e:
            f.append(Finding("error", "mounting", str(e)))
    for severity, message, refs in product.check(design):
        f.append(Finding(severity, "product", message, refs))
    from autoeda.checks import thermal  # imports this module, so not at the top
    for severity, message, refs in thermal.findings(design):
        f.append(Finding(severity, "heat", message, refs))

    def volt(net: str | None) -> float | None:
        return nets_meta.get(net, {}).get("voltage") if net else None

    # net -> list of (ref, pad)
    members: dict[str, list[tuple[str, str]]] = {}
    for p in parts:
        for pad, net in p.get("pads", {}).items():
            members.setdefault(net, []).append((p["ref"], pad))
    by_ref = {p["ref"]: p for p in parts}
    models = {p["ref"]: load_model(p.get("mpn", "")) for p in parts}
    for p in parts:
        issue = configured_resistor(p, models[p["ref"]] or {})
        if issue:
            f.append(Finding("error", "models", issue, [p["ref"]]))
    f += _design_findings(parts, models)
    bad_reqs = {(r, id(q)) for r, m in models.items() if m for q in m.get("requires", [])
                if requirement_problem(m, q)}

    # ---- parts and stock
    extended = set()
    lines = []
    qty: dict[str, int] = {}
    not_costed: list[str] = []
    for p in placed:
        key = p.get("lcsc") or p.get("mpn")
        if not key:
            f.append(Finding("error", "parts", "no LCSC number or MPN; cannot be sourced", [p["ref"]]))
            continue
        if p.get("lcsc"):
            qty[p["lcsc"]] = qty.get(p["lcsc"], 0) + 1
        else:
            not_costed.append(p["ref"])
    if not_costed:
        f.append(Finding("warning", "parts", f"{len(not_costed)} part(s) have an MPN but no LCSC number: stock and "
                                             f"cost not checked, and JLC cannot place them from its own stock",
                         sorted(not_costed)))
    if catalog:
        for lcsc, n in qty.items():
            refs = [p["ref"] for p in placed if p.get("lcsc") == lcsc]
            info = catalog.get(lcsc)
            if info is None:
                f.append(Finding("error", "parts", f"{lcsc} not in the JLC catalogue", refs))
                not_costed += refs
                continue
            if getattr(info, "present", True) is False:
                f.append(Finding("error", "parts", f"{lcsc} is no longer listed by JLC (catalogue entry kept "
                                                   f"as history)", refs))
            line = order_line(info, n, boards)
            lines.append(line)
            if not getattr(line, "priced", True):
                f.append(Finding("warning", "parts", f"{lcsc} has no price in the catalogue: the order total "
                                                     f"leaves it out", refs))
            need = line.buy  # what JLC buys for the order: loss allowance and minimum buys included
            if info.stock < need:
                # Diagnostic routing is barred from release. Only availability
                # can be deferred, never identity, ratings or connectivity.
                study = design.get("routing", {}).get("diagnostic_route") is True
                f.append(Finding("warning" if study else "error", "parts",
                                 f"{lcsc} stock {info.stock} < {need} needed" +
                                 (" (diagnostic only, blocks ordering)" if study else ""), refs))
            elif info.stock < 10 * need:
                f.append(Finding("warning", "parts", f"{lcsc} stock {info.stock} is thin for {need} needed", refs))
            if info.tier == "extended":
                extended.add(lcsc)
            mpn = by_ref[refs[0]].get("mpn")
            if mpn and info.mpn.upper().replace("-G", "") != mpn.upper().replace("-G", "") and \
                    not info.mpn.upper().startswith(mpn.upper()[:8]):
                f.append(Finding("warning", "parts",
                                 f"{lcsc} is {info.mpn} in the catalogue, design says {mpn}", refs))
        if lines:
            s = order_summary(lines, boards, not_costed)
            fee_note = (f", including ${s['extended_fees_usd']:.0f} loading fees for {len(extended)} Extended "
                        f"part(s): {', '.join(sorted(extended))}") if extended else ""
            gaps = ""
            if not s["complete"]:
                gaps = (f" Incomplete (a lower bound): {len(s['unpriced'])} unpriced line(s)"
                        f"{' (' + ', '.join(s['unpriced']) + ')' if s['unpriced'] else ''}, "
                        f"{len(s['not_costed'])} part(s) not costed.")
            src = catalog.source() if hasattr(catalog, "source") else None
            dated = (f" Catalogue copy of {src['file_date']} ({src['age_days']} days old): recheck stock and "
                     f"quote before ordering.") if src else ""
            f.append(Finding("info", "order",
                             f"{boards} boards: parts ${s['total_usd']:.2f} (${s['per_board_usd']:.2f}/board)"
                             f"{fee_note}. Excludes {s['excludes']}.{gaps}{dated}"))

    # ---- models and pin wiring
    for p in placed:
        m = models[p["ref"]]
        if _kind(p) != "other":
            continue
        if m is None:
            if p.get("no_model"):
                f.append(Finding("warning", "models", f"no pin model for {p.get('mpn') or p['footprint']} "
                                                      f"({p['no_model']}); pin checks skipped", [p["ref"]]))
            elif not needs_model(p):
                f.append(Finding("warning", "models",
                                 f"no pin model for {p.get('mpn') or p['footprint']}; pin checks skipped (give the "
                                 f"part \"no_model\": \"<why>\" to record that as a decision)", [p["ref"]]))
            else:
                f.append(Finding("error", "models",
                                 f"no pin model for {p.get('mpn') or p['footprint']}; pin checks cannot run. Write "
                                 f"one (autoeda.library.new_model) or give the part \"no_model\": \"<why none is "
                                 f"needed>\"", [p["ref"]]))
            continue
        if "TODO" in json.dumps(m):
            f.append(Finding("error", "models", f"model for {m['mpn']} still has TODO fields", [p["ref"]]))
            continue
        wired = set(p.get("pads", {}))
        nc = set(p.get("no_connect", []))
        for pin, spec in m["pins"].items():
            if pin not in wired and pin not in nc and not spec.get("optional"):
                f.append(Finding("error", "models", f"pin {pin} ({spec['name']}) is neither wired nor marked no_connect",
                                 [p["ref"]]))
        for pin in wired - set(m["pins"]):
            f.append(Finding("error", "models", f"pad {pin} is wired but the model has no such pin", [p["ref"]]))
        for pin, spec in m["pins"].items():
            if spec.get("review"):
                f.append(Finding("warning", "models",
                                 f"pin {pin} ({spec['name']}) needs human review: {spec.get('note', '')}", [p["ref"]]))

    # ---- power and voltage
    drivers: dict[str, list[str]] = {}
    for p in parts:
        m = models[p["ref"]]
        if not m:
            continue
        for pin, spec in m["pins"].items():
            net = p.get("pads", {}).get(pin)
            if not net:
                continue
            t = spec["type"]
            if t == "power_out":
                drivers.setdefault(net, [])
                if p["ref"] not in drivers[net]:
                    drivers[net].append(p["ref"])
                v = spec.get("voltage")
                if v is not None and volt(net) is not None and not math.isclose(v, volt(net), abs_tol=0.05):
                    f.append(Finding("error", "voltage",
                                     f"{spec['name']} drives {v} V onto {net}, which the design declares {volt(net)} V",
                                     [p["ref"]]))
            if t == "ground" and volt(net) not in (0, 0.0):
                f.append(Finding("error", "power", f"ground pin {spec['name']} on {net}, not a 0 V net", [p["ref"]]))
            if spec.get("max_v") is not None and volt(net) is not None and volt(net) > spec["max_v"]:
                f.append(Finding("error", "voltage",
                                 f"{spec['name']} sees {volt(net)} V on {net}, limit {spec['max_v']} V", [p["ref"]],
                                 m.get("datasheet", {}).get("lcsc")))
    for net, meta in nets_meta.items():
        if meta.get("driven_by"):  # rails fed by discrete parts, e.g. a diode/MOSFET power path
            drivers.setdefault(net, []).append(f"({meta['driven_by']})")
    for p in parts:
        m = models[p["ref"]]
        if not m:
            continue
        for pin, spec in m["pins"].items():
            net = p.get("pads", {}).get(pin)
            if spec["type"] == "power_in" and net and not drivers.get(net):
                f.append(Finding("error", "power", f"{spec['name']} on {net} has no power source", [p["ref"]]))
    for net, refs in drivers.items():
        real = [r for r in refs if not r.startswith("(")]
        if len(real) > 1:
            f.append(Finding("error", "power", f"{net} is driven by more than one source", real))

    for p in placed:
        if _kind(p) != "capacitor":
            continue
        a, b = (p["pads"].get("1"), p["pads"].get("2"))
        if volt(a) is None or volt(b) is None:
            continue
        working = abs(volt(a) - volt(b))
        rating = None
        if catalog and p.get("lcsc") and (info := catalog.get(p["lcsc"])):
            rating = parse(info.attributes.get("Voltage Rating"), "V")
        if rating is None:
            if catalog:
                f.append(Finding("warning", "voltage", "capacitor voltage rating unknown", [p["ref"]]))
        elif rating < CAP_DERATE * working:
            f.append(Finding("error", "voltage",
                             f"rated {rating:g} V but sees {working:g} V; needs >= {CAP_DERATE * working:g} V",
                             [p["ref"]]))

    # ---- datasheet requirements
    from autoeda.checks import pads as padgeo

    def dist(r1: str, pin: str, r2: str, net: str) -> float:
        """Distance from pad `pin` of r1 to r2's pad on `net`, as placed (rotation and side applied);
        0 when either part is not placed yet (the placer enforces it later)."""
        q_pad = next((k for k, v in by_ref[r2].get("pads", {}).items() if v == net), None)
        d, _how = padgeo.pad_distance(by_ref[r1], pin, by_ref[r2], q_pad)
        return 0.0 if d is None else d

    def other_pad_net(part: dict, net: str) -> str | None:
        pads = part.get("pads", {})
        if len(pads) != 2 or net not in pads.values():
            return None
        nets = list(pads.values())
        nets.remove(net)
        return nets[0]

    gnd_nets = {n for n, meta in nets_meta.items() if meta.get("voltage") == 0}
    for p in placed:
        m = models[p["ref"]]
        for req in (m or {}).get("requires", []):
            if (p["ref"], id(req)) in bad_reqs:
                continue  # reported under "models"
            net = p.get("pads", {}).get(req["pin"])
            label = f"{p['ref']} pin {req['pin']} ({m['pins'][req['pin']]['name']})"
            if req["kind"] == "must_float":
                if net:
                    f.append(Finding("error", "requires", f"{label} must be left unconnected; it is on {net}",
                                     [p["ref"]], req.get("source")))
                continue
            if not net:
                continue
            if req["kind"] == "no_pullup":
                ups = [q["ref"] for q in placed if _kind(q) == "resistor"
                       and (o := other_pad_net(q, net)) and (volt(o) or 0) > 0]
                if ups:
                    f.append(Finding("error", "requires", f"{label} must not be pulled up; {', '.join(ups)} does",
                                     [p["ref"], *ups], req.get("source")))
                continue
            if req["kind"] == "resistor_to_net":
                target = p.get("pads", {}).get(req["to_pin"])
                hits = [(q["ref"], parse(q.get("value", "") + "Ω", "Ω")) for q in placed
                        if _kind(q) == "resistor" and other_pad_net(q, net) == target]
                lo, hi = req.get("ohms_min", 0.0), req.get("ohms_max", float("inf"))
                if not any(h[1] and lo <= h[1] <= hi for h in hits):
                    f.append(Finding("error", "requires",
                                     f"{label} needs {lo:g}-{hi:g} ohm to {target}; found {hits or 'none'}",
                                     [p["ref"]], req.get("source")))
                continue
            if req["kind"] == "cap_to_ground":
                caps = []
                for q in placed:
                    if _kind(q) == "capacitor" and other_pad_net(q, net) in gnd_nets:
                        c = parse(q.get("value", "") + ("F" if not q.get("value", "").endswith("F") else ""), "F")
                        caps.append((q["ref"], c or 0.0, dist(p["ref"], req["pin"], q["ref"], net)))
                good = [c for c in caps if c[1] >= req["min_f"] * 0.999]
                near = [c for c in good if c[2] <= req.get("max_dist_mm", 1e9)]
                if not good:
                    f.append(Finding("error", "requires",
                                     f"{label} needs >= {req['min_f'] * 1e6:g} uF to ground; none found",
                                     [p["ref"]], req.get("source")))
                elif not near:
                    best = min(good, key=lambda c: c[2])
                    f.append(Finding("warning", "requires",
                                     f"{label}: nearest suitable capacitor {best[0]} is {best[2]:.1f} mm away "
                                     f"(pad to pad), limit {req['max_dist_mm']} mm", [p["ref"], best[0]],
                                     req.get("source")))
            elif req["kind"] == "resistor_to_ground":
                hits = []
                for q in placed:
                    if _kind(q) == "resistor" and other_pad_net(q, net) in gnd_nets:
                        r = parse(q.get("value", "") + "Ω", "Ω")
                        hits.append((q["ref"], r))
                if "ohms" in req:
                    lo = req["ohms"] * (1 - req.get("tolerance", 0.05))
                    hi = req["ohms"] * (1 + req.get("tolerance", 0.05))
                    want = f"{req['ohms']:g} ohm"
                else:
                    lo, hi = req.get("ohms_min", 0.0), req.get("ohms_max", float("inf"))
                    want = f"{lo:g}-{hi:g} ohm"
                ok = [h for h in hits if h[1] and lo <= h[1] <= hi]
                if req.get("exclusive") and len(hits) != 1:
                    ok = []
                    want = "exactly one " + want
                if not ok:
                    f.append(Finding("error", "requires",
                                     f"{label} needs {want} to ground; found {hits or 'none'}",
                                     [p["ref"]], req.get("source")))
            elif req["kind"] == "same_net":
                other = p.get("pads", {}).get(req["as_pin"])
                if net != other:
                    f.append(Finding(req.get("severity", "error"), "requires",
                                     f"{label} should share a net with pin {req['as_pin']} ({other}); it is on {net}",
                                     [p["ref"]], req.get("source")))

    # ---- LEDs
    def pulled_to(net: str | None) -> float | None:
        """Declared voltage, or the voltage a series resistor ties this net to."""
        if volt(net) is not None:
            return volt(net)
        for q in placed:
            if _kind(q) == "resistor" and net in q.get("pads", {}).values():
                v = volt(other_pad_net(q, net))
                if v is not None:
                    return v
        return None

    for p in placed:
        m = models[p["ref"]]
        if not m or m.get("kind") != "led":
            continue
        pins = {spec["type"]: p["pads"].get(pin) for pin, spec in m["pins"].items()}
        a_net, k_net = pins.get("anode"), pins.get("cathode")
        va, vk = pulled_to(a_net), pulled_to(k_net)
        if va is not None and vk is not None and va <= vk:
            f.append(Finding("error", "led", f"reverse biased: anode on {a_net} ({va} V), "
                                             f"cathode on {k_net} ({vk} V)", [p["ref"]]))
            continue
        series = [q for q in placed if _kind(q) == "resistor" and a_net in q.get("pads", {}).values()]
        if volt(k_net) == 0 and series:
            r = series[0]
            supply = other_pad_net(r, a_net)
            ohms = parse(r.get("value", "") + "Ω", "Ω")
            if volt(supply) is not None and ohms:
                i = (volt(supply) - m["limits"]["vf_v"]) / ohms
                lim = m["limits"]
                sev = "error" if i > lim["if_max_a"] or i <= 0 else (
                    "warning" if i < lim["if_min_visible_a"] else "info")
                f.append(Finding(sev, "led", f"forward current {i * 1e3:.2f} mA "
                                             f"(({volt(supply)} - {lim['vf_v']}) V / {r['value']})",
                                 [p["ref"], r["ref"]]))

    # ---- nets
    for net, mem in members.items():
        refs_on_net = {r for r, _ in mem}
        if len(mem) < 2:
            f.append(Finding("error", "nets", f"{net} connects only one pad", sorted(refs_on_net)))
        if net not in nets_meta and any(models.get(r) and any(
                s["type"] in ("power_in", "power_out") and by_ref[r]["pads"].get(pin) == net
                for pin, s in models[r]["pins"].items()) for r in refs_on_net):
            f.append(Finding("warning", "nets", f"power net {net} has no declared voltage", sorted(refs_on_net)))

    # ---- the spec's own assertions
    from autoeda.checks import intent as intent_mod
    f += intent_mod.check(design, design.get("intent") if intent is None else intent)
    return f


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("design", type=Path)
    ap.add_argument("--no-catalog", action="store_true")
    a = ap.parse_args()
    design = json.loads(a.design.read_text(encoding="utf-8"))
    cat = None if a.no_catalog else Catalog()
    from autoeda.checks import intent as intent_mod
    try:
        assertions, broken = intent_mod.load(a.design, design), None
    except ValueError as e:
        assertions, broken = None, Finding("error", "intent", f"intent assertions unreadable: {e}")
    findings = check(design, cat, assertions) + ([broken] if broken else [])
    out = {
        "errors": sum(x.severity == "error" for x in findings),
        "warnings": sum(x.severity == "warning" for x in findings),
        "findings": [asdict(x) for x in sorted(findings, key=lambda x: ["error", "warning", "info"].index(x.severity))],
    }
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 1 if out["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
