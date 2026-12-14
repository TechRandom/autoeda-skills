"""Run the pipeline: design check -> place -> layers -> board -> fan-out -> escape check -> route -> stitch -> DRC
-> mechanical -> JLC release.

    uv run python -m autoeda.pipeline spike/usb_ldo/design.json

Steps that import pcbnew run under KiCad's bundled Python; the rest run here.
Each step's result is printed as one JSON line so an agent can read the run log.
"""

from __future__ import annotations

import copy
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from dataclasses import asdict

from autoeda.checks.design_check import check as check_design
from autoeda.checks import layers as layer_estimate
from autoeda.fab import stacks
from autoeda.mech.concept import draw as draw_concept
from autoeda.parts.catalog import Catalog
from autoeda.place.fit import fit, grow, is_auto
from autoeda.place.placer import place
from autoeda.kicad.check import condense, run_drc
from autoeda.kicad.footprints import load as load_footprint, placed_box
from autoeda.kicad.paths import kicad_python
from autoeda.project import save as save_json, validate

REPO = Path(__file__).resolve().parents[1]

if sys.platform == "win32":
    # Child processes inherit the error mode: a crashing pcbnew step then exits instead of opening
    # the "python.exe has stopped working" dialog (SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX).
    import ctypes
    ctypes.windll.kernel32.SetErrorMode(0x0001 | 0x0002)


def _kicad_step(module: str, *args: str, timeout_s: int = 3600) -> dict:
    # A pcbnew crash can leave the process waiting on a Windows error dialog nobody sees; the
    # timeout turns that into a failed step instead of a stalled run.
    try:
        proc = subprocess.run([str(kicad_python()), "-m", module, *args], cwd=REPO,
                              capture_output=True, text=True, timeout=timeout_s)
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"{module} did not finish in {timeout_s} s (crashed or hung)") from e
    out = proc.stdout.strip()
    try:
        result = json.loads(out[out.index("{"):]) if "{" in out else {}
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{module} returned malformed JSON: {out[-500:]}") from exc
    key = {"build_board": "problems", "escape": "fenced", "route": "unrouted",
           "stitch": "pad_vias", "widen": "nets", "pair_route": "status"}[module.rsplit(".", 1)[-1]]
    diagnostic = key in ("problems", "fenced") and proc.returncode == 1
    if key == "status" and proc.returncode == 1 and isinstance(result, dict) and result.get(key) == "blocked":
        diagnostic = True
    if (not isinstance(result, dict) or key not in result or
            (proc.returncode and not (diagnostic and result[key]))):
        raise RuntimeError(f"{module} failed ({proc.returncode}):\n{proc.stdout[-2000:]}\n{proc.stderr[-2000:]}")
    result["exit"] = proc.returncode
    return result


_REF = re.compile(r"\bof ([A-Z]+[0-9]+)\b")


def _parts_at(design: dict, x: float, y: float, within_mm: float = 1.5) -> set[str]:
    """Parts whose courtyard is at or right next to a point on the board."""
    found = set()
    for p in design["parts"]:
        if "at_mm" not in p:
            continue
        x0, y0, x1, y1 = placed_box(load_footprint(p["footprint"]), tuple(p["at_mm"]), p.get("rot_deg", 0))
        if x0 - within_mm <= x <= x1 + within_mm and y0 - within_mm <= y <= y1 + within_mm:
            found.add(p["ref"])
    return found


