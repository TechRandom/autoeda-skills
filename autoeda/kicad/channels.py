"""Declared differential channels as routed: pad-centre lengths of both conductors, leg by leg,
for each plug orientation and each mode of a switch (autoeda.kicad.audit_pairs calls this).

The per-net pair audit guesses a pair's ends (the two parts farthest apart) and measures one
shortest path per net. On a connector with two contact rows, a switch and a clamp that guess can
mix contacts of the two orientations and skip the clamp. A channel says what to measure instead
(design["routing"]["channels"], see docs/channels.md):

    {"name": "storage", "speed_mbps": 480,
     "orientations": {"A": ["J1.A6", "J1.A7"], "B": ["J1.B6", "J1.B7"]},
     "legs": [{"nets": ["USB_DP", "USB_DN"], "to": ["U2.8", "U2.7"],
               "through": [["U3.1", "U3.3"], ["U3.6", "U3.4"]]},
              {"nets": ["SD_DP", "SD_DN"], "from": ["U2.3", "U2.4"], "to": ["U4.15", "U4.16"]}],
     "max_skew_mm": 1.25, "gap_mm": 0.2, "width_mm": 0.16}

Every pair is [plus, minus]; "through" is [[plus in, minus in], [plus out, minus out]], the
clamp's pads on each side (the shape placement, the pair router and SI use). The first leg starts
at the orientation's contacts, the others at their "from" pads. Each switch mode is its own channel.

Measurement convention: centreline copper from pad centre to pad centre, including the jog from a
pad's centre to where a track leaves it, and the traversed part of every via or plated-hole barrel
(from the stack's layer depths). Package transit (connector contact, switch, clamp, die), cable and
losses are excluded. Lengths are geometry, not delay: equal lengths on different layers are not
equal delays. Nothing here solves fields or judges impedance.
"""

from __future__ import annotations

import heapq
import math

from autoeda.kicad import audit_net, audit_pairs
from autoeda.kicad.audit_geom import Region, dist, seg_dist

POL = ("plus", "minus")
GAP_TOL_FRAC = 0.1        # a sample is "at the gap" within 10 % (or 0.02 mm) of the declared gap
GAP_TOL_MIN_MM = 0.02
VOID_JOIN_MM = 0.06       # void samples closer than this along the path form one void
DEFAULT_PLANE_CLEARANCE_MM = 0.3
MAX_RUNS = 5              # uncoupled runs and voids listed per conductor

NOTE = ("pad-centre centreline lengths including traversed via and plated-hole barrels; package transit, "
        "contacts, cable and losses excluded; geometry only, not delay or impedance")


def specs(design: dict) -> list[dict]:
    return list(((design.get("routing") or {}).get("channels")) or [])


def protected_digest(design, dump):
    """Hash physical channel items and locked ground vias, ignoring import IDs and order."""
    import hashlib
    import json
    ground = design.get("board", {}).get("stack", {}).get("ground", "GND")
    nets = {n for ch in specs(design) if ch.get("route", True) for leg in ch["legs"] for n in leg["nets"]}
    records = []
    for group in ("tracks", "vias"):
        for item in dump[group]:
            if item["net"] in nets or (group == "vias" and item["net"] == ground and item.get("locked")):
                records.append(json.dumps({k:v for k,v in item.items() if k != "id"}, sort_keys=True))
    return hashlib.sha256("\n".join(sorted(records)).encode()).hexdigest()


def routed_report(design, pcb):
    """Measure just the required pairs after the dedicated pass, before other nets exist."""
    from autoeda.kicad import audit
    selected = [c | {"name": c.get("name") or f"channel{i}"} for i, c in enumerate(specs(design), 1)
                if c.get("route", True)]
    target = design | {"routing": design["routing"] | {"channels": selected}}
    try:
        dump = audit.kicad_dump(pcb)
        stack = audit.stack_for(target, dump["copper_layers"])
        signals = audit_pairs.audit(target, dump, stack, audit.settings(target), lambda *a, **kw: None)
        results = signals["channels"]
    except (audit.AuditToolError, ValueError, OSError) as exc:
        return {"status": "unverified", "problems": [str(exc)], "channels": []}
    problems = [p for c in results for p in c["failures"] + c["unverified"]]
    expected = sum(len(c.get("orientations") or {}) or 1 for c in selected)
    if len(results) != expected:
        problems.append("Incomplete channel measurements")
    status = "failed" if any(c["failures"] for c in results) else "unverified" if problems else "passed"
    return {"status": status, "problems": problems, "channels": results,
            "protected_sha256": protected_digest(target, dump),
            **({"returns": signals["returns"]} if "returns" in signals else {})}


