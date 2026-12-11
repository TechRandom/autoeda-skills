"""Write a run's evidence: sim.json, requirements.json, cases/<id>.json, bench.md / bench.json,
report.md, SVG plots, and the SPICE decks and logs (already under spice/)."""

from __future__ import annotations

import json
from pathlib import Path

from autoeda.sim import ngspice, schema

_ICON = {"passed": "PASS", "failed": "FAIL", "unverified": "UNVERIFIED", "info": "info",
         "pending": "pending", "not_run": "not run", "n/a": "-"}


def _dump(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((json.dumps(data, indent=2, default=str) + "\n").encode("utf-8"))


def _text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


# ---- plots -------------------------------------------------------------------------------------
_COLOURS = ["#2563eb", "#dc2626", "#059669", "#d97706", "#7c3aed"]


def svg_plot(series: list[tuple[str, list[float], list[float]]], title: str, xlabel: str, ylabel: str,
             hlines: list[tuple[float, str]] = ()) -> str:
    w, h, ml, mr, mt, mb = 640, 360, 64, 16, 32, 48
    xs = [x for _, sx, _ in series for x in sx]
    ys = [y for _, _, sy in series for y in sy] + [y for y, _ in hlines]
    if not xs or not ys:
        return ""
    x0, x1 = min(xs), max(xs)
    y0, y1 = min(ys), max(ys)
    if x1 == x0:
        x1 = x0 + 1
    pad = (y1 - y0) * 0.08 or abs(y0) * 0.05 or 1
    y0, y1 = y0 - pad, y1 + pad

    def X(x):
        return ml + (x - x0) / (x1 - x0) * (w - ml - mr)

    def Y(y):
        return mt + (1 - (y - y0) / (y1 - y0)) * (h - mt - mb)

    out = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" font-family="sans-serif" font-size="11">',
           f'<rect width="{w}" height="{h}" fill="white"/>',
           f'<text x="{w / 2}" y="18" text-anchor="middle" font-size="13">{title}</text>',
           f'<rect x="{ml}" y="{mt}" width="{w - ml - mr}" height="{h - mt - mb}" fill="none" stroke="#999"/>']
    for i in range(5):
        yv = y0 + (y1 - y0) * i / 4
        xv = x0 + (x1 - x0) * i / 4
        out.append(f'<text x="{ml - 4}" y="{Y(yv) + 4:.1f}" text-anchor="end">{yv:.4g}</text>')
        out.append(f'<text x="{X(xv):.1f}" y="{h - mb + 14}" text-anchor="middle">{xv:.4g}</text>')
    out.append(f'<text x="{w / 2}" y="{h - 10}" text-anchor="middle">{xlabel}</text>')
    out.append(f'<text x="14" y="{h / 2}" text-anchor="middle" transform="rotate(-90 14 {h / 2})">{ylabel}</text>')
    for y, label in hlines:
        out.append(f'<line x1="{ml}" x2="{w - mr}" y1="{Y(y):.1f}" y2="{Y(y):.1f}" stroke="#dc2626" '
                   f'stroke-dasharray="5 4"/><text x="{w - mr - 4}" y="{Y(y) - 4:.1f}" text-anchor="end" '
                   f'fill="#dc2626">{label}</text>')
    for i, (label, sx, sy) in enumerate(series):
        col = _COLOURS[i % len(_COLOURS)]
        pts = " ".join(f"{X(x):.1f},{Y(y):.1f}" for x, y in zip(sx, sy))
        out.append(f'<polyline points="{pts}" fill="none" stroke="{col}" stroke-width="1.6"/>')
        out.append(f'<text x="{ml + 8}" y="{mt + 14 + 14 * i}" fill="{col}">{label}</text>')
    out.append("</svg>")
    return "\n".join(out)


