"""Differential-pair channels: placement scoring, corridor reservation and a fixed-board report.

A channel is a high-speed pair followed from a connector, through protection or a switch, to an
endpoint. It is declared in design["routing"]["channels"]:

    {"name": "storage", "speed_mbps": 480,
     "orientations": {"A": ["J1.A6", "J1.A7"], "B": ["J1.B6", "J1.B7"]},
     "legs": [{"nets": ["USB_DP", "USB_DN"], "to": ["U2.8", "U2.7"],
               "through": [["D1.1", "D1.3"], ["D1.6", "D1.4"]]},
              {"nets": ["OUT_DP", "OUT_DN"], "from": ["U2.3", "U2.4"], "to": ["U4.15", "U4.16"]}],
     "max_skew_mm": 1.25, "gap_mm": 0.2, "width_mm": 0.16, "layers": ["F.Cu"]}

Every pin pair is [positive, negative]. The first leg starts at each orientation's contacts (or at
its own "from"); every later leg needs its own "from" (a switch's output pins for this mode), as in
the routing audit (autoeda.kicad.channels, docs/channels.md). "through" lists
the pin pairs the pair must pass over in order (a clamp's flow-through lands). A channel with
"route": false (a full-speed firmware path that shares the first leg) is measured and reported but
neither scored nor reserved.

Geometry is a centreline estimate between pad centres: straight segments, no field solving. The
placer uses it to put the channel's parts first, keep a corridor clear for the pair and leave the
rest to the ordinary search. report(design) measures a placed board without changing it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from autoeda.kicad.footprints import load, mirrored, place_point, placed_box

# Placement settings (design["placement"]["channels"]); every key is optional.
PLACEMENT_DEFAULTS = {
    "enabled": True,      # false: channels are reported only, placement ignores them
    "weight": 1.0,        # scales every channel's pull on the search
    "clearance_mm": 0.3,  # free room each side of the pair's two tracks in the reserved corridor
    "seed": True,         # place the channel's parts first, before the rest
    "polish": True,       # after the search: try nearby spots and turns for the channel's parts
    "hold": False,        # keep the seeded parts where the seed put them for the rest of the search
}
CHANNEL_DEFAULTS = {"gap_mm": 0.2, "width_mm": 0.16, "layers": ["F.Cu"], "max_skew_mm": None, "speed_mbps": 12.0}

W_SKEW = 4.0      # per mm of skew beyond max_skew_mm (0.25 per mm when no limit is set)
W_CROSS = 10.0    # per polarity swap between two stages
W_ESCAPE = 1.0    # per mm of copper run under a part's own body to leave on the wrong side
W_DETOUR = 1.0    # per mm of estimated detour around a fixed part in the corridor
W_RESERVE = 60.0  # per mm of corridor a movable part sits in (times the search's penalty ramp)
SEED_BIG = 1800.0  # legality weight while seeding
REFINE_STEP_MM = 1.0  # largest typical move of a seeded channel part during the search (no swaps)


@dataclass(frozen=True)
class Pin:
    ref: str
    pad: str

    def __str__(self) -> str:
        return f"{self.ref}.{self.pad}"


Pair = tuple[Pin, Pin]


@dataclass(frozen=True)
class Leg:
    nets: tuple[str, str]
    start: Pair | None        # None: the channel's orientation contacts (first leg only)
    stages: tuple[Pair, ...]  # through pairs, then the "to" pair


@dataclass(frozen=True)
class Channel:
    name: str
    route: bool
    speed_mbps: float
    weight: float
    max_skew_mm: float | None
    gap_mm: float
    width_mm: float
    layers: tuple[str, ...]
    orientations: tuple[tuple[str, Pair], ...]
    legs: tuple[Leg, ...]

    @property
    def mask(self) -> int:
        """Faces the route may use: 1 top, 2 bottom (inner layers carry no parts)."""
        return (1 if "F.Cu" in self.layers else 0) | (2 if "B.Cu" in self.layers else 0)

    def waypoints(self, orient: Pair | None) -> list[list[Pair]]:
        """Per leg, the pin pairs the pair passes in order."""
        out = []
        for k, leg in enumerate(self.legs):
            start = leg.start or (orient if k == 0 else None)
            out.append(([start] if start else []) + list(leg.stages))
        return out

    def refs(self) -> set[str]:
        return {pin.ref for _, pair in self.orientations for pin in pair} | {
            pin.ref for leg in self.legs for pair in ((leg.start,) if leg.start else ()) + leg.stages for pin in pair}


# -- spec ------------------------------------------------------------------------------------
def present(design: dict) -> bool:
    return bool((design.get("routing") or {}).get("channels"))


def settings(design: dict) -> dict:
    given = (design.get("placement") or {}).get("channels") or {}
    if not isinstance(given, dict):
        raise ValueError("placement.channels must be an object")
    unknown = set(given) - set(PLACEMENT_DEFAULTS)
    if unknown:
        raise ValueError(f"placement.channels: unknown keys {sorted(unknown)}")
    return PLACEMENT_DEFAULTS | given


def _num(v, what: str, lo: float = 0.0, allow_none: bool = False) -> float | None:
    if v is None and allow_none:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < lo:
        raise ValueError(f"{what} must be a number >= {lo:g}, not {v!r}")
    return float(v)


def parse(design: dict) -> list[Channel]:
    """The channels in design["routing"]["channels"], checked against the parts' pads and nets.

    Raises ValueError listing every problem: an unknown part or pad, a pin on the wrong net, a leg
    with no start."""
    raw = (design.get("routing") or {}).get("channels") or []
    if not isinstance(raw, list):
        raise ValueError("routing.channels must be a list")
    pads = {p["ref"]: p.get("pads", {}) for p in design.get("parts", [])}
    errors: list[str] = []
    out: list[Channel] = []
    names: set[str] = set()

    def pin(text, where: str, net: str | None) -> Pin | None:
        if not isinstance(text, str) or "." not in text:
            errors.append(f"{where}: {text!r} is not 'REF.PAD'")
            return None
        ref, pad = text.split(".", 1)
        if ref not in pads:
            errors.append(f"{where}: no part {ref}")
            return None
        if pad not in pads[ref]:
            errors.append(f"{where}: {ref} has no pad {pad} with a net")
            return None
        if net is not None and pads[ref][pad] != net:
            errors.append(f"{where}: {ref}.{pad} is on {pads[ref][pad]}, not {net}")
        return Pin(ref, pad)

    def pair(v, where: str, nets) -> Pair | None:
        if not (isinstance(v, (list, tuple)) and len(v) == 2):
            errors.append(f"{where}: a pin pair is [positive, negative], not {v!r}")
            return None
        a, b = pin(v[0], f"{where}[0]", nets[0] if nets else None), pin(v[1], f"{where}[1]", nets[1] if nets else None)
        return (a, b) if a and b else None

    for k, c in enumerate(raw):
        where = f"routing.channels[{k}]"
        if not isinstance(c, dict):
            errors.append(f"{where} must be an object")
            continue
        name = str(c.get("name") or f"channel{k + 1}")
        where = f"channel '{name}'"
        if name in names:
            errors.append(f"{where}: name used twice")
        names.add(name)
        try:
            speed = _num(c.get("speed_mbps", CHANNEL_DEFAULTS["speed_mbps"]), f"{where}: speed_mbps", 0.001)
            gap = _num(c.get("gap_mm", CHANNEL_DEFAULTS["gap_mm"]), f"{where}: gap_mm", 0.01)
            width = _num(c.get("width_mm", CHANNEL_DEFAULTS["width_mm"]), f"{where}: width_mm", 0.01)
            skew = _num(c.get("max_skew_mm", CHANNEL_DEFAULTS["max_skew_mm"]), f"{where}: max_skew_mm", 0.0, True)
            weight = _num(c["weight"], f"{where}: weight", 0.0) if "weight" in c else \
                min(6.0, max(1.0, math.sqrt(speed / 12.0)))
        except ValueError as e:
            errors.append(str(e))
            continue
        layers = c.get("layers", CHANNEL_DEFAULTS["layers"])
        if not (isinstance(layers, list) and layers and all(isinstance(x, str) and x.endswith(".Cu") for x in layers)):
            errors.append(f"{where}: layers must be a list of copper layers such as ['F.Cu']")
            continue
        legs_raw = c.get("legs")
        if not (isinstance(legs_raw, list) and legs_raw):
            errors.append(f"{where}: needs at least one leg")
            continue
        legs: list[Leg] = []
        bad = False
        for n, lg in enumerate(legs_raw):
            lw = f"{where} leg {n + 1}"
            if not isinstance(lg, dict):
                errors.append(f"{lw} must be an object")
                bad = True
                continue
            nets = lg.get("nets")
            if not (isinstance(nets, list) and len(nets) == 2 and all(isinstance(x, str) for x in nets) and nets[0] != nets[1]):
                errors.append(f"{lw}: nets must be [positive net, negative net]")
                bad = True
                continue
            if n and "from" not in lg:
                errors.append(f"{lw}: needs 'from' (the pins this leg starts at)")
                bad = True
                continue
            start = pair(lg["from"], f"{lw} from", nets) if "from" in lg else None
            through = lg.get("through") or []
            if not isinstance(through, list):
                errors.append(f"{lw}: through must be a list of pin pairs")
                bad = True
                continue
            stages = [pair(t, f"{lw} through[{m}]", nets) for m, t in enumerate(through)]
            if "to" not in lg:
                errors.append(f"{lw}: needs 'to'")
                bad = True
                continue
            stages.append(pair(lg["to"], f"{lw} to", nets))
            if "from" in lg and start is None or any(s is None for s in stages):
                bad = True
                continue
            legs.append(Leg((nets[0], nets[1]), start, tuple(stages)))
        orients_raw = c.get("orientations") or {}
        if not isinstance(orients_raw, dict):
            errors.append(f"{where}: orientations must be an object of name: [positive, negative]")
            continue
        first_nets = legs[0].nets if legs and not bad else None
        orients = []
        for oname, v in orients_raw.items():
            p = pair(v, f"{where} orientation {oname}", first_nets)
            if p:
                orients.append((str(oname), p))
            else:
                bad = True
        if bad:
            continue
        if legs[0].start is None and not orients:
            errors.append(f"{where}: the first leg needs 'from' or the channel needs 'orientations'")
            continue
        route = c.get("route", True)
        if not isinstance(route, bool):
            errors.append(f"{where}: route must be true or false")
            continue
        out.append(Channel(name, route, speed, weight, skew, gap, width, tuple(layers), tuple(orients), tuple(legs)))
    if errors:
        raise ValueError("routing.channels: " + "; ".join(errors))
    return out


# -- geometry --------------------------------------------------------------------------------
def _clip(a, b, box) -> float:
    """Length of segment a-b inside an axis-aligned box (Liang-Barsky)."""
    (ax, ay), (bx, by) = a, b
    dx, dy = bx - ax, by - ay
    t0, t1 = 0.0, 1.0
    for p, q in ((-dx, ax - box[0]), (dx, box[2] - ax), (-dy, ay - box[1]), (dy, box[3] - ay)):
        if abs(p) < 1e-12:
            if q < 0:
                return 0.0
            continue
        r = q / p
        if p < 0:
            if r > t1:
                return 0.0
            t0 = max(t0, r)
        else:
            if r < t0:
                return 0.0
            t1 = min(t1, r)
    return max(0.0, t1 - t0) * math.hypot(dx, dy)


def _detour(a, b, box) -> float:
    """Rough extra length to go round a box the segment a-b runs into: twice the smaller sideways
    shift that clears it."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    n = math.hypot(dx, dy)
    if n < 1e-9:
        return 0.0
    nx, ny = -dy / n, dx / n
    offs = [(x - a[0]) * nx + (y - a[1]) * ny for x in (box[0], box[2]) for y in (box[1], box[3])]
    return 2.0 * max(0.0, min(max(offs), -min(offs)))


