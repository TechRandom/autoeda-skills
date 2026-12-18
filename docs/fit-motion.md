# Fit and motion checks

A closed assembly can be clear in CAD and still be impossible to build. A tail can meet the wrong contact face. A latch can end up under a part fitted earlier. A harness can be pinched while the lid closes, or a stiffener can come loose in an intermediate pose. `autoeda.mech.motion` rehearses the build as a sequence of rigid moves. It checks every sampled pose of installation and removal, plus the cables, tools, hands and thin printed stacks involved.

```python
from pathlib import Path
from autoeda.mech import motion

report = motion.run(Path("boards/x"))       # board folder, run folder (out/runs/<id>) or design.json
report["status"]                            # "passed", "failed" or "unverified"
```

The check reads only `design.json`, needs no CAD kernel and makes no tool calls. The plan is plain data in the optional `design["motion"]` object, so no code from a board folder is executed. [The synthetic example](../autoeda/mech/motion_example.json) shows a small handheld: a tray, a board screwed to posts, a display whose flex tail folds under into a latching connector, a lid, a grip and a printed face stack. It passes. [The tests](../tests/test_motion.py) break it in each of the ways below.

## Status

| Status | Meaning |
| --- | --- |
| `failed` | At least one error: a collision, blocked tool, wrong contact face or pin 1, impossible bend, short cable, detached stiffener, off-axis insertion, closed latch during mating, a stack that does not fit, or an unreadable plan. |
| `unverified` | No errors, but something rests on an assumption: a clearance below the margin, a stand-in body, an inconclusive tool test, missing bend or face data, excess cable with no declared place, a print height the slicer cannot reproduce, a critical seat without a coupon, bonded parts in removal, or no plan at all. |
| `passed` | Every modelled check is clear on the declared geometry. It is not physical evidence. |

Findings use the [fit check](../autoeda/mech/fitcheck.py) format `{check, severity, message, refs, numbers}`. The report also contains per-step summaries (`steps`), cables, tools, user poses, stacks, the settings used and the `limits` that always apply.

## Frame and bodies

Everything uses the mechanical frame in mm. The origin is at the outline's lower-left corner, x is right, y is towards the back and z = 0 is the board's bottom face. Each body is a list of boxes `[x0, y0, z0, x1, y1, z1]` drawn where the part sits when assembled. `"board": true` adds the outline box from `board.size_mm` and `thickness_mm`.

```json
"bodies": {
  "case_base": {"start": "installed", "boxes": [[...], [...]]},
  "board": {"board": true},
  "J3": {"parent": "board", "boxes": [[30, 10, 1, 33, 20, 2]]},
  "J3_latch": {"parent": "board", "boxes": [[33, 10, 1, 34.5, 20, 2]]},
  "display": {"boxes": [[2, 4, 4, 38, 26, 6]], "stand_in": false}
}
```

A child moves with its parent and may also move by itself, like a latch on a connector. Bodies are absent until a step introduces them, unless `start` is `"installed"`. A body with `stand_in: true` makes the result unverified. `contacts` lists pairs allowed to touch, such as a board on its posts or a lid on the walls. Touching pairs still may not interpenetrate. A parent and child may always touch. `bonded` lists adhesive joints. Removal that separates them is reported as destructive.

## Steps and removal

```json
{"name": "Insert tail", "move": "tail_stiffener", "path": [[-6, 0, 10], [-6, 0, 0], [0, 0, 0]],
 "mate": {"with": ["J3"], "stroke_mm": 2.5, "axis": [1, 0, 0]}},
{"name": "Fold display over", "move": "display", "pivot": [1, 15, 9], "axis": [0, -1, 0],
 "path": [{"deg": 180}, {"deg": 0}]}
```

A path is a list of poses, each an offset `[dx, dy, dz]` or `{"off": [...], "deg": a}`. A pose rotates about `axis` through `pivot`, then translates. A step leaves its bodies at the last pose, so an opened latch stays open until another step closes it. Every body must finish where it is drawn. A body that starts a step away from where the previous step left it is reported as a jump.

Each step is sampled so that no point travels more than `sample_mm` between samples. The default is the smaller of 0.25 mm and the clearance, or 0.1 mm when the clearance is zero. Rotation is measured by the arc length at the farthest corner. Each moving box is tested against every other present box with the separating-axis theorem. A negative gap is a collision. A gap below `clearance_mm` (default 0.2) is a warning. The summary for each step gives the tightest pair and where it occurs along the path.

`mate` allows overlap with the listed bodies only within the last `stroke_mm` of the path. That final stroke must be a straight translation along `axis`. A connector approached from the wrong direction therefore fails even if the boxes would have overlapped only at the end. After mating, the pair may overlap until a step separates them.

`removal` defaults to `"reverse"`, which undoes each step in reverse order. Mating, latches and tools are checked in the reversed state, and parts leave when their first installation step is undone. Use an explicit list of steps where service differs. Give each removal step `"remove": true` when the part should leave afterwards.

## Tools, latches and fingers

```json
"tools": [{"name": "M2 driver", "step": "Drive screws", "at": [[2.5, 2.5, 2.2], [37.5, 2.5, 2.2]],
           "axis": [0, 0, 1], "shaft_mm": [3, 40], "handle_mm": [20, 80]}],
"latches": [{"body": "J3_latch", "connector": "J3",
             "tool": {"name": "spudger", "on": "board", "at": [34, 15, 2], "axis": [0, 0, 1],
                      "shaft_mm": [1.5, 30], "handle_mm": [10, 80]}}]
```

