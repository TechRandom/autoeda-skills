"""Read and check the differential pair channels of a design (`design.routing.channels`).

No pcbnew here, so the rules can be tested anywhere. A channel:

    {"name": "storage", "speed_mbps": 480,
     "orientations": {"A": ["J1.A6", "J1.A7"], "B": ["J1.B6", "J1.B7"]},
     "legs": [{"nets": ["USB_DP", "USB_DN"], "to": ["U2.8", "U2.7"],
               "through": [["D1.1", "D1.3"], ["D1.6", "D1.4"]]},
              {"nets": ["OUT_DP", "OUT_DN"], "from": ["U2.3", "U2.4"], "to": ["U4.15", "U4.16"]}],
     "max_skew_mm": 1.25, "gap_mm": 0.2, "width_mm": 0.16, "layers": ["F.Cu"]}

Every pad pair lists the positive net's pad first. The first leg starts at the connector: at every
orientation's pads when `orientations` is given (one is routed, the others are linked to it), else
at its own `from`. Later legs start at their `from`. `through` pads are passed in order: two pad
pairs on one part are its flow-through lands, entered at the first and left at the second.
`"route": false` keeps a channel out (a slower channel that shares the first leg with a fast one).
Optional: `via_mm`, `via_drill_mm`, `max_link_mm` (an orientation link, default 3.5),
`link_layers` (layers an orientation link may use; default: `layers` first, then every other
signal layer next to a ground plane, because the links of a reversible connector interleave),
`reference` ("ground", default: every permitted layer must lie next to a ground plane; "any"),
`grid_mm` (search cell, default 0.1).
"""

from __future__ import annotations

import math

DEFAULT_LINK_MM = 3.5


class ChannelError(ValueError):
    pass


def _pad_pair(v, what: str) -> tuple[str, str]:
    if not (isinstance(v, (list, tuple)) and len(v) == 2 and all(isinstance(x, str) and "." in x for x in v)):
        raise ChannelError(f"{what} must be two pads named REF.PAD (positive first), not {v!r}")
    if v[0] == v[1]:
        raise ChannelError(f"{what} names the same pad twice: {v[0]}")
    return v[0], v[1]


def net_class(design: dict, net: str) -> dict:
    classes = design.get("netclasses") or {}
    for name, c in classes.items():
        if name != "Default" and net in (c.get("nets") or []):
            return c
    return classes.get("Default", {})


