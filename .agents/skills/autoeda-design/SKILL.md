---
name: autoeda-design
description: Start, resume or revise an AutoEDA board from a product brief. Coordinate the electrical, mechanical, verification and human review stages.
---

# Design a device in AutoEDA

Work from the repository root. Read AGENTS.md. Start with `uv run python -m autoeda doctor --json`. On an existing board, run `uv run python -m autoeda status boards/<name> --json`, then read its brief, spec, latest decisions, pending gate files and relevant run results. Treat legacy claims as historical. Explain the next decision in plain language.

For a new board, use `uv run python -m autoeda new boards/<name> --brief "…"` and adapt [the specification](references/spec-template.md). Give each requirement an ID, measurable limit and verification method. Separate product dimensions from PCB dimensions. Record assumptions and ask only when a tradeoff affects the product. Keep dated decisions, evidence and the user's actual words in decisions.md.

1. Review the spec. Use autoeda-mechanical to reserve the ports, controls, cell, supports and assembly path. Source off-board parts now. Show a dimensioned concept in chat.
2. Use autoeda-parts and autoeda-circuit together to build a power budget, parts shortlist, pad-level design and tests. Review parts and then connectivity.
3. Use autoeda-layout for placement, routing and diagnosis. Review the layout with both board faces and the actual residual findings.
4. Return to autoeda-mechanical for enclosure and assembly review. Use autoeda-verify for the candidate, evidence gaps and bench handoff.

Record decisions using the review commands in AGENTS.md. Stop at the affected decision. No purchase, publication, automatic pin swaps or substitutions. End a session with the board path, run ID, open evidence and next action.

## Review tools

Start with the hardware revision, trial/run ID, firmware target, enclosure variant and supplier package. Cross-check the actual files with status and recorded decisions. Identify the interfaces that may change, the invariants to protect and what is still unknown.

Run `uv run python -m autoeda preflight BOARD --baseline PREVIOUS_RUN --json` before placement. Group repeated blockers by stage, check and affected references. For each retry explain the changed input and rerun its smallest relevant check. Preserve successful alternatives. Use `compare BEFORE AFTER` on explicit runs and repeat `--protect NET` for critical nets. Review the changed categories even when the comparison passes. Keep normal verification and all applicable reviews before release.

See the [command guide and evidence limits](../../../docs/revision-workflow.md).
