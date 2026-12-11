# Simulation (`autoeda.sim`)

Use `uv run python -m autoeda run BOARD --through simulate` for an isolated trial. The CLI stages `measurements.json` alongside the design. The verify stage also passes audited 60 °C feed resistance into droop calculations when it can match a single source, net and load. It leaves paths with parallel pours or missing data unresolved. An explicit `sim.copper_ohm` value takes precedence. Return path losses and real load transients still require independent checks.

The tool finds circuits it knows how to judge in `design.json`, computes them by hand over every
tolerance corner, runs ngspice at the corners that matter when it is installed, and reports each
requirement as **calculated**, **simulated** and **measured** separately. It never turns missing
evidence into a pass: a missing model, an unsupported range, a solver failure or a disagreement
between SPICE and the hand formula is **unverified**.

```sh
uv run python -m autoeda.sim boards/x/design.json                 # spice auto: used if found
uv run python -m autoeda.sim boards/x/design.json --spice require  # no ngspice = unverified
uv run python -m autoeda.sim boards/x/design.json --spice off --json
```

Exit code 0 passed, 1 failed, 2 unverified. From Python:

```python
from autoeda.sim import run
res = run(Path("boards/x/design.json"), spice="auto")   # or "off" / "require"; ngspice_path=...
res["status"]            # "passed" | "failed" | "unverified"
res["requirements"]      # [{id, status, text, limit_text, calculated, simulated, measured}]
res["files"]             # where everything was written
```

`run(design_path, *, spice="auto", ngspice_path=None, out_dir=None, design=None)`: `design` lets a
caller pass a loaded (or modified) design; provenance records whether it differs from the file.

## Status

| Column | Values | Meaning |
| --- | --- | --- |
| calculated | passed, failed, unverified | hand formula over every corner |
| simulated | passed, failed, unverified, not_run, n/a | ngspice at nominal and each requirement's worst corner |
| measured | pending, passed, failed | from `<board>/measurements.json` |
| requirement | passed, failed, unverified | failed if any column failed; unverified if calculated or simulated is |

A case's status is the worst of its requirements (`info` when it has none, such as a charger's loss
figures). The run is `failed` if any case failed, `unverified` if any case is unverified or nothing
passed, else `passed`. Simulated is `not_run` when ngspice is off or missing under `auto`; under
`require` that is `unverified`. A SPICE result also covers every output computed from it (a margin
computed from a measured crossing time, a junction temperature from a measured dissipation).

SPICE is unverified when:
- a run exits non-zero, prints a solver complaint, or leaves a result out (convergence failure);
- the hand-calculated corners leave a model's `valid` range (the run is then not started);
- SPICE and the hand formula differ by more than 5 % at the same corner (`spice.agree_rel`).

## Output (`<design folder>/out/sim/`, cleared at the start of every run)

| File | Contents |
| --- | --- |
| `sim.json` | the result above: status, counts, cases, requirements, gaps, ngspice, provenance |
| `requirements.json` | every requirement with all three columns, limits, worst corners, margins |
| `cases/<id>.json` | the full case (inputs with sources, models, assumptions), every corner's outputs, the envelope, each SPICE run with its comparison |
| `spice/<id>/c<n>.cir`, `.log`, `.data` | the deck, ngspice's whole output with the command and exit code, waveform data |
| `plots/*.svg` | SPICE waveforms and hand-calculated sweeps (an LDO's output against load) |
| `report.md` | readable summary: table, why each requirement is not passed, inputs and sources per case, gaps |
| `bench.md`, `bench.json` | bring-up checklist: what to measure, where (test points), expected range, fail criterion |
| `measurements.template.json` | a blank `measurements.json` with every requirement id |

Readings go in `<design folder>/measurements.json`, which a run reads and never writes:

```json
{"measurements": {"led.D1.i_max": {"value": 0.00131, "unit": "A", "date": "2026-12-20", "by": "C", "note": "TP4"}}}
```

A reading of the requirement's own output is judged against its limit; a reading of another quantity
(the rail voltage for a headroom requirement) against that quantity's predicted range.

Provenance in `sim.json`: design SHA-256, library file SHA-256 and revision with the entries used,
the SHA-256 of every part model read, the measurements file, Python and ngspice versions, the
corner method and the agreement tolerance. Each case keeps its inputs' sources, its models (kind,
source, revision, licence, pin order, valid range) and its assumptions.