def _mid(p, q):
    return ((p[0] + q[0]) / 2, (p[1] + q[1]) / 2)


def _escape(m, q, body) -> float:
    """Copper run under a part's own body when its pair at m heads for q through a side other than
    the one nearest the pads. 0 when it leaves the natural way."""
    x0, y0, x1, y1 = body
    if not (x0 < m[0] < x1 and y0 < m[1] < y1) or (x0 <= q[0] <= x1 and y0 <= q[1] <= y1):
        return 0.0
    dist = {"l": m[0] - x0, "r": x1 - m[0], "t": m[1] - y0, "b": y1 - m[1]}
    near = min(dist.values())
    natural = {s for s, d in dist.items() if d <= near + 0.3}
    dx, dy = q[0] - m[0], q[1] - m[1]
    hits = []
    if dx < 0:
        hits.append((dist["l"] / -dx, "l"))
    if dx > 0:
        hits.append((dist["r"] / dx, "r"))
    if dy < 0:
        hits.append((dist["t"] / -dy, "t"))
    if dy > 0:
        hits.append((dist["b"] / dy, "b"))
    if not hits:
        return 0.0
    t, side = min(hits)
    return 0.0 if side in natural else t * math.hypot(dx, dy)


def _cross(d, p, n) -> float:
    return d[0] * (p[1] - n[1]) - d[1] * (p[0] - n[0])