A tool is a cylinder running outwards from each target point along `axis`. The shaft comes first, followed by an optional handle. It is checked against every present body at the start of its step, or at the end with `"when": "end"`. The part moved by that step is excluded, along with anything in `ignore`. With `on`, the point and axis follow that body's pose. The test is conservative and exact at the extremes. The tool is clear if either of two circumscribed square prisms, set 45 degrees apart, misses each obstacle. It is blocked if the inscribed prism hits an obstacle. Otherwise it is inconclusive, which is a warning.

A latch's tool is checked at every step that moves the latch, in both installation and removal. Any step that mates with the latch's connector requires the latch to be open, meaning it is away from its drawn pose. A latch without a tool is a warning.

## Cables

```json
{"name": "display tail", "kind": "fpc", "length_mm": 33.0, "width_mm": 6, "thickness_mm": 0.12,
 "min_bend_radius_mm": 1.0,
 "ends": [{"body": "display", "at": [2, 15, 5], "dir": [-1, 0, 0], "face": [0, 0, -1], "pin1": [0, 1, 0]},
          {"body": "tail_stiffener", "at": [27.5, 15, 1.5], "dir": [1, 0, 0], "face": [0, 0, 1],
           "pin1": [0, 1, 0], "straight_mm": 1.0}],
 "route": [[2, 15, 5], [0.2, 15, 5], [0.2, 15, 1.5], [27.5, 15, 1.5]],
 "stiffener": {"end": 1, "body": "tail_stiffener"}}
```

Each end is bound to a body. Here `dir` points along the route from the first end to the second. At the first end, `face` is the direction the exposed conductors face. At the second, it is the direction they must face to meet the mating contacts. `pin1` is the in-plane direction towards pin 1. The route is the installed centreline. Draw a 180 degree fold as two corners.

- **Continuity** — the route must start and end on its endpoints, leave in each end's direction and sit on its body.
- **Contact face, pin 1 and twist** — the conductor normal and pin 1 direction are carried along the route by the smallest rotation at each corner, without twist. They must arrive at the required directions. A flex turning in its own plane is a warning; model the crease as folds or test a sample.
- **Bends and straight sections** — each corner's largest fillet radius is calculated from the available segment lengths, after reserving `straight_mm` at each end. It must reach `min_bend_radius_mm`.
- **Slack** — `length_mm` minus the route length is the installed slack. A negative value is an error. Excess above `max_excess_mm` needs a declared `store`. The default is 1 mm for a flex, or 5 mm or 10% of a wire, whichever is greater. In any pose where an end has moved, the cable must still span its ends. That span includes both straight sections plus the chord between them. The minimum is reported, and anything below `min_slack_mm` is a warning.
- **Pinching** — while both ends are in their assembled positions, every moving body is tested against points along the route and across its width. The finished assembly is tested as well. This catches a rib or post that crushes a harness, even when the closed bodies do not overlap. Within `end_allowance_mm` of each end, that end's own body is ignored.
- **Stiffener continuity** — when `stiffener.body` is a separate body, it must stay with its cable end at every sampled pose. That separation is what reveals a stiffener detached in an animation.

## User poses

```json
"zones": {"mic": [[42, 13, 2, 44, 17, 4]]},
"use": [{"action": "hold and press record", "hand": [[...], [...]], "keep_clear": ["mic"],
         "plugs": {"usb": [[16, -25, -1, 24, -2, 4]]},
         "press": [{"name": "thumb on record", "at": [30, 28.5, 9.6], "axis": [0, 0, 1],
                    "finger_mm": [12, 40], "ignore": ["button"]}]}]
```

Each pose is checked on the finished assembly. Hand boxes must not cover the listed zones or bodies, such as sensing openings, vents or antennas. Hands must also clear plugs that are in use at the same time, and plugs must clear each other. Each press is tested like a tool against the case, hands and plugs.

## Printed and bonded stacks

```json
"print": {"layer_mm": 0.2, "first_layer_mm": 0.2, "min_layers": 3, "max_bridge_mm": 10},
"stacks": [{"name": "lid over display", "available_mm": 3.6, "available_tol_mm": 0.1, "min_gap_mm": 0.2,
            "source": "display top to lid top", "critical": false,
            "layers": [{"name": "lid face", "mm": 1.6, "tol_mm": 0.1, "printed": true, "span_mm": 8},
                       {"name": "foam pad", "mm": 1.0, "tol_mm": 0.1, "compression": 0.2},
                       {"name": "pad adhesive", "mm": 0.2, "liner_mm": 0.05, "tol_mm": 0.02,
                        "adhesive": true, "compression": 0.1}]}]
```

Adhesive is counted with the liner removed and after compression. A printed layer is counted at the height the slicer can produce: the first layer plus whole layers. A height that cannot be produced exactly is a warning, and fewer than `min_layers` is an error. If a printed span is longer than `max_bridge_mm`, it gets a warning. The nominal gap must meet `min_gap_mm`, or the stack fails. If the worst-case gap does not, it is a warning. The report also gives the root-sum-square gap. A `critical` seat remains unverified until `coupon` records a local test piece printed with the same settings. Give `source` so the available height can be traced to the drawing or datums.

## Limits

- Bodies are rigid nominal boxes. No tolerances, flex stiffness, snap forces or insertion forces are modelled.
- Gaps are separating-axis lower bounds at the sampled poses. With samples no longer than the clearance, a pair that passes its clearance cannot collide between samples. A touching pair, or any part thinner than one sample step, could still pass through another between samples.
- A cable's shape is known only on its installed route. In motion, only its length is checked.
- Hands, plugs and tools are declared envelopes. Connector cavities must be represented by envelopes or by `mate`.
- The result complements the mesh and sweep checks in the [mechanical skill](../.agents/skills/autoeda-mechanical/SKILL.md). It does not replace a physical fit test, slicer preview or dry fit.
