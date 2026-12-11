"""How many copper layers does a placed design need? An estimate made before any routing.

    uv run python -m autoeda.checks.layers boards/x/design.json            # every stack, and the choice
    uv run python -m autoeda.checks.layers boards/x/design.json --map out.png
    uv run python -m autoeda.checks.layers boards/x/design.json --apply      # and set the design up for it

The router is the judge, but a run on a full board takes an hour and only then says "no". This
puts a number on the question first, the way global routers do (wire density, "RUDY"):

1. Connections. Every net the router must route (two pins or more, no copper pour) is joined by its
   shortest tree, pin to pin, in right-angle distance. Each branch is one connection to make.
2. Demand. A connection needs copper as long as the branch and as wide as its track plus one
   clearance (from its net class). That area is spread evenly over the branch's bounding box, on a
   grid of 2.5 mm cells. Each connection also costs vias (VIAS_PER_CONNECTION, measured on our own
   routed boards), and a via blocks every signal layer.
3. Room. For every signal layer of a stack, a cell's room is its area inside the board less what
   already stands there: pads on that face with their clearance, drilled pins and screw keep-outs
   on every layer, and the via each plane pin sends down (inside the pad where the stack's vias are
   filled and capped, beside it otherwise).
4. Use = demand / room, for the whole board (`use`) and where the wires want to be (`busy`): the
   use of the 12.5 mm square around each cell, and of those the level that a tenth of the demand
   lies above. A single cell says little (under a fine-pitch part there is no room at all, and
   the router simply leaves sideways); a board-wide figure hides one crowded corner.

The thresholds are rules of thumb fitted to boards this tool has routed (CALIBRATION): starting
points like the thermal distances. The routing run still decides; this only says which stack to
try first, and the pipeline moves up a stack when a run leaves connections open.
"""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path

from autoeda.fab import stacks
from autoeda.kicad.footprints import load, mirrored, place_point
from autoeda.mech import round as round_board
from autoeda.mech.mounting import SCREWS

CELL_MM = 2.5
VIAS_PER_CONNECTION = 1.8   # example routing test, 4 layers: 176 signal vias for 98 connections made
# Use above which our router has not finished a board, and below which it has (see CALIBRATION).
# Each limit is halfway between the fullest board our router finished and the emptiest it did not.
# Few boards make a thin fit: add every board that is routed (or given up on) to CALIBRATION and
# move the limits with the evidence.
MAX_USE = 0.16              # whole board: demand / room
MAX_BUSY = 0.37             # the busy tenth: demand / room in 12.5 mm squares
WINDOW_CELLS = 2            # the square reaches this many cells each way (5 x 5 cells = 12.5 mm)
CALIBRATION = [
    {"board": "spike/usb_ldo", "layers": 2, "use": 0.074, "busy": 0.15, "routed": True},
    {"board": "sensor calibration", "layers": 2, "use": 0.150, "busy": 0.32, "routed": True},
    # The reference board (2026-11-16/17), with no fenced pin (autoeda.kicad.escape), 0.1 mm clearance
    # and 0.25 mm supply tracks. Six layers: three runs of three complete, in 5 to 8 minutes.
    {"board": "dense board calibration", "layers": 6, "use": 0.124, "busy": 0.308, "routed": True},
    # Four layers, the supply net wired by the router (it has no plane there): never complete. Five
    # full runs ended 1 to 15 connections short after DRC with the pour filled, the last ones mostly
    # at the processor's supply pins or the USB switch. An earlier figure for this board (0.194 /
    # 0.52, "not routed") was no evidence: it had fenced pins and would have failed on any stack.
    {"board": "dense board calibration", "layers": 4, "use": 0.170, "busy": 0.43, "routed": False,
     "note": "JLC04161H-7628, USB 0.34 mm: 7, 2 and 15 open in three runs"},
    {"board": "dense board calibration", "layers": 4, "use": 0.167, "busy": 0.421, "routed": False,
     "note": "JLC04161H-3313, USB 0.16 mm: 2 (1 after more rounds) and 6 open in two runs"},
]


