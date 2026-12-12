# AutoEDA Skills

Design and review printed circuit boards in a conversation with a coding agent. Six [Agent Skills](.agents/skills) guide the work from a product brief through part selection, circuit checks, enclosure design, routing, simulation and fabrication files.

The included Python tools run locally. Bring an agent that can read files and run shell commands. AutoEDA uses the model in your chat client and requires no separate model API key or web server.

[Try it in chat](#try-it-in-chat) · [Install the tools](#install-the-tools) · [Run the USB-C example](#run-the-example)

## A meditation player in six steps

This screen-free bedside player shows how the six skills work together. The renders, circuit details and simulation below come from a design in progress. The player’s project files stay private. The [USB-C example](#run-the-example) is included for you to try.

### 1. [Design](.agents/skills/autoeda-design/SKILL.md) · Start with how the player should feel

Start with what someone should be able to do. A listener reaching over in the dark needs to find the controls by touch. The design skill turns that goal into requirements to review, including a central knob you can turn and press, and a separate slide switch for playback mode.

<p align="center">
  <img src="docs/player/design.webp" width="800" alt="Product render of the round meditation player with a large brass knob and a smaller slide switch in the wooden lid">
</p>

### 2. [Mechanical](.agents/skills/autoeda-mechanical/SKILL.md) · Make room for the board, speaker and battery

The mechanical skill compares mounting positions, checks access to ports and screws, and generates the enclosure and assembly sequence. Follow the exploded view from the bottom up. Three M2 screws secure the stack, with the battery and speaker below the 70 mm round PCB and the control shaft passing through the lid.

<p align="center">
  <img src="docs/player/mechanical.webp" width="380" alt="Exploded assembly render showing screws, base, battery, speaker, support deck, circuit board, lid and knob in assembly order">
</p>

### 3. [Parts](.agents/skills/autoeda-parts/SKILL.md) · Choose the encoder behind the knob

The parts skill compares candidates, checks datasheets against footprints and flags gaps in price or stock. The player uses a Bourns PEC11R rotary encoder with a push switch. Its shaft has to fit the knob and reach through the lid, while its mounting tabs and electrical pins have to match the board.

<p align="center">
  <img src="docs/player/parts.webp" width="800" alt="KiCad close-up of the central rotary encoder, its flat-sided shaft, metal mounting tabs and pins among nearby components">
</p>

### 4. [Circuit](.agents/skills/autoeda-circuit/SKILL.md) · Give the audio converter its own supply

The circuit skill turns pin assignments into a KiCad schematic, checks electrical rules and compares the connections with the PCB. Here, regulator U12 converts 3.3 V to 1.8 V for the digital-to-analog converter. The processor switches the supply on with `AUD_EN`. Test point TP5 gives you a place to measure the output.

<p align="center">
  <img src="docs/player/circuit.png" width="550" alt="KiCad schematic excerpt of U12 with 3.3 V input, AUD_EN control, 1.8 V output, two capacitors, pull-down resistor and test point TP5">
</p>

### 5. [Layout](.agents/skills/autoeda-layout/SKILL.md) · Follow the 1.8 V audio supply

The layout skill places components, routes traces and checks the copper against the design rules. Follow the orange 0.25 mm trace from regulator U12 to its output capacitor C18. A via carries power to an inner layer, and the trace continues left to TP5, where you can check the voltage on a prototype.

<p align="center">
  <img src="docs/player/layout.png" width="800" alt="Front copper showing the 1.8 V path from U12 to capacitor C18, a via to the In3.Cu layer and test point TP5">
</p>

### 6. [Verify](.agents/skills/autoeda-verify/SKILL.md) · Test the audio supply under load

The verification skill audits routed copper, runs supported simulations and turns remaining questions into bench checks. At the estimated 14.4 mA playback load, the nominal ngspice model predicts **1.799 V** at TP5. The second curve shows how the output changes with a higher input voltage and a lower regulator setpoint.

<p align="center">
  <img src="docs/player/verify.png" width="800" alt="Simulated U12 output from 0 to 300 mA. The nominal curve falls from 1.800 to 1.787 V and the second from 1.773 to 1.760 V. A marker shows the expected 14.4 mA load.">
</p>

This DC simulation estimates steady-state voltage. On a prototype, measure TP5 during playback and check startup and noise with an oscilloscope.

## Try it in chat

Clone the whole repository so the skills can find the CLI, component models and design rules.

```sh
git clone https://github.com/TechRandom/autoeda-skills.git
cd autoeda-skills
```

Open the folder in your coding agent. If your client doesn't discover `.agents/skills` automatically, ask it to read [AGENTS.md](AGENTS.md). Start with a request like this one.

> Read AGENTS.md and inspect the USB-C example. Explain how power reaches the output header. Compare the regulator's estimated temperature at 50 mA and 200 mA. Show your assumptions and tell me what to measure on a prototype.

For a new board, describe how the product will be used and which dimensions are fixed.

> Design a desk temperature logger. The case must fit in a 70 mm square, with USB-C at the back and the sensor away from heat sources. Show me two mounting layouts and a parts estimate before routing.

## Install the tools

The full workflow has been tested on **Windows x64** with Python 3.13 and KiCad 10. The bundled setup commands for Java, Blender and ngspice target Windows. Other platforms may need manual tool configuration.

1. Install [uv](https://docs.astral.sh/uv/) and Python 3.13 or later.
2. Run the following from the repository root. The first command installs the locked Python dependencies. The second reports available tools without downloading EDA software.

```sh
uv sync --locked --group cad
uv run --group cad python -m autoeda doctor --json
```

You can inspect the example and run its analytical checks before installing KiCad. Add the tools for the operations you need.

| Capability | Setup |
| --- | --- |
| PCB layout, ERC, DRC and 3D export | Install [KiCad 10](https://www.kicad.org/download/) with footprint libraries, 3D models and Python bindings. Set `AUTOEDA_KICAD_ROOT` to the folder containing `bin` and `share` if discovery fails. |
| Automatic routing | `uv run python -m autoeda.setup_tools routing` downloads Freerouting and Java. |
| Circuit simulation | `uv run --with py7zr python -m autoeda.setup_tools simulation` or point `AUTOEDA_NGSPICE` at an existing ngspice console executable. |
| Optional renders and video | `uv run python -m autoeda.setup_tools render` installs Blender. MP4 encoding also needs ffmpeg on PATH. |
| Local stock and cost estimates | Supply a jlcparts source-db-v2 database at `data/jlcparts/cache.sqlite3`. Without it, stock and prices remain unverified. |

## Run the example

<p align="center">
  <img src="docs/usb-demo.png" width="800" alt="Angled view of the USB-C example with connector J1 on the left, regulator U1 in the center, indicator LED D1 below and three unpopulated J2 pads on the right">
</p>

*The 32 × 22 mm example board, rendered in Blender from the routed KiCad design. U1 supplies 3.3 V to the indicator LED and the middle pad of J2. The demo assumes a 50 mA total load on that rail.*

These commands create a disposable copy of the [example design](spike/usb_ldo/design.json) and run its supported electrical checks. Use a new destination if `boards/usb-demo` already exists.

```sh
uv run python spike/usb_ldo/low_load.py boards/usb-demo
uv run python -m autoeda run boards/usb-demo --through simulate --json
uv run python -m autoeda status boards/usb-demo --json
```

With KiCad and the routing tools installed, generate a PCB, verify it and export a candidate package.

```sh
uv run --group cad python -m autoeda run boards/usb-demo --through release --json
```

Open the directory returned in the JSON response. It contains the resolved design, stage reports, a manifest and logs. The `out/` subdirectory holds the PCB, schematic, review images, simulation evidence and candidate Gerbers, BOM and placement file. Routing can vary across runs.

**A completed run can still have unverified checks.** Read the `review` and `results` fields. The rotation table starts empty, so check every component's orientation and polarity in the supplier preview. Validate the schematic, footprint data, clearances, thermal assumptions and physical prototype before relying on a design. AutoEDA does not place orders.

## Project files and contributing

Local projects in `boards/`, generated outputs, downloaded tools and the supplier database are ignored by Git. Keep your own board projects backed up separately. Before sharing a report, check it for local paths and design details.

- [Project workflow and review decisions](docs/workflow.md)
- [Design schema](docs/design.schema.json) and [electrical checks](docs/electrical.md)
- [Routing audit](docs/routing-audit.md) and [simulation limits](docs/simulation.md)

Run `uv run --group cad python -m pytest -q` to test changes. Some integration tests require KiCad or ngspice. For a new check, include a passing example and a failing case using a small reproducible design.

## License

[MIT](LICENSE) © 2026 TechRandom. External tools and third-party libraries retain their own licenses.
