"""DC audit of the paths that carry real current: resistance, voltage drop, loss and heating of
the copper as routed (autoeda.kicad.audit).

For every audited net the source and the loads are worked out from the part models (a pin of type
power_out feeds the net; power_in, passive pins and series parts draw from it), and the copper
between them is solved as a resistor network (autoeda.kicad.audit_net). With one current for the
net, the whole of it is sent to each load in turn: the drop at a load is then the most it can be
whatever the others draw. With a current per load (`{"VSYS": {"L2": 1.6, "U11": 0.5}}`) every load
draws its own at once (superposition), and a drop counts everyone's current through shared copper.
Track temperature rise uses IPC-2221's chart fit, I = k dT^0.44 A^0.725 (A in square mils, k 0.048
outside, 0.024 inside): an old and cautious rule that ignores heat flowing into pads and planes.

Currents, in order of precedence (last wins): `nets[n].load_a`, an average, which leaves the peaks
unverified; a charger's programmed charge current (thermal.charge_a in its model) on its battery
net, and as a lower bound on its input; `nets[n].max_a`; `design.routing.audit.currents_a`; what
the caller passes.
"""

from __future__ import annotations

import itertools
import math

from autoeda.checks.design_check import load_model
from autoeda.kicad import audit_net, audit_sheet, trace_heat
from autoeda.kicad.audit_net import TEMP_COEFF
from autoeda.parts.units import parse


def _ohms(value) -> float | None:
    if value is None:
        return None
    text = str(value).strip()
    if text in ("0", "0R", "0Ω"):
        return 0.0
    try:
        return parse(text.replace("Ω", "").rstrip("R") + "Ω", "Ω")
    except Exception:  # noqa: BLE001 - an unparseable value is simply unknown
        return None


def part_kind(part: dict, model: dict) -> str:
    kind = model.get("kind")
    if kind:
        return kind
    ref = part["ref"].rstrip("0123456789")
    return {"C": "capacitor", "R": "resistor", "L": "inductor", "FB": "ferrite", "TP": "testpoint",
            "J": "connector", "H": "mounting", "D": "diode"}.get(ref, "other")


def currents(design: dict, cfg: dict, given: dict | None) -> dict:
    """{net: {"amps", "from", "peak": bool, ["per_load": {ref: amps}]}}."""
    out: dict[str, dict] = {}
    nets = design.get("nets", {}) or {}
    for n, meta in nets.items():
        if meta.get("load_a") is not None:
            out[n] = {"amps": float(meta["load_a"]), "from": "design.nets.load_a (an average; peaks not given)", "peak": False}
    for p in design.get("parts", []):
        model = load_model(p.get("mpn", "")) or {}
        rule = (model.get("thermal") or {}).get("charge_a")
        if model.get("kind") != "charger" or not rule:
            continue
        amps = p.get("charge_a")
        if amps is None:
            r = _prog_resistor(design, p.get("pads", {}).get(rule["prog_pin"]))
            amps = rule["k"] / r if r else None
        if not amps:
            continue
        pads = p.get("pads", {})
        bat = pads.get((model.get("thermal") or {}).get("battery_pin", ""))
        vin = next((pads.get(num) for num, pin in model.get("pins", {}).items()
                    if pin.get("type") == "power_in" and pads.get(num)), None)
        how = f"{p['ref']} charge current {rule['k']:g} / R(ISET) = {amps:.3f} A"
        if bat:
            out[bat] = {"amps": amps, "from": how, "peak": True}
        if vin and (vin not in out or not out[vin]["peak"]):
            out[vin] = {"amps": amps, "from": how + " (the input carries at least this; its limit may be higher)",
                        "peak": False}
    for n, meta in nets.items():
        if meta.get("max_a") is not None:
            out[n] = {"amps": float(meta["max_a"]), "from": "design.nets.max_a", "peak": True}
    for src, table in (("design.routing.audit.currents_a", cfg.get("currents_a") or {}),
                       ("given to the audit", given or {})):
        for n, a in table.items():
            if isinstance(a, dict):
                out[n] = {"amps": sum(float(v) for v in a.values()), "per_load": {k: float(v) for k, v in a.items()},
                          "from": src + " (per load)", "peak": True}
            else:
                out[n] = {"amps": float(a), "from": src, "peak": True}
    for n, cur in out.items():
        trace_heat.number(cur["amps"], f"current for {n}")
        for ref, value in cur.get("per_load", {}).items():
            trace_heat.number(value, f"current for {n} at {ref}")
    return out