def _netclass(design: dict, net: str) -> dict:
    classes = design.get("netclasses", {})
    for name, c in classes.items():
        if net in c.get("nets", []):
            return c
    return classes.get("Default", {"track_mm": 0.25, "clearance_mm": 0.2, "via_mm": 0.7, "via_drill_mm": 0.3})


def pins(design: dict) -> list[dict]:
    """Every pad with a net, where it lies on the board: x, y, box, net, face (top, bottom or both)."""
    out = []
    for p in design["parts"]:
        if "at_mm" not in p:
            raise ValueError(f"{p['ref']} is not placed: the layer estimate needs positions")
        fp = load(p["footprint"])
        bottom = p.get("side") == "bottom"
        if bottom:
            fp = mirrored(fp)
        rot = p.get("rot_deg", 0)
        turned = round(rot) % 180 == 90
        square = round(rot) % 90 != 0
        for pad in fp.pads:
            x, y = place_point(pad.x, pad.y, tuple(p["at_mm"]), rot)
            w, h = (pad.h, pad.w) if turned else (pad.w, pad.h)
            if square:  # an odd angle: the box that holds the turned pad
                w = h = max(pad.w, pad.h)
            drilled = pad.kind in ("thru_hole", "np_thru_hole")
            out.append({"ref": p["ref"], "pad": pad.number, "x": x, "y": y, "w": w, "h": h,
                        "net": p.get("pads", {}).get(pad.number), "drilled": drilled,
                        "copper": pad.kind != "np_thru_hole",
                        "face": "both" if drilled else ("bottom" if bottom else "top")})
    return out


def connections(design: dict, all_pins: list[dict] | None = None, layers: int | None = None) -> list[dict]:
    """The branches of each routed net's shortest tree (Prim, right-angle distance). `layers`: on that
    stack (four layers leave the supply net to the router, six give it a plane)."""
    poured = stacks.poured(design, layers)
    by_net: dict[str, list[dict]] = {}
    for pin in all_pins or pins(design):
        if pin["net"] and pin["net"] not in poured and pin["copper"]:
            by_net.setdefault(pin["net"], []).append(pin)
    out = []
    for net in sorted(by_net):
        pts = by_net[net]
        if len(pts) < 2:
            continue
        cls = _netclass(design, net)
        done = [0]
        left = list(range(1, len(pts)))
        while left:
            d, a, b = min((abs(pts[i]["x"] - pts[j]["x"]) + abs(pts[i]["y"] - pts[j]["y"]), i, j)
                          for i in done for j in left)
            out.append({"net": net, "a": pts[a], "b": pts[b], "mm": d,
                        "pitch_mm": cls["track_mm"] + cls["clearance_mm"],
                        "via_mm": cls.get("via_mm", 0.7) + cls["clearance_mm"]})
            done.append(b)
            left.remove(b)
    return out


