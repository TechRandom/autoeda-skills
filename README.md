# AutoEDA Skills

Design and review printed circuit boards in a conversation with a coding agent. Six [Agent Skills](.agents/skills) guide the work from a product brief through part selection, circuit checks, enclosure design, routing, simulation and fabrication files.

The included Python tools run locally. Bring an agent that can read files and run shell commands. AutoEDA uses the model in your chat client and requires no separate model API key or web server.

<p align="center">
  <img src="docs/usb-demo.png" width="620" alt="KiCad render of the example USB-C board, with its regulator, indicator LED and output header pads">
</p>

*The included 32 ? 22 mm USB-C example, rendered in KiCad. The demo uses a 50 mA total load on the 3.3 V rail.*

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

## What the skills do

| Skill | What to ask for |
| --- | --- |
| [Design](.agents/skills/autoeda-design/SKILL.md) | Turn a brief into testable requirements, record decisions or resume a project. |
| [Mechanical](.agents/skills/autoeda-mechanical/SKILL.md) | Compare mounting points, check connector and tool access, and generate enclosure STEP, STL and illustrated assembly instructions. |
| [Parts](.agents/skills/autoeda-parts/SKILL.md) | Compare candidate parts, verify footprint and pin mappings, and report cost and stock gaps. |
| [Circuit](.agents/skills/autoeda-circuit/SKILL.md) | Define electrical intent, generate a KiCad schematic and check connectivity against the PCB. |
| [Layout](.agents/skills/autoeda-layout/SKILL.md) | Place components, route copper, inspect both sides and diagnose unrouted pins. |
| [Verify](.agents/skills/autoeda-verify/SKILL.md) | Audit actual copper, run supported simulations, prepare a bench checklist and export a manufacturing candidate. |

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

[MIT](LICENSE) ? 2026 TechRandom. External tools and third-party libraries retain their own licenses.
