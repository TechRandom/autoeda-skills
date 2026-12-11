# Working across sessions

Use the [agent guide](../AGENTS.md) and [command index](../README.md). A client with a local shell can read any skill by path. Keep the six canonical skill directories and their references together. The provider-specific [Claude pointer](../CLAUDE.md) shares the same index. The installed model and reasoning effort are choices in the chat client.

## Authored inputs

A board folder holds `brief.md`, `spec.md`, `decisions.md`, `design.json`, optional `intent.json` and `measurements.json`, and review records under `gates/`. The [version 1 schema](design.schema.json) describes the common fields and permits specialist extensions. Existing unversioned JSON is read as v1 in memory. Unknown versions and duplicate references fail validation. Dimensions are millimetres. The placement origin is in KiCad board coordinates. A bottom pose is mirrored left to right before rotation. The KiCad rotation includes another half turn.

For a generated design, treat the generator as owner of parts, nets, netclasses, zones, placement, routing and the board fields it writes. Run `generator-diff` after editing the generator or the design. It executes the project's trusted Python on a copy and compares generated fields. Independent intent and measurements live beside the file so regeneration preserves them.

The [defaults](../autoeda/defaults.json) describe starting choices. Preserve explicit design choices on existing boards. The profile's approval list controls handoff reporting. Never infer approval for a substitution, pin change or a new price from an old answer.

## Runs and review

Each writer holds one project lock. A build takes a copy of the design under `out/runs/ID`. Keep `source.json` for comparison and read the resolved `design.json` for poses, layers, mounts and outline. Each completed stage updates `manifest.json` with inputs, engine fingerprint, tools, results and artifact hashes. A failed step leaves its evidence and log for diagnosis. Placement records its seed when provided. Freerouting may produce different geometry on another run. Preserve the actual PCB and companion project when exact tracks matter.

The CLI prints the run ID on stderr. Read `events.log` and `manifest.json` from another session or use `status`. Cancellation requests target just that ID. A new process can resume from the last matching checkpoint after interruption. Use the same tool environment. A changed engine, design, model, rule file or damaged checkpoint can require a new run. A retry may rerun the whole router stage. Keep the strongest previous candidate until another has been reviewed.

1. Review the spec, concept, parts, schematic, layout, enclosure and order through chat. Use `open` to save the question, `--details` for structured flags, deliverables and subquestions, and `--summary` for a Markdown file. A new question supersedes the prior open question of that kind. Independent `approval` questions can coexist.
2. Use `decide` only for the user's actual answer. Changed or legacy evidence needs a fresh review. Layout requires a verified run, enclosure a completed enclosure, and order a candidate package. Approving a layout cannot authorize an order.
3. Before selection, generate every desired branch on the same verified run. `resume --through assembly` and `resume --through release` reuse the PCB. The release branch can run without an enclosure for bare boards. The verification snapshot includes project and mandatory DRC, separate preferences, actual copper, schematic, fit inputs and targeted simulation. Export runs DRC again. Changes to supplier data and unverified measurements still need review.
4. `select BOARD --run ID` records the current layout approval, tool versions, hashes and results atomically in `accepted.json`. Selection leaves authored files untouched and freezes that run. Retain a private copy of the run directory for exact recovery. The selection and review history survive deletion of ignored outputs, but absent artifacts invalidate the selection. `restore BOARD --run ID` restores the prior pointer only while the current selection still matches the receipt. Start another run for subsequent revisions.