class _Grid:
    def __init__(self, design: dict):
        b = design["board"]
        self.ox, self.oy = b.get("origin_mm", [100, 100])
        self.w, self.h = b["size_mm"]
        self.nx, self.ny = math.ceil(self.w / CELL_MM), math.ceil(self.h / CELL_MM)
        edge = design.get("placement", {}).get("edge_clearance_mm", 0.3)
        self.round = round_board.is_round(design)
        if self.round:
            self.c, self.r = round_board.centre(design), round_board.radius(design) - edge
        self.edge = edge
        self.inside = [[self._inside_area(i, j) for i in range(self.nx)] for j in range(self.ny)]

    def _inside_area(self, i: int, j: int) -> float:
        n, hit = 5, 0
        for a in range(n):
            for c in range(n):
                x = self.ox + (i + (a + 0.5) / n) * CELL_MM
                y = self.oy + (j + (c + 0.5) / n) * CELL_MM
                if self.round:
                    hit += math.hypot(x - self.c[0], y - self.c[1]) <= self.r
                else:
                    hit += (self.ox + self.edge <= x <= self.ox + self.w - self.edge
                            and self.oy + self.edge <= y <= self.oy + self.h - self.edge)
        return CELL_MM * CELL_MM * hit / (n * n)

    def zeros(self) -> list[list[float]]:
        return [[0.0] * self.nx for _ in range(self.ny)]

    def add_box(self, field: list[list[float]], x0: float, y0: float, x1: float, y1: float, amount: float | None = None):
        """Add a box's area to the cells it covers (or `amount`, shared out by covered area)."""
        area = max((x1 - x0) * (y1 - y0), 1e-9)
        i0, i1 = int((x0 - self.ox) // CELL_MM), int((x1 - self.ox) // CELL_MM)
        j0, j1 = int((y0 - self.oy) // CELL_MM), int((y1 - self.oy) // CELL_MM)
        for j in range(max(j0, 0), min(j1, self.ny - 1) + 1):
            cy0, cy1 = self.oy + j * CELL_MM, self.oy + (j + 1) * CELL_MM
            hy = min(y1, cy1) - max(y0, cy0)
            if hy <= 0:
                continue
            for i in range(max(i0, 0), min(i1, self.nx - 1) + 1):
                cx0, cx1 = self.ox + i * CELL_MM, self.ox + (i + 1) * CELL_MM
                wx = min(x1, cx1) - max(x0, cx0)
                if wx > 0:
                    part = wx * hy
                    field[j][i] += part if amount is None else amount * part / area


def estimate(design: dict, layers: int) -> dict:
    """Demand, room and use of one stack for this placed design."""
    stack = stacks.STACKS[layers]
    signal = stack["signal"]
    g = _Grid(design)
    all_pins = pins(design)
    conns = connections(design, all_pins, layers)
    default = _netclass(design, "")
    clr = default["clearance_mm"]
    poured = stacks.poured(design, layers)
    ro = design.get("routing", {})
    plane_via = ro.get("plane_via_mm", default.get("via_mm", 0.7)) + 2 * clr
    in_pad = stack["vias_in_pad"]

    # room: what already stands on each signal layer
    blocked = {layer: g.zeros() for layer in signal}
    for pin in all_pins:
        box = (pin["x"] - pin["w"] / 2 - clr, pin["y"] - pin["h"] / 2 - clr, pin["x"] + pin["w"] / 2 + clr, pin["y"] + pin["h"] / 2 + clr)
        own = {"top": "F.Cu", "bottom": "B.Cu"}.get(pin["face"])
        for layer in signal:
            if pin["drilled"] or layer == own:
                g.add_box(blocked[layer], *box)
        if pin["net"] in poured and not pin["drilled"] and layers > 2:
            # the via that takes a plane pin down to its plane: every signal layer, bar the pad's own
            # layer when the via may sit in the pad
            half = plane_via / 2
            for layer in signal:
                if not (in_pad and layer == own):
                    g.add_box(blocked[layer], pin["x"] - half, pin["y"] - half, pin["x"] + half, pin["y"] + half)
    mounting = design["board"].get("mounting") or {}
    head = SCREWS.get(mounting.get("screw", "M2"), SCREWS["M2"])["boss_mm"] / 2
    for hole in mounting.get("holes", []):
        x, y = hole["at_mm"]
        for layer in signal:
            g.add_box(blocked[layer], x - head, y - head, x + head, y + head)
    room = g.zeros()
    for j in range(g.ny):
        for i in range(g.nx):
            room[j][i] = sum(max(0.0, g.inside[j][i] - blocked[layer][j][i]) for layer in signal)

    # demand: wires spread over each branch's box, vias at its ends
    demand = g.zeros()
    for c in conns:
        a, b = c["a"], c["b"]
        x0, x1 = sorted((a["x"], b["x"]))
        y0, y1 = sorted((a["y"], b["y"]))
        half = c["pitch_mm"] / 2
        g.add_box(demand, x0 - half, y0 - half, x1 + half, y1 + half, amount=max(c["mm"], c["pitch_mm"]) * c["pitch_mm"])
        via_area = c["via_mm"] ** 2 * len(signal) * VIAS_PER_CONNECTION / 2 if len(signal) > 1 else 0.0
        for end in (a, b):
            h = c["via_mm"] / 2
            g.add_box(demand, end["x"] - h, end["y"] - h, end["x"] + h, end["y"] + h, amount=via_area)

    total_d = sum(map(sum, demand))
    total_r = sum(map(sum, room))
    k = WINDOW_CELLS
    around = g.zeros()   # use of the square around each cell
    for j in range(g.ny):
        for i in range(g.nx):
            if demand[j][i] <= 1e-9:
                continue
            d = r = 0.0
            for b in range(max(0, j - k), min(g.ny, j + k + 1)):
                for a in range(max(0, i - k), min(g.nx, i + k + 1)):
                    d += demand[b][a]
                    r += room[b][a]
            around[j][i] = d / r if r > 1e-6 else 9.99
    # the level a tenth of the demand lies above: squares taken fullest first until they hold 10 % of it
    cells = sorted(((around[j][i], demand[j][i], i, j) for j in range(g.ny) for i in range(g.nx)
                    if demand[j][i] > 1e-9), reverse=True)
    busy, taken, tight = 0.0, 0.0, []
    for u, d, i, j in cells:
        taken += d
        busy = u
        tight.append((i, j))
        if taken >= 0.1 * total_d:
            break
    use = total_d / total_r if total_r else 9.99
    # who stands in the tight squares: the parts to give room to, or to move apart
    counts: dict[str, int] = {}
    tight_set = set(tight)
    for pin in all_pins:
        cell = (int((pin["x"] - g.ox) // CELL_MM), int((pin["y"] - g.oy) // CELL_MM))
        if cell in tight_set and pin["net"]:
            counts[pin["ref"]] = counts.get(pin["ref"], 0) + 1
    crowded = [ref for ref, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:6]]
    return {"layers": layers, "stack": stack["name"], "signal_layers": signal, "connections": len(conns),
            "wire_mm": round(sum(c["mm"] for c in conns), 1), "demand_mm2": round(total_d, 1), "room_mm2": round(total_r, 1),
            "use": round(use, 3), "busy": round(busy, 3), "enough": use <= MAX_USE and busy <= MAX_BUSY,
            "margin": round(min(1 - use / MAX_USE, 1 - busy / MAX_BUSY), 2), "tightest_at": crowded,
            "_grid": (g, demand, around)}


def choose(design: dict, candidates: tuple[int, ...] = (2, 4, 6)) -> dict:
    """The smallest stack whose use is under both limits, with the arithmetic for each one tried."""
    tried = [estimate(design, n) for n in candidates]
    pick = next((t for t in tried if t["enough"]), None)
    result = {"limits": {"use": MAX_USE, "busy": MAX_BUSY, "vias_per_connection": VIAS_PER_CONNECTION},
              "tried": [{k: v for k, v in t.items() if not k.startswith("_")} for t in tried],
              "layers": pick["layers"] if pick else candidates[-1], "fits": pick is not None}
    if pick is None:
        result["note"] = (f"even {candidates[-1]} layers are over the limits: expect open connections; "
                          "a bigger board or fewer parts per side is the other way out")
    return result


def draw(design: dict, layers: int, path: Path) -> None:
    """The use of every cell as a picture: where the board is tight."""
    from PIL import Image, ImageDraw
    g, demand, around = estimate(design, layers)["_grid"]
    s = 12
    img = Image.new("RGB", (g.nx * s, g.ny * s), "white")
    d = ImageDraw.Draw(img)
    for j in range(g.ny):
        for i in range(g.nx):
            if g.inside[j][i] <= 0:
                continue
            u = min(1.0, around[j][i] / (2 * MAX_BUSY))
            d.rectangle([i * s, j * s, (i + 1) * s - 1, (j + 1) * s - 1],
                        fill=(255, int(255 * (1 - u)), int(255 * (1 - u))), outline=(225, 225, 225))
    img.save(path)


if __name__ == "__main__":
    design = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    res = choose(design)
    if "--apply" in sys.argv:  # write the chosen stack into the design (what the pipeline's layer step does)
        res["applied"] = stacks.apply(design, res["layers"])
        Path(sys.argv[1]).write_text(json.dumps(design, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if "--map" in sys.argv:
        draw(design, res["layers"], Path(sys.argv[sys.argv.index("--map") + 1]))
    print(json.dumps(res, indent=2))