def plan_backtrack(design: dict, drc: dict, attempt: int) -> tuple[dict | None, str]:
    """Choose the cheapest change that addresses the DRC failure.

    First retry: give the parts named in the violations 0.5 mm more clearance and re-place.
    Later retries (auto-sized boards only): grow one step along the axis next to the failures.
    Returns (new design, explanation), or (None, reason) when there is nothing sensible to try.
    """
    items = [i for v in drc.get("violations", []) if v["severity"] == "error" for i in v["items"]]
    items += [i for u in drc.get("unconnected_items", []) for i in u["items"]]
    named = {m.group(1) for i in items for m in [_REF.search(i.get("what") or "")] if m}
    # An unrouted connection is reported as two track ends, not as parts: take the part each end is at.
    for i in items:
        at = i.get("at") or {}
        if "x" in at and not _REF.search(i.get("what") or ""):
            named |= _parts_at(design, at["x"], at["y"])
    refs = sorted(named)
    if not is_auto(design):
        return None, "fixed-size board: re-placing would discard a chosen layout; needs a decision"
    d = copy.deepcopy(design)

    def clear_positions():
        for p in d["parts"]:
            if not p.get("place", {}).get("fixed"):
                p.pop("at_mm", None)
                p.pop("rot_deg", None)

    if attempt == 0 and refs:
        for p in d["parts"]:
            if p["ref"] in refs:
                hint = p.setdefault("place", {})
                hint["extra_spacing_mm"] = hint.get("extra_spacing_mm", 0.0) + 0.5
        clear_positions()
        return d, f"DRC errors at {', '.join(refs)}: giving them 0.5 mm more clearance and re-placing"
    ox, oy = design["board"]["origin_mm"]
    w, h = design["board"]["size_mm"]
    axes = set()
    for i in items:
        at = i.get("at") or {}
        if "x" not in at:
            continue
        dx = min(at["x"] - ox, ox + w - at["x"])
        dy = min(at["y"] - oy, oy + h - at["y"])
        if min(dx, dy) < 3.0:  # near an edge: grow the axis that edge limits
            axes.add(0 if dx < dy else 1)
    axes = tuple(sorted(axes)) or (0, 1)
    nd = grow(design, axes)
    names = "+".join("width" if a == 0 else "height" for a in axes)
    return nd, f"DRC still failing: growing {names} by one step and re-placing"


