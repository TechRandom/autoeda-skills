# Routed bypass audit

The placement check measures pad-to-pad distance between a pin and a suitable capacitor.
Two adjacent pads can still be joined by a long trace and several vias.
`autoeda.kicad.bypass` traces the copper that was actually routed between each supply pin and its intended fitted capacitor.

```sh
uv run --group cad python -m autoeda.kicad.bypass boards/x/design.json boards/x/out/x.kicad_pcb [--out file.json]
```

```python
from autoeda.kicad import bypass
report = bypass.run(Path("boards/x/design.json"), Path("boards/x/out/x.kicad_pcb"))
report["status"]   # "passed", "failed" or "unverified"
```

`run()` reads the board through KiCad's Python on a temporary copy, as the routing audit does.
It writes `bypass.json` beside the board, or to `out`.
The routing audit (`autoeda.kicad.audit`) runs the same check on the dump it already holds.
It adds a `bypass` section to `audit.json`.
`bypass.report(design, dump)` and `bypass.audit(design, dump, stack, find)` operate on inputs that are already loaded, with no KiCad process.

## Status

| Status | When |
| --- | --- |
| `failed` | No copper joins a pin to its capacitor, or a capacitor's return pad is isolated from the IC's pads on that net. Also used for declared intent naming a missing part or a capacitor off the pin's net, a required capacitor present only as DNP, and a design limit with a `source` that is exceeded. |
| `unverified` | A supply or return leg needs a pour or plane, the IC has no return pad on the declared net, a pour on the net is unfilled, or a sourced limit cannot be judged on a pour path. When run on its own, a design with no bypass intent is also unverified. |
| `passed` | Otherwise. Warnings never change the status. |

Inside the routing audit, a design without bypass intent gets an `info` finding only.

## Intent

The audit checks only the capacitors the design intends for each pin. It never assumes the nearest one.
Sources, highest precedence first, give one link per pin and capacitor:

1. `design.routing.bypass.links` entries. Declaring a pin here replaces model binding for that pin.

   ```json
   {"routing": {"bypass": {
     "links": [
       {"pin": "U3.1", "cap": "C7"},
       {"pin": "U3.1", "cap": "C8", "max_routed_mm": 3, "max_vias": 1,
        "source": "regulator datasheet, layout section, p. 18"}
     ],
     "review": {"ratio": 3.0, "excess_mm": 3.0}
   }}}
   ```

   A limit with a `source` is a design constraint, and exceeding it is an error.
   A limit without a source only produces a warning that says it cannot fail.
   A plain list in place of the object is read as `links`.

2. Part-model `cap_to_ground` requirements, bound like the placer.
   A capacitor smaller than `min_f` never qualifies.
   A capacitor with `place: {"near": <ref>, "pin": <pin>}` comes first, followed by the smallest qualifying value.
   If that hinted capacitor is DNP, it is reported as `not_fitted`. The fitted capacitor is audited too.
   The model's `max_dist_mm` is a placement distance and is not applied to routed length.

3. Fitted ground-return capacitors with a `place` hint naming a pin on the same net.
   A DNP capacitor with only a hint is optional and is skipped.

Ground nets are those declared with `voltage: 0`. Otherwise, names like `GND`, `AGND`, `PGND` and `VSS` are used.

## What each link reports

| Field | Meaning |
| --- | --- |
| `direct_mm` | Pad-centre distance between the pin and the capacitor pad on the same net |
| `supply` | `path`: `track`, `pour`, `missing` or `not_fitted`. A `track` path includes `length_mm`, `vias`, `layers` and `min_width_mm`. A `pour` path includes `to_pour_mm` (track copper leading to the pour at both ends), `pour_layers` and `track_only_mm` when a longer track path also exists. |
| `detour_mm`, `detour_ratio` | Routed length minus, and divided by, `direct_mm` |
| `return` | The capacitor's return pad to the IC's pads on the same net, classified like `supply`. Includes `cap_to_via_or_pour_mm`, the copper to the nearest return via or pour (`null` when none exists). Reports `no_ic_pad` when the IC has no pad on that net. |
| `return_plane` | Supply-leg track that runs over a return-net pour on the nearest layer, as `covered_mm`, `fraction` and the first uncovered point |
| `alternative` | The fitted capacitor on the same two nets with the shortest routed track to the pin. It must be at least the intended value and must not already serve the pin. `shorter_than_intended` says whether it beats the intended part. The audit never substitutes it. |
| `rank`, `review_flag` | Review order and the detour heuristic flag |

A pour path is selected only when it beats every track path by more than 0.05 mm.
A distant track does not hide a plane connection.

## Ranking, suggestions and reservations

Links are ranked by missing paths first, then pour paths, then decreasing detour and via count.
A track link is flagged for review when it is at least `review.ratio` times `direct_mm` and at least `review.excess_mm` longer, with defaults of 3 and 3 mm.
That flag is a heuristic for directing attention. It produces a warning and is never a limit.

- `suggestions` gives one concrete action for each missing, pour or flagged link, in rank order.
  Examples are a direct same-layer track or one via beside the pads.
- `reserve` lists every measured link as `{net, from, to, layer, direct_mm}`, in rank order.
  The `layer` is shared by both pads, or `null` when they are on opposite sides.
  The list is intended for routing short local connections before general routing.

## Limits (also in every report)

- Lengths follow copper centrelines along the shortest path. Via barrels add no length.
  No inductance, ESR or loop area is computed.
  A shorter supply leg does not by itself prove a low-inductance loop.
- The resistor network merges overlapping copper with zero length, such as a track end on a via or on a wide neighbour shorter than their half widths.
  This audit weighs those links by the straight distance between the two points.
  A short track with a via in its middle, or a chain of wide stubs, therefore never reads as zero.
  Shortest-path figures taken from the raw network can be shorter than this audit's.
  Where copper overlaps, the result can be up to about half a track width per merge longer than the true conduction path.
- A pour or plane leg is not measured.
- The return leg stops at the IC's pads. Internal ground paths and exposed pads are not modelled.
- Return-plane cover is sampled every 0.25 mm and can miss narrower slots.
- Capacitance defaults to nominal. To check a known derated value, add `effective_f` in farads and a `source` for the operating point on the explicit link. A value below the model minimum fails. No derating curve is inferred. Ambiguous or reused automatic assignments need explicit links.
  The model minimum is checked per pin against all fitted linked capacitors.

## Tests

`tests/test_bypass_audit.py` builds small synthetic boards to cover these cases:

- a short link, a ranked detour with vias, a missing path, a plane-only path, and a pour shorter than a track path;
- a DNP decoy beside the pin, a hinted DNP capacitor with a fitted fallback, and a required capacitor present only as DNP;
- a capacitor beside an enable pin on the same net;
- sourced and unsourced limits, a fitted alternative, a missing return leg and return-plane cover;
- a via in the middle of a short track and a chain of wide stubs;
- a non-ground hint, missing intent, integration in the routing audit, and a missing board.