def plots(ev: dict, out_dir: Path) -> list[str]:
    case, files = ev["case"], []
    reqs = case.get("requirements", [])
    sw = case.get("sweep")
    if sw and ev["corners"]:
        by_label = {r["label"]: r for r in ev["corners"]}
        for out in sw["outputs"]:
            env = ev["envelope"].get(out, {})
            picks = list(dict.fromkeys(["nominal", env.get("argmin") or "nominal"]))
            series = []
            for label in picks:
                base = dict(by_label[label]["values"])
                xs, ys = [], []
                for k in range(sw["points"]):
                    x = sw["from"] + (sw["to"] - sw["from"]) * k / (sw["points"] - 1)
                    v = schema.outputs_at(case, base | {sw["input"]: x}).get(out)
                    if v is not None:
                        xs.append(x)
                        ys.append(v)
                series.append((f"hand: {label}"[:70], xs, ys))
            hl = [(r[k], f"{r['id']} {k}") for r in reqs if r.get("output") == out for k in ("min", "max") if k in r
                  and abs(r[k]) < 1e6]
            svg = svg_plot(series, f"{case['id']}: {out} vs {sw['input']}", sw["input"],
                           f"{out} ({case['outputs'][out].get('unit', '')})", hl)
            if svg:
                p = out_dir / "plots" / f"{case['id']}.sweep.{out}.svg"
                _text(p, svg)
                files.append(str(p))
    pl = (case.get("spice") or {}).get("plot")
    for run in ev["spice"].get("runs", []):
        if not pl or not run.get("data"):
            continue
        data = ngspice.read_wrdata(Path(run["data"]), pl["vectors"])
        if not data:
            continue
        series = [(f"SPICE {v}", data["x"], data[v]) for v in pl["vectors"]]
        svg = svg_plot(series, f"{pl.get('title', case['id'])} ({run['corner'][:60]})", pl.get("x", "x"),
                       pl.get("y", ""))
        if svg:
            p = out_dir / "plots" / f"{case['id']}.{run['tag']}.svg"
            _text(p, svg)
            files.append(str(p))
    return files


# ---- bench -------------------------------------------------------------------------------------
def bench_items(evidence: list[dict], gaps: list[dict]) -> list[dict]:
    items = []
    for ev in evidence:
        for r in ev["requirements"]:
            m = r.get("measure")
            if not m:
                continue
            q = m.get("quantity", r["output"])
            env = ev["envelope"].get(q, {})
            unit = env.get("unit", r["unit"])
            items.append({"id": r["id"], "requirement": r["id"], "what": r["text"], "how": m.get("how", ""),
                          "net": m.get("net"), "quantity": q, "unit": unit,
                          "expected": [env.get("min"), env.get("max")],
                          "fail_if": (f"{r['output']} {r['limit_text']} not met" if q == r["output"]
                                      else f"outside the predicted {schema.fmt(env.get('min'), unit)} .. "
                                           f"{schema.fmt(env.get('max'), unit)}"),
                          "measured": r["measured"]})
    for g in gaps:
        items.append({"id": g["id"], "requirement": None, "what": g["what"], "how": g["bench"], "net": None,
                      "quantity": None, "unit": "", "expected": None, "fail_if": "judged on the bench",
                      "measured": {"status": "pending"}})
    return items


def bench_md(name: str, items: list[dict]) -> str:
    lines = [f"# Bring-up checklist: {name}", "",
             "Generated by `autoeda.sim`. Record each reading in `measurements.json` next to design.json "
             "(`{\"measurements\": {\"<id>\": {\"value\": 3.29, \"unit\": \"V\", \"date\": \"...\", \"by\": \"...\"}}}`); "
             "the next run checks it against the limit. Expected ranges are the hand calculation over all corners.",
             "", "| | Check | How | Expected | Fails if | Recorded |", "| --- | --- | --- | --- | --- | --- |"]
    for i, it in enumerate(items, 1):
        exp = "-"
        if it["expected"] and it["expected"][0] is not None:
            exp = f"{schema.fmt(it['expected'][0], it['unit'])} .. {schema.fmt(it['expected'][1], it['unit'])}"
        rec = it["measured"]
        recorded = _ICON.get(rec["status"], rec["status"]) + (
            f" ({schema.fmt(rec['value'], it['unit'])})" if rec.get("value") is not None else "")
        lines.append(f"| [ ] {i} | **{it['id']}**: {it['what']} | {it['how']} | {exp} | {it['fail_if']} | {recorded} |")
    lines.append("")
    return "\n".join(lines)


