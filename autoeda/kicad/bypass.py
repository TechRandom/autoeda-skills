"""Routed bypass audit: how each intended capacitor is actually joined to the pin it serves.

    uv run python -m autoeda.kicad.bypass boards/x/design.json boards/x/out/x.kicad_pcb

    from autoeda.kicad import bypass
    report = bypass.run(Path("boards/x/design.json"), Path("boards/x/out/x.kicad_pcb"))

The placement check (autoeda.checks.design_check) judges a bypass capacitor by pad distance. Two
pads 1.4 mm apart can still be joined by 30 mm of copper and two vias. This audit follows the copper
that was routed. The routing audit (autoeda.kicad.audit) runs it on the same board dump and adds a
`bypass` section. `run()` reads the board on its own and writes `bypass.json` beside it.

Intent, highest precedence first (one link per pin and capacitor):
- `design.routing.bypass.links`: `{"pin": "U7.1", "cap": "C22"}`, optionally with `max_routed_mm`
  and/or `max_vias`. A limit with a `source` is a design constraint: exceeding it is an error.
  Without a source it is advisory and only warns.
- part models' `cap_to_ground` requirements, bound to a fitted capacitor as the placer binds them
  (an explicit `place: {"near": ref, "pin": pin}` first, then the smallest sufficient value);
- capacitors to ground with a `place` hint naming a pin they share a net with.

For each link it reports the pad-centre distance, the shortest routed supply leg (copper length,
layers, vias), the cap's return leg to the IC's pads on the same return net, the copper to the
nearest return via or pour, how much of the supply leg runs over a return-net pour, and the
nearest other fitted capacitor on the same two nets with at least the intended value. DNP
capacitors never count. A path that
needs a pour is unverified, not measured. A missing path is an error and is always listed.

Links are ranked for review: missing paths first, then pour paths, then the longest detours.
`reserve` lists short local connections to route before general routing. The detour flag
(`review` below) is a heuristic for a reviewer's attention, never a pass/fail limit.
"""

from __future__ import annotations

import argparse
import heapq
import json
import math
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from autoeda.kicad import audit_net
from autoeda.kicad.audit_geom import Region, dist

SCHEMA = "autoeda.bypass_audit/1"
CHECK = "bypass"
# Review heuristic, not a design limit: a supply leg is flagged when it is at least `ratio` times the
# pad-centre distance and at least `excess_mm` longer. Override in design.routing.bypass.review.
REVIEW = {"ratio": 3.0, "excess_mm": 3.0}
SAMPLE_MM = 0.25
TIE_MM = 0.05              # a pour path must beat the track path by this much to be preferred
GROUND_NAMES = re.compile(r"^(A|D|P)?GND|^VSS|^0V$", re.I)

LIMITS = [
    "Lengths are copper centreline lengths along the shortest path. Via barrels add no length. Where "
    "track ends overlap a via or another track, the straight distance between them is counted. "
    "No inductance, ESR or loop area is computed. A shorter supply leg alone does not prove a "
    "low-inductance loop.",
    "A leg completed by a pour or plane is not measured. It is reported as unverified with the "
    "copper to the pour at each end.",
    "The return leg is followed from the capacitor's other pad to the IC's pads on that net. "
    "Current through the IC's internal ground and exposed pads is not modelled.",
    "Return-plane cover is sampled along the supply leg on the nearest layer with a pour of the "
    "return net. Slots or gaps narrower than the sampling step can be missed.",
    "Capacitance is nominal unless an explicit effective_f is supplied. No derating curve is inferred.",
    "The detour flag is a review heuristic. Only a design limit with a source can fail the audit.",
]


# ---- intent ------------------------------------------------------------------------------------

@dataclass
class Link:
    ref: str
    pin: str
    cap: str
    net: str | None = None
    cap_pad: str | None = None
    return_net: str | None = None
    value_f: float | None = None
    min_f: float | None = None
    origin: str = ""
    source: str | None = None
    limits: dict = field(default_factory=dict)
    notes: list = field(default_factory=list)
    effective_f: float | None = None

    @property
    def name(self) -> str:
        return f"{self.ref}.{self.pin}:{self.cap}"


def _farads(part: dict) -> float | None:
    from autoeda.parts.units import parse
    v = str(part.get("value") or "").strip()
    if not v:
        return None
    return parse(v if v.upper().endswith("F") else v + "F", "F")


def is_capacitor(part: dict) -> bool:
    fp = str(part.get("footprint") or "")
    name = fp.split(":", 1)[-1]
    if fp:
        return name.startswith(("C_", "CP_"))
    return bool(re.match(r"^C\d", part.get("ref", "")))


