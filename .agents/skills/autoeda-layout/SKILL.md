---
name: autoeda-layout
description: Place components, choose PCB stack-ups, route copper or diagnose fenced pins and DRC failures with AutoEDA, KiCad and Freerouting.
---

# Place and route in a staged run

Use [placement guidance](references/placement.md) and consult [routing experiments](references/routing.md) for a specific failure. Preserve approved dimensions, fixed poses and net assignments. Apply pin-specific near constraints and anchors. Separate user constraints from automatically selected layers and positions.

Run `uv run python -m autoeda run boards/<name> --through place --json`. Inspect place.json, holes, skipped supports, distances, outline, sides, power loops and access. Use `diff boards/<name> --run <id>` for the proposed changes. A fully positioned design can skip placement. Verify the final geometry independently.

Use `uv run python -m autoeda resume boards/<name> --run <id> --through verify --timeout 7200 --json`. Track events.log and the manifest. If escape fails, inspect fenced.png and local views before adding layers. Check pitch, clearances, fixed fan-out and keep-outs. Prioritize sensitive paths when appropriate, then recheck escapes. Try targeted repair before enlarging a board. Limit retries and preserve the best validated candidate.

Read the actual copper audit, independent DRC results and board images. Review critical nets, both faces, returns, pair gaps and neckdowns. Use autoeda-verify for signoff. A successful router exit alone says nothing about manufacturing readiness.
