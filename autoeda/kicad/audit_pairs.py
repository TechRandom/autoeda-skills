"""Fast signals as routed: pair spacing, impedance, skew, stubs, layer changes and the plane under
each track (autoeda.kicad.audit). Also switch nodes of converters.

The general router handles independent nets. Declared channels can use a dedicated paired
pass before it. A nominal width estimate alone cannot verify either route.
This module checks what came out: it walks each pair's trunk (the shortest copper path between the
two parts farthest apart on it), samples both halves every `sample_mm`, finds the partner trunk's
nearest track on the same layer, and computes the impedance there with the actual width and gap.
The farthest-parts guess cannot tell a connector's orientations apart or follow a switch: declared
channels (autoeda.kicad.channels, under "channels") measure named contacts along a named path, and
a pair they cover is marked `superseded_by`. Outer layers over
a plane use IPC-2141 microstrip (autoeda.checks.impedance); anything else is reported as
unverified, never estimated.
"""

from __future__ import annotations

import math
import re

from autoeda.checks import impedance
from autoeda.kicad import audit_net
from autoeda.kicad.audit_geom import Region, dist, seg_dist

C_MM_PER_PS = 0.299792458
MIN_STUB_MM = 0.25         # shorter branches that lead to no pad are overlaps, not stubs


def partner(net: str, nets) -> str | None:
    """The other half of a differential pair by name: USB_DP/USB_DN, X_P/X_N, D+/D-."""
    rules = [(r"DP$", "DN"), (r"DN$", "DP"), (r"_P$", "_N"), (r"_N$", "_P"), (r"\+$", "-"), (r"-$", "+"),
             (r"P$", "N"), (r"N$", "P")]
    for pat, rep in rules:
        if re.search(pat, net):
            other = re.sub(pat, rep, net)
            if other in nets and other != net:
                return other
    return None


def fast_nets(design: dict, cfg: dict) -> dict[str, dict]:
    """{net: its net class (with pair_ohm)} for every net that has an impedance or is listed as fast."""
    out = {}
    for name, c in (design.get("netclasses") or {}).items():
        if c.get("pair_ohm"):
            for n in c.get("nets", []):
                out[n] = {**c, "class": name}
    for n in cfg.get("fast") or []:
        out.setdefault(n, {"class": None})
    return out


def references(design: dict, dump: dict, stack) -> dict:
    """For each copper layer: the nearest layer that carries a pour (the return path's plane), its
    net and distance, and whether a bare signal layer lies closer."""
    pours: dict[str, set] = {}
    for z in dump["zones"]:
        if not z.get("rule_area"):
            for layer, fills in z.get("fills", {}).items():
                if fills:
                    pours.setdefault(layer, set()).add(z["net"])
    planes = set((design.get("board") or {}).get("planes") or [])
    out = {}
    for L in stack.layers:
        others = [o for o in stack.layers if o != L]
        if stack.depth:
            key = lambda o: abs(stack.depth[o] - stack.depth[L])
        else:
            key = lambda o: abs(stack.layers.index(o) - stack.layers.index(L))
        ref = sorted((o for o in others if o in pours), key=key)
        nearest = min(others, key=key) if others else None
        entry = {"plane_layer": ref[0] if ref else None, "plane_nets": sorted(pours.get(ref[0], [])) if ref else [],
                 "full_plane": bool(ref) and ref[0] in planes,
                 "distance_mm": round(key(ref[0]), 4) if ref and stack.depth else None,
                 "nearest_copper": nearest,
                 "nearest_mm": round(key(nearest), 4) if nearest and stack.depth else None}
        entry["signal_closer"] = bool(nearest and ref and nearest != ref[0] and nearest not in pours)
        out[L] = entry
    return out


def _fills(dump: dict) -> dict[tuple[str, str], Region]:
    raw: dict[tuple[str, str], list] = {}
    for z in dump["zones"]:
        if not z.get("rule_area"):
            for layer, fills in z.get("fills", {}).items():
                raw.setdefault((z["net"], layer), []).extend(fills)
    return {k: Region(v) for k, v in raw.items()}


