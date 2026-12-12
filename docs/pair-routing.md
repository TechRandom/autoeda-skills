# Differential pair routing

`autoeda.kicad.pair_route` lays high-speed pairs as coupled tracks before Freerouting sees the
board. Freerouting routes every net on its own. It cannot keep two conductors together, so a pair
it routes can end up on different layers with unequal vias and long uncoupled runs. The pair
router lays each defined pair first. The autorouter then treats that copper as fixed.

```
"<KiCad>/bin/python.exe" -m autoeda.kicad.pair_route BOARD.kicad_pcb design.json [--done N1,N2]
    [--channel NAME ...] [--partial] [--dry-run]
```

Run it on the staged board after the plane fan-out (`stitch --phase pads`) and before
`autoeda.kicad.route`. Pass the nets it reports as `protected` to the router's `--done`. Run a
fresh DRC and the routing audit afterwards. The pair router checks its own copper exactly. It does
not replace either check.

## Channels

A design lists its pairs in `routing.channels`. This example defines a path through a protector and a switch.

```json
{"name": "storage", "speed_mbps": 480,
 "orientations": {"A": ["J1.A6", "J1.A7"], "B": ["J1.B6", "J1.B7"]},
 "legs": [{"nets": ["USB_DP", "USB_DN"], "to": ["U2.8", "U2.7"],
           "through": [["D1.1", "D1.3"], ["D1.6", "D1.4"]]},
          {"nets": ["OUT_DP", "OUT_DN"], "from": ["U2.3", "U2.4"], "to": ["U4.15", "U4.16"]}],
 "max_skew_mm": 1.25, "gap_mm": 0.2, "width_mm": 0.16, "layers": ["F.Cu"]}
```

- Every pad pair names the positive conductor first. A pad on the wrong net blocks the channel.
  The router never lays a malformed pair as two independent nets.
- The first leg starts at the connector. With `orientations`, the router routes one orientation's
  pads and links each other orientation's pads to them with short tracks. It tries each
  orientation as the routed one and keeps the plan whose links are shortest and whose skew is
  smallest. Without `orientations`, the first leg needs its own `from`.
- `through` lists pad pairs the pair passes in order. Two consecutive pad pairs on one part are its
  flow-through lands. The router joins them pad to pad (an uncoupled hop, reported as
  `through hop`) and carries the pair on from the second.
- `"route": false` leaves a channel out. Use it for a slower channel that shares the first leg
  with a faster one. A leg shared by two routed channels is laid once.
- `width_mm` and `gap_mm` default to the pair net class's track width and clearance (the values
  `autoeda.fab.stacks.apply` derives from the stack). A gap below the net clearance is refused.
- `layers` are the layers the pair may use. By default, these are the signal layers whose
  neighbouring copper layers carry only the ground net's planes. A permitted layer next to a
  supply plane, or next to no plane, blocks the channel unless `"reference": "any"`.
- `link_layers` are the layers an orientation link may use. By default, this is `layers` first,
  then every other signal layer next to ground. A reversible connector's contacts interleave
  (B6 A7 A6 B7). The two links cross unless one changes layer.
- `via_mm`, `via_drill_mm` (net class by default), `max_link_mm` (3.5) and `grid_mm` (0.1, the
  search cell) are also available.

- `crossover_layer` is optional. For example, set `"crossover_layer": "In2.Cu"` only when that
  signal layer has a ground reference. The router rejects a plane or a supply-referenced
  crossover layer even if the channel allows other references elsewhere.

## Keeping the connector accessible

The pipeline passes `--pair-design design.json` to the pad stitcher when a channel requires
paired routing. The stitcher uses the actual lands of both plug orientations and the spans
between pairs to reserve space. It prefers nearby legal vias outside these areas. If none
fit, it keeps the original legal connection. Inspect `steps.fanout.pair_space` in
`route.json` for each alternate and fallback, including the supply fan-out steps.
Set `routing.reserve_pairs` to `false` for a control run. Measurement-only channels
make no reservations. A shared leg uses the first routed declaration's layer policy.
Set `reserve` to `false` on a secondary channel to let it route around the primary
channel's fan-out without changing that fan-out.

When an alternate contact's via already touches the main escape, the router can join the
two paths at that via. It rechecks the replacement tracks for clearance. The link reports
`junction_mm` and `shared_mm` so the common section is counted once on the primary path
and excluded from the alternate path.

