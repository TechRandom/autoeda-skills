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
