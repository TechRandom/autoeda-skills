"""Soft reservations for differential copper during plane-pad fan-out (mm)."""

from __future__ import annotations

from dataclasses import dataclass

from autoeda.kicad import pair_config
from autoeda.kicad.audit_geom import seg_dist, seg_seg_dist


@dataclass(frozen=True)
class Lane:
    channel: str
    a: tuple
    b: tuple
    radius: float
    layers: tuple

    def conflicts(self, via, via_radius, track):
        if via is not None and seg_dist(via, self.a, self.b) < self.radius + via_radius:
            return True  # A through via blocks even a pair on the other face.
        if track:
            a, b, width, layer = track
            if not self.layers or layer in self.layers:
                return seg_seg_dist(a, b, self.a, self.b) < self.radius + width / 2
        return False


def lanes(design, pads, clearance):
    """Use actual pad locations. A pad record is (centre, bounding width, height, net).

    A centre corridor protects the pair between parts. At a row of contacts the
    traces have to leave the lands individually before they can turn together.
    Reserve both ends of elongated pads, including alternate connector contacts.
    """
    result = {}
    reserved = set()
    for ch in pair_config.channels(design):
        if not ch["route"] or not ch["reserve"]:
            continue
        layers = tuple(ch["layers"] or ())
        for index, leg in enumerate(ch["legs"]):
            # Shared copper is laid once using the first channel's layer policy.
            key = pair_config.leg_key(leg, ch["orientations"] if index == 0 else None)
            if key in reserved:
                continue
            reserved.add(key)
            starts = (
                ch["orientations"].values()
                if index == 0 and ch["orientations"]
                else [leg["from"]]
            )
            space = max(
                clearance,
                *(
                    pair_config.net_class(design, n).get("clearance_mm", 0)
                    for n in leg["nets"]
                ),
            )
            # Allow one search cell for snapping to the router's grid.
            half = space + ch["grid_mm"] + ch["width_mm"] / 2
            for start in starts:
                previous = None
                for pair in pair_config.waypoints(leg, start):
                    if any(
                        name not in pads or pads[name][3] != net
                        for name, net in zip(pair, leg["nets"])
                    ):
                        # The pair router diagnoses missing, ambiguous or miswired lands.
                        previous = None
                        continue
                    for name in pair:
                        (x, y), w, h, _ = pads[name]
                        if max(w, h) < 1.2 * min(w, h):
                            continue
                        reach = max(w, h) / 2 + 1.0
                        dx, dy = (reach, 0) if w > h else (0, reach)
                        result.setdefault(
                            ("exit", name, layers, half),
                            Lane(
                                ch["name"],
                                (x - dx, y - dy),
                                (x + dx, y + dy),
                                half,
                                layers,
                            ),
                        )
                    mid = tuple(
                        (a + b) / 2 for a, b in zip(pads[pair[0]][0], pads[pair[1]][0])
                    )
                    if previous is not None and pair_config.ref_of(
                        pair[0]
                    ) != pair_config.ref_of(previous[0]):
                        radius = half + (ch["width_mm"] + ch["gap_mm"]) / 2
                        result.setdefault(
                            ("span", previous, pair, layers, radius),
                            Lane(ch["name"], last_mid, mid, radius, layers),
                        )
                    previous, last_mid = pair, mid
    return list(result.values())


def from_board(board, design, clearance):
    import pcbnew

    pads = {}
    ambiguous = set()
    for pad in board.GetPads():
        name = f"{pad.GetParentFootprint().GetReference()}.{pad.GetNumber()}"
        if name in pads:
            ambiguous.add(name)
        pos, bb = pad.GetPosition(), pad.GetBoundingBox()
        pads[name] = (
            (pcbnew.ToMM(pos.x), pcbnew.ToMM(pos.y)),
            pcbnew.ToMM(bb.GetWidth()),
            pcbnew.ToMM(bb.GetHeight()),
            pad.GetNetname(),
        )
    return lanes(
        design, {k: v for k, v in pads.items() if k not in ambiguous}, clearance
    )