def run(design_path: Path, max_grow: int = 3, *, through: str = "release") -> dict:
    """Build in a staged directory. Legacy release calls go through the isolated runner."""
    if through == "release":
        from autoeda.runs import run as staged_run
        if design_path.name != "design.json":
            raise ValueError("Expected a project design.json")
        return staged_run(design_path.parent, "release")
    if through not in ("place", "route"):
        raise ValueError(through)
    design_path = design_path.resolve()
    design = validate(json.loads(design_path.read_text(encoding="utf-8")))
    out = design_path.parent / "out"
    pcb = out / f"{design['name']}.kicad_pcb"
    log: dict = {}

    def step(name, fn):
        t = time.time()
        res = fn()
        res["seconds"] = round(time.time() - t, 1)
        log[name] = res
        print(json.dumps({name: res}), flush=True)
        return res

    def design_gate() -> dict:
        try:
            catalog = Catalog()
        except FileNotFoundError:
            catalog = None
        try:
            from autoeda.checks import intent
            findings = check_design(design, catalog, intent.load(design_path, design))
        finally:
            if catalog:
                catalog.close()
        return {"errors": [asdict(x) for x in findings if x.severity == "error"],
                "warnings": [asdict(x) for x in findings if x.severity == "warning"],
                "info": [x.message for x in findings if x.severity == "info"]}

    gate = step("design_check", design_gate)
    if gate["errors"]:
        return log

    def save(d: dict) -> None:
        save_json(design_path, d)

    for attempt in range(max_grow + 1):
        suffix = "" if attempt == 0 else f"_retry{attempt}"
        if any("at_mm" not in p for p in design["parts"]):
            def do_place() -> dict:
                nonlocal design
                if is_auto(design):
                    placed, rep = fit(design)
                else:  # a big board asks for more and longer runs: placement.runs, placement.iterations
                    prefs = design.get("placement", {})
                    placed, rep = place(design, iterations=prefs.get("iterations", 40000), restarts=prefs.get("runs", 3))
                if rep.get("ok"):
                    design = placed
                    save(placed)
                keys = ("ok", "wire_mm", "used_box_mm", "board_mm", "overlaps", "outside", "seed", "aspects_tried",
                        "mounting", "product", "channels")
                return {k: rep[k] for k in keys if k in rep} | {"attempts": len(rep.get("history", []))} | {
                    "near_failed": [n for n in rep.get("near", []) if not n["ok"]]}
            if not step("place" + suffix, do_place)["ok"]:
                return log
            if design.get("product"):  # the sketch to judge the layout against: what was placed first, and why
                out.mkdir(parents=True, exist_ok=True)
                step("concept" + suffix, lambda: draw_concept(design, out / "concept.png"))
        # How many layers: an estimate from the placed parts, before an hour of routing finds out.
        # board.stack.layers "auto": take the smallest stack the estimate passes, never fewer than
        # the design already has (a run that left connections open moved it up: see below).
        # A fixed count is only reported on.
        if design["board"].get("stack") and attempt == 0:
            def do_layers() -> dict:
                nonlocal design
                res = layer_estimate.choose(design)
                have = design["board"].get("copper_layers", 2)
                if design["board"]["stack"].get("layers") == "auto":
                    res["applied"] = stacks.apply(design, max(res["layers"], have))
                    save(design)
                elif res["layers"] > have:
                    res["warning"] = f"the estimate asks for {res['layers']} layers; the design is fixed at {have}"
                return res
            step("layers", do_layers)
        channels = design.get("routing", {}).get("channels") or []
        if channels:
            from autoeda.place.channels import report as corridors
            step("corridors" + suffix, lambda: corridors(design))
        if through == "place":
            log["placed"] = {"ok": True}
            return log
        b = step("build" + suffix, lambda: _kicad_step("autoeda.kicad.build_board", str(design_path), str(out)))
        if b.get("problems"):
            return log
        # Ground vias beside every pad go in before routing, so the router works around them; boxed-in
        # pins (e.g. the middle pin of a SOT-23-6 between USB data lines) would get no room later.
        # design["routing"] (all optional): plane vias (plane_via_mm, plane_via_drill_mm,
        # plane_clearance_mm, in_pad_mm: vias inside plane pads at least that big), and the router's
        # budget (passes, timeout_s per run, tries). Every net with a pour gets its pad vias, not
        # only ground: a 3.3 V plane on an inner layer is reached the same way.
        ro = design.get("routing", {})
        via = [x for k, flag in (("plane_via_mm", "--via"), ("plane_via_drill_mm", "--drill"),
                                 ("plane_clearance_mm", "--clearance"), ("in_pad_mm", "--in-pad")) if k in ro
               for x in (flag, str(ro[k]))]
        if ro.get("via_in_pad") == "plane":  # the stack fills and caps its vias (autoeda.fab.stacks)
            via.append("--in-pad-first")
        # The net of a pour marked "routed" (the supply pour among tracks on a four-layer board) gets
        # its vias like the others: the router then wires that net itself, from via to via, because
        # the pour is cut up by tracks (autoeda.kicad.pours).
        plane_nets = list(dict.fromkeys(z["net"] for z in design.get("zones", []))) or ["GND"]
        paired = {net for c in channels if c.get("route", True) for leg in c["legs"] for net in leg["nets"]}
        reserve = ["--pair-design", str(design_path)] if paired and ro.get("reserve_pairs", True) else []
        for net in plane_nets:
            step(("fanout" if net == "GND" else f"fanout {net}") + suffix,
                 lambda net=net: _kicad_step("autoeda.kicad.stitch", str(pcb), "--net", net, "--phase", "pads",
                                            *via, *reserve))
        channel_nets = {net for c in channels for leg in c["legs"] for net in leg["nets"]}
        diagnostic = ro.get("diagnostic_route") is True
        if diagnostic:
            log["diagnostic"] = {"status": "unverified", "release": False}
        if paired:
            def pair_pass():
                if "eye_trials" in ro:
                    from autoeda.kicad.pair_trials import optimize
                    return optimize(design_path, pcb, design, lambda board, i: _kicad_step(
                        "autoeda.kicad.pair_route", str(board), str(design_path), "--variant", str(i)))
                return _kicad_step("autoeda.kicad.pair_route", str(pcb), str(design_path))
            result = step("pairs" + suffix, pair_pass)
            if result.get("changed") is True:
                from autoeda.kicad.channels import routed_report
                measured = step("pair_audit" + suffix, lambda: routed_report(design, pcb))
                if measured["status"] != "passed":
                    return log
            elif result.get("status") == "routed":
                step("pair_audit" + suffix, lambda: {
                    "status": "unverified", "channels": [],
                    "problems": ["Pair router did not confirm writing the staged board"],
                })
                return log
            permitted = result["status"] == "routed" or (diagnostic and result["status"] == "unverified")
            if not permitted or result.get("changed") is not True or set(result.get("protected", [])) != paired:
                return log
        # Can the router leave every pin? A pin fenced in by its neighbours and their plane vias stays
        # open however long the router runs, so ask before the hour of routing, not after it
        # (autoeda.kicad.escape; `routing.allow_fenced` routes anyway).
        esc = step("escape" + suffix, lambda: _kicad_step("autoeda.kicad.escape", str(pcb), "--png", str(out / "fenced.png")))
        if esc.get("fenced") and not ro.get("allow_fenced"):
            return log
        budget = [x for k, flag in (("passes", "--passes"), ("timeout_s", "--timeout"), ("tries", "--tries")) if k in ro
                  for x in (flag, str(ro[k]))]
        def do_route() -> dict:
            # routing.rounds: further runs of the router on its own result while connections are
            # open. Each starts where the last one stopped (the tracks stay), with a fresh budget.
            # The router makes most of a round's gain in its first pass after loading and then goes
            # round in circles (reference board: 38 open, then 14 and 12 in rounds of 3 minutes),
            # so further rounds are short (`round_timeout_s`, 600) and end when one gains nothing.
            # A supply net the router has to wire (the pour marked "routed" on four layers) goes first,
            # alone, on the empty board: wired with everything else, its vias ended up in pockets of
            # In2 that signal tracks had closed, and 5 of its links stayed open in run after run. The
            # main run then goes on from those tracks (which also leaves out the router's own fan-out
            # stage): its first round ended at 11 open, where it had ended at 38 to 42.
            left = []
            first = {}
            # routing.route_first {net: width mm, or 0}: the nets that carry real current, and fast
            # pairs, are routed before everything else, on the empty board, so they take the short
            # way on an outer layer; then widened to that width where there is room (0: left as
            # routed; autoeda.kicad.widen) and kept exactly so: the main run sees them as copper to
            # keep clear of. Routed with the rest, the charger's 1 A feed
            # of the reference board came out as 0.3 mm on thin inner copper (109 milliohm).
            # If the widened copper fences a pin in, the widths are tried again at three quarters,
            # then left as routed.
            done = sorted(paired)
            power = {n: w for n,w in (ro.get("route_first") or {}).items() if n not in paired}
            if power:
                # Routed alone, these nets know nothing of the pins beside them and may take a pin's only
                # way out (the charger's status pins of the reference board, shut in by its own supply
                # tracks). Then the whole pre-pass is dropped and the nets are routed with the rest.
                before = pcb.with_name(pcb.stem + ".before_first.kicad_pcb")
                shutil.copy(pcb, before)
                pre = _kicad_step("autoeda.kicad.route", str(pcb), "--passes", "30", "--timeout", "400", "--tries", "1",
                                  "--only", ",".join(power), "--outer", timeout_s=1200)
                first["route_first"] = {"nets": list(power), "open": pre.get("unrouted"), "seconds": pre.get("seconds")}
                fenced = [] if pre.get("unrouted") else _kicad_step("autoeda.kicad.escape", str(pcb)).get("fenced")
                if pre.get("unrouted") or fenced:
                    shutil.copy(before, pcb)
                    first["route_first"]["given_up"] = ("connections left open" if pre.get("unrouted") else
                                                        "its tracks fenced in " + ", ".join(f["pin"] for f in fenced))
                else:
                    done.extend(power)
                    if any(power.values()):
                        wide = _kicad_step("autoeda.kicad.widen", str(pcb), *[f"{n}={mm}" for n, mm in power.items() if mm])
                        first["route_first"]["widened"] = {n: v.get("mean_width_mm") for n, v in wide.get("nets", {}).items()}
                before.unlink(missing_ok=True)
            outer = [name for name, c in design.get("netclasses", {}).items() if c.get("layers") == "outer"]
            kept = (["--done", ",".join(done)] if done else []) + (["--outer-classes", ",".join(outer)] if outer else [])
            supply = list(dict.fromkeys(z["net"] for z in design.get("zones", []) if z.get("routed")))
            if supply:
                pre = _kicad_step("autoeda.kicad.route", str(pcb), "--passes", "30", "--timeout", "400", "--tries", "1",
                                  "--only", ",".join(supply), timeout_s=1200)
                first["supply_first"] = {"nets": supply, "open": pre.get("unrouted"), "seconds": pre.get("seconds")}
            for k in range(max(1, int(ro.get("rounds", 1)))):
                later = ["--keep-log", "--tries", "1", "--timeout", str(ro.get("round_timeout_s", 600))] if k else []
                res = _kicad_step("autoeda.kicad.route", str(pcb), *budget, *later, *kept,
                                  *(["--keep-log"] if supply and not k else []),
                                  timeout_s=max(3600, ro.get("timeout_s", 900) * ro.get("tries", 4) + 600))
                left.append(res.get("unrouted"))
                if not res.get("unrouted") or (k and left[-1] >= left[-2]):
                    break
            return ({k2: v for k2, v in res.items() if k2 != "freerouting_log"} | first
                    | ({"rounds": left} if len(left) > 1 else {}))
        routed = step("route" + suffix, do_route)
        widen = {n: w for n,w in (ro.get("widen_mm") or {}).items() if n not in channel_nets}
        if widen:
            step("widen" + suffix, lambda: _kicad_step("autoeda.kicad.widen", str(pcb),
                                                       *[f"{n}={mm}" for n, mm in widen.items()]))
        for net in plane_nets:  # ground: grid and islands too; other planes: the pads that had no room before
            step(("stitch" if net == "GND" else f"stitch {net}") + suffix,
                 lambda net=net: _kicad_step("autoeda.kicad.stitch", str(pcb), "--net", net,
                                             "--phase", "grid" if net == "GND" else "pads", *via))
        full: dict = {}

        def do_drc() -> dict:
            if ro.get("refine", True) and routed.get("unrouted") == 0:
                from autoeda.kicad.refine import check_route
                # Fixed first-pass and explicitly widened nets retain their exact copper.
                protected = set(ro.get("route_first") or {}) | set(ro.get("widen_mm") or {})
                refinement, verdict = check_route(pcb, exclude=protected | channel_nets)
                log["refine" + suffix] = refinement
                full.update(verdict)
            else:
                full.update(condense(run_drc(pcb)))
            if suffix or full["errors"] or full["unconnected"]:
                # keep each attempt's report: the next attempt overwrites <name>.drc.json
                report = pcb.with_name(pcb.stem + ".drc.json")
                report.with_name(f"{pcb.stem}.drc{suffix or '_first'}.json").write_bytes(report.read_bytes())
            return {k: v for k, v in full.items() if k in ("errors", "warnings", "unconnected", "by_type")}
        drc = step("drc" + suffix, do_drc)
        if diagnostic:
            if paired:
                step("pair_audit_final" + suffix, lambda: routed_report(design, pcb))
            elif full["ok"]:
                log["routed"] = {"ok": True, "diagnostic": True, "release": False}
            return log
        if full["ok"]:
            break
        if attempt == max_grow:
            return log
        new, why = plan_backtrack(design, full, attempt)
        if new is None and drc["unconnected"] and design["board"].get("stack", {}).get("layers") == "auto":
            # The router is the judge: connections left open on an "auto" stack mean the next stack up,
            # same placement. (The estimate said this one would do; the run is evidence for CALIBRATION.)
            have = design["board"].get("copper_layers", 2)
            bigger = [n for n in sorted(stacks.STACKS) if n > have]
            if bigger:
                new = copy.deepcopy(design)
                stacks.apply(new, bigger[0])
                why = (f"{drc['unconnected']} connections open on {have} layers: "
                       f"moving to {bigger[0]} ({stacks.STACKS[bigger[0]]['name']}) with the same placement")
        if new is None:
            return log
        design = new
        save(design)
        print(json.dumps({"backtrack": why}), flush=True)
    log["routed"] = {"ok": True}
    return log


if __name__ == "__main__":
    from autoeda.__main__ import main
    sys.exit(main(["run", str(Path(sys.argv[1]).parent), "--through", "release", "--json"]))