class Geo:
    """Where pads and bodies are. Subclasses answer for a placer in progress or a placed design."""

    def pad(self, pin: Pin) -> tuple[float, float]:
        raise NotImplementedError

    def body(self, ref: str) -> tuple:
        raise NotImplementedError

    def face(self, pin: Pin) -> int:
        raise NotImplementedError

    def others(self):
        """(ref, group, box, sides, fixed) for every part that may stand in a corridor."""
        raise NotImplementedError


class DesignGeo(Geo):
    """A placed design as it stands (every position fixed). Bottom parts use the mirrored footprint
    at the stored angle, as the placer does."""

    def __init__(self, design: dict):
        self.parts = {}
        self.missing = []
        for p in design.get("parts", []):
            if "at_mm" not in p:
                self.missing.append(p["ref"])
                continue
            bottom = p.get("side") == "bottom"
            fp = mirrored(load(p["footprint"])) if bottom else load(p["footprint"])
            at, rot = tuple(p["at_mm"]), p.get("rot_deg", 0)
            through = any(pd.drill > 0 for pd in fp.pads)
            self.parts[p["ref"]] = (fp, at, rot, bottom, 3 if through else (2 if bottom else 1))

    def pad(self, pin):
        fp, at, rot, _, _ = self.parts[pin.ref]
        pads = fp.pads_named(pin.pad)
        return place_point(pads[0].x, pads[0].y, at, rot) if pads else at

    def body(self, ref):
        fp, at, rot, _, _ = self.parts[ref]
        return placed_box(fp, at, rot)

    def face(self, pin):
        fp, _, _, bottom, _ = self.parts[pin.ref]
        pads = fp.pads_named(pin.pad)
        return 3 if pads and pads[0].drill > 0 else (2 if bottom else 1)

    def others(self):
        for ref, (_, _, _, _, sides) in self.parts.items():
            yield ref, ref, self.body(ref), sides, True