def ground_nets(design: dict) -> set[str]:
    nets = design.get("nets") or {}
    declared = {n for n, m in nets.items() if isinstance(m, dict) and m.get("voltage") == 0}
    if declared:
        return declared
    used = {v for p in design.get("parts", []) for v in (p.get("pads") or {}).values()}
    return {n for n in used if GROUND_NAMES.match(n)}


def _bypass_config(design: dict) -> dict:
    raw = (design.get("routing") or {}).get("bypass") or {}
    if isinstance(raw, list):
        raw = {"links": raw}
    return raw


def _other(part: dict, net: str) -> tuple[str | None, str | None]:
    """(pad on `net`, net of the other pad) for a two-pad part, else (None, None)."""
    pads = {str(k): v for k, v in (part.get("pads") or {}).items()}
    if len(pads) != 2 or net not in pads.values():
        return None, None
    mine = next(k for k, v in pads.items() if v == net)
    return mine, next(v for k, v in pads.items() if k != mine)


def intents(design: dict, find) -> list[Link]:
    """Every intended pin-capacitor link. Problems with the declared intent go to `find`."""
    from autoeda.checks.design_check import load_model
    parts = design.get("parts", [])
    by_ref = {p["ref"]: p for p in parts}
    gnd = ground_nets(design)
    cfg = _bypass_config(design)
    links: list[Link] = []
    seen: set[tuple[str, str, str]] = set()
    explicit_pins: set[tuple[str, str]] = set()

    def add(link: Link) -> None:
        key = (link.ref, link.pin, link.cap)
        if key not in seen:
            seen.add(key)
            links.append(link)

    for i, e in enumerate(cfg.get("links") or []):
        where = f"routing.bypass.links[{i}]"
        try:
            ref, pin = str(e["pin"]).split(".", 1)
            cap = str(e["cap"])
        except (KeyError, ValueError, TypeError):
            find("error", CHECK, f"{where}: needs \"pin\": \"REF.PAD\" and \"cap\": \"REF\"",
                 action="fix routing.bypass in the design")
            continue
        part, c = by_ref.get(ref), by_ref.get(cap)
        net = ((part or {}).get("pads") or {}).get(pin)
        if part is None or c is None or net is None:
            missing = ref if part is None else cap if c is None else f"{ref} pad {pin}"
            find("error", CHECK, f"{where}: {missing} is not in the design", refs=[ref, cap],
                 action="fix routing.bypass in the design")
            continue
        cap_pad, ret = _other(c, net)
        if cap_pad is None:
            find("error", CHECK, f"{where}: {cap} has no pad on {ref}.{pin}'s net {net}", refs=[ref, cap], net=net,
                 action="fix routing.bypass, or wire the capacitor to the pin's net")
            continue
        invalid = set(e) - {"pin", "cap", "max_routed_mm", "max_vias", "source", "note", "effective_f"}
        for key in ("max_routed_mm", "max_vias", "effective_f"):
            if key in e:
                v = e[key]
                if (type(v) not in (int, float) or not math.isfinite(v) or v < 0
                        or (key == "max_vias" and type(v) is not int)):
                    invalid.add(key)
        if "source" in e and (not isinstance(e["source"], str) or not e["source"].strip()):
            invalid.add("source")
        if invalid or part.get("dnp") or cap_pad is None or ret == net or not is_capacitor(c):
            find("error", CHECK, f"{where}: invalid link or fields {sorted(invalid)}", refs=[ref, cap])
            continue
        if (ref, pin, cap) in seen:
            find("error", CHECK, f"{where}: duplicate link", refs=[ref, cap])
            continue
        limits = {k: e[k] for k in ("max_routed_mm", "max_vias") if k in e}
        explicit_pins.add((ref, pin))
        add(Link(ref, pin, cap, net, cap_pad, ret, _farads(c), None, "design", e.get("source"), limits,
                 [e["note"]] if e.get("note") else [], e.get("effective_f")))

    used = {lk.cap for lk in links}
    for p in parts:
        if p.get("dnp"):
            continue
        model = load_model(p.get("mpn", "")) if p.get("mpn") else None
        for req in (model or {}).get("requires", []):
            if req.get("kind") != "cap_to_ground":
                continue
            pin = str(req.get("pin"))
            net = (p.get("pads") or {}).get(pin)
            if not net:
                continue
            min_f = req.get("min_f") or 0.0
            for lk in links:                          # an explicit link carries the model's minimum
                if (lk.ref, lk.pin) == (p["ref"], pin) and lk.min_f is None:
                    lk.min_f = min_f
                    if lk.return_net not in gnd:
                        find("error", CHECK, f"{lk.name}: required return is not ground", refs=[lk.ref, lk.cap])
            if (p["ref"], pin) in explicit_pins:
                continue
            cands = []
            for q in parts:
                if not is_capacitor(q):
                    continue
                cap_pad, ret = _other(q, net)
                if cap_pad is None or ret not in gnd:
                    continue
                hint = q.get("place") or {}
                hinted = hint.get("near") == p["ref"] and str(hint.get("pin")) == pin
                value = _farads(q) or 0.0
                if q.get("dnp") and not hinted:
                    continue
                if value < min_f * 0.999:             # as the placer binds: too small never serves
                    continue
                cands.append((0 if hinted else 2 if hint.get("near") else 1, value, q, cap_pad, ret))
            if not cands:
                find("error", CHECK, f"{p['ref']} pin {pin} on {net} needs a capacitor of at least "
                     f"{min_f * 1e6:g} uF to ground and the design fits none", refs=[p["ref"]], net=net,
                     source=req.get("source"), action="add the capacitor the part model requires")
                continue
            cands.sort(key=lambda c: (c[0] != 0, c[2]["ref"] in used, c[0], c[1], c[2]["ref"]))
            if cands[0][2]["ref"] in used or (len(cands) > 1 and cands[0][0] != 0 and cands[0][:2] == cands[1][:2]):
                find("unverified", CHECK, f"{p['ref']}.{pin}: shared or ambiguous bypass assignment",
                     refs=[p["ref"]], net=net, action="declare pin to capacitor links in routing.bypass.links")
            _, _, q, cap_pad, ret = cands[0]
            used.add(q["ref"])
            add(Link(p["ref"], pin, q["ref"], net, cap_pad, ret, _farads(q), min_f, "model", req.get("source")))
            if q.get("dnp"):                          # the hinted capacitor is not fitted: audit the fitted one too
                fitted = [c for c in cands[1:] if not c[2].get("dnp")]
                if fitted:
                    _, _, q, cap_pad, ret = fitted[0]
                    used.add(q["ref"])
                    add(Link(p["ref"], pin, q["ref"], net, cap_pad, ret, _farads(q), min_f, "model",
                             req.get("source"), notes=["fitted in place of a DNP capacitor"]))

    for q in parts:
        hint = q.get("place") or {}
        ref, pin = hint.get("near"), hint.get("pin")
        if not is_capacitor(q) or q.get("dnp") or ref not in by_ref or by_ref[ref].get("dnp") or pin is None:
            continue                                  # a DNP capacitor with only a hint is optional
        pin = str(pin)
        net = (by_ref[ref].get("pads") or {}).get(pin)
        cap_pad, ret = _other(q, net) if net else (None, None)
        if cap_pad is None or ret not in gnd:
            continue
        add(Link(ref, pin, q["ref"], net, cap_pad, ret, _farads(q), None, "placement hint"))
    return links


