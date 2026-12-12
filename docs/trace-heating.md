# Reviewing a trace heating warning

Run `uv run --group cad python -m autoeda run boards/example --from-pcb path/example.kicad_pcb --through audit --json`. The staged run produces `out/thermal.md`, `out/thermal.template.json` and `out/audit.json`. The verify stage uses the same audit. The standalone Python API returns the evidence in `power.thermal` and each path's `loads_measured[].thermal`.

Check the bench section first. A measured over-limit site fails the audit even when the conductor calculations look benign. The calculated classifications help choose what to measure. They do not certify the product.

| Classification | Interpretation and next step |
| --- | --- |
| measured_over_limit | The low end of the measured temperature interval exceeds a specified site limit. Resolve the measured failure before proceeding. |
| measured_rise_exceeded | The measured rise exceeds the screening budget even after uncertainty. Review local heat sources and the absolute site limit. |
| inconclusive | The measurement interval overlaps a threshold. Improve accuracy or increase the design margin. |
| no_site_limit | A reading is available but the absolute limit for that site is unknown. |
| sustained_risk | Even the lower RMS estimate exceeds the rise budget in both models. Check the actual load split and prioritize this path for testing or rerouting. |
| model_disagreement | One model stays over budget and the other stays below. Check terminal temperatures and heat spreading, especially at short necks. |
| needs_waveform | An RMS bound straddles a screening threshold. Measure the current waveform and duration. |
| needs_load_data | A peak raises concern and no sustained operating current is known. |
| peak_sensitive | The electrical peak triggers a screen, but both estimates stay within budget for the stated mode. Test other modes and long bursts separately. |
| within_screen | Neither calculation flags this load case. |
| unverified | Coverage is missing, for example an unknown stack, a path through a pour or simultaneous per-load currents. |

## Check the resistance behind the warning

With the CAD dependency group installed, the audit automatically compares two DC models for individual source-to-load paths with a known peak and stack. The track network follows centre lines. The sheet solver uses the union of the actual track, via annulus and surface pad shapes on each copper layer. It can catch resistance that the track network misses when short, wide segments overlap at a bend. Both models share the nominal stack, resistivity and via plating assumptions.

Read **Copper resistance** in `thermal.md`. It shows both estimates at 20 °C. The audit uses the larger of the track and converged sheet values, then applies the configured copper temperature for peak drop, loss and the axial screen. This choice preserves existing drop failures. Neither estimate is a worst-case tolerance guarantee. IPC still uses local widths and branch currents from the track network. The sheet solver does not predict local temperature or solve ground return, parts, solder joints, transient heating or the enclosure.

Each layer is a square grid with four neighbours per cell. The solver applies one amp between equipotential source and load pads, with each via rim connected through the plated barrel over its actual span. Floating islands carry no current. Each cell link has conductance equal to copper thickness divided by resistivity. The two initial pitches are 50 and 25 micrometres or smaller for narrow tracks. If the estimates differ by more than 5% relative to the finer result, the solver tries a third pitch at 75% of the second. The last two grids must agree within 5%. This numerical criterion checks sensitivity to grid spacing only.

Inspect `power.paths[].loads_measured[]` in `audit.json`. The fields `track_r_mohm`, `sheet.meshes`, `sheet.change_pct`, `sheet.status` and `resistance_model` record how the audit selected `r_mohm`. All resistances in the mesh records are at 20 °C. The report also gives the selected hot resistance and the electrical peak drop. Keep the full precision values for calculations.

The solver skips nets with pours, simultaneous loads, average-only inputs and unknown stack depths. Unpowered paths and sense taps retain their existing coverage. Unsupported pad geometry, through-hole pads, missing CAD dependencies, a disconnected mesh, instability or exceeding 8 million raster cells or 350,000 nodes leaves the sheet check unverified. Review the reason alongside the retained track estimate. A failed cross-check cannot clear an existing error. Set `routing.audit.sheet_resistance` to `false` for a track-only comparison. The report records that choice.

## Declare the electrical peak and operating modes

Keep the electrical peak in the top-level `currents_a` map in `intent.json`, or in the design as documented in [the routing audit](routing-audit.md). Only use the direct API's `currents` argument for the same purpose. The peak still drives the voltage-drop check. The solver applies the full rail current to one load at a time unless given per-load currents. Do not treat those separate scenarios as simultaneous measurements.