# ---- report ------------------------------------------------------------------------------------
def report_md(summary: dict, evidence: list[dict], gaps: list[dict]) -> str:
    s = summary
    lines = [f"# Simulation: {s['design']['name']}", "",
             f"Status: **{s['status'].upper()}** ({', '.join(f'{v} {k}' for k, v in s['counts'].items() if v)}). "
             f"Run {s['provenance']['started_utc']}; ngspice: {s['ngspice']['status']}"
             + (f" ({s['ngspice']['version']})" if s['ngspice'].get('version') else "") + ".", "",
             "Each requirement is tracked three ways: calculated (hand formula over every corner), simulated "
             "(ngspice at the worst corners, when available) and measured (from measurements.json).", "",
             "| Requirement | Limit | Calculated | Simulated | Measured | Status |", "| --- | --- | --- | --- | --- | --- |"]
    for ev in evidence:
        for r in ev["requirements"]:
            c, sm = r["calculated"], r["simulated"]
            calc = _ICON[c["status"]]
            if c.get("min") is not None:
                calc += f" {schema.fmt(c['min'], r['unit'])} .. {schema.fmt(c['max'], r['unit'])}"
            sim = _ICON.get(sm["status"], sm["status"])
            if sm.get("min") is not None:
                sim += f" {schema.fmt(sm['min'], r['unit'])} .. {schema.fmt(sm['max'], r['unit'])}"
            lines.append(f"| {r['id']}: {r['text']} | {r['output']} {r['limit_text']} | {calc} | {sim} | "
                         f"{_ICON[r['measured']['status']]} | **{_ICON[r['status']]}** |")
    lines += ["", "## Why not passed", ""]
    any_why = False
    for ev in evidence:
        for r in ev["requirements"]:
            if r["status"] == "passed":
                continue
            any_why = True
            whys = [f"{k}: {v.get('why')}" for k, v in (("calculated", r["calculated"]), ("simulated", r["simulated"]))
                    if v.get("why")]
            if r["calculated"]["status"] == "failed":
                whys.insert(0, f"calculated {r['output']} reaches {schema.fmt(r['calculated']['min'], r['unit'])} .. "
                               f"{schema.fmt(r['calculated']['max'], r['unit'])} (worst: "
                               f"{'; '.join(r['calculated'].get('worst_corner', []))})")
            lines.append(f"- **{r['id']}** ({_ICON[r['status']]}): " + " / ".join(whys or ["-"]))
        if ev["case"].get("unverified"):
            any_why = True
            lines.append(f"- **{ev['case']['id']}** (UNVERIFIED): {ev['case']['unverified']}")
    if not any_why:
        lines.append("Nothing: every requirement passed.")
    lines += ["", "## Cases", ""]
    for ev in evidence:
        case = ev["case"]
        lines.append(f"### {case['id']}: {case.get('title', '')} ({_ICON[ev['status']]})")
        lines.append("")
        if case.get("inputs"):
            lines.append("| Input | Range | Source |")
            lines.append("| --- | --- | --- |")
            for n, sp in case["inputs"].items():
                u = sp.get("unit", "")
                rng = schema.fmt(sp["nom"], u) if sp.get("min", sp["nom"]) == sp.get("max", sp["nom"]) else \
                    f"{schema.fmt(sp['min'], u)} .. {schema.fmt(sp['max'], u)} (nom {schema.fmt(sp['nom'], u)})"
                lines.append(f"| {n} | {rng} | {sp.get('source', '')}{' **(review)**' if sp.get('review') else ''} |")
            lines.append("")
        if ev["envelope"]:
            lines.append("| Output | Nominal | Range over corners |")
            lines.append("| --- | --- | --- |")
            for n, e in ev["envelope"].items():
                lines.append(f"| {n}: {e['what']} | {schema.fmt(e['nom'], e['unit'])} | "
                             f"{schema.fmt(e['min'], e['unit'])} .. {schema.fmt(e['max'], e['unit'])} |")
            lines.append("")
        for a in case.get("assumptions", []):
            lines.append(f"- Assumption: {a}")
        for m in case.get("models", []):
            lines.append(f"- Model {m['name']} ({m['kind']}): {m['source']}; pins {m.get('pin_order', '-')}")
        if ev["spice"].get("runs"):
            lines.append(f"- SPICE corners: {', '.join(r['corner'][:50] for r in ev['spice']['runs'])}")
        lines.append("")
    lines += ["## Not covered here", ""] + [f"- {g['what']}. Bench: {g['bench']}." for g in gaps] + [""]
    return "\n".join(lines)


def write(out_dir: Path, summary: dict, evidence: list[dict], gaps: list[dict], name: str) -> dict:
    files = {"summary": out_dir / "sim.json", "requirements": out_dir / "requirements.json",
             "bench_md": out_dir / "bench.md", "bench_json": out_dir / "bench.json", "report": out_dir / "report.md",
             "measurements_template": out_dir / "measurements.template.json"}
    for ev in evidence:
        ev["plots"] = plots(ev, out_dir)
        _dump(out_dir / "cases" / f"{ev['case']['id']}.json", ev)
    reqs = [r for ev in evidence for r in ev["requirements"]]
    items = bench_items(evidence, gaps)
    summary["files"] = {k: str(v) for k, v in files.items()} | {"cases": str(out_dir / "cases"),
                                                                 "spice": str(out_dir / "spice"),
                                                                 "plots": str(out_dir / "plots")}
    _dump(files["requirements"], reqs)
    _dump(files["bench_json"], items)
    _text(files["bench_md"], bench_md(name, items))
    _dump(files["measurements_template"],
          {"measurements": {it["id"]: {"value": None, "unit": it["unit"], "date": None, "by": None, "note": ""}
                            for it in items if it["requirement"]}})
    _text(files["report"], report_md(summary, evidence, gaps))
    _dump(files["summary"], summary)
    return summary
