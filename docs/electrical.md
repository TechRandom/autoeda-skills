# Electrical intent, schematic and parity

## Commands

```sh
uv run python -m autoeda.checks.design_check boards/x/design.json     # now also reads boards/x/intent.json
uv run python -m autoeda.schematic boards/x/design.json [--pcb boards/x/out/x.kicad_pcb] [--no-render] [--json]
```

`autoeda.schematic` exits 0 for passed, 1 for failed, 2 for unverified. From Python:

```python
from autoeda import schematic
r = schematic.run(Path("boards/x/design.json"), pcb=None)   # dict, also written to out/schematic/report.json
r["status"]            # "passed" | "failed" | "unverified"
r["checks"]            # {name: {"status", "note"}}: design, intent, schematic, erc, pcb_parity, kicad_parity
r["not_checked"]       # e.g. ["pcb_parity", "kicad_parity"] when there is no board yet
r["findings"]          # [{"severity", "check", "message", "refs", "source"}], errors first
r["evidence"]          # paths: schematic, netlist, erc, kicad_parity, pdf, png, summary, report, intent
r["coverage"]          # intent coverage (below)
r["power_tree"]        # each declared rail: sources, connector pins, power inputs it feeds
```

`pcb=None` uses `<design dir>/out/<name>.kicad_pcb` when it exists. Without a board the two PCB
checks are listed in `not_checked` and do not make the result unverified: the schematic review
stands on its own before layout. A `pcb` path that does not exist fails.

Status rules: any check failed, the result is failed; otherwise any check unverified (kicad-cli
missing, timed out, exited with an unexpected code, wrote no report or a report of the wrong
shape; an IC with no pin model; no intent assertions, or a power rail none of them covers), the
result is unverified; otherwise passed. Every report is deleted before its run and read only after
the run exits with a known code, so an old report cannot stand in for a failed run.

## What `run()` writes (`<design dir>/out/schematic/`)

| File | What |
| --- | --- |
| `<name>.kicad_sch`, `<name>.kicad_pro`, `autoeda.kicad_sym`, `sym-lib-table`, `fp-lib-table` | the schematic as a KiCad project; opens in Eeschema |
| `<name>.pdf`, `<name>.png` | the drawing (kicad-cli PDF, PNG through PyMuPDF) for review in chat |
| `<name>.net` | KiCad's netlist of the schematic, compared pad for pad with the design |
| `erc.json` | `kicad-cli sch erc --format json --severity-all` |
| `parity/` | a copy of the board linked to the symbols, the schematic beside it, `parity.json` |
| `schematic.md` | checks, power tree, blocks with parts and nets, findings |
| `report.json`, `schematic_meta.json` | the result of `run()`; symbol UUIDs, blocks, PWR_FLAG nets |

Nothing outside `out/schematic/` is written. The real board is never modified.

## The schematic

Generated from `design.json`, never edited. One symbol per part:

- **Pins are the footprint's own pad numbers.** A part with a model gets every model pin, every
  wired pad and every `no_connect` pad, named and typed from the model; a part without one gets
  every numbered pad of its footprint, passive. So a symbol pin and a board pad are the same thing
  by construction, and KiCad's parity check compares like with like.
- The generator uses one sheet with labelled connections. Large boards may require a large page.
- Pin types map from the model: `power_in`/`ground` to power input, `power_out` to power output,
  `input`, `output`, `bidir`, `open_drain` (open collector), `nc` (no connect); `analog`, `passive`,
  `shield`, `anode`, `cathode` to passive. Several pads of one part that drive one net (the four
  VBUS pads of a USB-C receptacle) are one source: only the first stays a power output.
- No-connect flags on `no_connect` pads and on unwired pins the model marks `optional` (both are
  decisions the design check already accepts). Any other unwired pin is left open and ERC reports it.
- `PWR_FLAG` on ground, on rails with `driven_by`, and on rails a connector brings in, unless a
  power output already drives them. Every other undriven power input is an ERC error.
