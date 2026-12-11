"""Which JLC rule files check a board, and what a DRC pass may and may not relax.

The policy (autoeda.kicad.check) runs three isolated DRC passes on copies of the same board:

  project      the board's own setup and net classes, custom rules emptied to `(version 1)`
  fabrication  JLC's hard limits for the board's real copper count (`mandatory`)
  advisory     JLC's preferences for that count, every rule a warning (`advisory`)

Errors of the first two block; the third never does. The stack is read from the board file itself,
not from design.json, so a board that went to four layers is never checked against two-layer
limits (or the other way round).
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
POLICY_VERSION = 1

# DRC checks whose findings stop a board from being made right. In the project and fabrication
# passes they are forced to "error" whatever the project's own severities say, so a project that
# downgraded or ignored one cannot pass on that account.
CRITICAL_CHECKS = (
    "track_width", "clearance", "hole_clearance", "copper_edge_clearance", "annular_width",
    "drill_out_of_range", "microvia_drill_out_of_range", "hole_to_hole",
    "shorting_items", "tracks_crossing", "unconnected_items", "invalid_outline",
    "items_not_allowed", "item_on_disabled_layer", "through_hole_pad_without_hole",
    "zones_intersect",
)

# Constraints every mandatory file must state (a file that lost one would quietly check less).
REQUIRED_CONSTRAINTS = ("track_width", "clearance", "hole_size", "annular_width", "edge_clearance",
                        "hole_to_hole")


class RulesError(ValueError):
    """A rules file breaks the policy, or the stack has no rules."""


@dataclass(frozen=True)
class RuleSet:
    copper_layers: int
    stack: str                # "1-2 layer" or "multilayer"
    mandatory: Path
    advisory: Path
    track_min_mm: float       # the mandatory track-width floor, read from the file

    def describe(self) -> dict:
        return {"stack": self.stack, "copper_layers": self.copper_layers,
                "fabrication": self.mandatory.name, "fabrication_sha256": _sha(self.mandatory),
                "advisory": self.advisory.name, "advisory_sha256": _sha(self.advisory),
                "track_min_mm": self.track_min_mm}


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def strip_comments(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def validate_mandatory(text: str, name: str = "rules") -> None:
    body = strip_comments(text)
    if not body.lstrip().startswith("(version"):
        raise RulesError(f"{name}: no (version ...) header")
    sev = re.findall(r"\(severity\s+(\w+)", body)
    if sev:
        raise RulesError(f"{name}: a mandatory rules file may not set severities (found {sev}); "
                         "preferences belong in the advisory file")
    missing = [c for c in REQUIRED_CONSTRAINTS if not re.search(rf"\(constraint\s+{c}\b", body)]
    if missing:
        raise RulesError(f"{name}: mandatory constraints missing: {', '.join(missing)}")


def validate_advisory(text: str, name: str = "rules") -> None:
    body = strip_comments(text)
    if not body.lstrip().startswith("(version"):
        raise RulesError(f"{name}: no (version ...) header")
    rules = re.findall(r"\(rule\s", body)
    warn = re.findall(r"\(severity\s+warning\)", body)
    if len(rules) != len(warn) or re.search(r"\(severity\s+(?!warning\))", body):
        raise RulesError(f"{name}: every advisory rule must be (severity warning)")


def track_floor(text: str) -> float:
    """The smallest unconditional track-width minimum in a mandatory file, in mm."""
    vals = [float(v) for v in re.findall(r"\(constraint\s+track_width\s+\(min\s+([0-9.]+)mm\)", strip_comments(text))]
    if not vals:
        raise RulesError("no track_width minimum")
    return min(vals)


def rules_for(copper_layers: int) -> RuleSet:
    """The canonical rule files for a board with this many copper layers."""
    if copper_layers in (1, 2):
        stack, mand, adv = "1-2 layer", "jlc_rules.kicad_dru", "jlc_advisory.kicad_dru"
    elif copper_layers >= 4 and copper_layers % 2 == 0 and copper_layers <= 32:
        stack, mand, adv = "multilayer", "jlc_rules_4layer.kicad_dru", "jlc_advisory_4layer.kicad_dru"
    else:
        raise RulesError(f"no JLC rules for a board with {copper_layers} copper layers")
    mp, ap = HERE / mand, HERE / adv
    mtext, atext = mp.read_text(encoding="utf-8"), ap.read_text(encoding="utf-8")
    validate_mandatory(mtext, mp.name)
    validate_advisory(atext, ap.name)
    return RuleSet(copper_layers=copper_layers, stack=stack, mandatory=mp, advisory=ap,
                   track_min_mm=track_floor(mtext))
