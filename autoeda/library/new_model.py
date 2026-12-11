"""Scaffold a part model for the agent to complete from the datasheet.

    uv run python -m autoeda.library.new_model C5446 Package_TO_SOT_SMD:SOT-23-3

Pre-fills what is mechanical: catalogue facts, pad numbers from the KiCad footprint, the
datasheet (fetched and digested) and the pages that probably hold the pinout. Pin names,
pin types, limits and requirements are left as "TODO" for the agent to fill from the
datasheet, citing pages. design_check refuses a model that still contains "TODO".

Pin types: power_in, power_out, ground, input, output, bidir, open_drain, passive, analog,
anode, cathode, shield, nc.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from autoeda.kicad.paths import footprint_lib
from autoeda.parts.catalog import Catalog
from autoeda.parts.datasheets import digest, fetch, find_pages

MODELS = Path(__file__).resolve().parent / "models"
PIN_TYPES = ["power_in", "power_out", "ground", "input", "output", "bidir", "open_drain",
             "passive", "analog", "anode", "cathode", "shield", "nc"]


def footprint_pads(footprint: str) -> list[str]:
    lib, name = footprint.split(":", 1)
    text = (footprint_lib(lib) / f"{name}.kicad_mod").read_text(encoding="utf-8")
    pads: list[str] = []
    for num in re.findall(r'\(pad "([^"]*)"', text):
        if num and num not in pads:
            pads.append(num)
    return pads


def scaffold(lcsc: str, footprint: str) -> Path:
    part = Catalog().get(lcsc)
    if part is None:
        raise LookupError(f"{lcsc} not in the catalogue")
    pdf = fetch(lcsc)
    d = digest(pdf)
    pin_pages = find_pages(pdf, r"pin\s*(configuration|assignment|description|function|no\.?)",
                           r"pinout", r"polarity|cathode")
    model = {
        "mpn": part.mpn,
        "manufacturer": part.manufacturer,
        "kind": "TODO",
        "lcsc": [part.lcsc],
        "alternates": [],
        "footprint": footprint,
        "datasheet": {"lcsc": part.lcsc, "markdown": str(d["markdown"]),
                      "candidate_pin_pages": pin_pages, "pinout_page": "TODO"},
        "catalogue": {"subcategory": part.subcategory, "package": part.package,
                      "description": part.description, "attributes": part.attributes},
        "pins": {pad: {"name": "TODO", "type": "TODO"} for pad in footprint_pads(footprint)},
        "limits": {},
        "requires": [],
        "_pin_types": PIN_TYPES,
    }
    MODELS.mkdir(parents=True, exist_ok=True)
    out = MODELS / f"{part.mpn}.json"
    if out.exists():
        raise FileExistsError(f"{out} exists; edit it instead")
    out.write_text(json.dumps(model, indent=2, ensure_ascii=False), encoding="utf-8")
    return out


if __name__ == "__main__":
    path = scaffold(sys.argv[1], sys.argv[2])
    print(json.dumps({"model": str(path), "next": "fill every TODO from the datasheet pages listed"}, indent=2))