- Global net labels at the pin ends (net names then match the board's exactly).
- **Blocks.** An anchor (anything with three or more pads, or ref J, U, SW, Y, BT) and the parts
  tied to it by signal nets, following chains (an LED behind its resistor). A part on rails only
  (decoupling) goes to the anchor whose `cap_to_ground` requirement names that rail, else the
  nearest by pad distance. `"block": "<name>"` on a part overrides. Single-part blocks are merged.
  Each block is framed and titled with the anchor's ref, MPN and role.

## Checks

| Check | Fails on | Evidence |
| --- | --- | --- |
| `design` | the design check's electrical errors (models, power, voltage, requires, led, nets, design) | in `findings` |
| `intent` | a broken assertion; unverified with no assertions or a rail without a `net` assertion | `intent.json` |
| `schematic` | KiCad's netlist of the generated schematic differs from the design in any pad (a generator fault) | `<name>.net` |
| `erc` | any ERC error (tooling notices such as library-table warnings are listed, not counted) | `erc.json` |
| `pcb_parity` | a part missing, extra (mounting holes excepted) or on another footprint or side; a pad on another net; a `no_connect` or unwired pad with a net; a pad more than 0.05 mm from where the design puts it | the board itself |
| `kicad_parity` | KiCad's `missing_footprint`, `extra_footprint`, `duplicate_footprints`, `net_conflict`, `footprint_symbol_mismatch`, `footprint_filters_mismatch` (an NC pad KiCad calls `unconnected-(...)` and a placer mounting hole are expected and reported as info) | `parity/parity.json` |

`kicad_parity` needs footprints linked to symbols, which the board compiler does not write. A copy
of the board gets `(path "/<symbol uuid>")` per footprint, matched by reference. That makes the
parity check about nets, footprints and fields, not identity.

**Parity alone can reproduce a shared mistake.** The schematic, the board and both parity checks
all come from `design.json`; if the netlist is wrong they agree with each other. The independent
half is the part models (datasheet rules) and the intent assertions (the spec).

## Intent assertions (`intent.json`)

Written from the spec and the datasheets, apart from the netlist, beside the design (a generator
that rewrites `design.json` cannot touch it). `design["intent"]` is also read. A pin is `REF.PAD`
(footprint pad number) or `REF.NAME` (model pin name, every pad with it).

```json
{"version": 1, "source": "spec.md, 2026-12-11",
 "assertions": [
  {"id": "vbus", "kind": "net", "net": "VBUS", "voltage": 5.0, "source": "external"},
  {"id": "3v3", "kind": "net", "net": "+3V3", "voltage": 3.3, "tolerance": 0.05, "source": "U1.VOUT"},
  {"kind": "connected", "pins": ["J1.A4", "U1.VIN", "C1.1"], "net": "VBUS"},
  {"kind": "separate", "pins": ["U1.VIN", "U1.VOUT"]},
  {"kind": "no_connect", "pins": ["J1.A6", "J1.A7"]},
  {"kind": "strap", "pin": "U2.IO0", "level": "high", "via": "resistor", "ohms_min": 1e3, "ohms_max": 100e3},
  {"kind": "domain", "parts": ["U2", "U3"], "supply": "+3V3"},
  {"kind": "test_access", "nets": ["+3V3", "GND"]},
  {"kind": "part", "ref": "U1", "mpn": "XC6206P332MR-G"}
 ]}
```

| Kind | Asserts |
| --- | --- |
| `net` | the net exists; declared `voltage` within `tolerance` (0.05 V) and every power output on it drives that voltage; `source`: exactly these pins drive it (no other power output), or `"external"` (a connector or `driven_by`, and no part's power output) |
| `connected` | all pins on one net (`net` names it) |
| `separate` | no two entries share a net (VBUS never on the 3.3 V rail) |
| `no_connect` | each pin unwired (warning if not also in the part's `no_connect`) |
| `strap` | boot, mode or enable pin at `level` high or low with no software: tied to a rail, or pulled by a resistor to one and not the other way; `via` `resistor`/`direct`/`any`; `ohms_min`/`ohms_max`; `internal: true` accepts an open pin the chip pulls itself |
| `domain` | the parts' power inputs on `supply` (one net or a list); no signal pin can see more than the highest supply + `margin_v` (0.3 V), by declared voltage or by a pull-up |
| `test_access` | each net has a test point or a connector pin |
| `part` | the part's `mpn`, `value`, `footprint`, `lcsc`, `dnp` are what the spec chose |

Unknown kinds, missing fields, unknown parts or pins are errors. Optional on any: `id`, `why`,
`cite` (reported as the finding's source).

Coverage (`intent.coverage`, and info/warning findings): the rails with no `net` assertion, the
modelled parts no assertion names, and how many nets are named at all. A board with assertions but
an uncovered rail is unverified.

## Design check changes

- **Distances are pad to pad** (`autoeda/checks/pads.py`), with rotation and bottom-side mirroring
  applied in the same coordinate frame as placement.
- **Rejected mappings** (check `design`): duplicate refs; a pad both wired and `no_connect`; a
  design pad or a model pin the footprint does not have; one LCSC number under two MPNs, or one MPN
  under two LCSC numbers. Warnings: a part's LCSC number not among its model's; a model written for
  another footprint; a footprint pad neither in the model nor the design.
- **Rejected requirements and models** (check `models`): unknown requirement kind, missing fields,
  pins the model lacks, `resistor_to_ground` without a value, non-numeric limits, unknown pin type.
  The requirement is then skipped, not half-checked.
- **Coverage.** An IC or module (ref U, or an IC/module footprint library) with no pin model is an
  error, unless the part carries `"no_model": "<why>"` (then a warning). Connectors and other
  passive-pin parts without a model stay warnings, as before.
- **Sourcing.** A part with an MPN but no LCSC number is reported as not costed; an unpriced
  catalogue line as a warning; a part JLC no longer lists as an error. The order finding says when
  the total is incomplete and how old the catalogue copy is.

## Sourcing changes

- `Part` carries `fetched_at` (when jlcparts last read it) and `present`; `Catalog.source()` gives
  the copy's date and age.
- `OrderLine.priced`; `to_dict()` gives `total_usd: None` when unpriced. `order_summary(lines,
  boards, not_costed=None)` adds `unpriced`, `not_costed` and `complete`. Existing keys unchanged.
- `parts.select` never ranks an unpriced part by cost: priced parts first by order cost, unpriced
  after by tier and stock. The JSON output adds `catalogue_date` and `order.priced`.

## Limits

- The generator uses one sheet with labelled connections. Large boards may require a large page.
- Pin types come from the models; an `analog` pin is passive to ERC, so ERC says nothing about
  analog drive. Parts without a model have passive pins: ERC checks only that they are connected.
- PWR_FLAG placement trusts connectors as sources. A rail fed through a discrete part (diode,
  MOSFET) needs `driven_by` or ERC reports its loads undriven, which is the intended prompt.
- `kicad_parity` links footprints to symbols by reference, so it cannot catch two swapped refs; the
  position check in `pcb_parity` can (a swapped part sits elsewhere).
- Intent assertions are only as independent as the person or agent who writes them from the spec.
  They are not generated from the design on purpose.
- None of this is simulation, a routed-copper check or a bench test. Routed resistance, pair
  geometry and current capacity are other checks (plan step 6, "Routing").