# ---- copper paths ------------------------------------------------------------------------------

@dataclass
class Leg:
    length_mm: float
    edges: list
    zones: bool
    track_layers: set = field(default_factory=set)   # layers of the track ends the path passes

    def summary(self, stack) -> dict:
        order = {L: i for i, L in enumerate(stack.layers)}
        layers = {e.layer for e in self.edges if e.kind == "track" and e.layer and e.length_mm > 0}
        layers = sorted(layers | self.track_layers, key=lambda L: order.get(L, 99))
        pours = sorted({e.layer for e in self.edges if e.kind == "zone" and e.layer}, key=lambda L: order.get(L, 99))
        widths = [e.width_mm for e in self.edges if e.kind == "track" and e.width_mm]
        out = {"length_mm": round(self.length_mm, 3), "vias": len({e.via for e in self.edges if e.via}),
               "layers": layers}
        if widths:
            out["min_width_mm"] = round(min(widths), 4)
        if pours:
            out["pour_layers"] = pours
        return out


def route(nc: audit_net.NetCopper, src, dst, zones: bool) -> Leg | None:
    """Shortest copper from any `src` node to any `dst` node. Track pieces weigh their length; vias,
    pad merges and (when `zones`) pour links weigh nothing, so with zones the length is the copper
    leading to and from the pour."""
    dst = set(dst)
    if not src or not dst:
        return None
    adj = _adjacency(nc, zones)
    best = {n: 0.0 for n in src}
    back: dict[int, tuple] = {}
    heap = [(0.0, n) for n in src]
    heapq.heapify(heap)
    while heap:
        d, u = heapq.heappop(heap)
        if d > best.get(u, math.inf):
            continue
        if u in dst:
            path, nodes = [], [u]
            while u in back:
                u, e = back[u]
                path.append(e)
                nodes.append(u)
            return Leg(d, path[::-1], any(e.kind == "zone" for e in path), _end_layers(nc, nodes))
        for v, e, mm in adj.get(u, []):
            nd = d + mm
            if nd < best.get(v, math.inf) - 1e-12:
                best[v] = nd
                back[v] = (u, e)
                heapq.heappush(heap, (nd, v))
    return None


