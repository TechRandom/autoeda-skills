---
name: autoeda-mechanical
description: Plan mounting, connectors, cable access, batteries, product envelopes and printable enclosures. Generate AutoEDA mechanical CAD and assembly instructions.
---

# Design around use and assembly

Read the [concept checklist](references/concept.md) and [geometry notes](references/product.md). Confirm orientation and mounting surfaces. Reserve real off-board parts and all cable, antenna, tool and finger envelopes before routing. Use the project defaults unless the brief overrides them. Prefer accessible supports near loads. Inspect skipped corners, screw heads, posts and inserts. Try alternative clock positions on a round board. Verify any fixed datum against the actual drawing.

Run `uv run python -m autoeda run boards/<name> --through concept --json`. Show the sketch with outside dimensions, hole positions, connector faces and outstanding assumptions. Revisit the concept if a feasible layout changes those decisions.

Use `uv run python -m autoeda.mech.supports boards/<name>/design.json --json` once the board has dimensions. Compare the support sets, driver access and unsupported spans. Set mounting.slide_mm or explicit extra supports on rectangles, or mix fixed hours and "auto" in mounting.clock on round boards. Declare enclosure.features[ref].plug_mm as [width, height] for simultaneous external plugs.

After layout, use `uv run --group cad python -m autoeda resume boards/<name> --run <id> --through assembly --json` on a compatible verified run. For a mechanical investigation use `run boards/<name> --through fit --from-pcb <pcb>` with a matching project and resolved design. Check mechanical.json, missing 3D models, enclosure.json, interference, tolerances, access, screw lengths and assembly order. Inspect STEP/STL, rendered views and the local assembly guide. Use the render stage for optional stills.

The mesh check samples vertical paths. Check a specific final vertical insertion independently with `uv run --group cad python -m autoeda.mech.sweep <run>/out/assembly <moving> <fixed>`. Inspect the physical fit for angled plugs, leads, moving controls and tight tolerances. Call out stand-ins and untested motion. Review before printing.

For a permanent edge recess, add a `board.cutouts` entry with `fixed` set to true and `rect_mm` set to absolute [x0, y0, x1, y1] in the rectangular board frame. Check the mounting report after placement.

For an externally designed enclosure, put `case-study.step` and `case-study.json` beside the design. Record `board_sha256`, `case_sha256` and the `mounting_mm` reference-to-coordinate map in the mechanical frame. Run the enclosure stage and inspect the solid overlaps and missing models. A static fit remains unverified for assembly motion, tolerances and retention. For each flex tail, check the contact face after folding, pin 1, latch travel, stiffener and bend clearance with the actual parts.

## Review tools

Define a [motion plan](../../../docs/fit-motion.md) before fixing connector positions. Use one frame for the port, each tail root, contact face, pin 1, straight ends, actuator and tool. Include insertion and removal, other already connected cables, slack storage, plug sweeps, grip and microphone clearance. Run `fit-motion BOARD` and inspect intermediate poses. Keep stiffeners attached in animations and check the physical mates on samples.

Use installed adhesive and compressed thicknesses, stack tolerances, printed layers, unsupported spans and part variation. Check actual slicer output. Print a section or clearance gauge before the full enclosure. Record the measured fit. List unmodeled geometry, moving cable shapes and irreversible service steps.

See the [command guide and evidence limits](../../../docs/revision-workflow.md).
