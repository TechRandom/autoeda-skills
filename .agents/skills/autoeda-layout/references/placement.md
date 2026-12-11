## Placement (`autoeda/place/placer.py`)

Simulated annealing over pad-accurate wirelength (pour nets skipped), courtyard overlap with `spacing_mm`,
board bounds, and proximity terms bound from part-model requirements (a capacitor only binds to a
`cap_to_ground` requirement if its value is big enough). Hints per part: `place.edge`, `place.near` (+`pin`),
`place.fixed`, `place.rotations`. Footprint geometry comes from `.kicad_mod` files (`autoeda/kicad/footprints.py`),
verified against KiCad DRC positions. Reference labels are placed by `autoeda/kicad/silk.py` during build;
any label with no clear spot is hidden and listed in the build notes.

PCB antennas (model `mechanical.antenna`, from Espressif's hardware design guidelines): the module is
pinned to the corner on its feed-point side, courtyard 0.5 mm from both edges. `place.antenna: "overhang"`
(default) hangs the antenna past the edge; `"cutout"` keeps the outline <= 1 mm past the antenna tip and
notches the board away under it and 15 mm past its far end. The placer writes the notch to
`board.cutouts`, keeps parts out of it, and `build_board` cuts it into Edge.Cuts (inner corners 0.5 mm).

Board size (`autoeda/place/fit.py`): `"size_mm": "auto"` shrinks every aspect ratio side by side (area
steps of 20%, then 10%, then 5%), each trial warm-started from the last legal layout, then trims width
and height, trades one dimension for the other where that lowers the area (needed when pinned parts
couple width and depth), and places once at full quality. A `label_room_mm` strip (1.9 mm, at least as wide as the
label text) is kept above each part so every reference label fits; two parts tied by a hard distance rule
may use each other's strip. While fitting, a compactness term pulls parts together. The fitted size is
written back with `auto_size` kept, so a re-run (positions cleared) re-fits.

What sets the size. With a product concept the outline is usually decided by the pinned parts alone:
`placer.pinned_parts_fit` answers in milliseconds whether an outline can hold them, the search skips
outlines where it cannot, and a last pass tests the smallest remaining candidates thoroughly (8
full-length runs each) so a workable outline is not written off after two unlucky quick runs. If the
board looks empty, compare its size with the smallest outline the pinned parts fit before touching any
clearance rule: on the ESP32 board the two were equal, and moving two anchors from fractions to fixed
distances (`at_mm`) took 10% off, where no label or spacing rule would have. The search's area floor
must count an edge part by what is on the board (`place_hints`): counting a module's whole antenna
keep-out once made it refuse every outline below 3400 mm2.
`auto_size.labels` chooses who gets a label strip: `"all"` (default), `"not_passives"`, `"none"`; a
part's strip may overlap a mounting hole's keep-out or a part it is tied to by a distance rule.

Speed (45 parts: 40-90 s, was 5-15 min). Three things, in order of effect:
- Annealing ends with `repair()`: each part still breaking a rule moves to its nearest legal spot, parts
  bound by distance rules first (they may displace loose parts, which then move into free room). Before
  this, 1 run in 4 was legal on a roomy board; now nearly all are, so far fewer trials are wasted.
- The annealer keeps every part's box in lists and refreshes only the part that moved (6x per run).
  `_cost`/`_breach` are the fast forms of `local_cost`/`violation`; a test holds them equal.
- Trials are independent runs, so each round goes to a process pool (`make_pool`, one worker per core up
  to 8, `AUTOEDA_WORKERS` overrides). The result is the same for any worker count: sums run in a fixed
  order, because Python orders string sets differently in every process.

A new rule on a layout that routes (`placer --repair`, `repair_only`): keep every part where it is
and move only the ones that now break a rule. Start with a local repair to preserve existing routing constraints. Repair does not move a part that breaks no rule
to make room (a converter beside its coil): shift those first. A part tied to a connector by a
distance rule is tied to one of its pins (`"pin"`): a flush connector's reference point is past the
board's edge. Positions are stored to 0.01 mm, so a stored layout can show a 0.02 mm courtyard
overlap that the placer never made (U1 and C52); KiCad's DRC does not mind.

Mounting holes (`autoeda/mech/mounting.py`): `board.mounting = {"screw": "M2"}` (M2, M2.5, M3; optional
`edge_mm`, `corners`, `min_holes`). The placer adds KiCad's unplated `MountingHole` footprint as a fixed
item in every free corner (H1 top-left, H2 top-right, H3 bottom-left, H4 bottom-right) and skips a corner
taken by a fixed part or an outline notch, or within an antenna's metal clearance (Espressif: 15 mm).
Fewer than three holes makes the placement illegal, so auto-sizing cannot shrink a hole away.
`build_board` adds a rule area under each screw head (no tracks, vias or pour, both sides).


Parts on both sides: `"side": "bottom"` on a part. The placer works on the footprint mirrored
(`footprints.mirrored`), so rotations mean the same on both faces; `Item.sides` says which faces a
part takes room on (anything with a hole: both; on a round board a fixed through-hole part blocks
the far face only at its pins, as "ghost" boxes). `build_board` flips the footprint left-right and
sets KiCad's orientation to the placer's angle + 180 (KiCad's flip is a top-bottom mirror plus a
half turn, and it counts that half turn in the orientation), then checks one pad of every bottom
part against the placer's position and reports a mismatch as a build problem. Big bottom parts get
stuck on through-hole pins in the search: give them `place.fixed` at a spot a script confirms clear.
`board.planes: ["In1.Cu"]` marks plane layers (KiCad layer type power; the DSN says so and
Freerouting does not route there). `placement.labels: "none"` leaves all reference labels off the
silkscreen. Gerbers include the inner layers. `autoeda.checks.impedance` gives microstrip and pair
impedance for JLC's 4-layer 7628 stack, and the track width for a pair the router lays loosely.