def _keys(nc: audit_net.NetCopper) -> dict:
    """node id -> the key audit_net built it from (cached on the net)."""
    if "_bypass_keys" not in nc.__dict__:
        nc.__dict__["_bypass_keys"] = {i: k for k, i in nc.nodes.items()}
    return nc.__dict__["_bypass_keys"]


def _end_layers(nc: audit_net.NetCopper, nodes) -> set[str]:
    key = _keys(nc)
    layer = {t["id"]: t["layer"] for t in nc.tracks}
    return {layer[k[1]] for n in nodes if (k := key.get(n)) and k[0] == "end"}


def _adjacency(nc: audit_net.NetCopper, zones: bool) -> dict[int, list]:
    """(neighbour, edge, mm) per node. audit_net joins overlapping copper with no length: a track end
    on a via, or on a wide neighbour shorter than their half widths. Here such a link between two track
    ends or a track end and a via weighs the straight distance between them, so a short track with a
    via in its middle, or a chain of wide stubs, is never read as zero copper. Links into pads stay
    zero: the pad itself is the copper."""
    cache = nc.__dict__.setdefault("_bypass_adj", {})
    if zones not in cache:
        key = _keys(nc)
        ends = {t["id"]: (t["start"], t["end"]) for t in nc.tracks}
        vias = {v["id"]: v["at"] for v in nc.vias}

        def where(n):
            k = key.get(n)
            if k and k[0] == "end":
                return "end", ends[k[1]][k[2]]
            if k and k[0] == "via":
                return "via", vias[k[1]]
            return None, None

        adj: dict[int, list] = {}
        for e in nc.edges:
            if e.kind == "zone" and not zones:
                continue
            mm = e.length_mm if e.kind == "track" else 0.0
            if e.kind == "track" and not e.length_mm and e.track is None:
                (ku, pu), (kv, pv) = where(e.u), where(e.v)
                if ku and kv:
                    mm = dist(pu, pv)
            adj.setdefault(e.u, []).append((e.v, e, mm))
            adj.setdefault(e.v, []).append((e.u, e, mm))
        cache[zones] = adj
    return cache[zones]


def leg(nc, src, dst, stack) -> dict:
    """Classify the connection: `track` (measured), `pour` (completed by a pour, not measured) or
    `missing`."""
    t = route(nc, src, dst, zones=False)
    z = route(nc, src, dst, zones=True) if nc.zone_nodes else None
    if t is None and z is None:
        return {"path": "missing"}
    if z is not None and z.zones and (t is None or z.length_mm < t.length_mm - TIE_MM):
        out = {"path": "pour", **z.summary(stack), "_leg": z}
        out["to_pour_mm"] = out.pop("length_mm")
        if t is not None:
            out["track_only_mm"] = round(t.length_mm, 3)
        return out
    return {"path": "track", **t.summary(stack), "_leg": t}


def _nodes_of(nc, ref: str, num: str | None = None) -> list[int]:
    return [n for (r, k, _), ns in nc.pad_nodes.items() if r == ref and (num is None or str(k) == num) for n in ns]


def _pads(dump: dict, ref: str, num: str | None = None) -> list[dict]:
    return [p for p in dump["pads"] if p["ref"] == ref and (num is None or str(p["num"]) == num)]


def _fills(dump: dict, net: str) -> dict[str, Region]:
    raw: dict[str, list] = {}
    for z in dump["zones"]:
        if not z.get("rule_area") and z["net"] == net:
            for layer, polys in (z.get("fills") or {}).items():
                raw.setdefault(layer, []).extend(polys)
    return {L: Region(v) for L, v in raw.items() if v}


def _to_via_or_pour(nc, src) -> float | None:
    """Copper from `src` to the nearest via or pour of its net (0 when the pad itself touches one)."""
    zone = set(nc.zone_nodes.values())
    hops = {n for ids in nc.via_nodes.values() for n in ids.values()}
    hops |= {n for e in nc.edges if e.kind == "zone" for n in (e.u, e.v) if n not in zone}
    if set(src) & hops:
        return 0.0
    near = route(nc, src, hops, zones=False)
    return near.length_mm if near else None