## What is recognised (`autoeda/sim/blocks.py`)

All generators are generic: they recognise topologies from part models and nets.

| Block | Recognised by | Requirements |
| --- | --- | --- |
| `led_branch` | a part of kind `led` (or an LED footprint) and its series resistor, fed by a rail or a GPIO, sunk to ground or a driven pin | current within the LED's rating, above its visible minimum; resistor dissipation |
| `ldo` | a part of kind `ldo` | out of dropout (only when no load states a minimum), rail above its loads' minimum supply, below their maximum, junction temperature; load sweep plot |
| `divider` | a net with exactly two resistors, one to ground and one to a net with a known voltage, feeding a pin | pin rating; ADC range (`adc` data); logic high (`vih_*` data) |
| `feedback` | the same divider into a pin named FB | regulator output within its own and its loads' ratings |
| `enable_rc` | `enable` data for a part, a pull-up and a capacitor to ground on its enable pin | leaves reset only after the rail settles; reaches VIH before the programmer releases the boot pin |
| `droop` | a part with `pulse` data (or `sim.pulses`) on a rail fed by a linear regulator | rail above the part's minimum during the pulse: DC part, and with the datasheet's load-step undershoot |
| `power_path` | a charger, and the low-value resistors (<= 1 ohm) from its battery pin towards the cell | resistor dissipation, 0-ohm link current; charge and discharge drops, charger loss, current under thermal regulation |

Net voltage ranges come from, in order: `sim.nets` in the design; `min_voltage` / `max_voltage`
on the net; the regulator feeding it (simulation library accuracy); USB 2.0 for VBUS (4.75-5.25 V);
the power path (diodes, P-MOSFETs) from the nets behind it, at the case's current; else the net's
`voltage` with an assumed +-5 % marked for review. Resistor and capacitor tolerances come from the
MPN's tolerance code (`0603WAF` = 1 %, `CL10A105K` = 10 %), else 5 % / 20 % marked for review.
Capacitors also lose 20-40 % to DC bias at their low end.

The behavioural regulator used in SPICE is `min(setpoint, input - dropout)` behind its
load-regulation resistance, with dropout proportional to current (`Fdo` mirrors the load into a
series resistance). It has no loop dynamics, so start-up, line and load transients are listed as
gaps; a droop case adds the undershoot read off the datasheet's load-transient graph.

## Simulation data (`autoeda/sim/library.json`)

Per MPN, separate from the part models so the design check is unchanged: output accuracy,
dropout points, load regulation, thermal resistance, transient undershoot, feedback reference,
GPIO output resistance (from VOH at a stated current), VIH, ADC range and error, enable timing,
current pulses, LED forward voltage. Every number cites its datasheet page; figures read off a graph
or assumed carry `"review": true` and show as **(review)** in the report. `_packages` holds the
typical resistor ratings per size used when a design gives none (`power_w`, `jumper_a` on a part
override them). Entries so far: XC6206P332MR-G, RT9013-33GB, TPS7A2018PDBVR, TPS61023DRLR,
BQ25185DLHR, TP4056-42-ESOP8, ESP32-WROOM-32E-N4, STM32L496VET6, KT-0603R, LTST-C190KFKT.

## Design inputs (`design["sim"]`, all optional)

