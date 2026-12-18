# AutoEDA

**Design, verify, and package PCBs and 3D-printable enclosures in a conversation with an AI coding agent.**

AutoEDA turns your coding agent (Claude Code, Codex, Cursor, or any client with a local shell) into a hardware design co-pilot. Instead of generating an opaque black-box board in the cloud, your agent follows [six structured engineering skills](AGENTS.md) and runs deterministic local tools—**KiCad**, **Freerouting**, **ngspice**, and **build123d**—right on your machine.

Every stage produces real, inspectable project files, and every major milestone pauses for your review before moving forward. No web server, account, or browser UI required.

![Meditation Player designed in AutoEDA — front 3/4 view and rear flush USB-C / 3.5 mm audio ports](docs/images/meditation-player-hero.png)

*Example project: an 80 mm handheld meditation audio player designed end-to-end with AutoEDA — 4-layer circular PCB, walnut lid, brushed brass controls, flush USB-C port, and 3D-printable enclosure. (The player's project files stay private; the included USB-C example below is ready for you to run.)*

---

## How designing with an AI co-pilot works

Working with AutoEDA feels like pairing with a hardware engineer who does the legwork—researching parts, writing design files, running KiCad/SPICE/CAD jobs, and surfacing tradeoffs—while **you** make the product and sign-off calls.

Here is the end-to-end flow from an idea in chat to verified fabrication files:

### 1. Start with a plain-English brief → Spec
Tell your agent what you want to build: what it does, how it's powered, rough size, and any must-have ports or constraints. The agent creates a project folder under `boards/<name>/`, drafts a measurable `spec.md` with acceptance criteria, flags any assumptions it made, and asks you to confirm before designing.

### 2. Shape the physical product first → Mechanical Concept
Before wiring or routing anything, your co-pilot works out how the device will actually be held, plugged in, mounted, and assembled—placing connectors, buttons, indicator LEDs, antennas, batteries, and screw holes. It renders a dimensioned concept sketch in chat so you can catch ergonomics and clearance issues early.

![Product concept sketch for the Meditation Player showing the 70 mm round board inside its 80 mm pebble enclosure](docs/images/meditation-player-concept.png)

### 3. Pick real parts & wire the circuit → Parts & Schematic
Next, the co-pilot selects real components, checks manufacturer datasheets and pinouts, builds a power budget, and maps every physical pad to named nets in `design.json`. It runs electrical rule checks, generates a KiCad schematic, and simulates key subcircuits with `ngspice`. You review the parts shortlist, estimated cost, and functional blocks before layout begins.

### 4. Place, route & audit the actual copper → Layout & Verification
AutoEDA runs placement and routing in an isolated run folder (`out/runs/<id>/`) so your authored files are never overwritten in place. Passing DRC alone isn't enough: the verification stage audits the **actual routed copper**—checking real track widths, DC voltage drop, trace heating, ground returns, differential pairs, and schematic-to-PCB parity—then shows you rendered top and bottom views alongside any residual warnings.

![Routed 4-layer circular PCB of the Meditation Player, top and bottom faces](docs/images/meditation-player-pcb.png)

### 5. Fit the enclosure & package candidate files → Enclosure & Release
From the exact verified PCB, AutoEDA generates a matching 3D-printable enclosure (STEP/STL), checks mechanical clearances and assembly paths, writes step-by-step assembly instructions, and builds a **candidate** manufacturing package (Gerbers, BOM, and pick-and-place CPL).

![Annotated exploded mechanical assembly of the Meditation Player](docs/images/meditation-player-exploded.png)

### 6. Stay in the driver's seat → Human Gates & Bench Bring-up
AutoEDA records every review checkpoint (`spec`, `concept`, `parts`, `schematic`, `layout`, `enclosure`, `order`) in `gates/` and `decisions.md`. It never silently swaps pins, hides missing models, or places an order. Results clearly distinguish **passed**, **failed**, and **unverified** checks—so you always inspect the supplier preview, verify rotations and stock, place orders yourself, and bring up the board with a clear bench test plan.

---

## Quick start

### Prerequisites

- **Python 3.13+** and **[uv](https://docs.astral.sh/uv/)**
- **[KiCad 10](https://www.kicad.org/)** with its footprint and 3D libraries, `kicad-cli`, and Python bindings
  - If KiCad isn't auto-detected, set `AUTOEDA_KICAD_ROOT` to the directory containing `bin` and `share`.
- **Platform note:** The agent skills and CLI workflow are provider-independent. The automated portable tool downloads below target **Windows x64** (and the full native toolchain has been exercised on Windows); on other platforms, install Java/Freerouting and `ngspice` natively and place them on `PATH` (or set `AUTOEDA_NGSPICE`).

### Install

```powershell
uv sync --locked --group cad
uv run python -m autoeda.setup_tools routing
uv run --with py7zr python -m autoeda.setup_tools simulation
uv run --group cad python -m autoeda doctor --json
```

What these steps install:
- `routing` downloads a portable Java runtime and **Freerouting**.
- `simulation` downloads **ngspice** (skip if `ngspice` is already on `PATH` or configured via `AUTOEDA_NGSPICE`).
- **Optional renders:** Run `uv run python -m autoeda.setup_tools render` for Blender product stills (`ffmpeg` is needed for MP4 encoding).
- **Optional offline pricing & stock:** Place a `jlcparts` `source-db-v2` SQLite database at `data/jlcparts/cache.sqlite3`. Without it, AutoEDA still runs and explicitly flags unpriced or unverified stock lines.
- **Lightweight review mode:** Basic review and circuit checks also work without `--group cad`, Blender, or the parts catalog.

---

## Start designing with your agent

1. Open this repository in your coding agent.
2. If your client doesn't automatically discover `.agents/skills/`, ask it to read [`AGENTS.md`](AGENTS.md) first.
3. Start a conversation—for example:

> Design a pocket USB-C environmental logger with a rechargeable LiPo cell. Walk me through the spec, port positions, mounting choices, and estimated parts cost before routing.

> Check the status of `boards/usb-demo`, summarize the electrical checks and open review items, and tell me what should be verified on the bench.

> Audit my routed KiCad PCB, explain any power-path voltage drops or narrow traces, and list what still needs human sign-off before ordering.

Under the hood, the agent coordinates six modular skills in [`.agents/skills/`](.agents/skills):

| Skill | What your co-pilot uses it for |
| --- | --- |
| [`autoeda-design`](.agents/skills/autoeda-design/SKILL.md) | Starting or resuming a board, writing specs, and running review gates |
| [`autoeda-mechanical`](.agents/skills/autoeda-mechanical/SKILL.md) | Port layout, mounting holes, batteries, fit checks, enclosures, and assembly guides |
| [`autoeda-parts`](.agents/skills/autoeda-parts/SKILL.md) | Component search, datasheet/pinout checks, pad models, and BOM pricing |
| [`autoeda-circuit`](.agents/skills/autoeda-circuit/SKILL.md) | Power budgets, pad-level wiring, electrical assertions, and schematics |
| [`autoeda-layout`](.agents/skills/autoeda-layout/SKILL.md) | Placement, stack-ups, routing, differential pairs, and diagnosing DRC/fenced pins |
| [`autoeda-verify`](.agents/skills/autoeda-verify/SKILL.md) | Copper audits, `ngspice` simulation, candidate release checks, and bench plans |

---

## Try the local pipeline (5-minute smoke test)

Want to verify your workstation setup end-to-end before starting a board? Run the included USB-C 3.3 V regulator demo (`spike/usb_ldo`). The script creates a disposable **50 mA total load** copy (including the indicator LED) in a fresh directory—use a new destination path each time you run it:

```powershell
uv run python spike/usb_ldo/low_load.py boards/usb-demo
uv run --group cad python -m autoeda run boards/usb-demo --through release --json
```

Inspect the run directory returned in the JSON output (`out/runs/<id>/`) to see the staged placement, routed KiCad PCB, DRC reports, copper audit, simulation results, and candidate Gerber/BOM/CPL archive.

> **Important:** A completed run is not an authorization to order. Even a passing run can contain **unverified** checks (such as component rotations, missing 3D models, or offline pricing gaps). Always inspect the fabricator's Gerber/assembly preview, reconcile parts and costs, and complete physical fit and bench checks yourself.

---

## What lives in a board folder

Each board lives in its own directory under `boards/<name>/`:

```text
boards/<name>/
├── brief.md            # Original product request
├── spec.md             # Measurable requirements and acceptance tests
├── decisions.md        # Dated log of tradeoffs and user decisions
├── design.json         # Structured parts, nets, board geometry, and rules
├── intent.json         # Optional electrical assertions and current budgets
├── measurements.json   # Optional real bench measurements
├── gates/              # Durable review checkpoints and approvals
└── out/runs/<id>/      # Isolated, reproducible build runs (git-ignored)
```

Authored files stay clean while trials run on staged copies in `out/runs/<id>/`, making it safe to iterate, compare runs, or roll back to a previously selected revision.

---

## CLI command reference

Your agent runs these commands on your behalf, and you can run any of them directly from the repository root. Prefix each command with `uv run --group cad python -m autoeda` (omit `--group cad` for lightweight review). Commands emit structured JSON on `stdout` and progress on `stderr`.

| Command | Purpose |
| --- | --- |
| `doctor --json` | Check installed local tools (KiCad, Freerouting, ngspice, Blender) and defaults. |
| `new boards/<name> --brief "…"` | Initialize a new board folder from a short product brief. |
| `status boards/<name>` | Inspect open review gates, changed evidence, run history, and blockers without building. |
| `report boards/<name> --section <name>` | Read `parts`, `nets`, `spec`, `concept`, `board`, `enclosure`, or `release` (add `--run ID` for a specific trial). |
| `generator-diff boards/<name>` | Check a board's `netlist.py` generator on a disposable copy to catch drift. |
| `run boards/<name> --through verify` | Run circuit checks, placement, routing, and full verification (`--timeout` defaults to `7200` s). |
| `run boards/<name> --from-pcb FILE --through verify` | Verify an existing routed PCB without re-routing it. |
| `resume boards/<name> --run ID --through assembly` | Continue a compatible verified run through `enclosure`, `assembly`, `render`, or `release`. |
| `cancel boards/<name> --run ID` | Cancel an active run and its child processes. |
| `diff boards/<name> --run ID` | Compare authored inputs against resolved component poses, outline, and stack-up. |
| `open`, `decide`, `select`, `restore` | Record human review gates and decisions, or select/restore a reviewed run (see [`AGENTS.md`](AGENTS.md)). |

**Standalone stages:** `--through concept`, `schematic`, and `simulate` run independently. With `--from-pcb`, you can also run `audit`, `fit` (enclosure and assembly independently of circuit checks), `si`, `repair`, `optimize`, or `reroute`. Standalone analyses cannot be promoted directly to a release.

**Exit codes:** `0` completed, `1` rejected or generator drift, `2` invalid input or tool failure, `130` cancelled. Always inspect the JSON payload and individual stage reports even on exit `0`—a failed requirement is distinct from an unverified model or pending bench measurement.

---

## Documentation & testing

- **Agent operating guide:** [`AGENTS.md`](AGENTS.md)
- **Runs, revisions & recovery:** [`docs/workflow.md`](docs/workflow.md)
- **Engineering checks:** [`docs/electrical.md`](docs/electrical.md), [`docs/routing-audit.md`](docs/routing-audit.md), [`docs/simulation.md`](docs/simulation.md), [`docs/signal-integrity.md`](docs/signal-integrity.md), [`docs/trace-heating.md`](docs/trace-heating.md)
- **Run the test suite:** `uv run --group cad python -m pytest -q`

## License

[MIT](LICENSE) © 2026 TechRandom. External tools and third-party libraries retain their own licenses.

## Review tools

Before committing to a layout, run `uv run python -m autoeda preflight BOARD --json`. Use the [revision workflow](docs/revision-workflow.md) to compare two runs, protect critical nets, check routed bypass capacitors, export a firmware pin map, test an assembly sequence and reconcile a local supplier quote. You can also bundle the verified candidate and supporting files for a private review. These checks work without a supplier login.