## Mirrored launches

By default, incompatible pin order blocks routing. With a crossover layer configured,
the router can exchange the traces' positions along a sufficiently long straight run.
Each conductor gets two vias and equal nominal copper length on each layer of the
crossover. Net assignments stay fixed. The router checks the new segments and holes
and reports their locations in `channels[].crossovers`. The crossover always makes
the result `unverified`. Inspect the return path, barrel stubs and the uncoupled section.
The pipeline normally stops before general routing.

## Return paths and routing experiments

These optional settings belong inside `routing`, alongside `channels`.

```json
{
  "return_vias_mm": 1.5,
  "eye_trials": 2,
  "diagnostic_route": true
}
```

`return_vias_mm` sets a maximum centre-to-centre search radius in millimetres, up to 5.
The value above is an example. The pair router first looks for a ground through-via
in filled ground-plane copper. If none is close enough it searches rings around the
signal via and checks the ground net class, drill, pads, keep-outs, outline and
the enlarged via obstacles used in the DSN handoff. It locks new stitches and refills.
Inspect `steps.pairs.returns.sites` for added, reused and missing vias. Ground stays
available to the rest of the router. The audit remeasures the saved board in
`signals.returns`, including alternate connector links.

Proximity is a geometric observation. Check actual reference nets, voids, loop area,
via stubs and continuity. When a signal changes from a ground reference to a supply
reference, a nearby ground via cannot bridge those two nets. The channel stays
unverified even with complete coverage.