def plane_cover(leg_: Leg, fills: dict[str, Region], stack) -> dict | None:
    """How much of the supply leg's track runs over a pour of the return net on the nearest layer."""
    pieces = [e for e in leg_.edges if e.kind == "track" and e.length_mm > 0 and e.a and e.b]
    if not pieces or not fills:
        return None

    def gap(a, b):
        if stack.depth:
            return abs(stack.depth[a] - stack.depth[b])
        return abs(stack.layers.index(a) - stack.layers.index(b))

    total = covered = 0.0
    planes, first_gap = {}, None
    for e in pieces:
        if e.layer not in stack.layers:
            continue
        under = sorted((L for L in fills if L != e.layer and L in stack.layers), key=lambda L: gap(L, e.layer))
        planes[e.layer] = under[0] if under else None
        n = max(1, math.ceil(e.length_mm / SAMPLE_MM))
        for k in range(n):
            s = (k + 0.5) / n
            pt = (e.a[0] + (e.b[0] - e.a[0]) * s, e.a[1] + (e.b[1] - e.a[1]) * s)
            total += e.length_mm / n
            if under and fills[under[0]].contains(pt):
                covered += e.length_mm / n
            elif first_gap is None:
                first_gap = [round(pt[0], 3), round(pt[1], 3)]
    if total <= 0:
        return None
    out = {"plane_by_layer": planes, "covered_mm": round(covered, 3), "track_mm": round(total, 3),
           "fraction": round(covered / total, 3)}
    if first_gap:
        out["first_uncovered_at_mm"] = first_gap
    return out


# ---- the audit ---------------------------------------------------------------------------------

def _review(design: dict) -> dict:
    given = _bypass_config(design).get("review") or {}
    return {**REVIEW, **{k: float(v) for k, v in given.items() if k in REVIEW and isinstance(v, (int, float))}}


def _limit_findings(link: Link, entry: dict, find) -> None:
    s = entry["supply"]
    measured = {"max_routed_mm": s.get("length_mm") if s["path"] == "track" else None,
                "max_vias": s.get("vias") if s["path"] == "track" else None}
    for key, limit in link.limits.items():
        got = measured.get(key)
        what = "routed supply leg" if key == "max_routed_mm" else "vias on the supply leg"
        if got is None:
            find("unverified", CHECK, f"{link.name}: the {what} limit of {limit} cannot be judged on a "
                 f"{s['path']} path", refs=[link.ref, link.cap], net=link.net, limit=limit,
                 action="route the bypass connection as a track so its length can be measured")
            continue
        if got <= limit + 1e-9:
            continue
        if link.source:
            find("error", CHECK, f"{link.name}: {what} {got} exceeds the design limit {limit} ({link.source})",
                 refs=[link.ref, link.cap], net=link.net, measured=got, limit=limit, source=link.source,
                 action=f"reroute {link.ref}.{link.pin} to {link.cap} within the stated limit")
        else:
            find("warning", CHECK, f"{link.name}: {what} {got} is over the advisory {limit}; the design gives no "
                 "source, so this cannot fail the audit", refs=[link.ref, link.cap], net=link.net,
                 measured=got, limit=limit, action="cite a source for the limit or review the route")


def _suggestion(entry: dict) -> str:
    pin, cap, d = entry["pin"], entry["cap"], entry.get("direct_mm")
    shared = entry.get("shared_layers") or []
    s = entry["supply"]
    if s["path"] == "missing":
        return f"connect {pin} to {cap} ({entry['net']}); the copper joins them nowhere"
    if s["path"] == "pour":
        return (f"{pin} reaches {cap} only through the {'/'.join(s.get('pour_layers', []))} pour; add a short track "
                f"if a measured connection is wanted, or review the pour around both pads")
    how = (f"a direct {shared[0]} track" if shared else "one via beside the pads")
    return (f"join {pin} to {cap} with {how} (pads {d} mm apart, routed {s['length_mm']} mm, {s['vias']} vias), "
            "and reserve it before general routing")


class _Board:
    """The dump with per-net copper and return-net pours built once."""

    def __init__(self, dump: dict, stack):
        self.dump, self.stack = dump, stack
        self.unfilled = {z["net"] for z in dump["zones"] if not z.get("rule_area") and not z.get("filled")}
        self._nets: dict[str, audit_net.NetCopper] = {}
        self._fills: dict[str, dict[str, Region]] = {}

    def copper(self, net: str) -> audit_net.NetCopper:
        if net not in self._nets:
            self._nets[net] = audit_net.build(self.dump, net, self.stack, zones=True)
        return self._nets[net]

    def fills(self, net: str) -> dict[str, Region]:
        if net not in self._fills:
            self._fills[net] = _fills(self.dump, net)
        return self._fills[net]


