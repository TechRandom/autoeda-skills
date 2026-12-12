# Routed differential channels

Describe one end-to-end channel per signal path. Use the same declaration for placement, coupled routing, copper inspection and simulation. Check the part pinout, switch state, connector orientation, speed and acceptance limits against the design brief before using the results.

During a [paired routing trial](pair-routing.md), inspect the saved-board measurements
in `route.json` under `steps.pair_audit`. These cover only channels assigned to the
pair router. Check both plug orientations and all switch paths on the final board.
A crossover can match planar length while introducing local discontinuities, and a
nearby hole can explain a void without providing a return path.

## Selecting copper by eye opening

Set `routing.eye_trials` to 2, 3 or 4 to compare isolated copies of the same board
after pad fan-out. Trial 0 uses the ordinary search. Trial 1 reverses the preferred
crossover direction, penalizes bends and signal layers without a ground reference,
and doubles the cost of a layer change. Trials 2 and 3 repeat
those policies with an 80% grid step. Each trial keeps the declared widths, gaps,
layer permissions and electrical limits.

An eligible trial must save every required pair, pass the independent channel
geometry checks and produce a usable simulated eye for every routed orientation.
The search prefers a clean router result, then fewer missing return vias. It ranks
the remaining choices by the smallest value of
`height_v / (2 * swing_v) * width_ui` across required eyes, with lower maximum
fallback length breaking ties. This relative score is a search heuristic. Model
coverage can change with routing. Compare the individual eye metrics, assumptions
and fallback lengths before attributing differences to geometry.

Read `steps.pairs.eye_search` in `route.json`. Each trial folder holds its paired
board, router report and, when available, audit, SI report and plots. The selected
board is hash-checked before replacement. The prepass audit can show open unrelated
nets. Always repeat the audit and simulation after general routing. If no trial
qualifies, the staged board retains its original copper.

## Run a check

For existing copper, point the runner at a board with its matching project and rules. The runner stages a private copy. Use the CAD group for NumPy and SciPy.

```sh
uv run --group cad python -m autoeda run boards/demo --from-pcb boards/demo/out/demo.kicad_pcb --through verify --json
```

Use `--through audit` for geometry alone or `--through si` for geometry and an eye diagram. For a new route, omit `--from-pcb`, start with `--through place`, inspect the corridors, then resume the same run through `verify`. Read the run's `place.json`, `route.json`, `out/audit.json`, `out/si/si.json` and `out/si/eye-*.svg` as applicable. Full verification includes the existing DRC, schematic and circuit checks. The SI stage alone does not run those checks.

## Example design fragment

The dimensions, thresholds and switch ports here are illustrative. Each pad pair and net pair lists positive first. This example has a reversible connector, a flow-through protector and a switch. The switch joins two copper legs internally.

```json
{
  "placement": {"channels": {"enabled": true, "clearance_mm": 0.3}},
  "routing": {
    "audit": {"er": 4.1, "pair_tolerance": 0.15},
    "channels": [{
      "name": "data", "speed_mbps": 480, "route": true,
      "width_mm": 0.16, "gap_mm": 0.2, "layers": ["F.Cu"],
      "target_ohm": 90, "max_skew_mm": 1.25, "max_uncoupled_mm": 3,
      "orientations": {"A": ["P1.A6", "P1.A7"], "B": ["P1.B6", "P1.B7"]},
      "legs": [
        {"nets": ["P", "N"], "through": [["D1.1", "D1.2"], ["D1.6", "D1.5"]],
         "to": ["U2.1", "U2.2"]},
        {"nets": ["OUT_P", "OUT_N"], "from": ["U2.3", "U2.4"], "to": ["U3.1", "U3.2"]}
      ],
      "si": {
        "switch": {"file": "demo.s4p", "ports": [1, 2, 3, 4]},
        "source_ohm": 45, "load_ohm": 45, "rise_ps": 500, "swing_v": 0.8,
        "load_pf": 3, "connector_pf": 0.5, "pad_pf": 0.25, "esd_pf": 2.5, "via_pf": 0.3
      }
    }]
  }
}
```