def _prog_resistor(design: dict, net: str | None) -> float | None:
    if not net:
        return None
    ground = {n for n, m in (design.get("nets") or {}).items() if m.get("voltage") == 0} or {"GND"}
    for p in design.get("parts", []):
        nets = set(p.get("pads", {}).values())
        if p["ref"].startswith("R") and net in nets and nets & ground:
            return _ohms(p.get("value"))
    return None


def candidates(design: dict, cfg: dict, amps: dict) -> list[str]:
    """Nets whose DC path is audited: a known current of at least `min_current_a`, or marked as
    carrying current by the design (routing.widen_mm, an outer-only or power net class, paths)."""
    ground = {((design.get("board") or {}).get("stack") or {}).get("ground", "GND"), "GND"}
    nets = {n for n, c in amps.items() if c["amps"] >= cfg["min_current_a"]}
    nets |= set((design.get("routing") or {}).get("widen_mm", {}) or {})
    nets |= set(cfg.get("paths") or {})
    for name, c in (design.get("netclasses") or {}).items():
        if c.get("layers") == "outer" or name.lower() in ("power", "feed"):
            nets |= set(c.get("nets", []))
    return sorted(n for n in nets if n not in ground)


def terminals(design: dict, net: str, cfg: dict, board_refs: set[str]) -> dict:
    """Who feeds the net, who draws from it, who taps it lightly, who only looks at it."""
    override = (cfg.get("paths") or {}).get(net)
    roles = {"sources": [], "sinks": [], "taps": [], "sense": [], "ignored": [], "how": ""}
    carriers = []
    for p in design.get("parts", []):
        pins = [num for num, n in p.get("pads", {}).items() if n == net]
        if not pins or p.get("dnp") or p["ref"] not in board_refs:
            continue
        model = load_model(p.get("mpn", "")) or {}
        kind = part_kind(p, model)
        types = {(model.get("pins", {}).get(num) or {}).get("type") for num in pins}
        if kind in ("capacitor", "testpoint", "mounting"):
            roles["ignored"].append(p["ref"])
            continue
        if kind == "resistor":
            r = _ohms(p.get("value"))
            if r is None or r > 1.0:
                roles["sense"].append(p["ref"])
                continue
            role = "series"
        elif kind in ("inductor", "ferrite", "fuse"):
            role = "series"
        elif "power_out" in types:
            role = "source"
        elif "output" in types:
            role = "driver"
        elif kind == "connector" or p["ref"].startswith("J"):
            role = "connector"
        elif types & {"power_in", "passive", None}:
            role = "sink"
        else:
            roles["sense"].append(p["ref"])
            continue
        carriers.append((p["ref"], role))
    if override:
        roles["sources"] = list(override.get("from", []))
        roles["sinks"] = list(override.get("to", []))
        roles["how"] = "design.routing.audit.paths"
        return roles
    for want, how in (("source", "a power_out pin"), ("driver", "an output pin"), ("connector", "a connector")):
        src = [r for r, role in carriers if role == want]
        if src:
            roles["sources"] = src
            roles["sinks"] = [r for r, _ in carriers if r not in src]
            roles["how"] = f"the source has {how}"
            return roles
    series = [r for r, role in carriers if role == "series"]
    if len(carriers) == 2 or len(series) == 2:
        ends = series if len(series) == 2 else [r for r, _ in carriers]
        roles["sources"], roles["sinks"] = [ends[0]], [ends[1]]
        roles["taps"] = [r for r, _ in carriers if r not in ends]
        roles["how"] = ("the current passes through: from one series part to the other" if len(series) == 2
                        else "two parts carry the current: from one to the other")
        return roles
    roles["sinks"] = [r for r, _ in carriers]
    roles["how"] = "no source found: every pair of parts measured"
    return roles


