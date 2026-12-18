# Firmware contract and operating states

Hardware and firmware disagree in ways a netlist check cannot see. Examples: an enable that floats until firmware runs, a strap a peripheral pulls the wrong way, an interrupt whose source is unpowered in sleep, a pull-up feeding an unpowered chip, or a pin that moved while the firmware target stayed the same. `autoeda.firmware` derives the controller pad map from the fitted parts and their pin models. It then checks that map against a short contract in `design["firmware"]` and, if you give one, a baseline design.

```python
from autoeda import firmware
r = firmware.run(Path("boards/x"))                                  # board folder, run folder or design.json
r = firmware.run(Path("boards/x"), baseline=Path("boards/x/out/runs/<id>"))
r = firmware.run(Path("boards/x"), out=Path("out/firmware"))        # also writes report.json, pinmap.json, pins.h, handoff.md
```

`python -m autoeda.firmware <board> [<baseline>]` prints the status and findings. It exits with 0 for passed, 1 for failed and 2 for unverified. Without `out`, nothing is written, so a staged run folder stays intact.

## Status

| Status | Meaning |
| --- | --- |
| `failed` | Any finding has severity `error`: a contradiction between the board, the contract, the baseline or the firmware definition. |
| `unverified` | No error, but something the result depends on is unknown. Examples: no contract, a controller without a pin model, a controller signal with no declaration, a strap with no required level, an undeclared wake capability or reset state, or an unknown current in a budgeted mode. |
| `passed` | Every declared item was checked. Coverage gaps such as no modes or no independent firmware definition are reported as warnings under `coverage.gaps`. |

Every finding has `severity`, `check`, `message`, `refs` and `nets`. Most also have an `action`. `next_actions` collects the actions for errors and unverified findings.

## The contract

All fields are optional. A pin is `REF.PAD`, `REF.NAME` or `REF.ALIAS`. For example, `U1.IO1` matches a model pin named `TXD0/IO1`. Signals are keyed by net name.

```json
"firmware": {
  "target": "sensor-fw 1.1",
  "board_id": {"method": "adc", "net": "ID_SENSE", "value": "rev B"},
  "controllers": ["U1"],
  "signals": {
    "SENS_EN":    {"dir": "out", "active": "high", "symbol": "PIN_SENS_EN"},
    "GAUGE_ALRT": {"dir": "in", "active": "low", "irq": "falling", "wake": ["deep_sleep"]},
    "VBAT_SENSE": {"dir": "analog", "function": "adc"},
    "LED_EN":     {"dir": "out", "active": "high", "owner": "U7", "retained": true}
  },
  "ignore": {"EN": "hardware reset, not a GPIO"},
  "buses": {
    "i2c0": {"protocol": "i2c", "speed_hz": 400000, "nets": {"sda": "I2C_SDA", "scl": "I2C_SCL"},
             "devices": [{"ref": "U3", "address": "0x44"}, {"ref": "U4", "address": "0x36", "max_hz": 400000}]},
    "spi0": {"protocol": "spi", "speed_hz": 8000000, "nets": {"sclk": "SCK", "miso": "MISO", "mosi": "MOSI"},
             "devices": [{"ref": "U5", "cs": "FLASH_CS"}, {"ref": "J6", "cs": "SD_CS"}]}
  },
  "rails": {"+3V3_SW": {"enable": "SENS_EN", "active": "high", "reset": "off", "order": 1, "settle_ms": 1}},
  "modes": {
    "active":     {"levels": {"SENS_EN": "high"}},
    "deep_sleep": {"rails_off": [], "levels": {"I2C_SCL": "low"}, "wake": [], "budget_ua": 20, "loads_ua": {"U1": 8}}
  },
  "straps": {"U1.IO0": {"boot": "high", "source": "module datasheet p13"}},
  "reset_states": {"U5.Y": "z"},
  "tolerant": ["U9.SDA"],
  "shared": [{"net": "BUSY", "select": {"U5.Y": "SEL_A", "U6.Y": "SEL_B"}, "why": "OE from separate selects"}],
  "capabilities": {"ESP32-WROOM-32E-N4": {"wake": {"deep_sleep": ["IO0", "IO2", "IO4", "IO32", "IO33"]}}},
  "programming": {"interface": "uart", "pins": ["U1.TXD0", "U1.RXD0"], "boot": "U1.IO0", "reset": "U1.EN",
                  "enclosed": false},
  "expect": {"source": "firmware/board_pins.h@<commit>", "target": "sensor-fw 1.1",
             "pins": {"SENS_EN": "GPIO4", "GAUGE_ALRT": 32, "VBAT_SENSE": "U1.IO35"}}
}
```