For fixed contacts omit `orientations` and use `from` on the first leg. Give each later leg a `from`. Omit `through` without a protector. For one leg, omit the switch. Use another named channel for a different switch state. A shared first leg should have identical pad and net order. Set `route: false` to measure an alternate path without reserving its own placement corridor or requesting a dedicated route. Its unprotected nets may go through the general router.

1. [Placement](channel-placement.md) scores polarity, obstacles, estimated skew and layer changes. A lower score does not guarantee a legal placement or a routable path.
2. [Pair routing](pair-routing.md) searches with both conductors together. Check `steps.pairs` for the status and reason. A blocked or unverified required pair stops the run before general routing. Investigate orientation links, permitted layers, fan-out vias and nearby fixed parts. Do not turn off coupling to get a green run.
3. [Copper inspection](channels.md) checks every declared orientation on the final board. Review signed skew per leg as well as total skew, bypassed clamps, uncoupled runs, via stubs and return-plane changes. A geometry error fails verification even when the eye is open.

## Interpret local impedance

`signals.impedance` in the audit samples each conductor at intervals up to 0.2 mm. The estimate uses the routed widths, gap rounded to 0.01 mm, copper thickness and distance to the designated filled reference planes. Set `board.stack.name` to a known build or supply `board.stack.dielectric_mm` between successive layers and `board.stack.copper_mm` per layer, top first. Use `board.planes` to list reference layers. The audit reads their nets from the filled zones. Set `routing.audit.er` for the dielectric constant. Confirm all dimensions with the fabricator.

The two-dimensional finite-volume solver computes unit differential capacitance in vacuum and dielectric with opposite conductor potentials. It estimates quasi-TEM impedance and delay for a parallel pair. Surface traces have air above. Buried traces require references on both sides. Different reference nets are idealized as equipotential and flagged. Inspect `estimated_mm`, `outside_mm`, `profiles` and `cautions_mm` per conductor. Unsupported samples include bends without a parallel partner, detected nearby third traces and missing reference fill. Cautions can overlap. The estimate excludes solder mask, etch shape, detailed material dispersion and three-dimensional discontinuities.

## Interpret the eye

Put local Touchstone 1.x files in the project's `si-models/` directory. The runner stages and hashes declared files. Use full single-ended S matrices from 4 to 16 ports with a real scalar reference and an explicit RI, MA or DB option line. Port numbers are one-based, in input positive, input negative, output positive, output negative order. Check the manufacturer's state and port diagram. Unused ports see matched terminations. Use `switches` for multiple junctions, one entry per junction. A missing specified model leaves the case unverified. Omit the file to model a lumped switch with `ron_ohm` and `on_pf` (defaults 3 ohms and 6 pF).

The solver drives a periodic 127-bit PRBS7 pattern, 64 samples per bit, through lossless line sections, attached branches, via travel, shunt capacitances and switch networks. `rise_ps` is the assumed 10–90% transition time. `swing_v` is the magnitude of the open-circuit differential drive in each state. The two plotted levels can therefore be separated by twice that value. Resistances are per conductor. A track uses length-weighted local estimates and a nominal 90 ohm differential fallback (5.6 ps/mm surface, 6.75 ps/mm buried). `fallback_mm` sums unsupported planar copper on both conductors including branches. Via lines default to 45 ohms and 6.75 ps/mm. The model omits package and cable behavior, coupled mode conversion, losses, driver nonlinearity, jitter and detailed return paths.

Read the frequency bounds, assumed values and fallback length with each eye. The solver holds the lowest response down to DC and removes harmonics beyond the available band. It aligns by correlation and reports worst high-to-low separation at bit center and the contiguous open interval around it in unit intervals. A closed eye or a missed `min_eye_v` or `min_width_ui` fails the screen. Otherwise the result remains **unverified**. This is a comparative engineering check. USB compliance requires appropriate test patterns, fixtures, masks and measurements.
