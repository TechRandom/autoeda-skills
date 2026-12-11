"""uv run python -m autoeda.sim boards/x/design.json [--spice auto|off|require] [--ngspice PATH] [--json]

Exit code: 0 passed, 1 failed, 2 unverified."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from autoeda.sim import SPICE_MODES, run


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m autoeda.sim", description=__doc__.splitlines()[0])
    ap.add_argument("design", type=Path)
    ap.add_argument("--spice", choices=SPICE_MODES, default="auto")
    ap.add_argument("--ngspice", type=Path, default=None, help="ngspice executable (overrides the search)")
    ap.add_argument("--json", action="store_true", help="print the summary as JSON")
    a = ap.parse_args(argv)
    res = run(a.design, spice=a.spice, ngspice_path=a.ngspice)
    if a.json:
        print(json.dumps(res, indent=2, default=str))
    else:
        print(f"{res['status'].upper()}: {res['design']['name']}  cases {res['counts']}  "
              f"requirements {res['requirement_counts']}  ngspice {res['ngspice']['status']}")
        for r in res["requirements"]:
            if r["status"] != "passed":
                print(f"  {r['status']:<10} {r['id']}: {r['text']} ({r['limit_text']}; calculated {r['calculated']},"
                      f" simulated {r['simulated']})")
        print(f"report: {res['files']['report']}\nbench:  {res['files']['bench_md']}")
    return {"passed": 0, "failed": 1}.get(res["status"], 2)


if __name__ == "__main__":
    sys.exit(main())
