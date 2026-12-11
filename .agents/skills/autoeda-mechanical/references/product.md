## Product concept (`autoeda/mech/product.py`, `autoeda/mech/concept.py`)

A board is designed from the outside in. `design.product` says how the device meets its user: which
board edge is the `front`, and `anchors` that put each interface part on a face (`front`, `back`,
`left`, `right`, the user's own) at a fraction `at` along it, optionally `inset_mm` in from the edge and
`pitch_mm` apart for a group, each with a `why`. `"flush": "enclosure"` on an edge connector puts its
mouth at the outside of the enclosure (board gap + wall past the edge): the connector overhangs by
what its datasheet draws (`board_edge.mouth_past_edge_mm`, 0.99 mm for the HRO USB-C) and the placer
adds a tab to the outline under it for the rest (`board.tabs`; `build_board` joins it to Edge.Cuts,
the enclosure cuts a pocket for it in the wall and an opening that only clears the shell). Do not
push a connector past its datasheet's board edge to save the tab: the front shell legs of the HRO
part would end 0.3 mm from the edge. The placer pins those first (`_pin_anchors`), computing
positions from the outline so they follow an automatic size, and never moves them; everything else
fills the remaining room. A side-entry connector set back from its edge takes
`"reserve_to_edge": true` in `mechanical.board_edge`, so the strip its plug needs stays free.
`product.cables` plans each lead: `"route": "under", "through": "notch"` makes the placer cut a notch
into the edge in front of the connector (plug width + 1 mm wide, from the mouth to the edge deep; the
connector's model gives `origin_to_mouth_mm` and `plug`), plan the run under the board to the cell's
lead end, keep pins and screws off that run, and report the lead length needed (written back as
`plan` on the cable, and into `board.cutouts`).
`product.battery` describes a cell under the board: through-hole parts and
mounting screws are kept off its rectangle, and it must keep the antenna's metal clearance. The place
report's `product.problems` must be empty. `autoeda.mech.concept` draws the sketch (provisional outline
before layout, real one after; the pipeline writes `out/concept.png`), and `mechanical.json` carries
the faces, anchors and battery for the enclosure. The design check warns about connectors, buttons,
LEDs, sensors and radio modules that have no anchor and are not listed under `product.internal`.

Round boards (`autoeda/mech/round.py`, clock positions): `board.shape: "round"` with
`diameter_mm`. A round product has no edges to name, so anchors are clock positions (12 = back, 6 =
front): `"face": "rim"` (looks out through the rim, both mouth corners on it, any angle; `inset_mm`
sets it back; `"flush": "enclosure"` carries the mouth to the outside of the case on a tab) or
`"face": "top"` (`r_mm` from the centre, `datum_mm` for the point that goes there, `cap_mm` for a
knob). `through: "notch"` on a cable cuts a slot from the mouth to the rim; `board.mounting.clock`
puts the screws on a circle. `layout()` gives positions, turned courtyards, tabs, notches and holes;
`problems()` the collisions; `concept` draws it and `product.check` uses it. It needs no placer, so
the sketch works with stand-in footprints before any part is chosen. The placer handles a round
board too: parts stay inside the circle, the concept's parts are fixed where `layout()` puts them
(one at an odd angle becomes a patchwork of upright "ghost" boxes, `round.cells`, and its own box
shrinks to a point), notches are keep-outs, and `write_back` stores the edge as arcs and lines in
`board.outline` (`round.outline`), which `build_board` draws. A round test board with the tab, a
notch, four copper layers and all of our own footprints builds with 0 DRC errors.
`mech.interface` describes a round board (centre, diameter, the edge as arcs and lines, clock
positions). A round board gets a pebble from `mech.enclosure` (`autoeda/mech/enclosure_round.py`), with a bowl and lid cut from one rounded solid, the same screws
from the bottom into inserts in the lid (heads up a well, since the pebble is taller than a screw),
a knob on the encoder's shaft, a slider that the lid's slot holds on a top-face slide switch, a
pocket for the board's tab, a counterbore for a jack set back from the outside. A first shape to
print and hold: no speaker chamber, sound openings, battery door or cable channels. `assembly`
shows it with two more steps (slider, knob); a case of another kind words its own steps through
`captions` in enclosure.json.
For a rounded enclosure, set `"form": "stone"` in `design.enclosure`. Inspect the shape, cable openings and usable internal clearance in the generated STEP.

## Enclosure and assembly (`autoeda/mech/enclosure.py`, `autoeda/mech/assembly.py`)

`enclosure` models a two-part printed case around the placed board: base (floor under the cell, a post
under every board screw tied into the walls, the screw's countersink in the outside of the floor, a
plain post where a corner has no screw, ribs that locate the cell), lid (a loose lip that locates it in
the base, a post with a heat-set insert over every board screw, a flexing tongue and post over every
button, a hole over every light, vents over and beside every sensor, an opening for every edge
connector: around its shell when its mouth is flush with the outside, else sized for the cable's
plug), the cell with its lead through the notch and its plug, inserts
and screws. Fastening: countersunk screws go in from the bottom, through the base's post and the
board, into the lid's insert; the board is clamped between the two posts and the walls of base and lid
stop 0.1 mm apart so the posts meet first. `screw_fit` picks the shortest standard length that puts
2 mm or more of thread in the insert (M2 x 12 on the ESP32 board). Heights come from the stack: tape +
cell + swelling room under the board, the tallest part + 0.6 mm above it. `design.enclosure` overrides
any default. It writes STEP and STL for printing, one GLB per moving group, and `enclosure.json` with
dimensions, assumptions and an interference check (base, lid, cell, board and every part's courtyard,
as tall as its datasheet says, else 1 mm); a non-empty `interference` list is a failed design. Screw
posts are 6 mm across for M2 (`mounting.SCREWS`), above and below the board. The placer keeps the cell
clear of the ones below; above, a post is 0.55 mm wider than the hole's courtyard all round, so it is
the part spacing (0.6 mm here) that keeps parts clear of it, and the interference check that catches a
board with less.

Mounting holes (`autoeda/mech/mounting.py`): `board.mounting = {"screw": "M2"}` (M2, M2.5, M3; optional
`edge_mm`, `corners`, `min_holes`). The placer adds KiCad's unplated `MountingHole` footprint as a fixed
item in every free corner (H1 top-left, H2 top-right, H3 bottom-left, H4 bottom-right) and skips a corner
taken by a fixed part or an outline notch, or within an antenna's metal clearance (Espressif: 15 mm).
Fewer than three holes makes the placement illegal, so auto-sizing cannot shrink a hole away.
`build_board` adds a rule area under each screw head (no tracks, vias or pour, both sides).

Enclosure hand-off (`autoeda/mech/interface.py`, pipeline step `mechanical`): `out/mech/<name>.step` and
`out/mech/mechanical.json`, both with the origin at the outline's lower-left corner (x right, y up; STEP
z = 0 is the board's bottom face). The JSON lists what the STEP lacks under `not_in_step`, and gives a
`height` for every feature whose part model has a body.

Stand-in 3D models (`autoeda/library/standins.py`): when KiCad's library has no model for a footprint,
describe the body in the part model under `mechanical.body` (a `shape` plus the dimensions from the
datasheet's outline drawing, page cited in `source`, anything not on the drawing listed in `estimated`)
and name the result in `mechanical.model3d` (`{"file": "<MPN>.step"}`, or `{"kicad": "<lib>.3dshapes/<name>.step"}`
to borrow a KiCad model with the same body). Shapes so far: `usb_c_receptacle`, `tact_switch`,
`dfn_sensor`, `wire_header_side_smt` (JST PH side entry), `rotary_encoder` (Bourns PEC11R),
`slide_switch_tht` (Alps SSSS2), `audio_jack_smt` (PJ-342), `qfn` (a plain no-lead body with its lands); each is a handful of coloured, labelled solids in the footprint's frame. The STEP files in
`autoeda/library/models3d/` are committed; `build_board` copies the ones a board uses to
`out/models3d/` and points the footprints at them, so renders and the board STEP include them.
For assembly diagrams and rendering, keep solids separate, labelled and coloured.

Backtracking (`pipeline.plan_backtrack`, auto-sized boards only): first retry gives the parts named in DRC
errors 0.5 mm extra clearance; later retries grow one 0.5 mm step along the axis next to the failures.
Fixed-size boards stop and report instead, so a chosen layout is never silently discarded.

Requirement distances: only a distance stated in a model (`max_dist_mm`) is a hard limit; a requirement
without one (e.g. USB-C CC pull-downs) is a soft pull. Boards allow 1 thermal spoke (`min_resolved_spokes`).
