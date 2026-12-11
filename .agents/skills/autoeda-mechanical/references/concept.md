# Product questions

2. **Product concept** → before choosing any part, decide how the thing is used. This is the step where a
   product engineer hands the board its mechanical definition: the parts a person touches, sees or plugs
   into get their places first, in the user's terms, and the electronics fill what is left. Work through
   these in order and write the answers in `spec.md` under "Product concept":
   - **Posture.** How does it sit, stand or hang? Which face is up, and where is the user? That edge is
     the front.
   - **Cables.** Plan every cable and wire, outside and inside; do not leave it to whoever assembles
     the thing. For each one: where does it start and which connector does it end at? Which way does it
     run (out the back; over, around or under the board)? What must the board give it (a notch or slot
     to pass through, a strip under the board free of pins and screws)? How long must it be, and where
     does the slack go? Can it be fitted in the order the product is assembled? An outside cable leaves
     where it does not cross the user's hands or drag the device around, usually the back; note what
     that demands of the connector (horizontal or vertical, which edge). An inside lead should not lie
     on top of the board or hang past the outline: with the battery under the board, give its plug a
     side-entry connector at an edge and `"route": "under", "through": "notch"` in `product.cables`.
     The placer then cuts the notch, plans the run to the cell's lead end and reports the lead length
     needed; tell the user that length so they can check it against their cell.
     For a flush connector, set `"flush": "enclosure"` on the anchor. Its part model needs
     `mechanical.board_edge` (where the mouth is, how far it may stand past the board, the height of
     its axis). Anything tied to such a connector by a distance rule is tied to one of its pins
     (`"pin"`), because its reference point ends up past the board's edge.
   - **Hands.** Which buttons are pressed in normal use, how often, with which hand? Pressed from above
     or from the side (this picks the part)? Keep them a finger apart (10 mm or more), a little in from
     the edge, away from the cable. Buttons only a developer needs go out of the way.
   - **Eyes.** Which lights or displays must be seen from where the user is?
   - **Sensors.** What has to reach the outside (air, light, sound), and what must it stay away from
     (heat, hands, the battery)?
   - **Height.** What is the tallest thing on each side, and can it be lower? A top-entry connector
     needs room above it for the plug and the wires; a side-entry one does not.
   - **Radio.** Antenna at an edge or corner away from hands, cables, the battery and other metal.
   - **Power.** Which battery, and where does it lie: under the board or beside it? Where do its leads
     come out? Nothing that pokes through the board (through-hole pins, screws) may sit over a cell.
   - **Fixing and size.** Screws and what the enclosure must leave open. Is the outline given by the
     product (fixed size) or free (`"auto"`)?
   Ask the user for what only they know: the battery, which buttons are theirs and which are for
   debugging, handedness, where the device will live. Mark every assumption.
   Record the result in `design.json` under `product` (schema at the top of `autoeda/mech/product.py`):
   `use`, `front`, `anchors` (refs, `face`, `at` or `at_mm`, optional `inset_mm` / `pitch_mm`, `"flush":
   "enclosure"` for a connector whose mouth should end at the outside of the case, and a `why` for each; use a fraction `at` for things placed relative to the product, like buttons and lights, and
   a distance `at_mm` for things that belong right next to something fixed, like a connector beside a
   module: a fraction there makes the board grow to keep them apart),
   `battery` (with `leads`: the end its wires leave from), `cables`, and `internal` for
   interface-looking parts that deliberately have no place of their own.
   Draw it with `autoeda.mech.concept boards/<name>/design.json` (the outline is provisional until
   layout). **GATE: product concept** (send the sketch and the list of assumptions).
   The answers feed the next stages: they add requirements to part choice (a side-press switch, a
   vertical connector), and the anchored parts are placed first in stage 7.
