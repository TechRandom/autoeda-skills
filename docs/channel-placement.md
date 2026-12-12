# Channel-aware placement

A high-speed pair is set up when its parts are placed. If a clamp ends up turned the wrong way, or a switch's pins face away from the connector, or a big part sits between them, routing can't recover a clean pair. [autoeda/place/channels.py](../autoeda/place/channels.py) reads the channels declared for the [routing audit](channels.md) and lets the placer act on them:

1. The channel's movable parts are placed **first**, before the less critical parts. The search covers a grid around the pins already fixed and tries every allowed rotation, then looks again more finely nearby.
2. A **corridor** along the pair's centreline is reserved. Movable parts that stand in it pay a penalty and count as a rule breach, so the search and the repair step move them out. Fixed parts in the corridor cost the channel an estimated detour instead.
3. The ordinary annealing search then places everything. It can still refine the channel's parts, but only with small moves and never by swapping them with other parts.
4. After the search, each channel part tries spots within 2 mm and every allowed rotation. It keeps one only when the cost drops without breaking any rule.

A design without `routing.channels`, or with an empty list, is placed exactly as before. No term is added and no random numbers are drawn.

## Declaring a channel

Use the declaration from [channels.md](channels.md). Each pair is written `[plus, minus]`. Every leg after the first needs its own `from`, and `through` is optional.

```json
{"name": "storage", "speed_mbps": 480,
 "orientations": {"A": ["J1.A6", "J1.A7"], "B": ["J1.B6", "J1.B7"]},
 "legs": [{"nets": ["USB_DP", "USB_DN"], "to": ["U3.5", "U3.6"],
           "through": [["U2.1", "U2.3"], ["U2.6", "U2.4"]]},
          {"nets": ["RDR_DP", "RDR_DN"], "from": ["U3.13", "U3.14"], "to": ["U4.16", "U4.15"]}],
 "max_skew_mm": 1.25, "gap_mm": 0.2, "width_mm": 0.16, "layers": ["F.Cu"]}
```

The placer adds two fields of its own:

| Field | Default | Meaning |
| --- | --- | --- |
| `layers` | `["F.Cu"]` | Layers the pair may use. A pad on a face outside them needs a via. The corridor is blocked only by parts on the faces of these layers. |
| `route` | `true` | When `false`, the channel is measured and reported but not scored or reserved. Use it for a full-speed path, such as a firmware port, that shares the first leg of a high-speed channel. |
| `weight` | √(speed / 12), from 1 to 6 | How strongly the channel pulls on the search. A 480 Mbit/s channel reaches the cap of 6, and a 12 Mbit/s one gets 1. |

Other defaults are `speed_mbps` 12, `gap_mm` 0.2 and `width_mm` 0.16. With no `max_skew_mm`, skew is a mild cost and never a failure. The placer ignores any other field, such as `max_uncoupled_mm`, which the audit uses.

The placer refuses a declaration that does not match the parts and names every problem. Examples are an unknown part or pad, a pin on the other net, a leg without `from`, or a first leg with neither `from` nor `orientations`.

## Placement settings

These go in `design["placement"]["channels"]`. Every key is optional, and an unknown key is refused.

| Key | Default | Meaning |
| --- | --- | --- |
| `enabled` | `true` | When `false`, the channels are reported only |
| `weight` | `1.0` | Multiplies every channel's weight |
| `clearance_mm` | `0.3` | Free room each side of the two tracks. The corridor's half-width is `width + gap / 2 + clearance` |
| `seed` | `true` | Places the channel's parts first |
| `polish` | `true` | Runs the local search after annealing |
| `hold` | `false` | Keeps seeded parts where the seed put them for the rest of the search |

Fixed parts, product-concept anchors, edge connectors, an antenna module's corner, mounting holes, spacing, label room and every distance rule work as before. An edge connector in a channel only slides along its edge. A part the concept pins doesn't move.

## What is measured

The estimate uses straight centrelines between pad centres. For each orientation it reports:

- `p_mm`, `n_mm` and the signed `skew_mm`, totalled through every leg. Each leg also appears in `legs`. Transit through a switch or clamp is not counted.
- `crossings`: a stage where the plus and minus order flips relative to the direction of travel. The contacts on a USB Type-C receptacle lie in opposite order in the two orientations, so one orientation always flips at the connector. That flip is flagged `orientation_contacts` and explained in a note. It isn't a problem, because the contacts are normally joined at the connector.
- `escapes_blocked`: a pair that must run under its own part to leave through a side other than the one its pads sit on. For example, a reader whose pins face away from the switch.
- `vias_min`: the least number of vias on each conductor to reach pads that lie off the allowed layers.

For each channel it also reports the corridor segments, the `blockers` in them (fixed or movable, with the estimated detour round a fixed one), a `score` and the `problems`. The placer minimises `score`. It is the mean over orientations of the average conductor length, skew beyond the limit, crossings and under-body escape, plus detours, all multiplied by the weight.

This is a placement estimate. It doesn't route, solve fields, model vias, measure coupling or judge impedance. The [routing audit](channels.md) measures the real copper.

## Reports

The placer's report has a `channels` key only when channels are declared. It holds the evaluation described above and a `placement` block with the settings used and the positions the seed chose. The top-level `ok` still covers placement legality alone. The channel verdict is in `channels.ok`.

`autoeda.place.channels.report(design)` measures a placed design without changing it. It returns `{"ok", "channels", "shared_legs", "problems", "method"}`. Without channels it returns `{"ok": true, "channels": [], "problems": []}`. A bad declaration or an unplaced part gives `ok: false` and says why. Use it before and after a placement change, or to compare candidates.

```python
from autoeda.place import channels
rep = channels.report(design)   # pure: reads footprints, writes nothing
```

## Limits

- Straight segments can't see a route bending round an obstacle. Fixed parts in the way are charged an estimated detour of twice the smaller sideways shift that clears them.
- The two orientations share one corridor, which starts at the mean of their contacts.
- Seeding sees only fixed parts and the channel's own parts. It leaves room for decoupling parts only through spacing, and the main search places those afterwards.
- The placer doesn't move parts between faces. A bottom-side pad on an `F.Cu` channel is reported as needing a via.
