# <Board name> — specification

Status: draft | approved <date>

## Purpose
One or two sentences: what it does and who uses it.

## Requirements
| ID | Requirement | Number | How it is tested |
| --- | --- | --- | --- |
| R1 | Powered from USB-C | 5 V, up to 500 mA drawn | Bench supply via USB-C, measure input current |
| R2 | ... | ... | ... |

## Product concept
How it is used, decided before any part is chosen (skill stage 2). One line each, with the reason.
- Posture and front: ...
- Cables: ...
- Hands (buttons): ...
- Eyes (lights, display): ...
- Sensors: ...
- Radio: ...
- Power (battery, where it lies, where it plugs in): ...
- Fixing and size: ...
- Assumptions to confirm: ...

## Constraints
- Board size and shape; mounting holes; enclosure; connector positions
- Layer constraints and approved cost ceiling, assembly (default JLC Economic, single-sided)
- Quantity (default 5) and target cost per board
- Environment: temperature, battery life, regulatory (pre-certified radio modules only)

## Power tree
| Rail | Source | Voltage | Max current | Loads | Regulator loss |
| --- | --- | --- | --- | --- | --- |

## Blocks
| Block | Function | Key part | Interfaces |
| --- | --- | --- | --- |

## Interfaces
Connector pinouts, logic levels, ESD exposure.

## Validation plan
| Test | Requirement | Board feature needed (test point, header, jumper) |
| --- | --- | --- |

## Open questions
- [ ] ...