```json
"sim": {
  "ambient_c": 40,
  "rail_rise_s": 0.001,
  "nets":   {"VBAT": {"min": 3.5, "max": 4.2, "source": "firmware cut-off"}},
  "loads":  {"+3V3": {"load_a": 0.05, "source": "..."}},
  "pulses": [{"net": "+3V3", "part": "U1", "peak_a": 0.379, "width_s": 0.001, "source": "..."}],
  "copper_ohm": {"+3V3": {"ohm": 0.02, "source": "routed-resistance report"}},
  "cases":  [ ...cases in the schema below... ],
  "skip":   ["led.D2"]
}
```

`copper_ohm` is where the routed resistance of a path goes (from the layout's resistance report);
without it, copper is listed as a gap and not included.

## The case schema (`autoeda/sim/schema.py`)

Generators and hand-written cases share one JSON form:

```json
{
  "id": "user.rc", "block": "custom", "title": "RC filter corner",
  "subgraph": {"parts": ["R5", "C9"], "nets": ["IN", "OUT"]},
  "inputs": {
    "r": {"nom": 1000, "min": 990, "max": 1010, "unit": "ohm", "source": "R5 1k 1 %"},
    "c": {"nom": 1e-7, "min": 0.9e-7, "max": 1.1e-7, "unit": "F", "source": "C9 100n 10 %", "review": true}
  },
  "outputs": {"fc": {"expr": "1 / (2 * 3.14159265 * r * c)", "unit": "Hz", "what": "corner frequency"}},
  "requirements": [{"id": "user.rc.fc", "output": "fc", "min": 1000, "max": 2000, "text": "corner in band",
                    "source": "spec R7", "measure": {"net": "OUT", "how": "sweep with a generator", "quantity": "fc"}}],
  "assumptions": ["..."],
  "models": [{"name": "RC", "kind": "ideal", "source": "...", "revision": "-", "license": "-",
              "pin_order": "-", "valid": {"fc": [10, 1e6]}}],
  "spice": {
    "circuit": "V1 in 0 AC 1\nR1 in out {r}\nC1 out 0 {c}",
    "params": {"f_stop": "100 * fc"},
    "analysis": ["ac dec 50 10 {f_stop}"],
    "measures": [{"name": "fc", "line": "meas ac res_fc WHEN vdb(out)=-3.0103", "compare": "fc"}],
    "after": [],
    "plot": {"vectors": ["vdb(out)"], "x": "Hz", "y": "dB", "title": "RC"},
    "agree_rel": 0.05
  },
  "sweep": {"input": "r", "from": 500, "to": 2000, "points": 41, "outputs": ["fc"]},
  "unverified": "set instead of everything else when the case cannot be judged, with the reason"
}
```

- Inputs are ranges with a source; corners are every combination of range ends (above 10 ranged
  inputs, each input at each end alone). Results assume outputs are monotonic in each input, as
  they are for every generated case.
- Output expressions use numbers, `+ - * / **`, `min max exp log ln sqrt abs` and earlier names. No
  Python runs from a design file.
- `{name}` in SPICE text is replaced by an input, output or `params` value at the corner (the deck
  on disk holds the numbers). A `measures` line starting with `meas` is used as written and must
  name its result `res_<name>`; any other line becomes `let res_<name> = <line>` and is printed.
  `compare` names the hand-calculated output it should match.
- A requirement may carry `"unverified": "reason"` (judged neither by hand nor by SPICE) and a
  `measure` for the bench checklist.

## ngspice

Looked for in `AUTOEDA_NGSPICE` (the executable or its folder), then `ngspice_con` / `ngspice` on
PATH, then `tools/ngspice/Spice64/bin/ngspice_con.exe`. Each deck runs as `<exe> -b deck.cir` in its
own folder with a 120 s timeout. A path ending in `.py` runs with Python; `tests/fake_ngspice.py`
uses that to produce convergence failures, missing results and wrong results.

## Not covered (listed as gaps in every run, with a bench check)

Radio behaviour; firmware; switching regulators (no vendor models); regulator start-up and real
transients; fast signals and return paths (layout-level review); audio noise; charging profile;
routed copper unless `sim.copper_ohm` gives it; board heating beyond per-part thetaJA.