def measure(design: dict, dump: dict, stack, cfg: dict, find, refs_by_layer: dict, fills: dict,
            couple_max: float) -> list[dict]:
    """One entry per declared channel and orientation."""
    out = []
    ctx = _Context(design, dump, stack, cfg, refs_by_layer, fills, couple_max)
    for index, spec in enumerate(specs(design), 1):
        if not spec.get("name"):
            spec = spec | {"name": f"channel{index}"}
        oris = spec.get("orientations") or {}
        if not oris and spec.get("legs") and spec["legs"][0].get("from"):
            oris = {"default": spec["legs"][0]["from"]}
        if not oris:
            entry = _blank(spec, None)
            entry["unverified"].append("no orientations: nothing to start the first leg from")
            _finish(entry, find)
            out.append(entry)
            continue
        for ori, contacts in oris.items():
            entry = _channel(ctx, spec, ori, contacts)
            _finish(entry, find)
            out.append(entry)
    return out


# ---- per channel ---------------------------------------------------------------------------------

class _Context:
    def __init__(self, design, dump, stack, cfg, refs_by_layer, fills, couple_max):
        self.design, self.dump, self.stack, self.cfg = design, dump, stack, cfg
        self.refs, self.fills, self.couple_max = refs_by_layer, fills, couple_max
        self.nets: dict[str, _Net] = {}
        clr = (design.get("routing") or {}).get("plane_clearance_mm")
        self.plane_clearance = float(clr) if clr else DEFAULT_PLANE_CLEARANCE_MM
        self.holes = [(tuple(v["at"]), v["d"] / 2, v["top"], v["bottom"], f"via {v['net']}") for v in dump["vias"]]
        for p in dump["pads"]:
            if p.get("hole"):
                r = _pad_radius(p)
                self.holes.append((tuple(p["at"]), r, None, None, f"{p['ref']}.{p['num']}"))

    def net(self, name: str) -> "_Net":
        if name not in self.nets:
            self.nets[name] = _Net(self.dump, name, self.stack)
        return self.nets[name]

    def pad_net(self, name: str) -> list[str]:
        ref, _, num = name.partition(".")
        return sorted({p["net"] for p in self.dump["pads"] if p["ref"] == ref and p["num"] == num})


def _pad_radius(p) -> float:
    pts = [q for poly in p.get("poly") or [] for q in poly.get("outline", [])]
    if not pts:
        return (p.get("drill") or 0.0) / 2
    return max(dist(p["at"], q) for q in pts)


def _blank(spec, ori) -> dict:
    return {"name": spec.get("name") or "?", "orientation": ori, "status": "unverified",
            "speed_mbps": spec.get("speed_mbps"), "plus_mm": None, "minus_mm": None, "signed_mm": None,
            "skew_mm": None, "max_skew_mm": None, "legs": [], "failures": [], "warnings": [], "unverified": [],
            "convention": NOTE}


def _channel(ctx: _Context, spec: dict, ori: str, contacts) -> dict:
    entry = _blank(spec, ori)
    max_skew = float(spec.get("max_skew_mm") or ctx.cfg.get("max_skew_mm") or 1.25)
    entry["max_skew_mm"] = max_skew
    legs = spec.get("legs") or []
    if not legs:
        entry["unverified"].append("no legs declared")
        return entry
    totals = [0.0, 0.0]
    running = 0.0
    complete = True
    for i, leg in enumerate(legs):
        start = contacts if i == 0 else leg.get("from")
        res = _leg(ctx, spec, leg, start, i, entry)
        entry["legs"].append(res)
        if res.get("plus") is None or res.get("minus") is None:
            complete = False
            continue
        for k, pol in enumerate(POL):
            totals[k] += res[pol]["length_mm"]
        running += res["signed_mm"]
        res["running_signed_mm"] = round(running, 3)
        if abs(res["signed_mm"]) > max_skew:
            res["over_skew"] = True
    if not complete:
        return entry
    signed = totals[0] - totals[1]
    entry.update({"plus_mm": round(totals[0], 3), "minus_mm": round(totals[1], 3), "signed_mm": round(signed, 3),
                  "skew_mm": round(abs(signed), 3)})
    where = f"{entry['name']} orientation {ori}"
    if abs(signed) > max_skew:
        entry["failures"].append(f"{where}: plus {totals[0]:.3f} mm, minus {totals[1]:.3f} mm, "
                                 f"skew {abs(signed):.3f} mm over {max_skew:g} mm")
    elif any(l.get("over_skew") for l in entry["legs"]):
        worst = max(entry["legs"], key=lambda l: abs(l.get("signed_mm") or 0))
        entry["warnings"].append(f"{where}: within {max_skew:g} mm overall only by cancellation; leg "
                                 f"{worst['index']} alone differs by {worst['signed_mm']:+.3f} mm "
                                 "(match where the conductors part, not across a switch)")
    if ctx.stack.depth is None and any(l[p]["vias"] for l in entry["legs"] for p in POL):
        entry["unverified"].append(f"{where}: the stack's layer depths are not known, so via travel is not counted")
    return entry