@dataclass
class Segment:
    a: tuple
    b: tuple
    hw: float          # corridor half-width
    exempt: frozenset  # refs that may stand in it (the pins' own parts, parts on the leg's nets)
    mask: int
    channel: str
    leg: int
    span: str
    bbox: tuple = (0, 0, 0, 0)

    def __post_init__(self):
        self.bbox = (min(self.a[0], self.b[0]) - self.hw, min(self.a[1], self.b[1]) - self.hw,
                     max(self.a[0], self.b[0]) + self.hw, max(self.a[1], self.b[1]) + self.hw)

    def blocked(self, box) -> float:
        if box[2] < self.bbox[0] or box[0] > self.bbox[2] or box[3] < self.bbox[1] or box[1] > self.bbox[3]:
            return 0.0
        h = self.hw
        return _clip(self.a, self.b, (box[0] - h, box[1] - h, box[2] + h, box[3] + h))


def _pairtxt(pr: Pair) -> str:
    return f"{pr[0]}/{pr[1]}"


def corridors(ch: Channel, geo: Geo, clearance: float, on_nets: dict[str, set], active=None) -> list[Segment]:
    """The reserved strip along the pair's centreline, one segment per span between stages. The
    first span starts at the mean of all orientations' contacts (they sit side by side)."""
    hw = ch.width_mm + ch.gap_mm / 2 + clearance
    segs = []
    starts = [o for _, o in ch.orientations]
    for k, (leg, pts) in enumerate(zip(ch.legs, ch.waypoints(starts[0] if starts else None))):
        if k == 0 and leg.start is None and len(starts) > 1:
            mids = [_mid(geo.pad(p), geo.pad(n)) for p, n in starts]
            first = (sum(m[0] for m in mids) / len(mids), sum(m[1] for m in mids) / len(mids))
            refs0 = {pin.ref for o in starts for pin in o}
        else:
            first = None
        exempt_nets = on_nets.get(leg.nets[0], set()) | on_nets.get(leg.nets[1], set())
        pts = [pr for pr in pts if active is None or (pr[0].ref in active and pr[1].ref in active)]
        for s in range(len(pts) - 1):
            p0, p1 = pts[s], pts[s + 1]
            # a flow-through span across one part is still copper; that part's body is exempt
            a = _mid(geo.pad(p0[0]), geo.pad(p0[1]))
            if s == 0 and first is not None and pts[0] in starts:
                a = first
                refs = refs0
            else:
                refs = {p0[0].ref, p0[1].ref}
            b = _mid(geo.pad(p1[0]), geo.pad(p1[1]))
            segs.append(Segment(a, b, hw, frozenset(refs | {p1[0].ref, p1[1].ref} | exempt_nets), ch.mask,
                                ch.name, k, f"{_pairtxt(p0)} -> {_pairtxt(p1)}"))
    return segs


