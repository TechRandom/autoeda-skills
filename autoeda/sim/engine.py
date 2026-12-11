"""Judge one case: hand calculation over every corner, then (optionally) ngspice at the corners that
matter, then each requirement as calculated, simulated and measured.

Status rules (a pass is never inferred from missing evidence):
  calculated  passed / failed over every corner; unverified when the case or requirement says so or
              an expression fails at some corner.
  simulated   n/a when the case has no SPICE measure of that output; not_run when ngspice is off or
              missing (unverified instead under spice="require"); unverified when a run fails, does not
              converge, leaves the model's valid range, or disagrees with the hand calculation at the
              same corner by more than `agree_rel`; else passed / failed against the limit.
  measured    pending until <board>/measurements.json holds a value; then passed / failed.
  requirement failed if any of the three failed; unverified if calculated or simulated is
              unverified; else passed.
"""

from __future__ import annotations

import re
from pathlib import Path

from autoeda.sim import ngspice, schema

AGREE_REL = 0.05
_FLOOR = {"V": 1e-3, "A": 1e-6, "W": 1e-6, "s": 1e-6, "ohm": 1e-3, "C": 0.1}
_SUB = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _num(v: float) -> str:
    return format(v, ".9g")


def _fill(text: str, env: dict[str, float]) -> str:
    def rep(m):
        if m.group(1) not in env:
            raise schema.CaseError(f"SPICE template names {{{m.group(1)}}}, which is not an input, output or param")
        return _num(env[m.group(1)])
    return _SUB.sub(rep, text)


def _limit_check(req: dict, lo: float, hi: float) -> bool:
    return not (("min" in req and lo < req["min"]) or ("max" in req and hi > req["max"]))


def _worst_corner(req: dict, rows: list[dict]) -> list[str]:
    out = req["output"]
    vals = [(r["outputs"].get(out), r["label"]) for r in rows if r["outputs"].get(out) is not None]
    labels = []
    if vals and "min" in req:
        labels.append(min(vals)[1])
    if vals and "max" in req:
        labels.append(max(vals)[1])
    return labels


def evaluate(case: dict, *, spice_mode: str, exe: Path | None, out_dir: Path,
             measurements: dict) -> dict:
    ev: dict = {"case": case, "status": "unverified", "corners": [], "envelope": {}, "requirements": [],
                "spice": {"mode": spice_mode, "runs": []}, "problems": []}
    reqs = case.get("requirements", [])
    if case.get("unverified"):
        ev["problems"].append(case["unverified"])
        ev["requirements"] = [_record(case, r, None, {"status": "unverified", "why": case["unverified"]},
                                      {"status": "n/a"}, measurements) for r in reqs]
        return ev
    errs = schema.validate(case)
    if errs:
        ev["problems"] += errs
        ev["requirements"] = [_record(case, r, None, {"status": "unverified", "why": "; ".join(errs)},
                                      {"status": "n/a"}, measurements) for r in reqs]
        return ev

    rows = []
    for corner in schema.corners(case):
        rows.append({**corner, "outputs": schema.outputs_at(case, corner["values"])})
    ev["corners"] = rows
    for name, spec in case["outputs"].items():
        vals = [(r["outputs"][name], r["label"]) for r in rows if r["outputs"][name] is not None]
        ev["envelope"][name] = {
            "unit": spec.get("unit", ""), "what": spec.get("what", ""),
            "nom": rows[0]["outputs"][name],
            "min": min(vals)[0] if vals else None, "max": max(vals)[0] if vals else None,
            "argmin": min(vals)[1] if vals else None, "argmax": max(vals)[1] if vals else None,
            "failed_corners": [r["label"] for r in rows if r["outputs"][name] is None]}

    # model validity, judged on the hand-calculated envelope
    invalid = []
    for model in case.get("models", []):
        for out, (lo, hi) in (model.get("valid") or {}).items():
            e = ev["envelope"].get(out)
            if e and e["min"] is not None and (e["min"] < lo or e["max"] > hi):
                invalid.append(f"{model['name']} is valid for {out} in [{lo:g}, {hi:g}]; the corners reach "
                               f"[{e['min']:.4g}, {e['max']:.4g}]")
    ev["spice"]["invalid"] = invalid

    sp = case.get("spice")
    sim_state = {"status": "n/a"}
    if sp:
        if spice_mode == "off":
            sim_state = {"status": "not_run", "why": "SPICE switched off for this run"}
        elif exe is None:
            sim_state = {"status": "unverified" if spice_mode == "require" else "not_run",
                         "why": "ngspice not found (AUTOEDA_NGSPICE, PATH, tools/ngspice)"}
        elif invalid:
            sim_state = {"status": "unverified", "why": "; ".join(invalid)}
        else:
            sim_state = _run_spice(case, rows, exe, out_dir, ev)

    ev["requirements"] = [_record(case, r, rows, _calc(case, r, rows, ev), _sim_for(case, r, sim_state, ev),
                                  measurements) for r in reqs]
    sts = [r["status"] for r in ev["requirements"]]
    ev["status"] = ("failed" if "failed" in sts else "unverified" if "unverified" in sts
                    else "passed" if sts else "info")
    return ev