def _finish(entry: dict, find) -> None:
    if entry["failures"]:
        entry["status"] = "failed"
    elif entry["unverified"]:
        entry["status"] = "unverified"
    else:
        entry["status"] = "passed"
    for m in entry["failures"]:
        find("error", "channels", m, net=_first_net(entry), action="route the channel's conductors together, "
             "through the declared pads, and equalise them where they part")
    for m in entry["unverified"]:
        find("unverified", "channels", m, net=_first_net(entry), action="fix the channel declaration or route it")
    for m in entry["warnings"]:
        find("warning", "channels", m, net=_first_net(entry))
    for m in entry.pop("_info", []):
        find("info", "channels", m, net=_first_net(entry))


def _first_net(entry):
    for l in entry["legs"]:
        if l.get("nets"):
            return l["nets"][0]
    return None


# ---- one leg -------------------------------------------------------------------------------------

def _leg(ctx: _Context, spec: dict, leg: dict, start, index: int, entry: dict) -> dict:
    nets = leg.get("nets") or []
    end = leg.get("to")
    through = leg.get("through")
    res = {"index": index, "nets": nets, "from": start, "to": end, "plus": None, "minus": None}
    where = f"{entry['name']} orientation {entry['orientation']} leg {index}"
    if len(nets) != 2 or not _pair(start) or not _pair(end) or (through is not None and not _through_ok(through)):
        entry["unverified"].append(f"{where}: needs nets, from (or the orientation's contacts) and to as "
                                   "[plus, minus], and through as [[plus in, minus in], [plus out, minus out]]")
        return res
    paths = {}
    per_pol = [(through[0][k], through[1][k]) for k in range(2)] if through else None
    for k, pol in enumerate(POL):
        net = nets[k]
        pads = [start[k], end[k]] + (list(per_pol[k]) if through else [])
        wrong = [f"{p} (on {', '.join(ctx.pad_net(p)) or 'no pad of that name'})" for p in pads
                 if net not in ctx.pad_net(p)]
        if wrong:
            entry["unverified"].append(f"{where}: {pol} conductor {net}: {'; '.join(wrong)} not on {net}")
            continue
        nc = ctx.net(net)
        r = _conductor(ctx, nc, start[k], end[k], per_pol[k] if through else None)
        if r is None:
            entry["failures"].append(f"{where}: {net} from {start[k]} to {end[k]} is not joined by copper")
            continue
        paths[pol] = r
    if len(paths) < 2:         # the reason is already in failures or unverified
        for pol, r in paths.items():
            res[pol] = r["report"]
        return res
    for k, pol in enumerate(POL):
        other = POL[1 - k]
        r = paths[pol]
        r["report"].update(_coupling(ctx, spec, r, paths[other]))
        r["report"].update(_reference(ctx, r, nets[k]))
        res[pol] = r["report"]
    res["signed_mm"] = round(res["plus"]["length_mm"] - res["minus"]["length_mm"], 3)
    _judge_leg(ctx, spec, res, where, entry, nets, through)
    for pol in POL:
        res[pol].pop("_ordered", None)
    return res


def _pair(x) -> bool:
    return isinstance(x, (list, tuple)) and len(x) == 2 and all(isinstance(s, str) and "." in s for s in x)


