"""Opt-in, uniform through-via geometry for multilayer projects. Dimensions in mm."""

from __future__ import annotations

import json
from pathlib import Path

PROFILE = "0.30/0.45"
RULES = {"min_through_hole_diameter": 0.30, "min_via_diameter": 0.45, "min_via_annular_width": 0.075}


def standard_drill(design: dict) -> bool:
    """Validate the explicit order profile without changing any legacy designs."""
    routing = design.get("routing", {})
    if "via_profile" not in routing:
        return False
    if routing["via_profile"] != PROFILE or design["board"].get("copper_layers", 2) < 4:
        raise ValueError(f"routing.via_profile must be {PROFILE} on a multilayer board")
    classes = design.get("netclasses", {})
    if "Default" not in classes or any(
        (nc.get("via_drill_mm"), nc.get("via_mm")) != (0.30, 0.45) for nc in classes.values()
    ):
        raise ValueError(f"Every net class including Default must use {PROFILE} mm vias")
    if (routing.get("plane_via_drill_mm"), routing.get("plane_via_mm")) != (0.30, 0.45):
        raise ValueError(f"Set plane_via_drill_mm and plane_via_mm for {PROFILE} mm vias")
    for ch in routing.get("channels", []):
        if (ch.get("via_drill_mm", 0.30), ch.get("via_mm", 0.45)) != (0.30, 0.45):
            raise ValueError(f"Channel via sizes conflict with {PROFILE}")
    return True


def project_profile(pcb: Path) -> bool:
    """The standalone SES importer has the project file but no design.json."""
    pro = pcb.with_suffix(".kicad_pro")
    if not pro.is_file():
        return False
    obj = json.loads(pro.read_text(encoding="utf-8-sig"))
    rules = obj.get("board", {}).get("design_settings", {}).get("rules", {})
    classes = obj.get("net_settings", {}).get("classes", [])
    return (all(rules.get(k) == val for k, val in RULES.items()) and bool(classes)
            and all((c.get("via_drill"), c.get("via_diameter")) == (0.30, 0.45) for c in classes))


def import_drill_nm(diameter: int, drill: int, use_profile: bool) -> int:
    """Keep legacy import repair except for explicitly configured 0.45 mm lands."""
    if use_profile and diameter == 450_000:
        return 300_000
    return max(200_000, diameter - 250_000) if diameter - drill < 250_000 else drill
