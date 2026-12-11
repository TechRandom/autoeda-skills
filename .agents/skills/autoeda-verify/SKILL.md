---
name: autoeda-verify
description: Audit AutoEDA layouts, run analytical or ngspice simulations, evaluate candidate manufacturing files and plan bench bring-up.
---

# Verify against the requirements

Read [inspection guidance](references/inspection.md). Start with `uv run python -m autoeda status boards/<name> --json`. Check the run's source and outputs against the intended revision. Use docs/routing-audit.md for current inputs and docs/simulation.md for supported models and test definitions.

- Run `uv run python -m autoeda run boards/<name> --through simulate --json` for targeted tests. Review the deck, limits, corners, pin order, convergence and provenance. Distinguish measured, calculated, simulated, failed and unverified results. Never infer full-board operation from a passing subcircuit.
- For a saved board, use `run boards/<name> --from-pcb <file.kicad_pcb> --through verify` with matching project and design. Inspect mandatory fabrication and project rules separately, connectivity, schematic parity, actual copper, current paths, mechanical fit and the remaining advisory items. Report skipped evidence.
- Generate a candidate with `resume boards/<name> --run <id> --through release` from a compatible verified run. Compare designators, DNP, BOM, CPL, bottom rotations, drills, stack, Gerber layers and actual copper. Recheck stock and identify all missing price lines and supplier checks. Require explicit review for uncertain pins, missing geometry and nonstandard rules.
- Keep supplier upload, preview confirmation and payment under user control. Record the actual reviewed revision, remaining blockers and a test plan including expected measurements and stop conditions. Record physical results separately.