| Field | Notes |
| --- | --- |
| `signals.<net>` | `dir`: in, out, bidir, od, analog or peripheral. `active` and `idle`: high or low. `pull`: up, down or none, for an internal pull that firmware enables. `irq`: rising, falling, both, low, high or none. `wake`: mode names. `reset_state`: the level of the controller pin from reset until firmware configures it. The default is `z`. `owner`: a non-default controller, such as an expander. `rail`: the rail that defines "high". `symbol`: the header name. |
| `rails` | `enable` net, `active` level, expected `reset` state, `from` (parent rail), `internal_pull` with `source` if the regulator holds its own enable, plus `order` and `settle_ms` for the handoff. |
| `modes` | `reset` always exists and covers the period from reset release until firmware takes over. A rail is off when it is listed in `rails_off`, its enable sits at the inactive level, or its parent is off. `levels` sets lines for that mode. An output with no level idles at its inactive level. |
| `straps` | `boot`: high, low or float. `internal`: up or down, the chip's internal default when nothing external holds the pin. Pins whose model note says "strap" or whose model requires `no_pullup` or `must_float` need an entry. |
| `reset_states` | Power-on levels of peripheral push-pull outputs. Open-drain and bidirectional pins are assumed released at power-on. A push-pull output without an entry is unknown. |
| `tolerant` | Pins or whole parts whose inputs are safe while unpowered. Cite the datasheet. |
| `capabilities` | Keyed by ref or MPN. `wake.<mode>` lists pin names or `"all"`. A model pin field `"wake": ["deep_sleep"]` also works. |
| `expect` | An independent firmware definition, such as the firmware's own pin header. Values may be `GPIO4`, `IO4`, `4`, `U1.IO4` or a pad number. |

## What is checked

| Check | Fails on | Unverified when |
| --- | --- | --- |
| `signals` | A declaration for a missing net or a non-controller net. An output on an input-only pin. Firmware and a peripheral both driving a line. | A controller signal has no declaration, bus or `ignore` entry. |
| `buses` | A missing I²C pull-up, a duplicate address or select, a device not on the bus nets, a speed above `max_hz`. A select that is not held inactive at reset is a warning. | |
| `rails` | An enable that floats from reset, or a reset state contradicting `reset`. | The enable driver's reset state is unknown. |
| `straps` | A held level against the required boot level, or a pull on a strap that must float. | No required level, a floating strap, or a peripheral with an unknown reset state on the net. |
| `drivers` | Two push-pull drivers, or push-pull with open-drain, unless distinct selects make them exclusive. A shared select. Open-drain with no pull-up. Push-pull on an I²C bus. | |
| `wake` | No pull-up for an open-drain or switch source. A source, pull-up rail or controller unpowered in the wake mode. A level wake held active. A pin declared unable to wake. | Wake capability is undeclared. |
| `current` | Pull, divider and `loads_ua` current over `budget_ua`. | A resistor current in a budgeted mode depends on an undeclared level or a diode. |
| `power-off` | A line declared or driven high into a part whose supplies are all off. A pull-up into such a part, or a high line back-feeding an off rail through a resistor, is a warning with a current bound. | |
| `expect` | A signal on a different pin from the firmware definition, a signal missing from the board, or a different target. | |
| `programming` | A programming, boot or reset pin that reaches no connector, test point or button. | No programming path is declared. |
| `changes` | A pin map or protocol change against the baseline with an unchanged `target`. A former firmware output pad now driven by another device. | Changes with no target in either design. |

## Revision comparison

With `baseline`, `changes` reports:

- `pins`: each controller pad whose net changed. A change is `renamed` (same other members, compatible) or `moved`.
- `signals`: each signal added, removed or moved to another pin.
- `protocol`: changes to the controller part, the target, signal attributes, bus speed, mode, nets or devices, and parts added or changed behind a controller signal. This list catches firmware changes when no pin moved.
- `contention`: pads that the baseline firmware drove as outputs but another device now drives.
- `binary_compatible`: `false` for incompatible pad or controller changes. Protocol and shared-device changes with no known pin conflict require review and return `null`.

Any change with an unchanged `board_id` produces a warning. An unchanged bus address does not let firmware tell revisions apart.

## Outputs

`pin_map` lists every pad of each controller, with pin name, GPIO, model type, net, bus role, firmware attributes and strap note. `firmware_map` maps each signal to its controller pad, pin and GPIO. `pinmap.json` and `pins.h` are generated from it. `modes` gives the rails that are off, the current contributors, the total, the budget and the unknown resistors for each mode. `handoff.init` is ordered in phases:

1. What holds each rail and strap before firmware runs.
2. Initialization: inactive latch before output enable, rail sequence, pulls, buses and interrupts.
3. What to set before each declared mode.

`handoff.bench` lists measurements: rails held in reset, strap levels at reset release, current in each mode against the prediction, every wake source, shared-line switching, the first flash and recovery, and a toggle test for each moved signal. `handoff.markdown` renders all of this along with the open items.

## Limits

- Levels come from declarations and from resistors to rails of declared voltage. Thresholds, leakage, diode and LED conduction, and IC quiescent current (unless given in `loads_ua`) are not modelled.
- A part counts as unpowered only when all of its modelled supplies are off.
- Each revision loads its own project library. Missing models use the installed library, so preserve project overrides with the run.
- A clean report is a plan for the bench. It is not evidence. Measure reset rails, sleep current and wake sources on hardware.

### Devices sharing time slots

For a tri-state output selected by a hardwired slot pin, give the output pin model `"type": "tri_state", "slot_pin": "2"` where 2 is the physical selector pad. Use `firmware.shared` to declare the actual selector nets, for example `{"net":"DATA","select":{"U2.SD":"GND","U3.SD":"VDD"}}`. The checker compares the claim to the pads and flags identical straps. Verify slot timing, thresholds and bus loading separately. Named GPIO aliases in the generated header need the target SDK's definitions.