def channels(design: dict) -> list[dict]:
    """The channels to route, normalised; raises ChannelError on a malformed one."""
    raw = (design.get("routing") or {}).get("channels") or []
    if not isinstance(raw, list):
        raise ChannelError("routing.channels must be a list")
    out, names = [], set()
    for k, ch in enumerate(raw):
        name = str(ch.get("name") or f"channel{k + 1}")
        if name in names:
            raise ChannelError(f"two channels are called {name}")
        names.add(name)
        legs = ch.get("legs") or []
        if not legs:
            raise ChannelError(f"channel {name} has no legs")
        orient = {}
        for o, pads in (ch.get("orientations") or {}).items():
            orient[str(o)] = _pad_pair(pads, f"channel {name} orientation {o}")
        norm_legs = []
        for n, leg in enumerate(legs):
            what = f"channel {name} leg {n + 1}"
            nets = leg.get("nets")
            if not (isinstance(nets, list) and len(nets) == 2 and all(isinstance(x, str) and x for x in nets)
                    and nets[0] != nets[1]):
                raise ChannelError(f"{what}: nets must be two different net names (positive first)")
            if "to" not in leg:
                raise ChannelError(f"{what} has no 'to'")
            frm = leg.get("from")
            if n == 0 and frm is None and not orient:
                raise ChannelError(f"{what} needs 'from' or the channel's 'orientations'")
            if n > 0 and frm is None:
                raise ChannelError(f"{what} needs 'from' (only the first leg starts at the connector)")
            norm_legs.append({
                "nets": (nets[0], nets[1]),
                "from": _pad_pair(frm, f"{what} from") if frm is not None else None,
                "through": [_pad_pair(t, f"{what} through") for t in (leg.get("through") or [])],
                "to": _pad_pair(leg["to"], f"{what} to"),
            })
        first = norm_legs[0]
        if first["from"] is not None and orient:
            raise ChannelError(f"channel {name}: the first leg has both 'from' and the channel's 'orientations'")
        layers = ch.get("layers")
        for key in ("layers", "link_layers"):
            requested = ch.get(key)
            if requested is not None and not (isinstance(requested, list) and requested
                    and all(isinstance(x, str) and x.endswith(".Cu") for x in requested)
                    and len(set(requested)) == len(requested)):
                raise ChannelError(f"channel {name}: {key} must be a list of distinct copper layer names")
        if ch.get("reference", "ground") not in ("ground", "any"):
            raise ChannelError(f"channel {name}: reference must be ground or any")
        auxiliary = ch.get("crossover_layer")
        if auxiliary is not None and not (isinstance(auxiliary, str) and auxiliary.endswith(".Cu")):
            raise ChannelError(f"channel {name}: crossover_layer must name a copper layer")
        for key in ("gap_mm", "width_mm", "max_skew_mm", "via_mm", "via_drill_mm", "max_link_mm", "grid_mm"):
            if key in ch and not (type(ch[key]) in (int, float) and math.isfinite(ch[key]) and ch[key] > 0):
                raise ChannelError(f"channel {name}: {key} must be a positive number")
        cls = net_class(design, first["nets"][0])
        out.append({
            "name": name,
            "route": ch.get("route", True) is not False,
            "reserve": ch.get("reserve", True) is not False,
            "speed_mbps": ch.get("speed_mbps"),
            "orientations": orient,
            "legs": norm_legs,
            "max_skew_mm": float(ch.get("max_skew_mm", 1.25)),
            "width_mm": float(ch.get("width_mm") or cls.get("track_mm") or 0.2),
            "gap_mm": float(ch.get("gap_mm") or cls.get("clearance_mm") or 0.2),
            "layers": list(layers) if layers else None,
            "link_layers": list(ch.get("link_layers") or []) or None,
            "crossover_layer": auxiliary,
            "via_mm": float(ch.get("via_mm") or cls.get("via_mm") or 0.45),
            "via_drill_mm": float(ch.get("via_drill_mm") or cls.get("via_drill_mm") or 0.2),
            "max_link_mm": float(ch.get("max_link_mm", DEFAULT_LINK_MM)),
            "reference": ch.get("reference", "ground"),
            "grid_mm": float(ch.get("grid_mm", 0.1)),
        })
    return out


def leg_key(leg: dict, orientations: dict | None) -> tuple:
    """What a leg lays: two legs with the same key are one piece of copper."""
    starts = tuple(sorted(orientations.items())) if orientations and leg["from"] is None else (leg["from"],)
    return (leg["nets"], starts, tuple(leg["through"]), leg["to"])


def tasks(chs: list[dict], done: set[str] = frozenset()) -> tuple[list[dict], list[str]]:
    """The legs to lay, each once, in channel order: [{"key", "channel", "leg", "index",
    "orientations", "shared_with": [channel names]}], and problems (a pair of nets defined twice
    with different pads). Legs on nets in `done` are left out (already laid and protected)."""
    seen: dict[tuple, dict] = {}
    by_nets: dict[frozenset, tuple] = {}
    out, problems = [], []
    for ch in chs:
        if not ch["route"]:
            continue
        for n, leg in enumerate(ch["legs"]):
            ori = ch["orientations"] if n == 0 else None
            key = leg_key(leg, ori)
            nets = frozenset(leg["nets"])
            if nets & set(done):
                if not nets <= set(done):
                    problems.append(f"channel {ch['name']} leg {n + 1}: only one of {sorted(nets)} is protected already")
                continue
            if key in seen:
                seen[key]["shared_with"].append(ch["name"])
                continue
            if nets in by_nets and by_nets[nets] != key:
                problems.append(f"channel {ch['name']} leg {n + 1}: {sorted(nets)} is defined with other pads "
                                "in another channel")
                continue
            by_nets[nets] = key
            t = {"key": key, "channel": ch["name"], "leg": leg, "index": n, "orientations": ori or {},
                 "shared_with": []}
            seen[key] = t
            out.append(t)
    return out, problems


def waypoints(leg: dict, start: tuple[str, str]) -> list[tuple[str, str]]:
    """The pad pairs a leg passes, in order, from `start` (its `from` or an orientation's pads)."""
    return [start, *leg["through"], leg["to"]]


def ref_of(pad: str) -> str:
    return pad.rsplit(".", 1)[0]