Here is an illustrative `design.json` fragment. The temperatures and loads are examples, not product limits.

```json
{
  "nets": {"VOUT": {"voltage": 5, "max_a": 1.2}},
  "routing": {
    "audit": {
      "temp_rise_c": 10,
      "max_temperature_c": {"output connector": 60},
      "thermal_modes": {
        "idle": {"VOUT": {"continuous_a": 0.05}},
        "active": {"VOUT": {"mean_a": 0.15, "source": "estimated active load"}},
        "cycling": {"VOUT": {"high_a": 1.2, "low_a": 0.05, "duty": 0.1}},
        "stress": {"VOUT": {"rms_a": 0.9}}
      }
    }
  }
}
```

Use one representation per net per mode. Add an optional `"load": "U2"` inside a profile to assess only that load. This models the selected path in isolation. Other loads still require their own coverage.

A declared mode replaces the automatic average for that net. A net without explicit modes uses `nets[net].load_a` and its `load_note` if a separate peak is known. A mean alone cannot establish peak current. A signed average across charging and discharging is unsuitable. Separate operating directions, or provide RMS magnitude. For average-based screening, the current must stay between zero and the stated peak. An incomplete or incompatible profile produces an unverified finding.

The audit evaluates the most concerning declared mode for each path and retains every individual result. Use `rms_a` from a representative waveform, including its DC component. A two-level repeating waveform uses the square root of the duty-weighted mean square. For a nonnegative bounded current, the RMS lies between the mean and the square root of mean times peak. This follows from nonnegative variance and the pointwise inequality `I^2 <= I_peak * I`. Heat generation is proportional to mean square current for fixed resistance. See [Tektronix on RMS and heating](https://www.tek.com/en/documents/application-note/fundamentals-of-ac-power-measurements).

## Read the two calculations

- The local IPC-2221 fit evaluates each track section at the solved branch current. The summary uses the worst section. The existing `over_rise` and `over_rise_mm` fields preserve the peak screen. A short section can exchange heat with nearby copper. The fit ignores this.
- The axial scenario considers the entire two-terminal copper network. It assumes both terminals remain at the same temperature, no lateral cooling or external heat sources, uniform material and temperature-independent properties evaluated at `temp_c`. It uses the calculated supply-side voltage drop. For electrical potential v between 0 and V, steady axial conduction gives `T(v) - T_end = v * (V - v) / (2 * k * rho)`. Differentiating along a uniform section gives its Joule heat per unit length, and fluxes balance at junctions by Kirchhoff's current law. The maximum occurs at V/2, giving `V^2 / (8 * k * rho)`. The calculation assumes k = 390 W/(m K) and uses the electrical solver's copper resistivity in ohm metres. Arbitrary track subdivision adds no heat sinks. A hot terminal or component can invalidate the result.

These calculations are sensitivity checks. Neither gives the actual hotspot temperature or guaranteed upper and lower bounds on it. The ranges in the report reflect uncertainty in **current** only. `screen_threshold_a` gives the current at which each estimate reaches the chosen rise budget at fixed geometry. It is not a current rating. RMS estimates describe average heating. A long high-current interval can approach steady peak heating even with low duty. Evaluate it as a separate continuous case if appropriate. For limitations of trace charts and the influence of planes, see [IPC's discussion of IPC-2152](https://www.ipc.org/system/files/technical_resource/E7%26S22_03.pdf).

## Attach prototype evidence

Use the exact tested PCB revision and the shipped enclosure configuration. Record the mode, duration, sensor position, instrument and test record in the reading or source notes. Include the highest supported ambient and simultaneous loads. Measure terminal temperature, the accessible hotspot and the actual ambient. A surface reading alone cannot resolve an internal hotspot.

Merge `routing_thermal` from the generated template into `measurements.json` beside the design, preserving the simulator's `measurements` key. Use the PCB hash already in that template. Each reading needs a known net, site, mode, ambient and hotspot in Celsius, nonnegative `uncertainty_c` covering both the absolute and differential measurements, and a source. Set `routing.audit.max_temperature_c` by site using the product requirements. Missing site readings, stale PCB hashes and malformed evidence remain unverified. A cool reading cannot cancel a hot reading or a failure of voltage drop, connectivity or DRC. No bench evidence is generated automatically.