def ipc_rise(amps: float, width_mm: float, thickness_mm: float, outer: bool) -> float:
    """IPC-2221 temperature rise of a track carrying `amps` (kelvin)."""
    k = 0.048 if outer else 0.024
    area_mil2 = (width_mm / 0.0254) * (thickness_mm / 0.0254)
    if area_mil2 <= 0:
        return math.inf
    return (abs(amps) / (k * area_mil2 ** 0.725)) ** (1 / 0.44)


def ipc_width(amps: float, rise_c: float, thickness_mm: float, outer: bool) -> float:
    """IPC-2221 width (mm) that carries `amps` with a rise of `rise_c`."""
    k = 0.048 if outer else 0.024
    area_mil2 = (abs(amps) / (k * rise_c ** 0.44)) ** (1 / 0.725)
    return area_mil2 / (thickness_mm / 0.0254) * 0.0254


def audit(design: dict, dump: dict, stack, cfg: dict, given: dict | None, find, *, evidence=None, board_hash=None) -> dict:
    """The `power` section of the report; `find(severity, check, message, **fields)` records findings."""
    amps = currents(design, cfg, given)
    if not isinstance(cfg.get("sheet_resistance", True), bool):
        raise ValueError("sheet_resistance must be a boolean")
    if not trace_heat.number(cfg["temp_rise_c"], "temp_rise_c"):
        raise ValueError("temp_rise_c must be positive")
    trace_heat.number(cfg["temp_c"], "temp_c", -100)
    modes = trace_heat.modes_for(design, cfg, amps, find)
    board_refs = {p["ref"] for p in dump["pads"]}
    zone_nets = {z["net"] for z in dump["zones"] if not z.get("rule_area")}
    paths = []
    for net in sorted(set(candidates(design, cfg, amps)) | set(modes)):
        if any(p["net"] == net for p in dump["pads"]):
            paths.append(_net(design, dump, stack, cfg, find, net, amps.get(net), board_refs, net in zone_nets, modes.get(net, {})))
        elif net in modes:
            find("unverified","thermal",f"No board pads for the thermal profile on {net}.",net=net)
    readings = trace_heat.bench(cfg, evidence, board_hash, {p["net"] for p in dump["pads"]}, find)
    return {"currents": amps, "paths": paths, "chains": chains(design, paths),
            "thermal": trace_heat.summary(paths, readings)}