def _through_ok(t) -> bool:
    return isinstance(t, (list, tuple)) and len(t) == 2 and all(_pair(x) for x in t)


def _judge_leg(ctx, spec, res, where, entry, nets, through) -> None:
    p, m = res["plus"], res["minus"]
    if through:
        for pol, net in zip(POL, nets):
            t = res[pol]["through"]
            if t["bypassed"]:
                entry["failures"].append(
                    f"{where}: {net} bypasses {t['pads'][0]}/{t['pads'][1]}; the clamp sits on a branch "
                    f"{t['branch_to_first_pad_mm']} mm from the path ({t['branch_copper_mm']} mm of branch copper)")
    if p["vias"] != m["vias"] or p["layers"] != m["layers"]:
        entry["warnings"].append(f"{where}: unequal via stacks: {nets[0]} {p['layers']} with {p['vias']} vias "
                                 f"({p['vertical_mm']} mm vertical), {nets[1]} {m['layers']} with {m['vias']} vias "
                                 f"({m['vertical_mm']} mm vertical)")
    limit = spec.get("max_uncoupled_mm")
    advisory = ctx.cfg.get("max_uncoupled_mm", ctx.cfg.get("max_stub_mm", 3.0))
    for pol, net in zip(POL, nets):
        run = res[pol]["coupling"]["longest_uncoupled_mm"]
        if limit is not None and run > float(limit):
            entry["failures"].append(f"{where}: {net} runs {run} mm apart from its partner (over {limit:g} mm)")
        elif limit is None and run > advisory:
            entry["warnings"].append(f"{where}: {net} runs {run} mm apart from its partner (more than "
                                     f"{ctx.couple_max:.3f} mm edge gap); advisory limit {advisory:g} mm")
    w = spec.get("width_mm")
    if w:
        for pol, net in zip(POL, nets):
            ws = res[pol]["width_mm"]
            if ws["min"] is not None and (abs(ws["min"] - w) > 0.005 or abs(ws["max"] - w) > 0.005):
                entry["warnings"].append(f"{where}: {net} is {ws['min']}-{ws['max']} mm wide, declared {w:g} mm")
    for pol, net in zip(POL, nets):
        pl = res[pol]["plane"]
        if pl["split_mm"] > 0:
            v = next(x for x in pl["voids"] if x["kind"] == "split")
            entry["warnings"].append(f"{where}: {net} crosses {pl['split_mm']} mm of reference-plane split "
                                     f"(first at {v['at']} on {v['layer']})")
        if pl["no_reference_mm"] > 0:
            entry["warnings"].append(f"{where}: {net} has {pl['no_reference_mm']} mm on layers without a poured "
                                     "reference")
        if pl["via_clearance_mm"] > 0:
            entry.setdefault("_info", []).append(
                f"{where}: {net} crosses {pl['via_clearance_mm']} mm of local via clearances in its reference plane")
        for ch in res[pol]["reference_changes"]:
            if not ch["same_net"]:
                bridge = ch.get("bridge")
                entry["warnings"].append(
                    f"{where}: {net} changes reference from {'/'.join(ch['planes'][0])} to "
                    f"{'/'.join(ch['planes'][1])} at {ch['at']} ({ch['from']} to {ch['to']}); "
                    + (f"nearest possible bridge {bridge['ref']} {bridge['mm']} mm away" if bridge else "no bridge identified")
                    + "; a ground via alone does not bridge different nets")


# ---- one conductor -------------------------------------------------------------------------------

