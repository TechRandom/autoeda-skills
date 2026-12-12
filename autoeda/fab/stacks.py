"""The layer stacks a board can be built on, and what each one means for the design.

A design names its ground and main supply net once (`board.stack`: `{"ground": "GND", "power":
"+3V3", "layers": "auto" | 2 | 4 | 6}`); `apply()` turns a layer count into the layer roles: which
layers are planes, where the pours go, whether a plane via may sit in a pad, and the track width of
every net class that asks for an impedance (`"pair_ohm": 90`). `autoeda.checks.layers` chooses the
count when it is "auto".

Sources (JLCPCB, read 2026-11-16): jlcpcb.com/impedance for the builds; jlcpcb.com/capabilities/
pcb-capabilities for "Epoxy Filled & Capped ... is the default for 6-layer and above multilayer
boards", "Compatible with via diameters from 0.15 to 0.55 mm", and no HASL on six layers and more.
"""

from __future__ import annotations

from autoeda.checks.impedance import loose_pair_width

STACKS = {
    2: {"name": "two layers, 1.6 mm", "signal": ["F.Cu", "B.Cu"], "planes": [],
        "ground": ["F.Cu", "B.Cu"], "power": [], "vias_in_pad": False, "impedance": None,
        "notes": []},
    4: {"name": "JLC04161H-7628", "signal": ["F.Cu", "In2.Cu", "B.Cu"], "planes": ["In1.Cu"],
        "ground": ["F.Cu", "In1.Cu", "B.Cu"], "power": ["In2.Cu"], "power_routed": True, "vias_in_pad": False,
        "impedance": "JLC04161H-7628",
        "notes": ["In2 carries the supply pour and tracks. Tracks cut the pour into islands, so the "
                  "router wires the supply net like any other and the pour only adds copper"]},
    6: {"name": "JLC06161H-3313", "signal": ["F.Cu", "In2.Cu", "In3.Cu", "B.Cu"], "planes": ["In1.Cu", "In4.Cu"],
        "ground": ["F.Cu", "In1.Cu", "B.Cu"], "power": ["In4.Cu"], "vias_in_pad": True,
        "impedance": "JLC06161H-3313", "max_via_mm": 0.55,
        "notes": ["vias are epoxy filled and capped by default at six layers, so a via may sit in a pad",
                  "no HASL at six layers: ENIG or OSP",
                  "In2 and In3 are 0.11 mm apart: two signal layers facing each other; the bottom layer "
                  "runs over the supply plane, not ground"]},
}


# Other builds of the same layer count that a design may ask for with `board.stack.build`: same layer
# roles, another dielectric, so another width for impedance tracks. The tool never picks one by itself.
BUILDS = {
    4: {"JLC04161H-3313": [
        "thin prepreg, 0.0994 mm: a 90 ohm pair is 0.16 mm wide (0.34 mm on the default 7628 build), which "
        "is what let a board full of USB tracks route on four layers",
        "In2 and the bottom layer are 0.1 mm apart: two signal layers facing each other",
        "order it as impedance control with stack-up JLC04161H-3313; JLC's page gives no price for it: "
        "compare the quote with the default build"]},
}


def of(design: dict) -> dict:
    return STACKS[design["board"].get("copper_layers", 2)]


def poured(design: dict, layers: int | None = None) -> set[str]:
    """The nets that pours and plane vias connect, which the router is therefore not given: as the
    design stands, or as it would be on a stack of `layers`. A pour marked `"routed": true` (the
    supply pour of a four-layer board, among tracks on In2) does not count: tracks cut it up."""
    nets = {z["net"] for z in design.get("zones", []) if not z.get("routed")}
    power = design["board"].get("stack", {}).get("power")
    if layers is not None and power:
        s = STACKS[layers]
        (nets.add if s["power"] and not s.get("power_routed") else nets.discard)(power)
    return nets


def apply(design: dict, layers: int) -> dict:
    """Set the design up for a stack of `layers` (in place) and say what changed."""
    if layers not in STACKS:
        raise ValueError(f"no stack with {layers} layers; known: {sorted(STACKS)}")
    s = STACKS[layers]
    board = design["board"]
    role = dict(board.get("stack", {}))
    ground, power = role.get("ground", "GND"), role.get("power")
    build_notes = BUILDS.get(layers, {}).get(role.get("build"))
    if build_notes is None:
        role.pop("build", None)      # a build of another layer count: the default of this one
    name, impedance = (role["build"], role["build"]) if build_notes is not None else (s["name"], s["impedance"])
    changed = []
    if board.get("copper_layers") != layers:
        changed.append(f"copper layers {board.get('copper_layers', 2)} -> {layers}")
    board["copper_layers"] = layers
    board["planes"] = list(s["planes"])
    old = {z["net"]: z for z in design.get("zones", [])}
    base = {"clearance_mm": 0.25, "min_width_mm": 0.2}
    zones = [{**base, **old.get(ground, {}), "net": ground, "layers": list(s["ground"])}]
    if power and s["power"]:
        was = old.get(power, {})
        zone = {**base, **({} if was.get("routed") else was), "net": power, "layers": list(s["power"])}
        if s.get("power_routed"):
            # A pour among tracks does not connect its net: the router does, and the pour adds what
            # copper it can. It has to get between tracks for that, so it may come closer than a plane.
            zone.update({"clearance_mm": 0.15, "min_width_mm": 0.15, "routed": True})
        zones.append(zone)
    zones += [z for net, z in old.items() if net not in (ground, power)]  # the design's own extra pours
    design["zones"] = zones
    routing = design.setdefault("routing", {})
    routing["via_in_pad"] = "plane" if s["vias_in_pad"] else "big"
    for cls, c in design.get("netclasses", {}).items():
        if c.get("pair_ohm") and impedance:
            pair = loose_pair_width(float(c["pair_ohm"]), gap_mm=c["clearance_mm"], stack=impedance)
            if c.get("track_mm") != pair["width_mm"]:
                changed.append(f"{cls} tracks {c.get('track_mm')} -> {pair['width_mm']} mm")
            c["track_mm"] = pair["width_mm"]
            c["note"] = (f"{c['pair_ohm']:g} ohm pairs on {pair['stack']}: {pair['width_mm']} mm tracks read "
                         f"{pair['together_ohm']} ohm side by side and {pair['apart_ohm']} ohm apart "
                         "(pre-route surface estimate only, see the routed channel audit)")
            c["pair_ok"] = pair["ok"]  # compatibility, never used as a routed verdict
            c["impedance_basis"] = "nominal_outer_estimate"
        if s.get("max_via_mm") and c.get("via_mm", 0) > s["max_via_mm"]:
            changed.append(f"{cls} via {c['via_mm']} -> {s['max_via_mm']} mm (the widest JLC fills and caps)")
            c["via_mm"] = s["max_via_mm"]
    board["stack"] = {**role, "ground": ground, **({"power": power} if power else {}),
                      "layers": role.get("layers", layers), "name": name,
                      "notes": list(s["notes"]) + list(build_notes or [])}
    return {"layers": layers, "stack": name, "changed": changed}