def measure(ch: Channel, geo: Geo, segs: list[Segment] | None = None, active=None) -> dict:
    """Lengths, skew, polarity swaps, blocked escapes and minimum vias per orientation, with the
    cost the placer minimises. `active` limits the measurement to pins on those parts (seeding)."""
    starts = list(ch.orientations) or [("-", None)]
    mask = ch.mask
    rows = []
    for oname, orient in starts:
        legs_out = []
        tot_p = tot_n = esc = 0.0
        crossings, escapes, vias = [], [], [0, 0]
        for k, pts in enumerate(ch.waypoints(orient)):
            pts = [pr for pr in pts if active is None or (pr[0].ref in active and pr[1].ref in active)]
            lp = ln = 0.0
            for pr in pts:
                for c in (0, 1):
                    if not geo.face(pr[c]) & mask:
                        vias[c] += 1
            for s in range(len(pts) - 1):
                (p0, n0), (p1, n1) = pts[s], pts[s + 1]
                P0, N0, P1, N1 = geo.pad(p0), geo.pad(n0), geo.pad(p1), geo.pad(n1)
                lp += math.dist(P0, P1)
                ln += math.dist(N0, N1)
                m0, m1 = _mid(P0, N0), _mid(P1, N1)
                d = (m1[0] - m0[0], m1[1] - m0[1])
                if math.hypot(*d) > 1e-6 and _cross(d, P0, N0) * _cross(d, P1, N1) < 0:
                    crossings.append({"at": f"{_pairtxt(pts[s])} -> {_pairtxt(pts[s + 1])}",
                                      "orientation_contacts": k == 0 and s == 0 and orient is not None
                                      and pts[0] == orient and len(starts) > 1})
                if p0.ref == p1.ref:  # flow-through across one part
                    continue
                for here, there, (hp, hn) in ((m0, m1, pts[s]), (m1, m0, pts[s + 1])):
                    if hp.ref == hn.ref:
                        e = _escape(here, there, geo.body(hp.ref))
                        if e > 1e-6:
                            esc += e
                            escapes.append({"at": _pairtxt((hp, hn)), "under_body_mm": round(e, 3)})
            legs_out.append({"nets": list(ch.legs[k].nets), "p_mm": round(lp, 3), "n_mm": round(ln, 3),
                             "skew_mm": round(lp - ln, 3)})
            tot_p += lp
            tot_n += ln
        skew = tot_p - tot_n
        rows.append({"name": oname, "p_mm": round(tot_p, 3), "n_mm": round(tot_n, 3), "skew_mm": round(skew, 3),
                     "skew_ok": ch.max_skew_mm is None or abs(skew) <= ch.max_skew_mm + 1e-9,
                     "crossings": crossings, "escapes_blocked": escapes, "vias_min": vias, "legs": legs_out,
                     "_cost": (tot_p + tot_n) / 2
                     + (W_SKEW * max(0.0, abs(skew) - ch.max_skew_mm) if ch.max_skew_mm is not None else 0.25 * W_SKEW * abs(skew))
                     + W_CROSS * len(crossings) + W_ESCAPE * esc})
    return {"orientations": rows, "cost": ch.weight * sum(r["_cost"] for r in rows) / len(rows)}


def blockers(segs: list[Segment], geo: Geo) -> list[dict]:
    """Parts standing in a corridor: fixed ones cost a detour, movable ones break the reservation."""
    out = []
    for ref, group, box, sides, fixed in geo.others():
        for sg in segs:
            if ref in sg.exempt or group in sg.exempt or not (sides & sg.mask):
                continue
            mm = sg.blocked(box)
            if mm > 1e-6:
                out.append({"ref": group, "fixed": fixed, "leg": sg.leg + 1, "span": sg.span,
                            "mm": round(mm, 3), "detour_mm": round(_detour(sg.a, sg.b, box), 3) if fixed else 0.0})
    return out


def nets_index(design: dict) -> dict[str, set]:
    on: dict[str, set] = {}
    for p in design.get("parts", []):
        for net in p.get("pads", {}).values():
            on.setdefault(net, set()).add(p["ref"])
    return on


