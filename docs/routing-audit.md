# Routing audit

In the agent CLI, use `run BOARD --from-pcb FILE --through audit` for an isolated audit. The verify stage also runs it automatically. A top-level `currents_a` map in the project's `intent.json` supplies per-net currents in amperes to both workflows. State which load case each value represents. The standalone Python API accepts this map as its `currents` argument. Avoid treating a charge limit as a discharge peak.

The audit measures the copper on the saved board. It
does not repeat DRC, and DRC does not replace it: a board with zero DRC errors can still carry its current
badly or route a USB pair over a gap in its plane.

```sh
uv run python -m autoeda.kicad.audit boards/x/design.json boards/x/out/x.kicad_pcb [--current VBUS=1.05 ...] [--out report.json]
```

```python
from autoeda.kicad import audit
report = audit.run(Path("boards/x/design.json"), Path("boards/x/out/x.kicad_pcb"))
```

`run(design_path, pcb, currents=None, timeout_s=300, out=None)` writes `audit.json` beside the board, or to
`out`, and returns the same dict. It never modifies the board or the design. KiCad's Python reads a copy
of the board in a fresh temporary folder (`autoeda/kicad/audit_dump.py`), in a separate process with a
timeout. Everything else runs in the project venv as plain Python (`audit_geom`, `audit_net`,
`audit_power`, `audit_pairs`), so it can be tested without KiCad.

## Status

| Status | Meaning |
| --- | --- |
| `failed` | At least one finding of severity `error`. Errors are: copper below the fabricator's minimum, a net whose pads are in unjoined groups, board pads that disagree with the design, a load not joined to its source, a pair half not joined between its parts, or a drop over a limit the **design** set. |
| `unverified` | No error, but something the audit could not judge. Examples: a current nobody gave, a path that only a pour completes, a fast pair on a layer with no impedance model, an unfilled pour, or KiCad failing to read the board (`check: "tool"`). |
| `passed` | No error and nothing unjudged. |

Warnings never change the status. They tell a reviewer where to look. Every error and unverified finding
has an `action`, and the report gathers them as `next_actions`. The CLI exits with 0 for passed, 1 for
failed and 3 for unverified.

The report also records `board.sha256` and `design.sha256`, the KiCad version, `generated` and `seconds`.
That lets a later step check that a report belongs to the board in hand.

## What it measures

**Widths** (`widths`). It checks every track against the first `track_width` minimum in the mandatory
JLC rule file for the layer count (`jlc_rules.kicad_dru` or `jlc_rules_4layer.kicad_dru`). It also checks
each track against its design net class (`netclasses.*.track_mm`):

- Below the fabricator's minimum: an error for each segment, with net, layer, start point and length.
- Below class width away from pins, on a power or fast net: a warning.
- Narrowing on other nets: a single info finding.
- A piece of track no longer than `neck_mm`, ending within 1.5 mm of a pad of its net: a neck at a pin, which is only counted.

**Connectivity** (`connectivity`). Each net's copper becomes a graph:

- pads, with one node per layer for a plated hole;
- vias, with one node per layer they span;
- track ends;
- each piece of each filled pour.

Two pieces of the same net join when they overlap: a track end inside a pad, via or another track's
width splits that track into a T, a via sitting in a pad, or a pour piece containing the item. Pads in more
than one group are an error. Two more things get warnings: track ends that join nothing, and vias that
join nothing.

**Parity** (`parity`). It compares every pad's net on the board with `design.parts[].pads`. This catches a
stale board or a pin swap nobody approved. It is not schematic ERC: board and design come from the same
source.

**Power** (`power`, `autoeda/kicad/audit_power.py`).

*Which nets are audited.* A net is audited when it has a known current of at least `min_current_a`, or
when the design marks it as carrying current: `routing.widen_mm`, a net class with `"layers": "outer"`,
or a class named Power or Feed. Ground is excluded.

*Source and loads.* The part models decide, where a design gives no `routing.audit.paths`:

- **Source:** a part with a `power_out` pin on the net. Failing that, an `output` pin, then a connector.
- **Loads:** `power_in`, `passive` or unknown pins. Series parts (resistor ≤ 1 Ω, inductor, ferrite, fuse) count as loads too.
- **Not loads:** capacitors, test points and resistors above 1 Ω.
- **Pass-through net** (two series parts, no source): it runs from one series part to the other. The rest are *taps*, for which only resistance is reported.

*Resistance.* The track model solves a resistor network between source and load.

- Each track is ρL/(wt), with copper at 1.72e-5 Ω·mm and 20 °C.
- Each via or plated hole is a barrel, ρ·dz/(π(drill − p)·p), with 18 µm plating.

Layer thicknesses and depths come from the JLC stack in `board.stack.name`. Outer copper is 35 µm; inner
copper is 15.2 µm on the four- and six-layer builds. A stack the audit does not know gets 35 and 15.2 µm
copper, and its vias count as zero resistance. The report says so.

The [sheet resistance check](trace-heating.md#check-the-resistance-behind-the-warning) uses the routed copper polygons to cross-check individual paths automatically with the CAD group. Review both estimates, convergence and any coverage gaps in `thermal.md`. The larger supported estimate drives electrical drop, loss, chain resistance and whole-path heating. The track network still supplies local branch currents.

*Drop, loss and heating.*

- **One current for the net:** the whole of it goes to each load in turn. Each drop is then the most that load can see.
- **A current per load** (`{"VSYS": {"L2": 1.6, "U11": 0.5}}`): every load draws its own share at once, by superposition, and shared copper carries the sum.
- **Drop:** judged at `temp_c` (60 °C by default; +15.7 % over 20 °C).
- **Loss:** I²R.
- **Heating** combines a local IPC-2221 screen, whole-path conduction estimate, operating-mode RMS bounds and board-specific bench measurements. See [reviewing a trace heating warning](trace-heating.md) for the classifications and inputs.
- **Chains** (`chains`): nets joined by series parts (cell → link → sense resistor → charger) are summed with the parts' own resistance (the value, or `limits.dcr_ohm` from the model).

**Fast signals** (`signals`, `autoeda/kicad/audit_pairs.py`).

*Which nets.* Nets in a class with `pair_ohm`, plus `routing.audit.fast`. They are paired by name:
`DP/DN`, `_P/_N`, `+/-`.

*The trunk.* For each pair, the trunk is the shortest copper path between the two parts on both halves
that lie farthest apart. Along it the audit reports:

- length and delay per half, and skew in mm and ps;
- layer sequence and number of vias;
- branches off the trunk (stubs, with the pads they lead to);
- the longest unused via barrel.

*Coupling and impedance.* The audit samples the first half every `sample_mm`. At each sample it measures
the gap to the second half on the same layer and computes the impedance with the actual width and gap,
using IPC-2141 microstrip from `autoeda/checks/impedance.py`. That model covers only outer layers over a
plane on a known stack. Length on other layers is reported as unverified, together with the plane and the
signal layer next to it.

*Reference plane.* Each layer's reference is the nearest copper layer carrying a pour. The audit checks
that the pour lies under every sample. Where the signal changes between layers whose planes are different
nets, it reports the change and the nearest capacitor joining those nets.

*Switch nodes* are nets joining a coil to an IC pin named SW, LX or PH. One gets a warning when it is
longer than `switch_max_mm`, has vias, or runs on an inner layer.

## Design keys (all optional)

`design.routing.audit` (defaults in `audit.DEFAULTS`):

| Key | Default | Meaning |
| --- | --- | --- |
| `currents_a` | – | `{net: amps}` or `{net: {load ref: amps}}`: the current each path must carry (peak, continuous) |
| `max_drop_v` | – | `{net: volts}`: a limit here makes an excess drop an **error** |
| `max_drop_pct` | 2.0 | drop allowed, % of `nets[n].voltage`. It is advisory (a warning) unless the design sets it. |
| `paths` | – | `{net: {"from": [refs], "to": [refs]}}` when the models do not say who feeds whom |
| `min_current_a` | 0.3 | a net with a known current at least this gets a DC audit |
| `temp_c`, `temp_rise_c` | 60, 10 | copper temperature for drops; IPC-2221 rise allowed |
| `max_skew_mm`, `max_stub_mm`, `pair_tolerance` | 1.25, 3.0, 0.15 | pair limits |
| `fast`, `coupled_gap_mm`, `sample_mm` | –, 5 h, 0.25 | extra fast nets, the gap counted as coupled, the sampling step |
| `switch_max_mm`, `neck_mm` | 10, 1.0 | switch node length; how long a narrow piece at a pin may be |

The audit also reads currents from `nets[n].max_a` (peak) and `nets[n].load_a` (average: drops are
judged, but the net stays unverified for peaks). For a charger whose model gives `thermal.charge_a`,
it uses the charge current from the programming resistor. That current goes on the battery net, and as a
lower bound on the input. Precedence, lowest first: `load_a`, charger, `max_a`, `currents_a`, then the
caller's `currents`.

## Limits (also in every report, `limits`)

- Pours and planes are joined for connectivity but have no resistance.
  - A path only a pour completes is unverified.
  - Where a pour runs beside a track, the track-only drop is an upper bound. A track-only figure over the limit is unverified, not failed.
- Ground return is not modelled. Drops are supply-side only, and the true loop drop is higher.
- With a single current per net, each load gets the whole current in turn: a bound, not a simulation of all loads at once. Give per-load currents for a simultaneous answer.
- IPC-2221 ignores heat spreading into pads, planes and the board. Short necks at pins read far hotter than they run. Treat its warnings as places to widen, and the spec's thermal test as the judge.
- Impedance is IPC-2141 microstrip on outer layers over a plane, for the stacks in `autoeda/checks/impedance.py` only. Inner layers (stripline, or broadside-coupled In2/In3 on the six-layer build), two-layer boards and unknown stacks are unverified. A board sold with impedance control is checked in the fabricator's calculator at the order.
- Copper, stack and plating thicknesses are nominal (JLC's figures; 18 µm plating assumed). Etching and plating tolerances are not modelled.
- Two tracks of one net that cross without an end on each other are not joined. The router does not make them, and connectivity would show them as split, which errs safe.
- Taps (a gauge's sense pin) and parts typed only `input`/`analog` draw no current in the model.
- Not done (steps 6–7 items outside this audit): no loop-area estimate for switch nodes, and no transient, AC or ngspice simulation. There is no ERC either: parity uses the same netlist as the board.

## Refining traces at pads

After a completed routing pass, AutoEDA looks for short jogs and narrow traces leaving surface pads. It follows up to eight segments and 5 mm of outer-layer copper to a pad, via or junction. It tries a straight line or one 45-degree bend at the net class width. If the shortcut is blocked, it can restore the width along the existing path. It preserves endpoints, excludes locked and grouped tracks, and skips nets with pours or arcs. The pipeline also protects nets in `routing.route_first` and `routing.widen_mm`.

The trial runs on a copy with refilled zones. Only a passing project and fabrication DRC with zero open connections can replace the working board. Check `steps.refine` in the route report for proposed edits and whether they were accepted. A rejection keeps the original route and checks it again. To keep the router's original geometry, set `routing.refine` to `false`.

To try this on one connector of a saved board, use a new output directory. Repeat `--net` to include multiple nets. The standalone command reads the PCB and project only, so name the nets you want to refine explicitly.

```sh
uv run python -m autoeda.kicad.refine boards/x/out/x.kicad_pcb --ref J1 --net D_P --net D_N --out boards/x/out/trial
uv run --group cad python -m autoeda run boards/x --from-pcb boards/x/out/trial/x.kicad_pcb --through verify --json
```

Run the second command only when the first returns an accepted board. An unchanged or rejected trial creates no candidate directory. The search caps shortening at 0.3 mm per escape. It does not tune pairs or model impedance. Check skew, stubs, reference planes and current paths in the audit before adopting a change.

## Declared differential channels

Use [the channel workflow](signal-integrity.md) for switched or reversible paths. The [route audit](channels.md) follows explicit pads, both conductors, barrels and branches per orientation. Check `signals.channels` and `signals.impedance` for those paths. Legacy net-name pairs marked `superseded_by` are supplementary. Only the dedicated pair router reserves a coupled path. Local pad refinement skips declared channels in the pipeline.
