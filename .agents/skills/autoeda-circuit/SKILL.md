---
name: autoeda-circuit
description: Design and validate AutoEDA power trees, circuits, pad mappings, schematics, boot states and electrical constraints before layout.
---

# Build the circuit

Keep electrical peaks separate from [operating-mode thermal profiles](../../../docs/trace-heating.md). Record the source, RMS current or load duty for each mode where known. A signed charge/discharge average cannot bound heating.

Use docs/electrical.md to translate spec requirements into intent.json beside the design. For supply budgets, include a top-level currents_a map of audited net names to peak amperes. Document the source and distinguish charge currents from discharge peaks. See docs/electrical.md for assertion examples.

Read the spec and [thermal model notes](references/thermal.md). Use spike/usb_ldo/design.json as a small input example. For each mode account for source limits, voltage range, average and peak current, load steps, dissipation, logic levels and startup order. Document assumptions.

Map physical pads to named nets. Declare unused pins explicitly. Include programming access and test points. Match decoupling, bias, pin straps, ESD polarity and regulator support networks to cited pages. Encode independent electrical assertions from requirements. Keep generated and hand-authored fields separate. Use `uv run python -m autoeda generator-diff boards/<name>` on a board with a known trusted netlist.py before regenerating it.

From the root, run `uv run python -m autoeda run boards/<name> --through check --json`, then a separate `--through schematic` run. Inspect check.json, schematic.json and the generated files in the returned directory. Use `report boards/<name> --section nets` for named pin membership. Check ERC coverage and actual symbol pin types. Treat unmatched pads, skipped checks and unknown ratings as unresolved. Repeat parity checks against the routed PCB at verification. Show the circuit by functional block and request connectivity review.

For programmable resistor straps, use the part's `resistor_setting` key when an exact setting exists in `autoeda/library/settings/<MPN>.json`. Confirm the pin and resistance against the manufacturer table. An explicit setting requires one matching resistor to ground. Keep charger input current, charge current and battery discharge limits separate. On connectors with mixed power and data, verify that generated ERC power flags only appear on supply nets.

## Review tools

Before assigning pins, record every strap, enable, interrupt, wake source and switched-domain crossing. Map the physical pad to its driver in reset, active, sleep and rail-off states. Include the pull rail, retained state, bias current, firmware obligation, limits and bench test. Check ownership, timing, loading and default levels even when an added device uses no new GPIO.

Declare a [firmware contract](../../../docs/firmware.md) with independent pin expectations. Run `firmware BOARD --baseline BEFORE` before layout. Check old binaries against repurposed pins, boot and recovery access, and behavior on software reset or bus failure. Verify each slot on time-shared outputs. Export the header to a fresh directory and review aliases before use.

See the [command guide and evidence limits](../../../docs/revision-workflow.md).