def _measure(link: Link, entry: dict, bd: _Board, find) -> None:
    """Supply leg, return leg and return-plane cover of one fitted link, into `entry`."""
    stack = bd.stack
    pin_pads, cap_pads = _pads(bd.dump, link.ref, link.pin), _pads(bd.dump, link.cap, link.cap_pad)
    if not pin_pads or not cap_pads:
        gone = f"{link.ref} pad {link.pin}" if not pin_pads else f"{link.cap} pad {link.cap_pad}"
        entry["supply"] = {"path": "missing", "why": f"{gone} is not on the board"}
        find("error", CHECK, f"{link.name}: {gone} is not on the board", refs=[link.ref, link.cap], net=link.net,
             action="rebuild the board from the design")
        return
    a, b = min(((p, q) for p in pin_pads for q in cap_pads), key=lambda pq: dist(pq[0]["at"], pq[1]["at"]))
    entry["direct_mm"] = round(dist(a["at"], b["at"]), 3)
    entry["at_mm"] = [round(a["at"][0], 3), round(a["at"][1], 3)]
    entry["shared_layers"] = [L for L in stack.layers if L in a["layers"] and L in b["layers"]]

    nc = bd.copper(link.net)
    s = leg(nc, _nodes_of(nc, link.ref, link.pin), _nodes_of(nc, link.cap, link.cap_pad), stack)
    supply_leg = s.pop("_leg", None)
    if s["path"] == "missing" and link.net in bd.unfilled:
        s["why"] = f"a pour on {link.net} is not filled"
    entry["supply"] = s
    if s["path"] == "track":
        entry["detour_mm"] = round(s["length_mm"] - entry["direct_mm"], 3)
        entry["detour_ratio"] = round(s["length_mm"] / entry["direct_mm"], 2) if entry["direct_mm"] > 0 else None
    if supply_leg is not None and link.return_net:
        cover = plane_cover(supply_leg, bd.fills(link.return_net), stack)
        if cover:
            entry["return_plane"] = cover

    if link.return_net:
        g = bd.copper(link.return_net)
        cap_g, ic_g = _nodes_of(g, link.cap), _nodes_of(g, link.ref)
        if ic_g:
            r = leg(g, cap_g, ic_g, stack)
            r.pop("_leg", None)
        else:
            r = {"path": "no_ic_pad", "why": f"{link.ref} has no pad on {link.return_net}; the return leg cannot be followed"}
        near = _to_via_or_pour(g, cap_g)
        r["cap_to_via_or_pour_mm"] = round(near, 3) if near is not None else None   # None: no return via or pour
        entry["return"] = r
        if r["path"] == "missing":
            severity = "unverified" if link.return_net in bd.unfilled else "error"
            find(severity, CHECK, f"{link.name}: {link.cap}'s {link.return_net} pad is not joined to {link.ref}'s "
                 f"{link.return_net} pads", refs=[link.ref, link.cap], net=link.return_net,
                 action="connect the capacitor's return pad")
        elif r["path"] in ("no_ic_pad", "pour"):
            why = r.get("why") or "the return path through a pour has unknown length"
            find("unverified", CHECK, f"{link.name}: {why}", refs=[link.ref, link.cap], net=link.return_net)

    if s["path"] == "missing":
        sev = "unverified" if link.net in bd.unfilled else "error"
        find(sev, CHECK, f"{link.name}: no copper joins {link.ref}.{link.pin} to {link.cap} on {link.net}"
             + (f" ({s['why']})" if s.get("why") else ""), refs=[link.ref, link.cap], net=link.net,
             at_mm=entry["at_mm"], action="refill the pours and audit again" if sev == "unverified"
             else f"route {link.ref}.{link.pin} to {link.cap}")
    elif s["path"] == "pour":
        find("unverified", CHECK, f"{link.name}: joined only through the {'/'.join(s.get('pour_layers', []))} "
             f"pour on {link.net} ({s['to_pour_mm']} mm of track to reach it, {s['vias']} vias); the pour part "
             "is not measured", refs=[link.ref, link.cap], net=link.net, at_mm=entry["at_mm"],
             action="review the pour between the pin and its capacitor, or add a direct track")
    _limit_findings(link, entry, find)


def _alternative(link: Link, entry: dict, parts: list, serving: set, bd: _Board) -> dict | None:
    """The fitted capacitor on the same two nets, of at least the intended value and not already
    serving the pin, with the shortest track to the pin. Reported, never substituted."""
    nc = bd.copper(link.net)
    src = _nodes_of(nc, link.ref, link.pin)
    need = link.value_f or link.min_f
    best = None
    for q in parts:
        if q["ref"] in serving or q.get("dnp") or not is_capacitor(q):
            continue
        q_pad, ret = _other(q, link.net)
        value = _farads(q)
        if q_pad is None or ret != link.return_net or (need and (value or 0.0) < need * 0.999):
            continue
        got = leg(nc, src, _nodes_of(nc, q["ref"], q_pad), bd.stack)
        got.pop("_leg", None)
        if got["path"] == "track" and (best is None or got["length_mm"] < best["supply"]["length_mm"]):
            best = {"cap": q["ref"], "value_f": value, "supply": got}
    if best:
        s = entry["supply"]
        best["shorter_than_intended"] = s["path"] != "track" or best["supply"]["length_mm"] < s["length_mm"] - TIE_MM
    return best


