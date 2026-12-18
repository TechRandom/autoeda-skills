# Reviewing a hardware revision

Use a checkout and the [normal setup](../README.md). Start with `uv run --group cad python -m autoeda doctor --json` and `uv run python -m autoeda status BOARD --json`. The commands below take paths. Replace BOARD with the authored project directory and BEFORE and AFTER with specific run directories such as `boards/example/out/runs/<id>`. Keep the hardware revision, trial ID, firmware target, case variant and supplier file set separate.

## Before the first route

```sh
uv run python -m autoeda preflight BOARD --baseline BEFORE --json
uv run python -m autoeda firmware BOARD --baseline BEFORE --out NEW_DIRECTORY --json
uv run --group cad python -m autoeda fit-motion BOARD --json
```

Omit the optional baseline for a new project. Preflight runs design checks, summarizes fitted parts by side and local costs, and groups repeated blockers from previous failed trials. Inspect `undeclared` and `not_checked` even when it passes. An undeclared optional check supplies no evidence.

- [Firmware](firmware.md) derives a physical pin map. Add `design.firmware` with independent expectations, reset levels, buses, modes and wake requirements. The export contains a pin header, map, report and bench checklist. Use a new output directory outside existing runs. Check SDK pin aliases before including the header. A baseline comparison also flags changes on shared buses.
- [Assembly motion](fit-motion.md) uses a declared plan in `design.motion`. Start with the [synthetic example](../autoeda/mech/motion_example.json). Check the actual build and service sequence. The sampled bodies are boxes. A passing cable length check during motion cannot establish the shape of a moving flex. Inspect the real latch and bend on a dry build.
- Declaring firmware enables its checks in the check and verify stages. Motion runs during verification when declared. Failed checks block the normal workflow. Unverified items need review. The standalone commands do not promote a run or answer gates.

### Project libraries

Place a pin model in `BOARD/library/models/MPN.json` and a footprint in `BOARD/library/footprints/Lib.pretty/Name.kicad_mod` for `Lib:Name`. Match part numbers and library identifiers exactly. These files override installed entries for the referenced parts only. Keep them with the private project. The CLI stages referenced overrides, hashes them and passes the staged library to workers, including KiCad. Use the CLI from the repo root. Direct low-level calls outside the library scope can use the installed defaults.

Use a versioned catalog snapshot via `AUTOEDA_CATALOG_DB` when reproducible costs matter. An explicitly selected database gets a content hash. Default catalog metadata is weaker evidence. Preserve the actual drawing page behind each model, its orientation and disputed dimensions.

## After routing

```sh
uv run python -m autoeda audit bypass AFTER --from-pcb AFTER/out/example.kicad_pcb --json
uv run python -m autoeda compare BEFORE AFTER --protect DATA_P --protect DATA_N --json
uv run python -m autoeda compare BEFORE AFTER --expect drills-only --json
```

The standalone [bypass audit](bypass-audit.md) reads a temporary board copy. Normal routing audits include the same checks. Supply-pad distance alone can hide a long detour. Review the measured path, returns, plane coverage and assignment of ambiguous capacitors. Supply explicit links and sourced limits for critical rails.

Use [compare](compare.md) for every scope check. A successful comparison can list changes. Only request `drills-only` when that was the intended scope. Inspect exceptions, unavailable categories and unverified evidence. The display limit applies after all changes are checked. Compare the same types of evidence on both sides. Changes to motion plans and firmware contracts are included. The comparison cannot establish electrical performance or real fit.

### Optional printed checks

With the Sculta CLI on PATH, make a gauge with clearances per side or clip a section from an existing STL. Use new output directories. Dimensions and bounds are in mm.

```sh
uv run python -m autoeda.mech.coupon gauge --pocket 4 6 2 --clearances 0.1 0.2 0.3
uv run python -m autoeda.mech.coupon section --source housing.stl --bounds 0 0 0 15 12 5
```

The first pocket is beside the notch. Each output includes an editable script, STL, preview and inspection report. Check the slicer paths and layers using the intended printer and material. Record the actual measured fit.

## Supplier and handoff

```sh
uv run python -m autoeda quote-diff AFTER quote.json --baseline previous-quote.json --json
uv run python -m autoeda package BOARD --run RUN_ID --attachments attachments.json --json
```

Capture a [local quote snapshot](supplier.md) with part selections, costs and upload hashes. Omit the baseline to check a single quote. Keep supplier edits separate from raw exports. Compare the placement preview on both sides. The command cannot confirm live stock or physically correct polarity.

Package a completed candidate after verification. Use just the run ID for this command. Omit `--attachments` for run evidence alone. For extra files, record the exact PCB SHA-256 and each file SHA-256 in a separate manifest. Paths are relative to BOARD. Allowed groups are `mechanical`, `firmware`, `supplier` and `evidence`.

```json
{
  "board_sha256": "<PCB hash>",
  "groups": {
    "mechanical": {
      "variant": "case-v2",
      "files": {"case/lid.stl": "<file hash>"}
    }
  }
}
```

The ZIP under `BOARD/out/handoff/` includes the unchanged manufacturing trio, selected reports and an index. Extra files go under `additional/`. Hashes bind the files but cannot prove compatibility. Keep this bundle private. It can contain local paths, source designs, component choices and supplier data. Upload only the reviewed supplier set.

Check `status` for archive integrity, current engineering inputs and review state. The package may include unverified findings. It never authorizes an order. No command here contacts a supplier, places an order or makes a payment.