def _calc(case: dict, req: dict, rows: list[dict], ev: dict) -> dict:
    if req.get("unverified"):
        return {"status": "unverified", "why": req["unverified"]}
    env = ev["envelope"][req["output"]]
    if env["failed_corners"]:
        return {"status": "unverified", "why": f"{req['output']} cannot be computed at "
                                               f"{', '.join(env['failed_corners'][:3])}"}
    ok = _limit_check(req, env["min"], env["max"])
    margin = []
    if "min" in req:
        margin.append(env["min"] - req["min"])
    if "max" in req:
        margin.append(req["max"] - env["max"])
    return {"status": "passed" if ok else "failed", "min": env["min"], "max": env["max"], "nom": env["nom"],
            "worst_corner": _worst_corner(req, rows), "margin": min(margin)}


def _run_spice(case: dict, rows: list[dict], exe: Path, out_dir: Path, ev: dict) -> dict:
    sp = case["spice"]
    measures = sp.get("measures", [])
    covered = schema.dependents(case, {m["compare"] for m in measures if m.get("compare")})
    wanted = ["nominal"]
    for req in case.get("requirements", []):
        if req["output"] in covered:
            wanted += _worst_corner(req, rows)
    labels = list(dict.fromkeys(wanted))
    by_label = {r["label"]: r for r in rows}
    folder = out_dir / "spice" / case["id"]
    problems, disagreements = [], []
    agree = float(sp.get("agree_rel", AGREE_REL))
    for idx, label in enumerate(labels):
        row = by_label[label]
        env = {**row["values"], **{k: v for k, v in row["outputs"].items() if v is not None}}
        tag = f"c{idx}"
        try:
            for k, expr in (sp.get("params") or {}).items():
                env[k] = schema.evaluate(str(expr), env)
            circuit = _fill(sp["circuit"], env)
            analysis = [_fill(a, env) for a in sp.get("analysis", ["op"])]
            ms = [{"name": m["name"], "line": _fill(m["line"], env)} for m in measures]
            extra = [_fill(a, env) for a in sp.get("after", [])]
        except (schema.CaseError, ZeroDivisionError, ValueError, OverflowError) as e:
            problems.append(f"{label}: cannot build the netlist: {e}")
            continue
        plot = sp.get("plot")
        data_name = f"{tag}.data"
        if plot:
            extra.append(f"wrdata {data_name} " + " ".join(plot["vectors"]))
        deck = ngspice.netlist(f"AutoEDA sim {case['id']} corner {label}", circuit, analysis, ms, extra)
        res = ngspice.run(exe, deck, folder / f"{tag}.cir", [m["name"] for m in measures])
        run = {"corner": label, "tag": tag, "netlist": str(folder / f"{tag}.cir"), "log": str(res.log),
               "ok": res.ok, "values": res.values, "problems": res.problems, "compare": {}}
        if plot:
            run["data"] = str(folder / data_name)
        if not res.ok:
            problems.append(f"{label}: " + "; ".join(res.problems))
        for m in measures:
            out = m.get("compare")
            if not out or m["name"] not in res.values:
                continue
            calc = row["outputs"].get(out)
            simv = res.values[m["name"]]
            unit = case["outputs"][out].get("unit", "")
            floor = _FLOOR.get(unit, 1e-9)
            rel = abs(simv - calc) / max(abs(calc), floor) if calc is not None else None
            run["compare"][out] = {"spice": simv, "calc": calc, "rel": rel}
            if rel is None or rel > agree:
                disagreements.append(f"{out} at {label}: SPICE {simv:.5g}, hand {calc if calc is None else round(calc, 6)}"
                                     f" (more than {agree * 100:g} % apart)")
        run["derived"] = schema.outputs_at(case, row["values"], {o: c["spice"] for o, c in run["compare"].items()})
        ev["spice"]["runs"].append(run)
    ev["spice"]["corners"] = labels
    if problems:
        return {"status": "unverified", "why": "; ".join(problems)}
    if disagreements:
        return {"status": "unverified", "why": "SPICE and hand calculation disagree: " + "; ".join(disagreements)}
    return {"status": "ran"}