def evaluate(chans: list[Channel], geo: Geo, design: dict, clearance: float) -> dict:
    """The full channel report for whatever `geo` describes."""
    on = nets_index(design)
    rows, all_ok = [], True
    for ch in chans:
        segs = corridors(ch, geo, clearance, on)
        m = measure(ch, geo)
        blk = blockers(segs, geo)
        problems = []
        for o in m["orientations"]:
            if not o["skew_ok"]:
                problems.append(f"orientation {o['name']}: skew {o['skew_mm']:+.3f} mm exceeds {ch.max_skew_mm:g} mm")
            for c in o["crossings"]:
                if not c["orientation_contacts"]:
                    problems.append(f"orientation {o['name']}: polarity swaps between {c['at']}")
            for e in o["escapes_blocked"]:
                problems.append(f"orientation {o['name']}: the pair at {e['at']} runs {e['under_body_mm']:.2f} mm "
                                "under its own part to leave on the far side")
            if any(o["vias_min"]):
                problems.append(f"orientation {o['name']}: at least {o['vias_min'][0]}/{o['vias_min'][1]} vias "
                                f"(P/N) to reach pads off {', '.join(ch.layers)}")
        for b in blk:
            problems.append(f"{b['ref']} stands {b['mm']:.2f} mm in the corridor of leg {b['leg']} ({b['span']})"
                            + (f", about {b['detour_mm']:.1f} mm detour" if b["detour_mm"] > 0.05
                               else " (squeezes the corridor)" if b["fixed"] else " (movable: should move)"))
        detour = sum(b["detour_mm"] for b in blk)
        ok = not problems
        all_ok = all_ok and (ok or not ch.route)
        notes = []
        if any(c["orientation_contacts"] for o in m["orientations"] for c in o["crossings"]):
            notes.append("the orientations' contacts lie in opposite polarity order (as on a USB Type-C "
                         "receptacle), so one orientation swaps at the connector; joining them there is expected")
        if not ch.route:
            notes.append("route: false — measured only, not scored or reserved during placement")
        rows.append({
            "name": ch.name, "route": ch.route, "speed_mbps": ch.speed_mbps, "weight": round(ch.weight, 3),
            "max_skew_mm": ch.max_skew_mm, "gap_mm": ch.gap_mm, "width_mm": ch.width_mm, "layers": list(ch.layers),
            "orientations": [{k: v for k, v in o.items() if not k.startswith("_")} for o in m["orientations"]],
            "corridor": {"half_width_mm": round(segs[0].hw, 3) if segs else None,
                         "segments": [{"leg": s.leg + 1, "span": s.span, "a_mm": [round(v, 3) for v in s.a],
                                       "b_mm": [round(v, 3) for v in s.b]} for s in segs]},
            "blockers": blk, "detour_mm": round(detour, 3),
            "score": round(m["cost"] + ch.weight * W_DETOUR * detour, 3),
            "problems": problems, "notes": notes, "ok": ok})
    shared = _shared_legs(chans)
    return {"ok": all_ok, "channels": rows, "shared_legs": shared, "problems": [
        f"{r['name']}: {p}" for r in rows if r["route"] for p in r["problems"]],
        "method": "straight centreline between pad centres; no field solving, vias or package transit"}


def _shared_legs(chans: list[Channel]) -> list[dict]:
    seen: dict = {}
    out = []
    for ch in chans:
        for k, leg in enumerate(ch.legs):
            key = (leg.nets, leg.stages)
            if key in seen and seen[key][0] != ch.name:
                out.append({"leg": f"{ch.name} leg {k + 1}", "same_as": f"{seen[key][0]} leg {seen[key][1] + 1}"})
            else:
                seen.setdefault(key, (ch.name, k))
    return out


def report(design: dict) -> dict:
    """Measure the channels of a placed design. Pure: reads footprints, changes nothing.

    Returns {"ok", "channels": [...], "problems": [...]}; with no channels, {"ok": True, "channels": []}."""
    if not present(design):
        return {"ok": True, "channels": [], "problems": []}
    try:
        chans = parse(design)
        clearance = settings(design)["clearance_mm"]
    except ValueError as e:
        return {"ok": False, "channels": [], "problems": [str(e)]}
    geo = DesignGeo(design)
    need = set().union(*(ch.refs() for ch in chans))
    missing = sorted(need & set(geo.missing))
    if missing:
        return {"ok": False, "channels": [], "problems": [f"not placed yet: {', '.join(missing)}"]}
    return evaluate(chans, geo, design, clearance)


# -- placer side -----------------------------------------------------------------------------
class PlacerGeo(Geo):
    def __init__(self, pl, idx: dict, bottom: set):
        self.pl, self.idx, self.bottom = pl, idx, bottom

    def pad(self, pin):
        return self.pl.pad_xy(self.idx[pin.ref], pin.pad)

    def body(self, ref):
        return self.pl.box(self.idx[ref], 0.0, False)

    def face(self, pin):
        pads = self.pl.items[self.idx[pin.ref]].fp.pads_named(pin.pad)
        return 3 if pads and pads[0].drill > 0 else (2 if pin.ref in self.bottom else 1)

    def others(self):
        for i, it in enumerate(self.pl.items):
            yield it.ref, it.group or it.ref, self.pl.box(i, 0.0, False), it.sides, it.fixed


