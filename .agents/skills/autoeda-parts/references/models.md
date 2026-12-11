## Part models (`autoeda/library/models/<MPN>.json`)

Every non-passive part needs one before the design check passes. Start with `new_model`, then fill each
`TODO` from the datasheet: pin name and type per pad, `max_v`, output `voltage`, `limits`, and `requires`
(`cap_to_ground`, `resistor_to_ground` with `ohms` or `ohms_min/max`, `same_net`). Cite pages in `source`.
Mark anything the datasheet does not state as `"review": true` with a note; never guess silently. Record
datasheet errors under `datasheet.errata`. Keys are KiCad footprint pad numbers, not the datasheet's own.

Our own footprints (`autoeda/library/footprint_gen.py`): when KiCad's library has no footprint for a
part, write its land pattern as `autoeda/library/footprints/specs/<name>.json` (pads, body, the
datasheet page in `source`) and run `uv run python -m autoeda.library.footprint_gen`. The result goes
to `footprints/AutoEDA.pretty/`, which `paths.footprint_lib` looks in before KiCad's libraries
(`footprints.load`, `new_model`, `build_board`); a design names it `AutoEDA:<name>`. pcbnew loads them
(KiCad warns `lib_footprint_issues`, since the library is not in its table; the generator's
silkscreen corners still cross pads on some). A large schematic can
be written as a script beside the design (`boards/example/netlist.py`): one line per part,
passives chosen through `parts.select`, positions in design.json kept.


## Off-board parts (`autoeda/library/offboard/`, `product.fitted`)

The cell, the speaker, the motor: parts the product needs that are not on the board. They are chosen
with the product concept (the design skill's stage 2), as real parts with data sheets, because their
sizes decide the case and sometimes the board. A record per part
(`autoeda/library/offboard/<MPN>.json`): `what`, `body` (dimensions from the drawing, page cited,
`estimated` for what the drawing lacks), `mass_g`, `electrical`, `leads`, `source` (store, link,
date checked), `review` (what is not certain), and `magnet.keep_mm` where it has one. The design
lists them in `product.fitted` (`ref`, `mpn`, `to` the connector its lead plugs into, `at` as clock
and radius or `at_mm`), the cell in `product.battery` with `mpn`. What uses them:
- `product.fitted_check` (in the design check): a cable that stays inside the product must end at a
  chosen part; a record must have a body and a source; every `review` line is repeated as a warning.
- the placer: `product.magnets` gives the axis of every part with a magnet, and every inductor (ref
  `L<n>`, or a model with `magnetic.sensitive`) keeps `keep_mm` from it (a `NearTerm` with `point`).
- the stone case: a speaker gets a deck (a plate under the board, clear of the longest pin; the
  speaker front-up against it; the body below is the sealed volume, the cell in it; slots through
  the neck let the sound out behind the cloth; the base's posts end under the deck and the deck's
  bosses carry the board), a motor a ring under the deck. `enclosure.json` reports `fitted`: the
  stack, the sealed volume, the slot area.
- the animation: a deck step, speaker and motor with it.

Check the manufacturer drawing and current supplier listing for off-board parts. Record availability, price breaks, source URL and retrieval date.