def _sim_for(case: dict, req: dict, state: dict, ev: dict) -> dict:
    if req.get("unverified"):
        return {"status": "n/a", "why": "requirement not judged: " + req["unverified"]}
    if state["status"] != "ran":
        if state["status"] == "n/a":
            return state
        covered = req["output"] in _covered(case)
        # A run that failed or disagreed taints every requirement of the case; not_run only those it covers.
        if state["status"] == "not_run" and not covered:
            return {"status": "n/a"}
        return dict(state)
    out = req["output"]
    if out not in _covered(case):
        return {"status": "n/a"}
    vals = [(r["derived"][out], r["corner"]) for r in ev["spice"]["runs"] if r["derived"].get(out) is not None]
    if not vals:
        return {"status": "unverified", "why": "no SPICE value"}
    lo, hi = min(vals)[0], max(vals)[0]
    direct = any(m.get("compare") == out for m in case["spice"].get("measures", []))
    return {"status": "passed" if _limit_check(req, lo, hi) else "failed", "min": lo, "max": hi,
            "corners": [c for _, c in vals],
            "basis": "SPICE result" if direct else "computed from SPICE results with the hand formula"}


def _covered(case: dict) -> set[str]:
    return schema.dependents(case, {m["compare"] for m in (case.get("spice") or {}).get("measures", [])
                                    if m.get("compare")})


def _measured(req: dict, rows, measurements: dict, ev_env: dict | None) -> dict:
    rec = measurements.get(req["id"])
    if not rec or rec.get("value") is None:
        return {"status": "pending"}
    v = float(rec["value"])
    q = (req.get("measure") or {}).get("quantity", req["output"])
    if q == req["output"]:
        ok = _limit_check(req, v, v)
        basis = "requirement limit"
    else:
        e = (ev_env or {}).get(q) or {}
        ok = e.get("min") is not None and e["min"] <= v <= e["max"]
        basis = f"predicted range of {q}"
    return {"status": "passed" if ok else "failed", "value": v, "basis": basis,
            **{k: rec[k] for k in ("unit", "date", "by", "note") if k in rec}}


def _record(case: dict, req: dict, rows, calc: dict, sim: dict, measurements: dict) -> dict:
    unit = case.get("outputs", {}).get(req.get("output"), {}).get("unit", "")
    env = None
    if rows is not None:
        env = {}
        for name in case["outputs"]:
            vals = [r["outputs"][name] for r in rows if r["outputs"].get(name) is not None]
            env[name] = {"min": min(vals), "max": max(vals)} if vals else {}
    meas = _measured(req, rows, measurements, env)
    sts = [calc["status"], sim["status"], meas["status"]]
    status = ("failed" if "failed" in sts else
              "unverified" if "unverified" in (calc["status"], sim["status"]) else "passed")
    return {"id": req["id"], "case": case["id"], "block": case.get("block"), "text": req.get("text", ""),
            "output": req.get("output"), "unit": unit,
            "limit": {k: req[k] for k in ("min", "max") if k in req},
            "limit_text": schema.requirement_text(req, unit), "source": req.get("source", ""),
            "status": status, "calculated": calc, "simulated": sim, "measured": meas,
            "measure": req.get("measure")}