def _net(design, dump, stack, cfg, find, net, cur, board_refs, poured, modes) -> dict:
    roles = terminals(design, net, cfg, board_refs)
    nc = audit_net.build(dump, net, stack, zones=poured)
    voltage = ((design.get("nets") or {}).get(net) or {}).get("voltage")
    per_load = (cur or {}).get("per_load")
    if per_load:
        roles["sinks"] = [r for r in per_load if r not in roles["sources"]]
    entry = {"net": net, "current_a": cur["amps"] if cur else None, "current_from": cur["from"] if cur else None,
             "per_load_a": per_load, "voltage": voltage, "sources": roles["sources"], "loads": roles["sinks"],
             "taps": roles["taps"], "sense_only": roles["sense"], "how": roles["how"], "loads_measured": [],
             "pour_on_net": poured, "return": "ground return not modelled (planes)"}
    if not cur:
        find("unverified", "power", f"{net}: no current known, so drop and heating are not judged "
             "(the copper's resistance is measured)", net=net,
             action=f"give the current {net} must carry in design.routing.audit.currents_a or nets.{net}.max_a")
    elif not cur["peak"]:
        find("unverified", "power", f"{net}: only an average current is known ({cur['amps']:g} A, {cur['from']}); "
             "peaks are not judged", net=net, action=f"add nets.{net}.max_a (the peak) from the power tree")
    pairs = ([(s, k) for s in roles["sources"] for k in roles["sinks"] if s != k] if roles["sources"]
             else list(itertools.combinations(roles["sinks"], 2)))
    for mode, (spec, _) in modes.items():
        if "load" in spec and not any(snk == spec["load"] for _, snk in pairs):
            find("unverified", "thermal", f"{mode} has no path on {net} to {spec['load']}.",
                 net=net, action="Check the profile's load reference against the audit terminals.")
    if not pairs:
        entry["note"] = "fewer than two parts carry this net's current: nothing to measure"
        return entry
    taps = [(roles["sources"][0], t) for t in roles["taps"]] if roles["sources"] else []
    unit = {}                                  # (src, sink) -> Solution at 1 A
    for src, snk in pairs + taps:
        m = {"from": src, "to": snk}
        S, T = nc.part_nodes(src), nc.part_nodes(snk)
        sol = audit_net.solve(nc, S, T, 1.0)
        if sol is None:
            if any(set(S) & c and set(T) & c for c in nc.components(with_zones=True)):
                m.update(status="unverified", note="joined only through a pour, whose resistance is not modelled")
                find("unverified", "power", f"{net}: {src} to {snk} is joined only through a pour; its resistance "
                     "is not modelled", net=net, refs=[src, snk],
                     action="route a track for the path, or judge the pour's drop by hand")
            else:
                m.update(status="failed", note="not joined by copper")
                find("error", "power", f"{net}: {src} and {snk} are not joined by copper", net=net, refs=[src, snk],
                     action="route the missing connection; DRC's unconnected count should show it too")
            entry["loads_measured"].append(m)
            continue
        unit[(src, snk)] = sol
        m["r_mohm"] = round(sol.ohms * 1000, 2)
        m["pour_in_parallel"] = bool(poured and nc.zone_touched(
            {n for e, i in sol.currents if e.kind == "track" and abs(i) > 1e-6 for n in (e.u, e.v)}))
        if (src, snk) in taps:
            m["note"] = "a tap that draws little: resistance only"
        entry["loads_measured"].append(m)
    if not cur:
        return entry
    hot = 1 + TEMP_COEFF * (cfg["temp_c"] - 20)
    measured = {(m["from"], m["to"]): m for m in entry["loads_measured"] if "r_mohm" in m}
    cases = []
    if per_load and roles["sources"]:
        src = roles["sources"][0]
        flow: dict[int, list] = {}
        for k, I_k in per_load.items():
            for e, i in (unit[(src, k)].currents if (src, k) in unit else []):
                flow.setdefault(id(e), [e, 0.0])[1] += i * I_k
        flows = [(e, i) for e, i in flow.values()]
        for k, I_k in per_load.items():
            if (src, k) not in unit:
                continue
            Tk = nc.part_nodes(k)
            volts = max(sum(I_j * unit[(src, j)].volts.get(n, 0.0) for j, I_j in per_load.items() if (src, j) in unit)
                        for n in Tk)
            cases.append((measured[(src, k)], I_k, volts * hot, flows))
        entry["loss_mw"] = round(sum(i * i * (e.ohms or 0.0) for e, i in flows) * hot * 1000, 1)
    else:
        if per_load:
            entry["note"] = "per-load currents need a source; judged with the total to each load in turn"
        I = cur["amps"]
        eligible = [k for k in measured if k in unit and k not in taps]
        reason = ("disabled by design" if not cfg.get("sheet_resistance", True) else
                  "per-load currents" if per_load else
                  "average current only" if not cur["peak"] else
                  "unknown stack depths" if not stack.depth else
                  "pour on net" if poured else None)
        checks = ({k: {"status": "skipped", "reason": reason} for k in eligible}
                  if reason else audit_sheet.compare(nc, eligible))
        for key in eligible:
            m, sheet = measured[key], checks[key]
            track = unit[key].ohms
            m["sheet"] = sheet
            m["track_r_mohm"] = track * 1000
            resistance = track
            if sheet["status"] == "converged":
                resistance = max(track, sheet["r_mohm"] / 1000)
            elif sheet["status"] == "unverified":
                find("unverified", "power", f"{net} {key[0]} to {key[1]}: sheet check unavailable "
                     f"({sheet['reason']}). Retained the track estimate.", net=net, refs=list(key),
                     action="Review the mesh evidence and verify the drop independently.")
            m["resistance_model"] = "sheet" if resistance > track else "track"
            m["r_mohm"] = round(resistance * 1000, 2)
            cases.append((m, I, resistance * hot * I, [(e, i * I) for e, i in unit[key].currents]))
    for m, I, drop, flows in cases:
        if per_load and roles["sources"]:
            m["sheet"] = {"status": "skipped", "reason": "simultaneous loads"}
        limitation = ("Average only, no electrical peak" if not cur["peak"] else
                      "Simultaneous loads" if per_load else
                      "Parallel pour" if m["pour_in_parallel"] else
                      "Unknown layer depths" if not stack.depth else None)
        active = {name: item for name, item in modes.items() if item[0].get("load", m["to"]) == m["to"]}
        _judge(cfg, find, net, voltage, m, I, drop, flows, stack, hot, active, limitation)
    return entry


