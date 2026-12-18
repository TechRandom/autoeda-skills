# Comparing two revisions

`autoeda.compare` compares a baseline with a candidate. Pass two explicit folders, either board folders or run folders. Neither has to be the selected run. The comparison only reads files. It never starts a job, edits a design or carries an approval forward.

```python
from pathlib import Path
from autoeda import compare

report = compare.run(Path("boards/example/out/runs/<baseline>"), Path("boards/example/out/runs/<candidate>"),
                     expect="drills-only", protect=["USB_DP", "USB_DN"])
```

The command line takes the same two folders, an optional `--expect drills-only` and `--protect NET`, which can be repeated.

## What each side supplies

- **Run folder.** `manifest.json`, the resolved `design.json` (or `source.json` when that is missing), `out/<name>.kicad_pcb` with its `.kicad_dru` and `.kicad_pro`, `out/release/` and `out/mech/mechanical.json`. If the manifest's artifact hashes no longer match the files, the result is unverified.
- **Board folder.** `design.json`, plus `out/<name>.kicad_pcb` and `out/release/` when they exist. A board folder's outputs can be older than its design. The comparison checks the PCB against the design with the release cross-check. Any disagreement makes the result unverified.
- **Either kind.** `intent.json` and an optional `firmware.json` sit next to `design.json`.

A release counts only when its `release.json` records the same design and PCB hashes. Otherwise the BOM, CPL and drill files are treated as stale. Drill holes are then read from the PCBs if both sides have one.

## Categories

| Category | Compared from | Notes |
| --- | --- | --- |
| parts | design.json | Added and removed references, fitted/DNP, footprint, MPN, LCSC, value, manufacturer, resistor setting |
| nets | design.json, plus PCB pads when both boards exist | Pad nets and no-connects. Pads of added or removed parts are listed separately |
| poses | design.json, plus PCB footprints | Position (0.02 mm), rotation (0.01°), side, PCB footprint and attributes |
| copper | PCB | Tracks, arcs, via lands, pad copper and zone outlines, per net, to 1 µm. Zone fills are ignored. Reports track length before and after |
| drills | Bound release Excellon files, else PCB pads and vias | A hole in the same place with a new size is reported as a resize. PCB holes carry their net and owner |
| outline | PCB Edge.Cuts | Graphic items added or removed |
| rules | design.json, intent.json, .kicad_dru, .kicad_pro | Net classes, routing, zones, net properties, placement rules, stack and layer count, intent assertions, rule lines, project rules and net settings |
| firmware | firmware.json, else derived | See below |
| mechanical | design.json, plus mechanical.json when both exist | Board geometry, mounting, product anchors and cables, enclosure and edge or interface parts (connectors, buttons, LEDs, modules, sensors, edge-placed and anchored parts) |
| bom, cpl | Bound release CSVs | Rows by designator. CPL position to 0.01 mm and rotation to 0.01° |

Each category reports a `status`: `compared`, `unavailable` (missing on both sides), `one-sided`, `stale` or `mismatched` (different kinds of evidence). It also lists `changes` (up to 400, with an exact `count`) and its `source`.

## Firmware

A `firmware.json` maps `REF.PAD` to the net the firmware expects. Other keys, such as a GPIO name, are compared only between the two maps.

```json
{"target": "fw-1.4", "pins": {"U1.12": "DISPLAY_BUSY", "U1.13": "SD_CS_N"}}
```

The comparison checks each map against its own design and then compares the two maps. Without a map on both sides it derives controller pads. A controller is an IC or module whose role or value names an MCU, SoC, processor, FPGA or expander, a part whose MPN matches a known microcontroller or I/O-expander family, an `RF_Module` footprint or a part marked `"firmware": true`. A firmware change is reported when:

- a controller pad's net changes
- the devices on a controller's signal net change, including a different MPN on the same pad (for example a strap resistor)
- an IC is added, removed or replaced on a signal net it shares with another IC, even through a buffer the controller does not touch directly

Supply and ground nets are left out of the bus checks. A derived map cannot see protocol, timing or reset-state changes. Read the firmware recommendation as a prompt to review, not as proof that nothing changed.

## Status

- `failed`: a locked track, via, zone or footprint changed, an explicitly protected net changed, or a change falls outside the expectation.
- `unverified`: evidence for the claim is missing, one-sided, stale, mismatched or unreadable. Other causes are a design that disagrees with its PCB, changed run artifacts, a protected net absent from the baseline or `firmware.json` on one side only.
- `passed`: everything requested could be evaluated and held. Without an expectation or protected nets, this means only that the comparison was complete. Read `changed`, `summary` and the categories for what differs. A passed comparison is not approval.

`--expect drills-only` allows hole changes and rule entries whose path or line mentions a drill or hole. Every other change is listed in `exceptions`. The expectation needs copper, drills and outline from both sides. It notes when no hole changed at all, which usually means the wrong folders were compared.

`--protect NET` is checked against copper, pad membership, drills and parts on that net. A net that vanishes or is renamed in the candidate is a violation. A protected net needs a readable PCB on both sides. Channel and impedance nets declared in the design are tagged `design_protected` on each change and get an SI recommendation. They do not fail the comparison by themselves.

## Recommendations

`recommendations` lists the targeted checks for the changed interfaces, by priority. They cover the part drawing and pin map, connectivity and intent, firmware, DRC and the routing audit, current paths and bypass loops for changed power copper, SI, drill rules and fabrication tier, outline and enclosure fit, full DRC under new rules, enclosure and assembly, and the supplier package. Run those first for speed. A release still needs the full verify and release stages on the candidate run.

## Limits

- Copper is matched exactly. Re-routing that leaves the same geometry with different item IDs shows no change, while a 1 µm shift shows as one item removed and one added.
- Pad copper is compared in footprint coordinates. A moved or turned part is reported under poses, not copper.
- Zone fills, teardrops, silkscreen, mask, paste and footprint-internal graphics are not compared.
- Excellon files must use decimal coordinates. Excellon and PCB holes are never compared with each other.
- Hole moves appear as a removal and an addition.
- Bypass quality, impedance and current density are not measured here. Use the routing audit.
- Mechanical comparison uses the design and the saved mechanical report, not the 3D models or enclosure geometry.
