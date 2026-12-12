"""Compact review and bench template for a staged routing audit."""

from __future__ import annotations

import json
from collections import defaultdict

from autoeda.kicad.trace_heat import ACTIONS


def _format(value):
    if value is None:
        return "-"
    if isinstance(value, list):
        lo, hi = value
        return f"{lo:g}" if lo == hi else f"{lo:g} to {hi:g}"
    return str(value).replace("|", "/").replace("\n", " ")


def _row(*values):
    return "| " + " | ".join(map(_format, values)) + " |"


def review(report):
    power = report.get("power", {})
    heat = power.get("thermal")
    lines = [
        "# Copper heating review",
        "",
        f"Board SHA-256 `{report['board']['sha256']}`",
        "",
    ]
    if heat is None:
        return "\n".join(
            lines + ["No thermal assessment was available. Inspect the audit findings."]
        )
    lines.extend(["## Bench evidence", ""])
    if heat["readings"]:
        lines += [
            "| Site | Net | Mode | Hotspot (C) | Uncertainty (C) | Rise (C) | Site limit (C) | Result |",
            "|---|---|---|---:|---:|---:|---:|---|",
        ]
        for r in heat["readings"]:
            lines.append(
                _row(
                    r["site"],
                    r["net"],
                    r["mode"],
                    r["hotspot_c"],
                    r["uncertainty_c"],
                    r["rise_c"],
                    r["max_temperature_c"],
                    r["classification"].replace("_", " "),
                )
            )
    else:
        lines.append(
            "No valid measurements for this board. The calculations below cannot confirm overheating or safe operation."
        )
    for f in report["findings"]:
        if f["check"] == "thermal" and not f.get("classification"):
            lines.append("- " + f["message"])
    groups = defaultdict(list)
    rows = []
    resistance = []
    sites = []
    sources = {}
    for path in power["paths"]:
        net = path["net"]
        measured = [m for m in path["loads_measured"] if m["to"] not in path["taps"]]
        if not measured:
            groups["unverified"].append(net)
        for m in measured:
            label = f"{net} {m['from']} to {m['to']}"
            sheet = m.get("sheet")
            if sheet:
                value = sheet.get("r_mohm")
                resistance.append(_row(
                    label,
                    round(m.get("track_r_mohm", m["r_mohm"]), 3),
                    round(value, 3) if value is not None else None,
                    sheet.get("change_pct"),
                    m.get("resistance_model", "track"),
                    sheet["status"] + (" - " + sheet["reason"] if "reason" in sheet else ""),
                ))
            t = m.get("thermal")
            if not t:
                groups["unverified"].append(label)
                continue
            groups[t["classification"]].append(label)
            section = t.get("critical_section")
            if section and t["classification"] != "peak_sensitive":
                x, y = section["at"]
                thresholds = t.get("screen_threshold_a", {})
                sites.append(
                    _row(
                        label,
                        section["layer"],
                        f"{x:g}, {y:g}",
                        section["width_mm"],
                        thresholds.get("ipc"),
                        thresholds.get("axial"),
                    )
                )
            for case in t["modes"] or [{}]:
                source = case.get("input", {}).get("source")
                if source:
                    sources[net, case["mode"]] = source
                rows.append(
                    _row(
                        label,
                        case.get("mode", "unknown"),
                        m["amps"],
                        case.get("rms_a"),
                        case.get("loss_mw"),
                        case.get("ipc_rise_c"),
                        case.get("axial_rise_c"),
                        case.get("classification", t["classification"]).replace(
                            "_", " "
                        ),
                    )
                )
    lines += ["", "## Review priorities", ""]
    for state in [*ACTIONS, "within_screen"]:
        if state not in groups:
            continue
        lines.extend(
            [
                "### " + state.replace("_", " ").capitalize(),
                "",
                ACTIONS.get(state, "Both estimates are within the screening budget."),
                "",
                ", ".join(groups[state]),
                "",
            ]
        )
    if resistance:
        lines += [
            "## Copper resistance",
            "",
            "Resistances are in milliohms at 20 C. The larger of the track estimate and a converged "
            "sheet estimate drives voltage drop, loss and axial heating at the configured temperature. "
            "The width screen uses track currents. Mesh change compares the two finest grids. "
            "Convergence checks numerical stability only.",
            "",
            "| Path | Track | Sheet | Mesh change (%) | Used | Sheet check |",
            "|---|---:|---:|---:|---|---|",
            *resistance,
            "",
        ]
    if sites:
        lines += [
            "## Where to investigate",
            "",
            "Coordinates locate the start of a section flagged by the width screen. Each current is where one calculation reaches the rise budget. These values are screening thresholds, not component ratings.",
            "",
            "| Path | Layer | X, Y (mm) | Width (mm) | IPC (A) | Axial (A) |",
            "|---|---|---|---:|---:|---:|",
            *sites,
            "",
        ]
    lines += [
        "## Operating modes",
        "",
        f"The review uses a {report['settings']['temp_rise_c']:g} C rise budget. Both estimates refer to self-heating above the local surroundings.",
        "IPC uses the highest width-based estimate. Extreme chart extrapolations indicate a need for investigation and cannot predict physical temperature. The axial calculation uses the full supply path with equally warm terminals and no lateral cooling. Neither includes heating from nearby parts.",
        "A range uses the nonnegative average and peak to bound RMS. The comparison assumes each load can take the rail current in turn. Simultaneous load splits and unmodeled pours need separate review.",
        "The input column gives the electrical audit current. Mode results use RMS. See audit.json for the operating assumptions, the separate peak screen and the track locations.",
        "",
        "| Path | Mode | Input (A) | RMS (A) | Loss (mW) | IPC rise (C) | Axial rise (C) | Classification |",
        "|---|---|---:|---:|---:|---:|---:|---|",
        *rows,
        "",
        "## Load assumptions",
        "",
    ]
    lines.extend(
        f"- **{_format(net)} ({_format(mode)})** {_format(source)}"
        for (net, mode), source in sources.items()
    )
    if not sources:
        lines.append("No operating-mode source notes were supplied.")
    lines += [
        "",
        "## Prototype checks",
        "",
        "Record the actual current waveform and longest bursts in each operating mode. Measure pad and hotspot temperatures with the enclosure assembled, including the highest supported ambient. Record combined uncertainty and the sensor location. A surface reading cannot establish an internal copper or junction temperature.",
        "Merge the routing_thermal section of thermal.template.json into the project's measurements.json. Keep other readings. Define absolute site limits from the product requirements before testing. Rerun the audit against the same saved PCB.",
        "",
    ]
    return "\n".join(lines)


def write(folder, report):
    (folder / "thermal.md").write_text(review(report), encoding="utf-8")
    template = {
        "routing_thermal": {
            "board_sha256": report["board"]["sha256"],
            "readings": [
                {
                    "net": "",
                    "site": "",
                    "mode": "",
                    "ambient_c": None,
                    "hotspot_c": None,
                    "uncertainty_c": None,
                    "source": "",
                }
            ],
        }
    }
    (folder / "thermal.template.json").write_text(
        json.dumps(template, indent=2), encoding="utf-8"
    )
