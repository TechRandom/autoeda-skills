# Local routing on an existing PCB

Run with the CAD dependency group and KiCad 10. Both commands take an existing PCB alongside its project and rules. Each works inside a fresh run and returns an unverified candidate. Inspect the stage report's `adopted` flag and use the PCB directly under that run's `out/` for verification. The trial subdirectory can contain rejected copper.

## Repair open connections

```sh
uv run --group cad python -m autoeda run boards/example --from-pcb path/example.kicad_pcb --through repair --json
```

For example, set this in the design's `routing` object.

```json
{
  "local_repair": {
    "nets": ["VREG", "SENSE"],
    "ripup": [],
    "grid_mm": 0.04,
    "margin_mm": 3,
    "min_mm": {"SENSE": 0.12}
  }
}
```

For a four-layer or higher board, set `routing.via_profile` to `"0.30/0.45"` to select a 0.30 mm drill and **0.45 mm land**. Set `via_drill_mm` to 0.30 and `via_mm` to 0.45 in every net class including Default. Set `routing.plane_via_drill_mm` and `routing.plane_via_mm` to the same sizes. Use matching channel vias. The project enforces a 0.075 mm minimum radial ring. Fabrication checks and preferred-ring warnings still apply. Confirm the supplier supports this combination, refill the zones and verify the exported drill file. Changing a rule alone does not resize existing holes.

Order the nets by priority. The search first tries the class width. Supply an explicit lower width only for a net where a neck is acceptable. Use `ripup` to remove **all unlocked tracks and vias** of named nets in the trial, then reconnect them. Include such nets in `nets` to control their routing order. A displaced net that cannot be reconnected cancels the plan.

The search joins nearby islands using a grid with straight and diagonal steps. It scores bends and layer changes and tests the board outline, keepouts, pad polygons, tracks and vias. By default it uses 0.45 mm lands with 0.20 mm through drills and skips the declared plane layers. It honors outer-only net classes. It skips a search above 1.5 million cells including layers. There is a limit of 24 distinct selected nets. The route window surrounds the closest sampled endpoints. A wider window or a different routing order can change the result. This is a local search and can miss legal routes. It cannot route planes, protected pairs, arcs or blind vias. The candidate must reduce the number of open connections and have no project or fabrication errors. Check all remaining open nets and dangling ends.

## Optimize a connected board

```sh
uv run --group cad python -m autoeda run boards/example --from-pcb path/example.kicad_pcb --through optimize --json
```

The optimizer slides isolated signal runs between bends to improve clearance. It tries to widen undersized traces to the 0.127 mm advisory width and splits long power runs so a tight pad exit need not limit the entire trace. Set `routing.widen_mm` to a map of net names to desired widths in millimetres. Analyze the actual necks, vias and inner copper. A target width does not guarantee a current rating.

With `return_vias_mm` enabled, the optimizer looks for a closer ground stitch at pair vias more than 1 mm from a ground via. The 1 mm search goal is a heuristic. A ground stitch cannot bridge a supply reference. The optimizer clips straight footprint silkscreen lines reported by DRC at pads or the board edge. Review the resulting artwork for small missing marks and expected footprint-library differences.

Both stages preserve locked tracks and vias, channel and fast nets, pad geometry, net assignments and board outline. Optimization requires zero errors and opens and no increase in total reported warnings. The report includes independent width counts and approximate close copper pairs. The latter use polygon distances, omit pours and can differ from KiCad. Review the changes in `out/optimize-trial/edits.json`.

## Verify the saved board

```sh
uv run --group cad python -m autoeda run boards/example --from-pcb boards/example/out/runs/RUN_ID/out/example.kicad_pcb --through verify --json
```

Compare power paths at the same declared loads. Inspect every channel orientation, ground-via proximity and reference change. The reference-change report uses the actual via centre when the path contains a single identifiable barrel. A capacitor is only a possible bridge.

For sensitivity analysis set `routing.audit.impedance_sweep` to an object such as `{"width_mm":0.01,"height_fraction":0.10}`. These are example assumptions. The cross-section solver varies both widths together at fixed trace centres, adjusting the edge gap, and varies dielectric heights together at both extremes. Each profile records its minimum and maximum estimate. Lengths in `corner_lengths_mm` cover modeled profiles only. Inspect unmodeled lengths, mask, material assumptions, launches and return discontinuities separately. Confirm the manufacturing profile and validate on hardware.