def _samples(e, step: float):
    n = max(1, int(math.ceil(e.length_mm / step)))
    for k in range(n):
        s = (k + 0.5) / n
        yield (e.a[0] + (e.b[0] - e.a[0]) * s, e.a[1] + (e.b[1] - e.a[1]) * s), e.length_mm / n


def _eff_er(stack_name: str | None, layer: str, outer: bool, w: float) -> float | None:
    s = impedance.STACKS.get(stack_name or "")
    if not s:
        return None
    er, h = s["er"], s["h_mm"]
    if outer:
        return (er + 1) / 2 + (er - 1) / 2 / math.sqrt(1 + 12 * h / max(w, 1e-3))
    return er


def audit(design: dict, dump: dict, stack, cfg: dict, find) -> dict:
    fast = fast_nets(design, cfg)
    board_nets = {p["net"] for p in dump["pads"]} | {t["net"] for t in dump["tracks"]}
    refs_by_layer = references(design, dump, stack)
    fills = _fills(dump)
    outer = {stack.layers[0], stack.layers[-1]}
    stack_name = stack.name if stack.name in impedance.STACKS else None
    h = impedance.STACKS[stack_name]["h_mm"] if stack_name else 0.1
    couple_max = cfg.get("coupled_gap_mm") or 5 * h
    done, pairs = set(), []
    for net, cls in sorted(fast.items()):
        if net in done or net not in board_nets:
            continue
        other = partner(net, fast.keys() & board_nets)
        if not other:
            find("warning", "pairs", f"{net} is in an impedance class but has no partner by name: checked as a single track",
                 net=net)
            continue
        done |= {net, other}
        p, n = sorted([net, other], key=lambda x: (not re.search(r"(DP|_P|\+|P)$", x), x))
        pairs.append(_pair(design, dump, stack, cfg, find, p, n, cls, refs_by_layer, fills, outer, stack_name, couple_max))
    from autoeda.kicad import channels as channels_mod
    chans = channels_mod.measure(design, dump, stack, cfg, find, refs_by_layer, fills, couple_max)
    covered: dict[str, list] = {}
    for c in chans:
        for leg in c["legs"]:
            for n in leg.get("nets") or []:
                if c["name"] not in covered.setdefault(n, []):
                    covered[n].append(c["name"])
    for pr in pairs:
        names = sorted({x for n in pr["pair"] for x in covered.get(n, [])})
        if names:
            pr["superseded_by"] = names     # the channel measures named contacts and the declared path
    extra = {}
    if chans and "return_vias_mm" in design["routing"]:
        from autoeda.kicad.pair_returns import measure
        returns = extra["returns"] = measure(design, dump, fills)
        if returns["sites"]:
            find("unverified", "returns", f"{returns['missing']} of {len(returns['sites'])} signal vias lack "
                 "a nearby ground stitch. Proximity alone cannot verify the return path.",
                 action="Inspect reference changes, via clearances and ground continuity.")
    return {**extra, "layers": refs_by_layer, "coupled_gap_mm": round(couple_max, 4), "pairs": pairs, "channels": chans,
            "switch_nodes": switch_nodes(design, dump, stack, cfg, find, outer)}


def _ends(nc, nc_other) -> tuple[str, str] | None:
    """The two parts on both nets that lie farthest apart along the first net's copper."""
    refs = sorted({k[0] for k in nc.pad_nodes} & {k[0] for k in nc_other.pad_nodes})
    if len(refs) < 2:
        refs = sorted({k[0] for k in nc.pad_nodes})
    best = None
    for i, a in enumerate(refs):
        for b in refs[i + 1:]:
            sp = audit_net.shortest(nc, nc.part_nodes(a), nc.part_nodes(b))
            if sp and (best is None or sp[0] > best[0]):
                best = (sp[0], a, b)
    return (best[1], best[2]) if best else None


