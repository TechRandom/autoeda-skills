# Supplier quote and file-set checks

`autoeda.fab.supplier` compares what a supplier quoted, and the files given to that supplier, with the fitted design and the original release package. It works offline from a snapshot the user captured. It never contacts a supplier, uploads, confirms or pays.

```
quote-diff BOARD QUOTE [--baseline PREVIOUS_QUOTE]
```

```python
from autoeda.fab import supplier
report = supplier.run(Path("boards/demo"), Path("boards/demo/quotes/2026-12-17.json"),
                      baseline=Path("boards/demo/quotes/2026-12-01.json"))
```

`BOARD` is a board folder or a staged run folder containing `design.json`. A board folder with `accepted.json` resolves to its accepted run. Otherwise the original package comes from `BOARD/out/release/`, which holds `release.json`, `<name>-gerbers.zip`, `<name>-bom.csv` and `<name>-cpl.csv`. `status` checks whether the accepted run is still current. This check does not repeat that.

## Statuses

| Status | Meaning |
| --- | --- |
| `failed` | The quote or supplier files disagree with the fitted design or the original package. |
| `unverified` | Nothing disagrees, but evidence is missing or not current. The `unverified` list names each gap. |
| `passed` | Every fitted line, quantity, file and declared adjustment matched. Every stock and price figure is a live supplier figure for the stated basis. |

A quote file that is not JSON or does not declare `autoeda.supplier-quote/1` raises `supplier.QuoteError`. A missing `design.json` raises `FileNotFoundError`. `authorization.order_approved` is always false. A passed check is evidence for the order review, not approval.

## What is checked

**Fitted BOM.** Each fitted designator in `design.json` must appear on exactly one quote line. That line must be selected, have a non-zero quantity and carry the design's LCSC number. When the design and quote both include an MPN, it must match too. `qty_per_board` must equal the number of fitted designators on the line. `order_qty`, when given, must cover `qty_per_board × boards`. Lines that are unselected or have zero quantity fail even when the match count looks complete. DNP designators, unknown designators and duplicate designators also fail.

**Basis.** The basis needs `boards`, `layers`, `assembly_sides`, `finish` and `currency`. Layers, thickness and assembly sides are compared with the design. Bottom-side fitted parts need `"both"`. A board count different from `design.build.boards` is unverified, because the package's stock and cost were checked for the planned quantity.

**Stock.** Each line has a `stock_basis`, or inherits the top-level one. `live` is the supplier's figure at capture time. `account` is inventory already owned in the supplier account. `cached` is a local or earlier snapshot. `preorder` must still be bought. A live or account shortage fails. Any cached, preorder or unstated basis is unverified. `cached_vs_quote` lists unit-price, stock and tier differences from the catalogue snapshot in `release.json`. A tier change alters the loading fee.

**Costs.** `excluded` must name the costs left out of `total`, such as shipping, tax or customs. Included items must sum to `total`. Selected lines need a price. `cost.tiers` counts lines by part tier. Unknown cost keys are included in the sum and noted.

**Revision.** `bound_to.design_sha256` and `bound_to.board_sha256` must match the design and the release. A quote without them is unverified. A release built from a different `design.json` fails. Each original package file must still match the hash in `release.json`. The original archive must still contain the exported Gerbers recorded in `gerber_files`.

**Supplier files.** `package` lists the uploaded Gerber archive, BOM and CPL. Paths are relative to the quote file. Each file should include the `sha256` recorded at upload. A file that changed afterwards fails. A missing hash is unverified.

- Gerber archive members are compared by name and bytes. Every added, removed, modified or renamed member needs an entry in `zip_changes` with a reason. A declared change that did not occur also fails.
- BOM lines are compared by LCSC number and designator set. Byte differences with the same content are noted.
- The CPL must equal the original except for the changes in `cpl_adjustments`.

**CPL adjustments.** `original_sha256` must be the hash of the untouched original CPL in the release. Each change records the part identity it was made for: `lcsc`, `mpn`, `footprint` and `side`. It also records the original `before` pose, the `after` pose and a reason. The check fails when:

- the part under that reference no longer has the recorded identity, such as a changed footprint;
- `before` does not match the original row, because the change was written for another export;
- the supplier row equals `after` applied twice;
- the original export already contains `after` and the supplier row applies the change again;
- the change was not applied, moves a part to the other side or appears twice for one reference;
- any other row differs from the original or is missing or extra.

When the export already contains the change and the supplier row equals it, the result is unverified. Remove the stale declaration. Poses use CPL coordinates as written: `Mid X`, `Mid Y` and `Rotation` in degrees. The tolerance is 0.001 mm and 0.01°. `mm` suffixes and alternate column names are accepted, including `Ref`, `PosX`, `PosY`, `Rot` and `Side`.

