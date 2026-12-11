"""Read what Freerouting says about a run (plain Python, no pcbnew).

Two things matter to the pipeline:
  unrouted(log)          connections left open at the end of the auto-routing stage
  input_violations(log)  clearance violations Freerouting found in the board *we gave it*, before routing

The second is the early warning. KiCad and Freerouting do not mean the same thing by a keep-out:
KiCad lets copper touch a rule area's edge, Freerouting keeps its clearance from it. Copper we place
before routing (escape stubs) can therefore be legal in KiCad and illegal to the router, which then
logs it as an "unfixable" violation and may never connect to it. A violation that involves a fixed
trace or via is always our hand-off being wrong, never a placement problem.
"""

from __future__ import annotations

import re

_FINAL = re.compile(r"Auto-routing stage completed.*?\((\d+) unrouted")
_HEAD = re.compile(r"Board has (\d+) pre-existing clearance violation")
_GROUP = re.compile(r"\*\s+(\d+)\s+(.+?) clearance violations")
_ITEM = re.compile(r"^\s+-\s+(\S.*?)\s+<->\s+(\S.*?)\s*$")


def unrouted(log: str) -> int | None:
    found = None
    for m in _FINAL.finditer(log):
        found = int(m.group(1))
    return found


def input_violations(log: str) -> dict:
    """{"total": n, "groups": {"pin-to-pin": n, ...}, "fixed": ["FixedTrace [net SCL] <-> ObstacleArea", ...]}.

    `fixed` lists every violation that involves copper fixed before routing; it must be empty."""
    out = {"total": 0, "groups": {}, "fixed": []}
    lines = log.splitlines()
    for k, ln in enumerate(lines):
        m = _HEAD.search(ln)
        if not m:
            continue
        out["total"] = int(m.group(1))
        group = None
        for nxt in lines[k + 1:k + 60]:
            if "Notice:" in nxt or "Resolving these" in nxt:
                break
            g = _GROUP.search(nxt)
            if g:
                group = g.group(2).strip()
                out["groups"][group] = int(g.group(1))
                continue
            it = _ITEM.match(nxt)
            if it and group and "fixed" in group:
                a, b = (re.sub(r"#\d+", "", s) for s in it.groups())
                out["fixed"].append(f"{a} <-> {b}")
        break
    return out
