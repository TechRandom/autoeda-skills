# Inspect the actual layout

9. **Visual review** → render with `kicad-cli pcb render` and look at it: silkscreen legibility, polarity
   marks, connector overhang, anything a rule would miss.
   A board with no DRC error is not yet a board to order. Before the release, check what DRC does not:
   - Current. For every path that carries more than about 0.3 A (socket to charger, charger to cell,
     supply to its biggest load), the resistance of the routed copper between the two pads and the
     drop and heat at the path's real current; say which layer the loss sits on. Inner copper is 15 um
     thin. A net that needs better gets a net class with `"layers": "outer"` and a width in
     `routing.widen_mm` (the routing notes), and the board is routed again.
   - Fast pairs. Routed length of each line, the difference within a pair, vias, layers, and
     whether a protection part sits in line or on a stub. For a declared channel, inspect
     the coupled routing result, every orientation and the measured return path.
   - Heights against the product concept, both faces, from the part models.
   - Every part in the angled render: a footprint of our own has no 3D model until one is made.
10. **Enclosure hand-off** → the pipeline writes `out/mech/<name>.step` (board with part models) and
   `out/mech/mechanical.json` (outline, notches, screw positions, connectors on edges, buttons, LEDs,
   antenna keep-clear), both with the origin at the outline's lower-left corner. Parts listed under
   `not_in_step` have no 3D model. For each, read the outline drawing in its datasheet, add
   `mechanical.body` and `mechanical.model3d` to the part model (see the routing notes, stand-in 3D models) and
   regenerate with `autoeda.library.standins`; then look at an angled render
   (`kicad-cli pcb render --perspective --rotate "-52,0,38"`) to check the part faces the right way.
