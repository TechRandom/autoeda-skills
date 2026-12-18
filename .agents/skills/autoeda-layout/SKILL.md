---
name: autoeda-layout
description: Place components, choose PCB stack-ups, route copper or diagnose fenced pins and DRC failures with AutoEDA, KiCad and Freerouting.
---

# Place and route in a staged run

For a saved PCB, see [local routing](../../../docs/local-routing.md). Use the CAD group and `--from-pcb` with `--through repair` for selected opens or `--through optimize` on a connected board. Inspect adoption, protected copper, changed graphics, power necks and advisory gaps. Run verification on the resulting staged PCB.

Use [placement guidance](references/placement.md) and consult [routing experiments](references/routing.md) for a specific failure. Preserve approved dimensions, fixed poses and net assignments. Apply pin-specific near constraints and anchors. Separate user constraints from automatically selected layers and positions.

In KiCad 10 Python, `board.GetTracks()` includes vias. In repair and inspection scripts, branch on `isinstance(item, pcbnew.PCB_VIA)` before reading a width. Use `item.GetWidth(layer_id)` for the via diameter on the copper layer being checked and `item.GetDrillValue()` for its hole. Reserve zero-argument `GetWidth()` for traces. Calling it on a via can open a blocking wxWidgets alert even in a command-line job. Test on a staged board containing both tracks and vias, then rerun DRC on the saved copy.

Run `uv run python -m autoeda run boards/<name> --through place --json`. Inspect place.json, holes, skipped supports, distances, outline, sides, power loops and access. Use `diff boards/<name> --run <id>` for the proposed changes. A fully positioned design can skip placement. Verify the final geometry independently.

Use `uv run python -m autoeda resume boards/<name> --run <id> --through verify --timeout 7200 --json`. Track events.log and the manifest. If escape fails, inspect fenced.png and local views before adding layers. Check pitch, clearances, fixed fan-out and keep-outs. Prioritize sensitive paths when appropriate, then recheck escapes. Try targeted repair before enlarging a board. Limit retries and preserve the best validated candidate.

Inspect `steps.refine` for pad exits that changed after routing. For a saved board, use the [local refinement workflow](../../../docs/routing-audit.md#refining-traces-at-pads) on selected nets in a new directory. Compare the original and trial copper, widths, vias and pair skew before proposing a revision.

Read the actual copper audit, independent DRC results and board images. Review critical nets, both faces, returns, pair gaps and neckdowns. Use autoeda-verify for signoff. A successful router exit alone says nothing about manufacturing readiness.

For differential buses, declare [end-to-end channels](../../../docs/signal-integrity.md) with connector orientations, flow-through lands, switch paths, target geometry and limits. Review placement corridors before routing. Inspect `steps.pairs` before general routing and keep successful pairs locked. A blocked or unverified required pair needs a new trial. Preserve the declared limits and inspect the connector links and reference planes first.

Check `steps.fanout.pair_space` for plane vias that obstruct connector exits. Prefer placement changes for mirrored launches. If testing a [balanced crossover](../../../docs/pair-routing.md#mirrored-launches), specify a ground-referenced signal layer in `crossover_layer` on a trial copy. Compare `steps.pair_audit` for every orientation, including vertical travel. Keep the result unverified until the transitions and return paths are reviewed.

For a [routing experiment](../../../docs/pair-routing.md#return-paths-and-routing-experiments), set a trial return-via radius and compare two or more eye trials. Check the saved ground-via distances, changes of reference and worst simulated eye. Use `diagnostic_route` only on a separate copy to assess remaining connections. Keep diagnostic results out of the release workflow.

For a supplier's 0.30 mm drill and 0.45 mm via land option on multilayer boards, follow the [via profile instructions](../../../docs/local-routing.md). Verify the actual drills after routing and export. For an antenna clearance that keeps the substrate, use `board.copper_keepouts` with an absolute `rect_mm` and optional module reference in `owner`. This excludes other components on either face. The copper exclusion still applies to the module. Use a fixed edge cutout only where the substrate must be removed.

## Review tools

Declare [bypass links](../../../docs/bypass-audit.md) for critical supply pads. Reserve short local routes and return vias before general routing. After any cleanup, check `audit bypass RUN --from-pcb PCB` on the actual routed file. Inspect the supply and return, vias, detours, coverage gaps and effective capacitance at bias. Review the assignment of every suggested alternative. Plane-only paths and uncertain geometry need more evidence.

Run `compare BEFORE AFTER --protect NET` on the routed revisions. Use `--expect drills-only` for a drill trial. Investigate changed rules and every unexpected movement, including previously locked items. Recheck impedance, current, fabrication limits and clearance whenever their inputs change.

See the [command guide and evidence limits](../../../docs/revision-workflow.md).