**Baseline.** With `--baseline`, cost and line-price changes are reported only when the basis fields and the `excluded` set match exactly. These fields are `boards`, `pcb_qty`, `layers`, `thickness_mm`, `assembly_sides`, `finish`, `process_tier`, `via_option`, `review_options` and `currency`. Otherwise `price_change.comparable` is false, the differences are listed and the report is unverified. `bom_changed` marks deltas that include added or removed parts, or changed designators, rather than price movement alone.

## Quote schema

```json
{
  "schema": "autoeda.supplier-quote/1",
  "supplier": "jlcpcb",
  "captured": "2026-12-17T10:00:00Z",
  "stock_basis": "live",
  "bound_to": {
    "design_sha256": "<sha256 of design.json>",
    "board_sha256": "<board_sha256 from release.json>"
  },
  "basis": {
    "boards": 5,
    "pcb_qty": 5,
    "layers": 2,
    "thickness_mm": 1.6,
    "assembly_sides": "top",
    "finish": "HASL lead-free",
    "process_tier": "economic",
    "via_option": "tented",
    "review_options": {"confirm_production_file": true, "photo_confirmation": false},
    "currency": "USD"
  },
  "lines": [
    {"designators": ["R1", "R2"], "lcsc": "C25804", "mpn": "0603WAF1002T5E", "selected": true,
     "qty_per_board": 2, "order_qty": 20, "unit_price": 0.001, "ext_price": 0.02, "tier": "basic",
     "stock": 900000},
    {"designators": ["U1"], "lcsc": "C5446", "selected": true, "qty_per_board": 1, "order_qty": 5, "unit_price": 0.2,
     "ext_price": 1.0, "tier": "extended", "stock": 3000, "stock_basis": "cached"}
  ],
  "costs": {"pcb": 4.0, "assembly": 16.0, "setup": 8.0, "stencil": 1.5, "components": 1.02,
            "extended_fees": 3.0, "shipping": 9.0, "total": 33.52},
  "excluded": ["shipping", "tax", "customs"],
  "package": {
    "gerbers": {"path": "upload/demo-gerbers.zip", "sha256": "<sha256 at upload>"},
    "bom": {"path": "upload/demo-bom.csv", "sha256": "<sha256 at upload>"},
    "cpl": {"path": "upload/demo-cpl-jlc.csv", "sha256": "<sha256 at upload>"},
    "zip_changes": [
      {"member": "demo-NPTH.drl", "change": "removed", "reason": "empty file rejected by the uploader"}
    ],
    "cpl_adjustments": {
      "original_sha256": "<sha256 of out/release/demo-cpl.csv>",
      "changes": [
        {"ref": "U1", "lcsc": "C5446", "mpn": "XC6220B331MR-G", "footprint": "SOT-23-5", "side": "top",
         "before": {"x": 20.0, "y": -10.0, "rot": 180}, "after": {"x": 20.0, "y": -10.0, "rot": 270},
         "reason": "supplier preview shows pin 1 a quarter turn out"}
      ]
    }
  }
}
```

The fields are:

- `lines[].designators` may be a list or a comma-separated string. Record `selected` as a boolean. Omission leaves selection unverified.
- Even a declared modification to CAM content, or an added or removed manufacturing layer, requires a fresh CAM review.
- `ext_price` is the line total in the quote currency. When it is absent, the line total is `unit_price × order_qty`.
- `costs` may use `pcb`, `assembly`, `setup`, `stencil`, `components`, `extended_fees`, `handling`, `shipping`, `tax`, `customs`, `discount` (negative), `other` and `total`.
- `zip_changes[].change` is `added`, `removed`, `modified` or `renamed`. A rename uses `from`. `sha256` optionally pins an added or modified member.
- Each `cpl_adjustments` pose may include `layer`, which defaults to the original row's layer.

## Report

The report includes `schema` (`autoeda.quote-diff/1`), `status`, `failures`, `unverified` and `notes`. Each list entry is prefixed by its area. Detail sections are `basis`, `bom`, `stock`, `cost`, `cached_vs_quote`, `release`, `package` and `price_change`. The report also includes the design and quote hashes.

## Limits

- This checks the captured snapshot only. It cannot confirm the snapshot matches the supplier's current page, or that the supplier preview shows correct pin 1, polarity or orientation. Those checks stay with the user.
- Only the JLCPCB package layout is modelled. Other suppliers are noted and checked against the same layout.
- The release catalogue snapshot is in USD. `cached_vs_quote` compares prices without converting currencies.
- CPL adjustments are verified, not applied. The original release files are never written.
- An adjustment is identified by reference, part identity and the exact original pose. It does not judge whether the new pose is physically right.