class _Net:
    """A net's copper as a length graph: tracks, barrels, and same-copper links costed by the
    distance between their points (pad centre to track end, via centre to track end)."""

    def __init__(self, dump, net, stack):
        self.nc = nc = audit_net.build(dump, net, stack, zones=False)
        self.pt: dict[int, tuple] = {}
        tracks = {t["id"]: t for t in nc.tracks}
        vias = {v["id"]: v for v in nc.vias}
        for key, node in nc.nodes.items():
            if key[0] == "pad":
                self.pt[node] = tuple(nc.pad_info[key[1]]["at"])
            elif key[0] == "via":
                self.pt[node] = tuple(vias[key[1]]["at"])
            elif key[0] == "end":
                t = tracks[key[1]]
                self.pt[node] = tuple(t["start"] if key[2] == 0 else t["end"])
        self.adj: dict[int, list] = {}
        for e in nc.edges:
            if e.kind == "zone":
                continue
            if e.kind == "barrel":
                cost = e.length_mm
            elif e.a is not None:
                cost = e.length_mm
            else:
                pu, pv = self.pt.get(e.u), self.pt.get(e.v)
                cost = dist(pu, pv) if pu and pv else 0.0
            self.adj.setdefault(e.u, []).append((e.v, e, cost))
            self.adj.setdefault(e.v, []).append((e.u, e, cost))

    def pad(self, name: str) -> list[int]:
        ref, _, num = name.partition(".")
        return [n for (r, nm, _), ns in self.nc.pad_nodes.items() if r == ref and nm == num for n in ns]

    def path(self, src, dst, banned=frozenset()):
        """(length, [(edge, from node, to node, cost)]) or None."""
        best = {n: 0.0 for n in src if n not in banned}
        heap = [(0.0, n) for n in best]
        heapq.heapify(heap)
        back = {}
        targets = set(dst)
        while heap:
            d, u = heapq.heappop(heap)
            if d > best.get(u, math.inf):
                continue
            if u in targets:
                steps = []
                while u in back:
                    w, e, c = back[u]
                    steps.append((e, w, u, c))
                    u = w
                return d, steps[::-1]
            for v, e, c in self.adj.get(u, []):
                if v in banned and v not in targets:
                    continue
                nd = d + c
                if nd < best.get(v, math.inf) - 1e-12:
                    best[v] = nd
                    back[v] = (u, e, c)
                    heapq.heappush(heap, (nd, v))
        return None


def _conductor(ctx, net: _Net, a: str, b: str, through) -> dict | None:
    src, dst = net.pad(a), net.pad(b)
    t_report = None
    if through:
        tin, tout = net.pad(through[0]), net.pad(through[1])
        clamp = set(tin) | set(tout)
        bypass = net.path(src, dst, banned=clamp)
        # Touching trace ends are connected directly as well as via the pad
        # node. A copper hop from land to land must not look like a bypass
        # just because a shortest path used those equivalent graph edges.
        def contacts(pads):
            return set(pads) | {v for p in pads for v, edge, _ in net.adj.get(p, [])
                                if edge.kind == "track" and edge.a is None}

        incoming, outgoing = contacts(tin), contacts(tout)
        if (bypass is not None and net.path(src, dst, banned=incoming) is None
                and net.path(src, dst, banned=outgoing) is None):
            length, steps = bypass
            first = next(n for _, _, n, _ in steps if n in incoming or n in outgoing)
            t_report = {"pads": list(through), "bypassed": False, "in_order": first in incoming,
                        "to_first_pad_mm": round(net.path(src, tin if first in incoming else tout)[0], 3),
                        "transit": "routed copper"}
        elif bypass is None:
            legs = None
            for x, y in ((tin, tout), (tout, tin)):
                p1, p2 = net.path(src, x, banned=set(y)), net.path(y, dst, banned=set(x))
                if p1 and p2:
                    legs = (p1, p2, x is tin)
                    break
            if legs is None:
                return None
            length = legs[0][0] + legs[1][0]
            steps = legs[0][1] + legs[1][1]
            t_report = {"pads": list(through), "bypassed": False, "in_order": legs[2],
                        "to_first_pad_mm": round(legs[0][0], 3), "transit": "excluded"}
        else:
            length, steps = bypass
            on = {s[1] for s in steps} | {s[2] for s in steps}
            to_clamp = net.path(on, clamp)
            branch = audit_pairs._stubs(net.nc, [s[0] for s in steps])
            hit = [s for s in branch if set(s["to"]) & set(through)]
            t_report = {"pads": list(through), "bypassed": True,
                        "branch_to_first_pad_mm": round(to_clamp[0], 3) if to_clamp else None,
                        "branch_copper_mm": round(sum(s["length_mm"] for s in hit), 3)}
    else:
        found = net.path(src, dst)
        if found is None:
            return None
        length, steps = found
    report = _shape(ctx, net, steps, length)
    if t_report:
        report["through"] = t_report
    return {"steps": steps, "report": report, "net": net}