def _rank(entries: list, review: dict, find) -> tuple[list, list]:
    """Rank measured links (missing, then pour, then the longest detours) and flag detours past the
    review heuristic. Returns (ranked, flagged)."""
    def key(e):
        s = e["supply"]
        tier = {"missing": 0, "pour": 1, "track": 2}.get(s["path"], 3)
        return (tier, -(e.get("detour_mm") or 0.0), -(s.get("vias") or 0), e["pin"])

    ranked = sorted((e for e in entries if "direct_mm" in e), key=key)
    flagged = []
    for i, e in enumerate(ranked, 1):
        e["rank"] = i
        s = e["supply"]
        if (s["path"] == "track" and e["direct_mm"] > 0 and e["detour_mm"] >= review["excess_mm"]
                and s["length_mm"] >= review["ratio"] * e["direct_mm"]):
            e["review_flag"] = True
            flagged.append(e)
            find("warning", CHECK, f"{e['pin']}:{e['cap']}: pads {e['direct_mm']} mm apart are joined by "
                 f"{s['length_mm']} mm of copper with {s['vias']} vias on {'/'.join(s['layers'])} (review flag, "
                 "not a limit)", refs=[e["pin"].split(".")[0], e["cap"]], net=e["net"], at_mm=e["at_mm"],
                 measured=s["length_mm"], action="route the bypass connection locally (see bypass.reserve)")
    return ranked, flagged


def audit(design: dict, dump: dict, stack, find, *, empty: str = "info") -> dict:
    """The bypass section for an already-read board. `find(severity, check, message, **fields)`
    collects findings; `empty` is the severity used when the design declares no bypass intent."""
    t0 = time.monotonic()
    parts = design.get("parts", [])
    by_ref = {p["ref"]: p for p in parts}
    links = intents(design, find)
    if not links:
        find(empty, CHECK, "no bypass intent found: no cap_to_ground requirement, placement hint or "
             "routing.bypass link", action=None if empty == "info" else "declare the intended capacitor for each supply pin")
    bd = _Board(dump, stack)
    serving: dict[str, set] = {}
    for link in links:
        serving.setdefault(f"{link.ref}.{link.pin}", set()).add(link.cap)

    entries = []
    for link in links:
        entry = {"pin": f"{link.ref}.{link.pin}", "cap": link.cap, "cap_pad": link.cap_pad, "net": link.net,
                 "return_net": link.return_net, "origin": link.origin, "value_f": link.value_f, "min_f": link.min_f}
        entry.update({k: v for k, v in (("source", link.source), ("limits", link.limits),
                                        ("notes", list(link.notes))) if v})
        entries.append(entry)
        if by_ref.get(link.cap, {}).get("dnp"):
            entry["supply"], entry["cap_dnp"] = {"path": "not_fitted"}, True
            fitted = sorted(c for c in serving[entry["pin"]] if not by_ref.get(c, {}).get("dnp"))
            msg = f"{link.name}: the intended capacitor {link.cap} is DNP"
            if fitted:
                find("warning", CHECK, f"{msg}; {', '.join(fitted)} is the fitted capacitor audited for this pin",
                     refs=[link.ref, link.cap], net=link.net)
            else:
                find("error", CHECK, f"{msg} and no fitted capacitor serves the pin", refs=[link.ref, link.cap],
                     net=link.net, action=f"fit {link.cap} or declare the fitted capacitor for {link.ref}.{link.pin}")
            continue
        if link.effective_f is not None:
            entry["effective_f"] = link.effective_f
            if not link.min_f or not link.source:
                find("unverified", CHECK, f"{link.name}: effective capacitance needs a source and model minimum",
                     refs=[link.ref, link.cap])
            elif link.effective_f < link.min_f:
                find("error", CHECK, f"{link.name}: effective capacitance below the required minimum",
                     measured=link.effective_f, limit=link.min_f, source=link.source, refs=[link.ref, link.cap])
        _measure(link, entry, bd, find)
        if "direct_mm" in entry:
            alt = _alternative(link, entry, parts, serving[entry["pin"]], bd)
            if alt:
                entry["alternative"] = alt

    pins: dict[tuple, list] = {}
    for link in links:
        if link.min_f and not by_ref.get(link.cap, {}).get("dnp"):
            pins.setdefault((link.ref, link.pin), []).append(link)
    for (ref, pin), group in pins.items():
        if not any((lk.value_f or 0.0) >= lk.min_f * 0.999 for lk in group):
            find("warning", CHECK, f"{ref}.{pin}: the part model asks for at least {group[0].min_f * 1e6:g} uF and the "
                 f"capacitors linked to the pin ({', '.join(lk.cap for lk in group)}) are all smaller",
                 refs=[ref, *(lk.cap for lk in group)], net=group[0].net, source=group[0].source)

    ranked, flagged = _rank(entries, _review(design), find)
    suggestions = [{"rank": e["rank"], "link": f"{e['pin']}:{e['cap']}", "do": _suggestion(e)}
                   for e in ranked if e["supply"]["path"] in ("missing", "pour") or e.get("review_flag")]
    reserve = [{"net": e["net"], "from": e["pin"], "to": f"{e['cap']}.{e['cap_pad']}",
                "layer": (e["shared_layers"] or [None])[0], "direct_mm": e["direct_mm"]} for e in ranked]
    if ranked:
        top = ", ".join(f"{e['pin']}:{e['cap']} {e['supply'].get('length_mm', e['supply'].get('to_pour_mm', '-'))} mm"
                        f" ({e['supply']['path']})" for e in ranked[:5])
        find("info", CHECK, f"{len(ranked)} bypass links measured; first for review: {top}")
    paths = [e["supply"]["path"] for e in entries]
    counts = {"links": len(entries), **{k: paths.count(k) for k in ("track", "pour", "missing", "not_fitted")},
              "review_flags": len(flagged)}
    return {"links": entries, "counts": counts, "review": {**_review(design), "kind": "heuristic, not a limit"},
            "suggestions": suggestions, "reserve": reserve, "ground_nets": sorted(ground_nets(design)),
            "limits": LIMITS, "seconds": round(time.monotonic() - t0, 2)}