def _judge(cfg, find, net, voltage, m, I, drop, flows, stack, hot, modes, limitation) -> None:
    """Drop, loss and heating of one load's case, written into its record `m`."""
    outer = {stack.layers[0], stack.layers[-1]}
    src, snk = m["from"], m["to"]
    hot_mohm = drop * 1000 / I if I and "resistance_model" in m else m["r_mohm"] * hot
    m[f"r_mohm_at_{cfg['temp_c']:g}c"] = round(hot_mohm, 2)
    m["amps"] = round(I, 4)
    m["drop_mv"] = round(drop * 1000, 1)
    m["loss_mw"] = round(I * drop * 1000, 1)
    if voltage:
        m["drop_pct"] = round(100 * drop / voltage, 2)
    carrying = [(e, i) for e, i in flows if e.kind == "track" and abs(i) > 1e-9]
    main = [(e, i) for e, i in carrying if abs(i) >= 0.5 * I]
    if main:
        e0 = min(main, key=lambda ei: ei[0].width_mm)[0]
        m.update(narrowest_mm=round(e0.width_mm, 3), narrowest_at=[round(e0.a[0], 3), round(e0.a[1], 3)],
                 narrowest_layer=e0.layer)
    m["inner_layer_mm"] = round(sum(e.length_mm for e, _ in main if e.layer not in outer), 2)
    m["vias_in_path"] = len({e.via for e, i in flows if e.kind == "barrel" and e.via and abs(i) > 0.01 * I})
    pieces = []
    worst_rise = 0.0
    for e, i in carrying:
        th = stack.thickness.get(e.layer, 0.035)
        rise = ipc_rise(i, e.width_mm, th, e.layer in outer)
        worst_rise = max(worst_rise, rise)
        if rise > cfg["temp_rise_c"]:
            pieces.append({"layer": e.layer, "width_mm": round(e.width_mm, 3), "length_mm": round(e.length_mm, 2),
                           "amps": round(abs(i), 3), "rise_c": round(rise, 1),
                           "needs_mm": round(ipc_width(i, cfg["temp_rise_c"], th, e.layer in outer), 3),
                           "at": [round(e.a[0], 3), round(e.a[1], 3)]})
    pieces.sort(key=lambda h: -h["rise_c"] * h["length_mm"])
    m["over_rise"] = pieces[:8]
    m["over_rise_mm"] = round(sum(h["length_mm"] for h in pieces), 2)
    trace_heat.assess(m, I, drop, hot, worst_rise, cfg["temp_rise_c"], modes, limitation)
    # An unresolved cross-check cannot establish a safe path. Keep adverse
    # track-only findings and all per-mode estimates available for review.
    thermal = m["thermal"]
    if thermal["classification"] in ("within_screen", "peak_sensitive"):
        if m["sheet"]["status"] == "unverified":
            thermal.update(classification="unverified", limitation=m["sheet"]["reason"])
        elif not carrying and I > 0:
            thermal.update(classification="unverified", limitation="No resolved track currents")
    trace_heat.finding(find, net, m, max(pieces, key=lambda h: h["rise_c"], default=None))
    limit = (cfg.get("max_drop_v") or {}).get(net)
    strict = limit is not None or "max_drop_pct" in (cfg.get("_given") or set())
    if limit is None and voltage:
        limit = voltage * cfg["max_drop_pct"] / 100
    if limit is None:
        m["status"] = "measured"
        return
    m["drop_limit_mv"] = round(limit * 1000, 1)
    if drop <= limit:
        m["status"] = "passed"
        return
    if m.get("pour_in_parallel"):
        m["status"] = "unverified"
        find("unverified", "power", f"{net}: {m['drop_mv']} mV from {src} to {snk} at {I:g} A on the tracks alone, over "
             f"{limit * 1000:.0f} mV; a pour in parallel lowers it by an amount not modelled", net=net, refs=[src, snk],
             measured=m["drop_mv"], limit=round(limit * 1000, 1),
             action="widen the tracks, or check the pour's share by hand")
        return
    m["status"] = "failed" if strict else "warning"
    find("error" if strict else "warning", "power",
         f"{net}: {m['drop_mv']} mV drop from {src} to {snk} at {I:g} A ({m['r_mohm'] * hot:.1f} milliohm at "
         f"{cfg['temp_c']:g} C), over {limit * 1000:.0f} mV"
         + ("" if strict else f" (the audit's default {cfg['max_drop_pct']:g} % of {voltage:g} V)"),
         net=net, refs=[src, snk], measured=m["drop_mv"], limit=round(limit * 1000, 1),
         action=f"widen {net} or move it to outer copper; set design.routing.audit.max_drop_v if the circuit "
                "tolerates more")


