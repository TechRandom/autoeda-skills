# Differential channels

The routing audit's per-net pair check (`signals.pairs`) guesses each pair's ends. It picks the two parts farthest apart and takes one shortest path per net. That guess fails on a reversible connector, where it can pair a D+ contact from one orientation with a D− contact from the other. It also fails through a switch, which it cannot follow, and at a clamp the route skips. A **channel** names exactly what to measure. [autoeda/kicad/channels.py](../autoeda/kicad/channels.py) measures it. The audit reports the result under `signals.channels`, with one entry per channel and orientation.

## Declaring a channel

Channels go in `design["routing"]["channels"]`. Each switch mode is its own channel. Every pair is written `[plus, minus]`.

```json
{"name": "storage", "speed_mbps": 480,
 "orientations": {"A": ["J1.A6", "J1.A7"], "B": ["J1.B6", "J1.B7"]},
 "legs": [{"nets": ["USB_DP", "USB_DN"], "to": ["U2.8", "U2.7"],
           "through": [["U3.1", "U3.3"], ["U3.6", "U3.4"]]},
          {"nets": ["SD_DP", "SD_DN"], "from": ["U2.3", "U2.4"], "to": ["U4.15", "U4.16"]}],
 "max_skew_mm": 1.25, "gap_mm": 0.2, "width_mm": 0.16}
```

| Field | Meaning |
| --- | --- |
| `orientations` | The contacts the first leg starts from, for each plug orientation |
| `legs[].nets` | The leg's two nets |
| `legs[].from` | Start pads. Required on every leg after the first, such as a switch's output pins for this mode |
| `legs[].to` | End pads |
| `legs[].through` | Optional. Flow-through pads of a clamp as `[[plus in, minus in], [plus out, minus out]]`, the same shape as `from` and `to`. If the copper enters at the out side, the measurement still works and reports `in_order: false` |
| `max_skew_mm` | Limit on the total plus-minus difference. Defaults to the audit's `max_skew_mm` |
| `gap_mm`, `width_mm` | The intended edge gap and track width, used for reporting |
| `max_uncoupled_mm` | Optional. A hard limit on the longest separated run |

## Measurement convention

Lengths follow the copper centreline from pad centre to pad centre. They include:

- the jog from a pad's centre to where a track leaves it (`pad_links_mm`)
- the traversed part of each via and plated-hole barrel (`vertical_mm`), taken from the stack's layer depths

They exclude transit through packages (connector contacts, switch, clamp, die), the cable and losses. A length is geometry, not delay: equal lengths on different layers don't mean equal delays. This module solves no fields, simulates no waveforms and doesn't judge impedance.

## Output

Each entry contains `name`, `orientation`, `status` (`passed`, `failed` or `unverified`), `plus_mm`, `minus_mm`, `signed_mm` (plus minus minus), `skew_mm` (absolute), `max_skew_mm`, `speed_mbps`, `legs`, `failures`, `warnings` and `unverified`. The lengths are `null` when a leg couldn't be measured.

Each leg reports `signed_mm` and `running_signed_mm`. A per-leg difference that cancels across a switch stays visible. Each conductor of a leg reports the following.

- **Length:** `length_mm`, `planar_mm`, `vertical_mm`, `pad_links_mm`, `vias`, the layer sequence `layers`, and the unused barrel beyond the used layers of each via (`via_barrels`, `unused_barrel_mm`).
- **Stubs:** copper off this conductor's path, such as the unused orientation's contact or a clamp on a branch.
- **Through:** whether the clamp is flow-through or `bypassed`. For a bypassed clamp it also gives the distance from the path to the first clamp pad and the total branch copper. These are two different figures.
  A path that requires both land contacts and joins them with board copper reports
  `transit: "routed copper"`. It includes the hop in the measured path. When the
  connection runs inside the part, `transit: "excluded"` omits the unknown package length.
- **Coupling:** every sample checked against the partner conductor's path on the same layer. The fields are:
  - `coupled_mm` and `uncoupled_mm`
  - `no_mate_on_layer_mm`: samples with no partner on the same layer
  - `longest_uncoupled_mm`, plus the longest runs
  - `at_declared_gap_mm`: length within 10 % (at least 0.02 mm) of `gap_mm`
  - `gap_mm`: minimum, median and maximum over every sample with a mate, coupled or not

  A sample is coupled when its edge gap is at most the audit's `coupled_gap_mm`.
- **Plane:** each void in the reference plane under the conductor is classed one of two ways. A `via_clearance` lies wholly within a via's or plated hole's clearance, from `routing.plane_clearance_mm` (0.3 mm when unset). A `split` is anything else. `no_reference_mm` covers layers with no poured reference.
- **Reference changes:** layer changes where the reference plane's net changes, with the nearest capacitor joining the two nets. A stitching via of one net doesn't carry a return between a power plane and ground.

## Status and findings

- **`unverified`:** the declaration doesn't match the board (a pad missing or on another net), or the stack's depths are unknown while the path has vias. Raises an `unverified` finding.
- **`failed`:** the conductor is not joined by copper, the total skew is over `max_skew_mm`, a declared clamp is bypassed, or a run exceeds `max_uncoupled_mm`. Raises an `error` finding.
- **`passed`:** only these geometric checks held. It doesn't verify impedance, return-path quality or signal integrity.

These raise warnings and don't change the status:

- unequal via stacks
- cancellation across legs
- a separated run longer than the audit's `max_uncoupled_mm` (default: its `max_stub_mm`, 3 mm)
- width not as declared
- plane splits
- a reference-net change

Via-clearance voids are reported as information.

A legacy `signals.pairs` entry covered by a channel gains a `superseded_by` field. Its gap statistics now cover both halves against the partner's trunk. They include uncoupled samples, and `coupled_gap_stats_mm` keeps the coupled-only view.