# ---- standalone --------------------------------------------------------------------------------

def report(design: dict, dump: dict, stack=None) -> dict:
    """The standalone report on already-read inputs: status, findings and the bypass section."""
    from autoeda.kicad import audit as routing
    stack = stack or routing.stack_for(design, dump["copper_layers"])
    find = routing.Findings()
    section = audit(design, dump, stack, find, empty="unverified")
    order = {"error": 0, "unverified": 1, "warning": 2, "info": 3}
    findings = sorted(find, key=lambda f: order.get(f["severity"], 9))
    counts = {k: sum(1 for f in findings if f["severity"] == k) for k in order}
    status = "failed" if counts["error"] else "unverified" if counts["unverified"] else "passed"
    actions = list(dict.fromkeys(f["action"] for f in findings
                                 if f.get("action") and f["severity"] in ("error", "unverified")))
    return {"schema": SCHEMA, "status": status, "counts": counts, "findings": findings, "next_actions": actions,
            "bypass": section}


def run(design_path: Path, pcb: Path, out: Path | None = None, timeout_s: int = 300) -> dict:
    """Audit the bypass connections of `pcb` against `design_path`. Writes `bypass.json` beside the
    board (or to `out`) and returns the report; `status` is passed, failed or unverified."""
    from autoeda.kicad import audit as routing
    design_path, pcb = Path(design_path), Path(pcb)
    started = time.monotonic()
    header = {"board": {"path": str(pcb), "sha256": routing._sha(pcb)},
              "design": {"path": str(design_path), "sha256": routing._sha(design_path)}}
    try:
        design = json.loads(design_path.read_text(encoding="utf-8"))
        dump = routing.kicad_dump(pcb, timeout_s)
        if routing._sha(pcb) != header["board"]["sha256"]:
            raise routing.AuditToolError("Board changed during the audit")
        if routing._sha(design_path) != header["design"]["sha256"]:
            raise routing.AuditToolError("Design changed during the audit")
        from autoeda.project_library import scope
        with scope(design_path.parent):
            result = report(design, dump)
    except (routing.AuditToolError, OSError, json.JSONDecodeError) as e:
        msg = f"the bypass audit could not read its inputs: {e}"
        result = {"schema": SCHEMA, "status": "unverified", "counts": {"error": 0, "unverified": 1, "warning": 0, "info": 0},
                  "findings": [{"severity": "unverified", "check": "tool", "message": msg}],
                  "next_actions": ["fix the inputs or the KiCad install and run the audit again"], "limits": LIMITS}
    result = routing._clean({**result, **header, "seconds": round(time.monotonic() - started, 1)})
    target = Path(out) if out else pcb.parent / "bypass.json"
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_bytes(json.dumps(result, indent=1, allow_nan=False).encode("utf-8"))
    tmp.replace(target)
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("design", type=Path)
    ap.add_argument("pcb", type=Path)
    ap.add_argument("--out", type=Path, help="write the report here instead of beside the board")
    ap.add_argument("--timeout", type=int, default=300)
    a = ap.parse_args()
    r = run(a.design, a.pcb, a.out, a.timeout)
    print(json.dumps({"status": r["status"], "counts": r["counts"],
                      "report": str(a.out or a.pcb.parent / "bypass.json"),
                      "findings": [f"{f['severity']}: {f['message']}" for f in r["findings"][:40]]}, indent=1))
    return {"passed": 0, "unverified": 3, "failed": 1}[r["status"]]


if __name__ == "__main__":
    sys.exit(main())