def chains(design: dict, paths: list[dict]) -> list[dict]:
    """Nets joined end to end through series parts (a sense resistor, a link, a ferrite): the
    path's total, from each net's worst measured resistance and the parts' own (value or model DCR)."""
    worst = {p["net"]: max((m.get("r_mohm") or 0.0 for m in p["loads_measured"] if m["to"] not in p["taps"]), default=0.0)
             for p in paths}
    links = []
    for p in design.get("parts", []):
        model = load_model(p.get("mpn", "")) or {}
        kind = part_kind(p, model)
        nets = sorted(set(p.get("pads", {}).values()))
        if len(nets) != 2 or not all(n in worst for n in nets):
            continue
        if kind == "resistor":
            r = _ohms(p.get("value"))
            if r is None or r > 1.0:
                continue
        elif kind in ("inductor", "ferrite", "fuse"):
            r = (model.get("limits") or {}).get("dcr_ohm")
        else:
            continue
        links.append((p["ref"], nets, r))
    groups: list[tuple[set, list]] = []
    for ref, nets, r in links:
        merged = (set(nets), [(ref, r)])
        for g in [g for g in groups if g[0] & set(nets)]:
            merged[0].update(g[0])
            merged[1].extend(g[1])
            groups.remove(g)
        groups.append(merged)
    out = []
    for nets, parts in groups:
        copper = sum(worst[n] for n in nets)
        known = [r for _, r in parts if r is not None]
        out.append({"nets": sorted(nets), "parts_mohm": {ref: (round(r * 1000, 2) if r is not None else None) for ref, r in parts},
                    "copper_mohm": round(copper, 2), "total_mohm": round(copper + sum(known) * 1000, 2),
                    "complete": len(known) == len(parts),
                    "note": "at 20 C; upper bound: each net's worst load path; a part with no known resistance counts 0"})
    return out
