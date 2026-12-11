# Working with AutoEDA

Use the current conversation as the interface. Run commands from the repository root. A checkout and local shell are required. Start with `uv run --group cad python -m autoeda doctor --json` on a provisioned workstation. For a machine without CAD dependencies, omit `--group cad` and use the available operations.

## Finding the right skill

Read the matching SKILL.md even if the host lacks automatic skill discovery.

| Request | Workflow |
| --- | --- |
| Start a device, resume work or revise a brief | [Design](.agents/skills/autoeda-design/SKILL.md) |
| Ports, mounting holes, fit, enclosure, assembly | [Mechanical](.agents/skills/autoeda-mechanical/SKILL.md) |
| Source parts, model components or review pricing | [Parts](.agents/skills/autoeda-parts/SKILL.md) |
| Power, wiring, schematic and electrical rules | [Circuit](.agents/skills/autoeda-circuit/SKILL.md) |
| Placement, routing and diagnosis | [Layout](.agents/skills/autoeda-layout/SKILL.md) |
| Simulation, evidence, release and bench tests | [Verify](.agents/skills/autoeda-verify/SKILL.md) |

## Working on a board

- Run `uv run python -m autoeda status boards/<name> --json` before changing anything. Recover the brief, open gates, decisions, spec, design and relevant artifacts. Prefer the evidence scoped to the chosen run. Do not trust stale outputs or a historical order question.
- Keep authored files in the project folder. Run trials under the CLI. It stages copies in `out/runs/<id>/`. Use the same Python environment for a resumed job. Never run the placer or a netlist generator directly on the only copy of an approved design.
- Use [project defaults](autoeda/defaults.json) when the brief is silent. Preserve explicit legacy choices. Use code for measurements and the exact part drawing for pin, package and geometry claims. Cite the page and disclose uncertain assumptions. Keep board-specific decisions in the board folder.
- At each review, show a concise recommendation, assumptions and relevant images or reports in chat. Open a durable record with `uv run python -m autoeda open boards/<name> <kind> "Question" [--run <id>] [--summary file.md]`. Review spec, concept, parts, schematic, layout, enclosure and order. Use `approval` for a pin swap, substitution or a disputed model fact. Stop the dependent change until the user decides.
- Record the user's actual answer with `uv run python -m autoeda decide boards/<name> <gate-id> approve --comment "User decision"` or use `changes`. Do not infer approval from a default, elapsed time, a generated file or another model. Reopen changed or historical questions against current inputs. Use the run ID for layout, enclosure and order reviews.
- A candidate package carries no purchase authorization. Identify every unverified rotation, missing coverage, skipped test, cost exclusion and physical check. Supplier preview, upload and payment remain with the user. Never commit, push or publish unless requested.