`eye_trials` enables [simulation-based selection](signal-integrity.md#selecting-copper-by-eye-opening).
Omitting the setting runs the ordinary single search.

`diagnostic_route` allows a trial of the remaining board with unverified paired
copper after all required nets are protected and their saved geometry passes.
Blocked, incomplete or failed geometry still stops the handoff. Read the fresh DRC
and `steps.pair_audit_final` after general routing. Diagnostic runs always stop at
the route stage, including when DRC is clean. Fabrication packaging also refuses
designs with this flag. Leave it off for the normal review workflow.

For long Freerouting jobs with protected nets, the first round performs a short
DSN import check before the main run. Look for `<board>.preflight.log` next to the
board. An input conflict involving a fixed trace or via stops routing. Freerouting
sees approximations of pads and expanded obstacles for plane copper. A conflict in
that representation needs a layout or handoff correction even if KiCad accepts the
original shape. The normal run repeats its input checks and the final board still
requires KiCad DRC.

### Continuing a diagnostic route

Run `uv run --group cad python -m autoeda run boards/demo --from-pcb <board.kicad_pcb> --through reroute --json`
with `diagnostic_route` enabled. Use a matching project file and design. The stage
requires a passing saved-channel audit. It runs one additional round in a sandbox
inside the run directory. For a conflict on a signal routed in a previous round,
`routing.retry_nets` can name signals whose unlocked tracks and vias may be
removed on the trial copy. Protected and zone nets are excluded.

Review `reroute.json` for the before and after DRC counts, protected copper hash
comparison and `adopted` flag. The staged board is replaced only when there are
fewer opens, no increase in DRC errors, the protected channel copper and locked
ground vias match, and the saved-channel geometry still passes. The result stays
unverified. Compare `open_connections`, the larger count from the two mandatory
passes. Each pass can select a different track endpoint for the same open
connection, which can inflate the merged `unconnected` finding count. Use a fresh
`--from-pcb` check for simulation and full verification.

## How a pair is laid

1. **The board as obstacles.** Pads (per copper layer, true shape), tracks, arcs, vias, holes,
   rule areas, copper drawings and the board outline are recorded with their net and net class
   clearance. Nothing on the board moves, locked or not. Pours are not obstacles; they are
   refilled around the new copper.
2. **Fan-out.** At each end, every free cell within about 2 mm of the pads and each of eight
   directions is a candidate launch. Each conductor needs a clear fan-out from the exact pad
   centre to its track: straight, or one straight and one 45 degree piece. The fan-out can first
   leave the outer end of the pad along its long axis. It meets its track at no sharper than a
   right angle, and the two fan-outs keep the clearance between them. The candidates are checked
   at once on a 0.025 mm raster and ranked by length, length difference and turn.
3. **Coupled search.** An A* over (cell, layer, direction) moves the pair's centre line. A cell is
   free only when every obstacle is at least the clearance plus half the pair's copper width away.
   That width is two tracks plus the gap, so both widths and the gap on both sides are reserved.
   The pair leaves its launch straight and arrives straight. Bends are 45 or 90 degrees and cost
   extra. A layer change is a jump over a pair of vias side by side, far enough apart for the
   hole-to-hole and copper rules. It is allowed only between permitted layers, and only where both
   vias fit on every copper layer. Both polarities (positive on the left or right of travel) are
   tried.
4. **Two tracks from one line.** The centre line is offset by half the pitch to each side, with
   mitred corners. The coupled sections follow the declared gap. At a via pair,
   both tracks spread to their via and close again on the far side.
5. **Exact check.** Every planned segment and via is checked against every obstacle with exact
   geometry: copper clearance, hole clearance, hole to hole, rule areas and board edge. It is also
   checked against the other new copper. A failed check tries a wider window or a finer grid, then
   blocks. The checked copper becomes an obstacle for what is planned next.
6. **Writing.** The staged board is changed only when every channel planned (or with
   `--partial`). New tracks and vias are locked, zones are refilled and the board is saved. After
   the refill, every new track is sampled every 0.1 mm against the ground fill of its reference
   plane. Samples near a via or plated hole are counted separately as clearance voids.

## Result

The router prints JSON and exits 0, or 1 when blocked.

| Field | Meaning |
| --- | --- |
| `status` | `routed`: every channel laid and every check passed. `unverified`: laid, but a check failed or could not be made. `blocked`: a channel could not be laid or is defined wrongly. |
| `protected` | Nets laid on the saved board. Pass them to the autorouter's `--done`. Empty when nothing was written. |
| `changed` | Whether the board file was written. A blocked run without `--partial` and a `--dry-run` never write. |
| `channels[].legs[]` | Each coupled stretch, hop and orientation link, with per-net length, coupled length, fan-out length, layers and via pairs. |
| `channels[].skew` | Planned signed planar difference per orientation. This estimate excludes vertical travel. |
| `channels[].reference` | The plane nets next to each permitted layer. |
| `channels[].reference_fill` | Ground-fill samples under the new tracks: covered, near a hole, and gaps. |
| `channels[].impedance` | The surface microstrip estimate on an outer layer of a known stack. Inner layers are reported as not modelled. |
| `channels[].problems` | Why a channel is blocked or unverified. |

After writing copper, the pipeline measures the saved board in `steps.pair_audit`.
Use its per-orientation skew, which includes via travel, when reviewing the result.
Incomplete or failing measurements stop the handoff. A geometry pass alone cannot clear
an unverified router result.

A channel is `unverified` in any of these cases.

- the skew is over `max_skew_mm`
- a link is longer than `max_link_mm`
- a track sample has no ground fill under it
- a coupled track, orientation link or through hop changes layer and its via return path needs review

A blocked report says why:

- **Bad definition.** A pad is on the wrong net, or a pad is not on the permitted layers.
- **Boxed-in pad.** A pad's own track cannot leave it. The report names the copper that fences it
  in.
- **Polarity mismatch.** The pair can leave one end only with the positive conductor on one side
  and reach the other only with it on the other side. The tracks would have to cross. The report
  names the closest copper at the constrained end.
- **No coupled path.**

## Limitations

- **Polarity.** A tight bend or a crowded via field may leave no room for a crossover.
  Revisit placement before accepting the extra transitions.
- **Skew.** It does not tune length. Skew comes from fan-outs, bends and orientation links, and is
  reported, not compensated.
- **Return path.** It does not add ground return vias beside a via pair. A layer change marks the
  channel `unverified`.
- **Fan-outs.** These are at most three straight pieces. A pad that needs a longer way out (round a
  neighbour, over the top of a connector's pad row) needs another layer or a placement change. The
  orientation links are free paths and may go round.
- **Impedance.** The search uses an outer-layer estimate. After routing, the [channel audit](signal-integrity.md) uses a two-dimensional field solver for supported surface and inner-layer sections and reports gaps in coverage.
- **Search.** It runs on a 0.1 mm grid (0.05 mm on retry). A gap narrower than a cell may be
  missed. The exact check keeps that from producing a violation, not from missing a path.
- **Order.** It routes channels and legs in the order given. An earlier pair can take the room a
  later one needed. It does not rip up and retry.