def _shape(ctx, net: _Net, steps, length) -> dict:
    stack = ctx.stack
    planar = sum(c for e, _, _, c in steps if e.kind == "track" and e.a is not None)
    vertical = sum(c for e, _, _, c in steps if e.kind == "barrel")
    links = length - planar - vertical
    layers, vias, widths = [], [], []
    for e, _, _, _ in steps:
        if e.kind == "track" and e.a is not None and e.length_mm > 0:
            if not layers or layers[-1] != e.layer:
                layers.append(e.layer)
            widths.append(e.width_mm)
        if e.kind == "barrel" and e.via and e.via not in vias:
            vias.append(e.via)
    on = {s[1] for s in steps} | {s[2] for s in steps}
    via_stubs = []
    for vid in vias:
        lay = net.nc.via_nodes[vid]
        used = [L for L, n in lay.items() if n in on]
        if stack.depth and used:
            span = [stack.depth[L] for L in lay]
            ud = [stack.depth[L] for L in used]
            unused = (max(span) - max(ud)) + (min(ud) - min(span))
            via_stubs.append({"via": vid, "used": [min(used, key=stack.depth.get), max(used, key=stack.depth.get)],
                              "unused_barrel_mm": round(unused, 3)})
    stubs = audit_pairs._stubs(net.nc, [s[0] for s in steps])
    return {"length_mm": round(length, 3), "planar_mm": round(planar, 3),
            "vertical_mm": round(vertical, 3) if stack.depth else None, "pad_links_mm": round(links, 3),
            "vias": len(vias), "layers": layers, "via_barrels": via_stubs,
            "unused_barrel_mm": round(sum(v["unused_barrel_mm"] for v in via_stubs), 3) if stack.depth else None,
            "width_mm": {"min": round(min(widths), 4) if widths else None, "max": round(max(widths), 4) if widths else None},
            "stubs": stubs}


def _segments(r) -> list:
    """Track pieces of a conductor in path order: (layer, start, end, width, length)."""
    out = []
    for e, u, v, _ in r["steps"]:
        if e.kind != "track" or e.a is None or e.length_mm <= 0:
            continue
        a, b = (e.a, e.b) if u == e.u else (e.b, e.a)
        out.append((e.layer, tuple(a), tuple(b), e.width_mm, e.length_mm))
    return out


def _samples(seg, step):
    layer, a, b, w, L = seg
    n = max(1, int(math.ceil(L / step)))
    for k in range(n):
        s = (k + 0.5) / n
        yield (a[0] + (b[0] - a[0]) * s, a[1] + (b[1] - a[1]) * s), L / n


