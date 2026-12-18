---
name: autoeda-verify
description: Audit AutoEDA layouts, run analytical or ngspice simulations, evaluate candidate manufacturing files and plan bench bring-up.
---

# Verify against the requirements

For routed power paths, run the audit with the CAD group and compare the track and sheet resistance estimates in `thermal.md`. Inspect mesh convergence, skipped paths and the selected model in `audit.json`. Preserve the peak drop check and report a failed or unavailable cross-check. Treat mesh agreement as numerical evidence only.

Read [trace heating](../../../docs/trace-heating.md) and inspect `out/thermal.md` with the routing audit. Distinguish peak-sensitive cases from sustained risks and measurements. Preserve peak drop checks. Identify missing operating modes, long bursts and missing site limits. Use only real readings from the tested PCB in `measurements.json`.

For a [local routing trial](../../../docs/local-routing.md), confirm the candidate was adopted and verify the PCB under the run's output directory. Check modeled impedance lengths at process extremes separately from unsupported sections. Inspect both reference nets at each signal via and review changed footprint artwork.

Read [inspection guidance](references/inspection.md). Start with `uv run python -m autoeda status boards/<name> --json`. Check the run's source and outputs against the intended revision. Use docs/routing-audit.md for current inputs and docs/simulation.md for supported models and test definitions.

- Run `uv run python -m autoeda run boards/<name> --through simulate --json` for targeted tests. Review the deck, limits, corners, pin order, convergence and provenance. Distinguish measured, calculated, simulated, failed and unverified results. Never infer full-board operation from a passing subcircuit.
- For a saved board, use `run boards/<name> --from-pcb <file.kicad_pcb> --through verify` with matching project and design. Inspect mandatory fabrication and project rules separately, connectivity, schematic parity, actual copper, current paths, mechanical fit and the remaining advisory items. Report skipped evidence.
- Generate a candidate with `resume boards/<name> --run <id> --through release` from a compatible verified run. Compare designators, DNP, BOM, CPL, bottom rotations, drills, stack, Gerber layers and actual copper. Recheck stock and identify all missing price lines and supplier checks. Require explicit review for uncertain pins, missing geometry and nonstandard rules.
- Keep supplier upload, preview confirmation and payment under user control. Record the actual reviewed revision, remaining blockers and a test plan including expected measurements and stop conditions. Record physical results separately.

For [declared differential channels](../../../docs/signal-integrity.md), use the CAD group and inspect each orientation and switch path in `out/audit.json`. Report cumulative and per-leg skew, clamp branches, gap, return changes and impedance coverage. Use `--from-pcb <pcb> --through si` for a focused screen. Read `out/si/si.json` and the eyes alongside the model ports, assumptions, frequency bounds and fallback lengths. Keep SI unverified until appropriate physical validation. A clean DRC or open simulated eye cannot override a failed channel.

For an authorized assembly quote, reconcile every fitted designator, matched manufacturer part number and selected quantity against the BOM. Investigate omitted or zero-quantity lines even when the match count looks complete. Compare finishes with the same stack, assembly sides, part selections and review options. Record extra handling warnings.

Inspect both faces of the supplier preview. Check pin 1, polarity, contact rows, insertion direction, shell tabs, plated slots and acoustic holes against copper and drills. If the supplier uses a different part origin or rotation, preserve the raw export. Create a separate supplier-specific placement file and record each changed reference, original and new coordinates or rotation, part code and file hashes. Recheck the preview and selected quantities after every change. A rendered model alone cannot establish machine placement. Require confirmation against production data before treating any correction as verified.

## Review tools

Compare the intended baseline and final run, then verify the exact board. Distinguish calculation, simulation, geometric checks, supplier evidence and bench measurements. Record incomplete checks, unmodeled paths, warning dispositions and the first physical test. Retain the raw manufacturing set unchanged.

Use `quote-diff RUN QUOTE` on a captured [supplier snapshot](../../../docs/supplier.md). Reconcile every reference, selected quantity, part, side, origin, rotation and archive member. Separate corrections from original exports and review polarity on both faces. Compare prices only on the same basis. Use `package BOARD --run ID` to collect a private candidate. Check the archive hash, remaining holds and review state separately. A package never approves a purchase.

See the [command guide and evidence limits](../../../docs/revision-workflow.md).