class Planner:
    """The placer's view of the channels: a cost term, a corridor reservation, a seed and a polish."""

    def __init__(self, pl):
        self.pl = pl
        d = pl.design
        self.cfg = settings(d)
        self.all = parse(d)
        self.chans = [c for c in self.all if c.route] if self.cfg["enabled"] else []
        self.idx = {it.ref: i for i, it in enumerate(pl.items) if not it.ghost and not it.hole}
        self.geo = PlacerGeo(pl, self.idx, {p["ref"] for p in d["parts"] if p.get("side") == "bottom"})
        self.on = nets_index(d)
        self.clear = float(self.cfg["clearance_mm"])
        self.parts = frozenset(self.idx[r] for c in self.chans for r in c.refs())
        order: list[int] = []
        for c in sorted(self.chans, key=lambda c: -c.weight):
            for _, o in c.orientations:
                order += [self.idx[p.ref] for p in o]
            for leg in c.legs:
                for pr in ((leg.start,) if leg.start else ()) + leg.stages:
                    order += [self.idx[p.ref] for p in pr]
        self.order = list(dict.fromkeys(order))
        self._key = None
        self._geom = 0.0
        self._segs: list[Segment] = []

    # cached geometry, refreshed when a channel part moves
    def _state(self):
        items = self.pl.items
        key = tuple((items[i].x, items[i].y, items[i].rot) for i in self.order)
        if key != self._key:
            self._key = key
            self._segs = [s for c in self.chans for s in corridors(c, self.geo, self.clear, self.on)]
            cost = sum(measure(c, self.geo)["cost"] for c in self.chans)
            weight = {c.name: c.weight for c in self.chans}
            for i, it in enumerate(items):
                if not it.fixed:
                    continue
                box = self.pl.box(i, 0.0, False)
                for s in self._segs:
                    if it.ref in s.exempt or (it.group or it.ref) in s.exempt or not (it.sides & s.mask):
                        continue
                    if s.blocked(box) > 1e-9:
                        cost += weight[s.channel] * W_DETOUR * _detour(s.a, s.b, box)
            self._geom = cost * self.cfg["weight"]
        return self._geom, self._segs

    def reserve(self, i: int) -> float:
        """mm of corridor movable part i stands in."""
        it = self.pl.items[i]
        if it.fixed:
            return 0.0
        _, segs = self._state()
        box = self.pl.box(i, 0.0, False)
        group = it.group or it.ref
        v = 0.0
        for s in segs:
            if (it.sides & s.mask) and it.ref not in s.exempt and group not in s.exempt:
                v += s.blocked(box)
        return v

    def _touches(self, parts) -> bool:
        return any(i in self.parts for i in parts)

    def breach(self, parts) -> float:
        if self._touches(parts):
            return sum(self.reserve(j) for j in range(len(self.pl.items)))
        return sum(self.reserve(i) for i in parts)

    def cost(self, parts) -> float:
        pen = self.pl.pen * W_RESERVE
        if self._touches(parts):
            geom, _ = self._state()
            return geom + pen * sum(self.reserve(j) for j in range(len(self.pl.items)))
        return pen * sum(self.reserve(i) for i in parts)

    # seeding: the channel's parts go first, judged against what is fixed and each other
    def _seed_cost(self, i: int, known: set[int]) -> float:
        pl = self.pl
        v = pl.outside(i) + sum(pl.overlap(i, j) for j in known if j != i)
        active = {pl.items[j].ref for j in known | {i}}
        c = 0.0
        for ch in self.chans:
            if pl.items[i].ref not in ch.refs():
                continue
            c += measure(ch, self.geo, active=active)["cost"]
            for s in corridors(ch, self.geo, self.clear, self.on, active=active):
                for j in known:
                    it = pl.items[j]
                    if j == i or it.ref in s.exempt or (it.group or it.ref) in s.exempt or not (it.sides & s.mask):
                        continue
                    box = pl.box(j, 0.0, False)
                    if s.blocked(box) > 1e-9:
                        c += ch.weight * W_DETOUR * _detour(s.a, s.b, box) if it.fixed else W_RESERVE * s.blocked(box)
        for k in pl.part_near[i]:
            t = pl.near[k]
            if t.point is not None or {t.a, t.b} <= known | {i}:
                c += pl.near_cost(k)
        return SEED_BIG * v + c

    def seed(self) -> list[str]:
        """Put the channel's movable parts first, before the search: a coarse grid over the region
        around the pins already known, every allowed turn, then a finer look nearby. Deterministic
        (no random numbers), so every restart starts the channel the same way."""
        pl = self.pl
        if not (self.chans and self.cfg["seed"]):
            return []
        movable = [i for i in self.order if not pl.items[i].fixed]
        if not movable:
            return []
        saved_pen = pl.pen
        pl.pen = 30.0
        fixed = {j for j, it in enumerate(pl.items) if it.fixed}
        done: set[int] = set()
        span = max(pl.w, pl.h)
        step = max(0.5, min(2.0, span / 40))
        for rnd in range(3):
            for i in movable:
                known = fixed | done | ({j for j in movable if j != i} if rnd else set())
                it = pl.items[i]
                if rnd == 0:
                    pts = [pl.pad_xy(j, p.pad) for c in self.chans if it.ref in c.refs()
                           for j, p in ((self.idx[p.ref], p) for p in self._pins(c)) if j in known]
                    margin = max(8.0, 0.2 * span)
                    if pts:
                        x0 = max(pl.ox, min(p[0] for p in pts) - margin)
                        x1 = min(pl.ox + pl.w, max(p[0] for p in pts) + margin)
                        y0 = max(pl.oy, min(p[1] for p in pts) - margin)
                        y1 = min(pl.oy + pl.h, max(p[1] for p in pts) + margin)
                    else:
                        x0, y0, x1, y1 = pl.ox, pl.oy, pl.ox + pl.w, pl.oy + pl.h
                    xs = [x0 + step * k for k in range(int((x1 - x0) / step) + 1)]
                    ys = [y0 + step * k for k in range(int((y1 - y0) / step) + 1)]
                    cands = [(x, y) for y in ys for x in xs]
                else:
                    cands = [(it.x + dx, it.y + dy) for dx, dy in _ring(4.0, 0.5)]
                if it.edge in ("left", "right"):
                    cands = [(it.x, y) for _, y in cands]
                elif it.edge in ("top", "bottom"):
                    cands = [(x, it.y) for x, _ in cands]
                best = None
                for x, y in dict.fromkeys(cands):
                    for rot in it.rotations:
                        it.x, it.y, it.rot = x, y, rot
                        c = self._seed_cost(i, known)
                        if best is None or c < best[0] - 1e-9:
                            best = (c, x, y, rot)
                _, bx, by, br = best
                for dx, dy in _ring(step, 0.25):
                    x, y = bx + dx, by + dy
                    if it.edge in ("left", "right"):
                        x = bx
                    if it.edge in ("top", "bottom"):
                        y = by
                    it.x, it.y, it.rot = x, y, br
                    c = self._seed_cost(i, known)
                    if c < best[0] - 1e-9:
                        best = (c, x, y, br)
                it.x, it.y, it.rot = best[1], best[2], best[3]
                done.add(i)
        pl.pen = saved_pen
        self._key = None
        held = []
        if self.cfg["hold"]:
            for i in movable:
                pl.items[i].fixed = True
                pl.items[i].rotations = (pl.items[i].rot,)
                held.append(pl.items[i].ref)
        self.seeded = {pl.items[i].ref: [round(pl.items[i].x, 3), round(pl.items[i].y, 3), pl.items[i].rot] for i in movable}
        return held

    def _pins(self, c: Channel):
        for _, o in c.orientations:
            yield from o
        for leg in c.legs:
            for pr in ((leg.start,) if leg.start else ()) + leg.stages:
                yield from pr

    def polish(self) -> int:
        """After the search: try spots up to 2 mm away and every allowed turn for each channel part;
        keep one that lowers the cost without breaking any rule. Returns the number of parts moved."""
        pl = self.pl
        if not (self.chans and self.cfg["polish"]):
            return 0
        moved = 0
        for i in self.order:
            it = pl.items[i]
            if it.fixed:
                continue
            home = (it.x, it.y, it.rot)
            base_v = pl._breach(i)
            best = (pl._cost(i), home)
            for rot in it.rotations:
                for dx, dy in _ring(2.0, 0.25):
                    if (dx and it.edge in ("left", "right")) or (dy and it.edge in ("top", "bottom")):
                        continue
                    it.x, it.y, it.rot = home[0] + dx, home[1] + dy, rot
                    pl._sync(i)
                    if pl._breach(i) > base_v + 1e-9:
                        continue
                    c = pl._cost(i)
                    if c < best[0] - 1e-6:
                        best = (c, (it.x, it.y, it.rot))
            it.x, it.y, it.rot = best[1]
            pl._sync(i)
            moved += best[1] != home
        return moved

    def report(self) -> dict:
        rep = evaluate(self.all, self.geo, self.pl.design, self.clear)
        rep["placement"] = {k: self.cfg[k] for k in ("enabled", "weight", "clearance_mm", "seed", "polish", "hold")}
        if getattr(self, "seeded", None):
            rep["placement"]["seeded"] = self.seeded
        return rep


def _ring(radius: float, grid: float) -> list[tuple[float, float]]:
    n = int(radius / grid)
    pts = [(x * grid, y * grid) for x in range(-n, n + 1) for y in range(-n, n + 1)
           if (x * x + y * y) * grid * grid <= radius * radius + 1e-9]
    return sorted(pts, key=lambda q: (q[0] * q[0] + q[1] * q[1], q))