def _coupling(ctx, spec, mine, other) -> dict:
    step = ctx.cfg.get("sample_mm", 0.25)
    mates: dict[str, list] = {}
    for s in _segments(other):
        mates.setdefault(s[0], []).append(s)
    gap0 = spec.get("gap_mm")
    tol = max(GAP_TOL_MIN_MM, GAP_TOL_FRAC * gap0) if gap0 else None
    total = coupled = at_gap = no_mate = 0.0
    gaps = []
    runs, cur = [], None
    ordered = []
    for seg in _segments(mine):
        for pt, piece in _samples(seg, step):
            g = math.inf
            for s in mates.get(seg[0], []):
                g = min(g, seg_dist(pt, s[1], s[2]) - (seg[3] + s[3]) / 2)
            total += piece
            ordered.append((pt, piece, seg[0]))
            if g == math.inf:
                no_mate += piece
            else:
                gaps.append(g)
            if g <= ctx.couple_max:
                coupled += piece
                if tol is not None and abs(g - gap0) <= tol:
                    at_gap += piece
                cur = None
            else:
                if cur is None:
                    cur = {"length_mm": 0.0, "from": [round(pt[0], 3), round(pt[1], 3)], "layer": seg[0]}
                    runs.append(cur)
                cur["length_mm"] += piece
                cur["to"] = [round(pt[0], 3), round(pt[1], 3)]
    gaps.sort()
    runs.sort(key=lambda r: -r["length_mm"])
    for r in runs:
        r["length_mm"] = round(r["length_mm"], 3)
    return {"coupling": {
        "sampled_mm": round(total, 3), "coupled_mm": round(coupled, 3),
        "coupled_fraction": round(coupled / total, 3) if total else None,
        "uncoupled_mm": round(total - coupled, 3), "no_mate_on_layer_mm": round(no_mate, 3),
        "longest_uncoupled_mm": runs[0]["length_mm"] if runs else 0.0, "uncoupled_runs": runs[:MAX_RUNS],
        "at_declared_gap_mm": round(at_gap, 3) if tol is not None else None,
        "coupled_within_mm": round(ctx.couple_max, 4),
        # over every sample with a partner track on the same layer, coupled or not
        "gap_mm": {"min": round(gaps[0], 4), "median": round(gaps[len(gaps) // 2], 4),
                   "max": round(gaps[-1], 4)} if gaps else None}, "_ordered": ordered}


def _reference(ctx, r, net) -> dict:
    """Reference plane under each sample: present, a local via clearance, a split, or no plane;
    and the reference nets at each layer change."""
    rep = r["report"]
    plane = {"via_clearance_mm": 0.0, "split_mm": 0.0, "no_reference_mm": 0.0, "voids": []}
    cur = None
    regions = {}
    for pt, piece, layer in rep.get("_ordered", []):
        ref = ctx.refs.get(layer) or {}
        pl = ref.get("plane_layer")
        if not pl:
            plane["no_reference_mm"] += piece
            cur = None
            continue
        if layer not in regions:
            regions[layer] = [x for x in (ctx.fills.get((n, pl)) for n in ref.get("plane_nets", [])) if x]
        if any(reg.contains(pt) for reg in regions[layer]):
            cur = None
            continue
        near = _near_hole(ctx, pt, pl)
        if cur is None or cur["layer"] != layer or dist(pt, cur["_last"]) > max(VOID_JOIN_MM, piece * 1.5):
            cur = {"layer": layer, "plane_layer": pl, "at": [round(pt[0], 3), round(pt[1], 3)], "length_mm": 0.0,
                   "_all_near": True, "near": set()}
            plane["voids"].append(cur)
        cur["length_mm"] += piece
        cur["_last"] = pt
        if near:
            cur["near"].add(near)
        else:
            cur["_all_near"] = False
    for v in plane["voids"]:
        v["kind"] = "via_clearance" if v.pop("_all_near") else "split"
        v.pop("_last")
        v["near"] = sorted(v["near"])
        v["length_mm"] = round(v["length_mm"], 3)
        plane["via_clearance_mm" if v["kind"] == "via_clearance" else "split_mm"] += v["length_mm"]
    for k in ("via_clearance_mm", "split_mm", "no_reference_mm"):
        plane[k] = round(plane[k], 3)
    plane["voids"] = sorted(plane["voids"], key=lambda v: (v["kind"] != "split", -v["length_mm"]))[:2 * MAX_RUNS]
    changes, prev = [], None
    via_at = {v["id"]: v["at"] for v in ctx.dump["vias"]}
    barrels = set()
    segments = iter(_segments(r))
    for edge, *_ in r["steps"]:
        if edge.kind == "barrel" and edge.via:
            barrels.add(edge.via)
        if edge.kind != "track" or edge.a is None or edge.length_mm <= 0:
            continue
        seg = next(segments)
        if prev and prev[0] != seg[0]:
            r0, r1 = ctx.refs.get(prev[0], {}), ctx.refs.get(seg[0], {})
            n0, n1 = sorted(r0.get("plane_nets", [])), sorted(r1.get("plane_nets", []))
            via = next(iter(barrels)) if len(barrels) == 1 else None
            at = [round(x, 6) for x in via_at.get(via, seg[1])]
            item = {"at": at, "via": via, "from": prev[0], "to": seg[0], "planes": [n0, n1],
                    "same_net": bool(set(n0) & set(n1)) if n0 and n1 else None}
            if n0 and n1 and not (set(n0) & set(n1)):
                item["bridge"] = audit_pairs._nearest_bridge(ctx.design, ctx.dump, at, set(n0), set(n1))
            changes.append(item)
        barrels.clear()
        prev = seg
    return {"plane": plane, "reference_changes": changes}


def _near_hole(ctx, pt, plane_layer) -> str | None:
    """A via or plated hole whose clearance in the plane covers this point."""
    order = ctx.stack.layers
    for at, r, top, bottom, label in ctx.holes:
        if top is not None and top in order and bottom in order and plane_layer in order:
            i, j, k = order.index(top), order.index(bottom), order.index(plane_layer)
            if not min(i, j) <= k <= max(i, j):
                continue
        if dist(pt, at) <= r + ctx.plane_clearance + 0.05:
            return f"{label} at ({at[0]:.3f}, {at[1]:.3f})"
    return None
