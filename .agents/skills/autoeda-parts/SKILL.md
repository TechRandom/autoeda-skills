---
name: autoeda-parts
description: Find and compare PCB or off-board components, inspect datasheets, create pad models and verify sourcing for AutoEDA projects.
---

# Choose parts with evidence

Read [model conventions](references/models.md). Work from the electrical requirements and the volume a part must fit. Use the longest lead-time or most constrained component to decide feasibility first.

- Search locally with `uv run python -m autoeda.parts.select capacitor 1u --pkg 0603 --vmin 16 --qty 2 --boards 5` or `uv run python -m autoeda.parts.catalog "MPN"`. Check actual build quantity, stock date, losses, minimum buys, tier fees and unpriced lines. Get current availability before purchase.
- Fetch drawings with `uv run python -m autoeda.parts.datasheets C1234 [--url URL]`. Inspect the manufacturer's drawing and pin table. Record revision, page, footprint orientation, exposed pads and absolute limits. An alternate needs its own evidence and approval.
- Scaffold new ICs with `uv run python -m autoeda.library.new_model C1234 Lib:Footprint`. Complete each field using physical pad numbers. Mark ambiguity for review. For custom land patterns inspect the generated footprint against the drawing, including paste and mask.
- For a cell, motor, speaker or display, use the off-board library. Include plug, polarity, assembly space, lead route and source. Unknown data stays unknown.

Use `uv run python -m autoeda report boards/<name> --section parts --json`. Show options, recommendation, exceptions and parts-only cost. Resolve proposed substitutions with the user before changing a reviewed design.

Set `AUTOEDA_CATALOG_DB` to the absolute path of a compatible local SQLite snapshot when a project needs a separate catalog. Use the same snapshot for the run and review. A diagnostic routing study may show shortages as warnings. Check the live assembly quantity and price for every fitted line before release, including any parts the supplier left unselected.

## Review tools

For each connector, pair the exact fitted MPN and drawing revision with the mating part. Record viewing direction, pin 1, contact face, pitch, contact length, thickness, stiffener, latch travel and insertion stroke. Overlay the lands, tabs, holes and notches. Resolve conflicting claims field by field using a drawing page, supplier clarification or measured sample.

Record the purchased variant, lead length, polarity, per-unit quantity, batch size, spares, minimum buy and dated stock source. Keep live assembly stock, account inventory, preorder and cached values separate. Check cost at the intended layer count, process tier, side count and via option. Use `quote-diff` on a local [snapshot](../../../docs/supplier.md). Keep project-specific part data in the board library.

See the [command guide and evidence limits](../../../docs/revision-workflow.md).