def _pair(design, dump, stack, cfg, find, p, n, cls, refs_by_layer, fills, outer, stack_name, couple_max) -> dict:
    ncp, ncn = audit_net.build(dump, p, stack, zones=False), audit_net.build(dump, n, stack, zones=False)
    entry = {"pair": [p, n], "class": cls.get("class"), "target_ohm": cls.get("pair_ohm")}
    ends = _ends(ncp, ncn)
    if not ends:
        find("unverified", "pairs", f"{p}/{n}: no two parts on the pair are joined by copper; nothing measured",
             net=p, action="route the pair first")
        entry["status"] = "unverified"
        return entry
    a, b = ends
    entry["between"] = [a, b]
    trunks = {}
    for net, nc in ((p, ncp), (n, ncn)):
        sp = audit_net.shortest(nc, nc.part_nodes(a), nc.part_nodes(b))
        if sp is None:
            find("error", "pairs", f"{net}: {a} and {b} are not joined by copper", net=net, refs=[a, b],
                 action="route the connection")
            entry["status"] = "failed"
            return entry
        trunks[net] = sp
    tracks_on = {}
    report = {}
    for net, nc in ((p, ncp), (n, ncn)):
        length, path = trunks[net]
        on = [e for e in path if e.kind == "track" and e.length_mm > 0]
        tracks_on[net] = on
        per_layer: dict[str, float] = {}
        for e in on:
            per_layer[e.layer] = per_layer.get(e.layer, 0.0) + e.length_mm
        delay = 0.0
        for e in on:
            er = _eff_er(stack_name, e.layer, e.layer in outer, e.width_mm)
            delay += e.length_mm * math.sqrt(er if er else 4.0) / C_MM_PER_PS
        vias = []
        seq = []
        for e in path:
            if e.kind == "track" and e.length_mm > 0 and (not seq or seq[-1] != e.layer):
                seq.append(e.layer)
            if e.kind == "barrel" and e.via and e.via not in vias:
                vias.append(e.via)
        stubs = _stubs(nc, path)
        report[net] = {"length_mm": round(length, 3), "delay_ps": round(delay, 1),
                       "per_layer_mm": {k: round(v, 3) for k, v in per_layer.items()},
                       "layers": seq, "vias": len(vias), "stubs": stubs,
                       "via_stub_mm": _via_stubs(nc, path, stack),
                       "min_width_mm": round(min((e.width_mm for e in on), default=0.0), 3)}
    entry["nets"] = report
    skew = abs(report[p]["length_mm"] - report[n]["length_mm"])
    entry["skew_mm"] = round(skew, 3)
    entry["skew_ps"] = round(abs(report[p]["delay_ps"] - report[n]["delay_ps"]), 1)
    if skew > cfg["max_skew_mm"]:
        find("warning", "pairs", f"{p}/{n}: the two halves differ by {skew:.2f} mm ({entry['skew_ps']} ps) between {a} and {b}, "
             f"over {cfg['max_skew_mm']:g} mm", net=p, refs=[a, b], measured=round(skew, 3), limit=cfg["max_skew_mm"],
             action="add length to the shorter half near the end where they part, or reroute the pair together")
    if report[p]["vias"] != report[n]["vias"] or report[p]["layers"] != report[n]["layers"]:
        find("warning", "pairs", f"{p}/{n}: the halves change layers differently ({report[p]['layers']} with "
             f"{report[p]['vias']} vias, {report[n]['layers']} with {report[n]['vias']})", net=p,
             action="route both halves through the same layers, with their vias side by side")
    for net in (p, n):
        for s in report[net]["stubs"]:
            if s["length_mm"] > cfg["max_stub_mm"]:
                find("warning", "pairs", f"{net}: a {s['length_mm']} mm branch off the {a}-{b} path"
                     + (f" to {', '.join(s['to'])}" if s["to"] else " that ends in nothing"),
                     net=net, at_mm=s["at"], measured=s["length_mm"], limit=cfg["max_stub_mm"],
                     action="route through the part on the branch instead of to it, or move it onto the path")
    # coupling and impedance along both halves, each against the other's trunk tracks
    step = cfg["sample_mm"]
    target, tol = cls.get("pair_ohm"), cfg["pair_tolerance"]
    total = coupled = out_band = unmodelled = no_mate = 0.0
    gaps, coupled_gaps, worst_z, unmodelled_layers = [], [], None, set()
    no_plane = {p: 0.0, n: 0.0}
    no_plane_at = {p: None, n: None}
    per_net = {}
    for net, mate in ((p, n), (n, p)):
        others = tracks_on[mate]
        t_net = c_net = 0.0
        for e in tracks_on[net]:
            mates = [t for t in others if t.layer == e.layer]
            ref = refs_by_layer.get(e.layer, {})
            plane = None
            if ref.get("plane_layer"):
                regs = [fills.get((net_, ref["plane_layer"])) for net_ in ref["plane_nets"]]
                plane = [r for r in regs if r]
            for pt, piece in _samples(e, step):
                total += piece
                t_net += piece
                best = math.inf
                for t in mates:
                    g = seg_dist(pt, t.a, t.b) - (e.width_mm + t.width_mm) / 2
                    best = min(best, g)
                if best == math.inf:
                    no_mate += piece
                else:
                    gaps.append(best)
                is_coupled = best <= couple_max
                if is_coupled:
                    coupled += piece
                    c_net += piece
                    coupled_gaps.append(best)
                if plane is not None and not any(r.contains(pt) for r in plane):
                    no_plane[net] += piece
                    no_plane_at[net] = no_plane_at[net] or [round(pt[0], 3), round(pt[1], 3)]
                if not target:
                    continue
                if e.layer in outer and stack_name and ref.get("plane_layer"):
                    z = impedance.pair(e.width_mm, max(best, 0.0), stack_name) if is_coupled else 2 * impedance.microstrip(e.width_mm, stack_name)
                    if abs(z - target) > target * tol:
                        out_band += piece
                        if worst_z is None or abs(z - target) > abs(worst_z[0] - target):
                            worst_z = (z, [round(pt[0], 3), round(pt[1], 3)], e.layer, e.width_mm, best if is_coupled else None)
                else:
                    unmodelled += piece
                    unmodelled_layers.add(e.layer)
        per_net[net] = {"sampled_mm": round(t_net, 2), "coupled_mm": round(c_net, 2),
                        "no_plane_under_mm": round(no_plane[net], 2)}

    def _stats(xs):
        xs = sorted(xs)
        return {"min": round(xs[0], 4), "median": round(xs[len(xs) // 2], 4), "max": round(xs[-1], 4)} if xs else None

    # totals over both halves; gap_mm covers every sample with a partner track on its layer
    entry.update({"sampled_mm": round(total, 2), "coupled_mm": round(coupled, 2),
                  "coupled_fraction": round(coupled / total, 3) if total else None,
                  "gap_mm": _stats(gaps), "coupled_gap_stats_mm": _stats(coupled_gaps),
                  "no_mate_on_layer_mm": round(no_mate, 2), "per_net": per_net,
                  "out_of_band_mm": round(out_band, 2), "impedance_unmodelled_mm": round(unmodelled, 2),
                  "no_plane_under_mm": round(sum(no_plane.values()), 2)})
    if worst_z:
        entry["worst_ohm"] = {"ohm": round(worst_z[0], 1), "at": worst_z[1], "layer": worst_z[2],
                              "width_mm": worst_z[3], "gap_mm": None if worst_z[4] is None else round(worst_z[4], 4)}
    if out_band > cfg["max_stub_mm"]:
        find("warning", "pairs", f"{p}/{n}: {out_band:.1f} mm of {total:.1f} mm outside {target:g} ohm +-{tol * 100:.0f} %; "
             f"worst {worst_z[0]:.0f} ohm on {worst_z[2]} ({worst_z[3]} mm wide)", net=p, layer=worst_z[2], at_mm=worst_z[1],
             measured=round(worst_z[0], 1), limit=target,
             action="route the halves together at the class gap, or change the class width for this layer")
    if unmodelled > 0 and target:
        why = "; ".join(f"{L}: plane {refs_by_layer[L]['plane_layer']} ({'/'.join(refs_by_layer[L]['plane_nets'])}) "
                        f"{refs_by_layer[L]['distance_mm']} mm away" + (f", signal layer {refs_by_layer[L]['nearest_copper']} "
                        f"{refs_by_layer[L]['nearest_mm']} mm away" if refs_by_layer[L]["signal_closer"] else "")
                        for L in sorted(unmodelled_layers) if L in refs_by_layer)
        find("unverified", "pairs", f"{p}/{n}: {unmodelled:.1f} mm on {', '.join(sorted(unmodelled_layers))}, where no "
             f"impedance model applies (inner layer or no plane beside it; {why}); not judged", net=p,
             action="keep fast pairs on outer layers over a plane, or check those layers in the fabricator's calculator")
    for net in (p, n):
        if no_plane[net] > step:
            find("warning", "pairs", f"{net}: {no_plane[net]:.2f} mm runs over a gap in its reference plane (via "
                 "clearances included; see signals.channels for which are splits)", net=net, at_mm=no_plane_at[net],
                 action="move the track off the gap or fill the plane under it")
    _ref_changes(design, dump, stack, find, p, trunks[p][1], refs_by_layer, entry)
    entry["status"] = "measured"
    return entry


def _stubs(nc, path) -> list[dict]:
    on = {id(e) for e in path}
    branch = [e for e in nc.edges if e.kind == "track" and e.length_mm > 0 and id(e) not in on]
    if not branch:
        return []
    uf = audit_net._UnionFind(len(nc.nodes))
    zero = [e for e in nc.edges if e.kind != "zone" and not (e.kind == "track" and e.length_mm > 0) and id(e) not in on]
    for e in branch + zero:
        uf.union(e.u, e.v)
    on_nodes = {x for e in path for x in (e.u, e.v)}
    path_nodes = {uf.find(x) for x in on_nodes}
    groups: dict[int, list] = {}
    for e in branch:
        groups.setdefault(uf.find(e.u), []).append(e)
    pad_of = nc.pad_names()
    out = []
    for root, es in groups.items():
        nodes = {x for e in es for x in (e.u, e.v)}
        # pads the branch reaches, not the path's own pads it starts from
        on_pads = {pad_of[x] for x in on_nodes if x in pad_of}
        to = sorted(({pad_of[x] for x in nodes if x in pad_of} | {pad_of[x] for x in range(len(nc.nodes))
                                                                 if x in pad_of and uf.find(x) == root}) - on_pads)
        length = sum(e.length_mm for e in es)
        if length < MIN_STUB_MM and not to:
            continue           # slivers where the router's pieces overlap at a bend
        out.append({"length_mm": round(length, 3), "to": to,
                    "joins_path": root in path_nodes, "at": [round(es[0].a[0], 3), round(es[0].a[1], 3)]})
    return sorted(out, key=lambda s: -s["length_mm"])


def _via_stubs(nc, path, stack) -> float | None:
    """Longest unused barrel of a via on the path: the part beyond the layers the path uses there."""
    if not stack.depth:
        return None
    worst = 0.0
    for vid, layers in nc.via_nodes.items():
        used = set()
        for e in path:
            if e.kind == "track":
                for lay, node in layers.items():
                    if node in (e.u, e.v):
                        used.add(lay)
        if len(used) < 2 and not any(e.kind == "barrel" and e.via == vid for e in path):
            continue
        ds = [stack.depth[l] for l in used] or [0.0]
        span = [stack.depth[l] for l in layers]
        worst = max(worst, (max(span) - max(ds)) if span else 0.0, (min(ds) - min(span)) if span else 0.0)
    return round(worst, 3)


def _ref_changes(design, dump, stack, find, net, path, refs_by_layer, entry) -> None:
    """Where the signal changes layers, the return current changes planes; if the planes are of
    different nets it has to cross through a capacitor: report the nearest one."""
    changes = []
    prev = None
    for e in path:
        if e.kind != "track" or e.length_mm <= 0:
            continue
        if prev and prev.layer != e.layer:
            r0, r1 = refs_by_layer.get(prev.layer, {}), refs_by_layer.get(e.layer, {})
            n0, n1 = set(r0.get("plane_nets", [])), set(r1.get("plane_nets", []))
            at = [round(e.a[0], 3), round(e.a[1], 3)]
            item = {"at": at, "from": prev.layer, "to": e.layer, "planes": [sorted(n0), sorted(n1)]}
            if n0 and n1 and not (n0 & n1):
                cap = _nearest_bridge(design, dump, at, n0, n1)
                item["bridge"] = cap
                find("warning", "pairs", f"{net}: changes from {prev.layer} (over {'/'.join(sorted(n0))}) to {e.layer} "
                     f"(over {'/'.join(sorted(n1))}) at {at}: the return current must cross between planes"
                     + (f" through {cap['ref']}, {cap['mm']} mm away" if cap else ", and no capacitor joins them"),
                     net=net, at_mm=at, action="keep the pair on layers over the same plane, or put a ground via / "
                                               "decoupling capacitor next to the layer change")
            changes.append(item)
        prev = e
    entry["layer_changes"] = changes


def _nearest_bridge(design, dump, at, n0, n1) -> dict | None:
    best = None
    byref: dict[str, list] = {}
    for p in dump["pads"]:
        byref.setdefault(p["ref"], []).append(p)
    for ref, pads in byref.items():
        nets = {p["net"] for p in pads}
        if not ref.startswith("C") or not (nets & n0 and nets & n1):
            continue
        d = min(dist(at, p["at"]) for p in pads)
        if best is None or d < best["mm"]:
            best = {"ref": ref, "mm": round(d, 2)}
    return best


def switch_nodes(design, dump, stack, cfg, find, outer) -> list[dict]:
    """Converter switch nodes (a coil pin and an IC pin named SW, LX or PH on one net): short,
    on the outer layer, no vias."""
    from autoeda.checks.design_check import load_model
    from autoeda.kicad.audit_power import part_kind
    out = []
    pins_by_net: dict[str, list] = {}
    for p in design.get("parts", []):
        model = load_model(p.get("mpn", "")) or {}
        kind = part_kind(p, model)
        for num, net in p.get("pads", {}).items():
            name = ((model.get("pins") or {}).get(num) or {}).get("name", "")
            pins_by_net.setdefault(net, []).append((p["ref"], num, kind, name))
    for net, pins in sorted(pins_by_net.items()):
        coil = [r for r, _, k, _ in pins if k == "inductor"]
        switch = [f"{r}.{num}" for r, num, k, name in pins if k != "inductor" and re.match(r"^(SW|LX|PH)\d*$", name or "")]
        if not coil or not switch:
            continue
        tracks = [t for t in dump["tracks"] if t["net"] == net]
        vias = [v for v in dump["vias"] if v["net"] == net]
        length = sum(audit_net.track_length(t) for t in tracks)
        layers = sorted({t["layer"] for t in tracks})
        entry = {"net": net, "pins": switch, "coil": coil, "track_mm": round(length, 2), "layers": layers,
                 "vias": len(vias), "min_width_mm": round(min((t["w"] for t in tracks), default=0.0), 3)}
        out.append(entry)
        if length > cfg["switch_max_mm"] or vias or any(l not in outer for l in layers):
            find("warning", "switch_node", f"{net} (switch node of {', '.join(switch)} and {', '.join(coil)}): "
                 f"{length:.1f} mm of track on {', '.join(layers) or 'no layer'}, {len(vias)} vias; a switch node "
                 f"should be short (under {cfg['switch_max_mm']:g} mm), on the outer layer and without vias", net=net,
                 measured=round(length, 2), limit=cfg["switch_max_mm"],
                 action="move the coil against the converter's switch pin")
    return out
