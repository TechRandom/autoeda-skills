"""Evidence for copper heating. Keep peak droop, RMS heating and bench limits separate."""

from __future__ import annotations

import math
from collections import Counter

from autoeda.kicad.audit_net import RHO_OHM_MM

K_COPPER = 390.0  # W/(m K), assumed constant for the axial sensitivity check


def number(value, name, minimum=0):
    if type(value) not in (int, float) or not math.isfinite(value) or value < minimum:
        raise ValueError(f"Invalid {name}: expected a finite number >= {minimum}")
    return value


def text(value, name):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Missing {name}")
    return value


def profile(spec, peak):
    """RMS interval of a nonnegative current bounded by peak. Never use mean as RMS."""
    if not isinstance(spec, dict):
        raise ValueError("A thermal profile must be an object")
    keys = set(spec) - {"source", "load"}
    if "load" in spec:
        text(spec["load"], "load reference")
    if "source" in spec:
        text(spec["source"], "profile source")

    def amps(key):
        value = number(spec[key], key)
        if value > peak:
            raise ValueError(f"{key} exceeds the {peak:g} A electrical peak")
        return value

    if keys == {"mean_a"}:
        mean = amps("mean_a")
        # I**2 <= peak*I pointwise. Jensen gives the other end of the interval.
        return mean, math.sqrt(mean * peak)
    if keys in ({"continuous_a"}, {"rms_a"}):
        value = amps(next(iter(keys)))
        return value, value
    if keys == {"low_a", "high_a", "duty"}:
        low, high, duty = amps("low_a"), amps("high_a"), number(spec["duty"], "duty")
        if low > high or duty > 1:
            raise ValueError("Expected low_a <= high_a and duty in [0,1]")
        value = math.sqrt((1 - duty) * low**2 + duty * high**2)
        return value, value
    raise ValueError("Give one of continuous_a, rms_a, mean_a or low_a/high_a/duty")


def modes_for(design, cfg, amps, find):
    """Normalize once. An invalid or unknown profile must never disappear silently."""
    result = {}
    declared = set()
    modes = cfg.get("thermal_modes", {})
    if not isinstance(modes, dict):
        raise ValueError("thermal_modes must be an object")
    for mode, table in modes.items():
        text(mode, "mode")
        if not isinstance(table, dict) or not table:
            raise ValueError(f"Expected a nonempty net map for {mode}")
        for net, spec in table.items():
            declared.add(net)
            cur = amps.get(net)
            try:
                if not cur or not cur["peak"] or cur.get("per_load"):
                    raise ValueError(
                        "A single peak current is required for a net profile"
                    )
                bounds = profile(spec, cur["amps"])
                result.setdefault(net, {})[mode] = (spec, bounds)
            except ValueError as exc:
                find(
                    "unverified",
                    "thermal",
                    f"{mode} / {net}: {exc}",
                    net=net,
                    action="Check the thermal mode, units, net name and electrical peak.",
                )
    for net, cur in amps.items():
        meta = design.get("nets", {}).get(net, {})
        if (
            net in declared
            or cur.get("per_load")
            or not cur["peak"]
            or meta.get("load_a") is None
        ):
            continue
        spec = {
            "mean_a": meta["load_a"],
            "source": meta.get("load_note") or "design.nets.load_a",
        }
        try:
            result[net] = {"design average": (spec, profile(spec, cur["amps"]))}
        except ValueError as exc:
            find(
                "unverified",
                "thermal",
                f"{net}: {exc}",
                net=net,
                action="Reconcile the average load and peak before judging heat.",
            )
    return result


def axial_rise(drop_v, hot):
    """Two isothermal terminals, constant copper properties, no lateral heat flow.

    In electrical potential coordinates, T(v)-T_end = v*(drop-v)/(2*k*rho).
    The maximum occurs at half the total drop. Independent of how KiCad splits a run.
    """
    return drop_v**2 / (8 * K_COPPER * RHO_OHM_MM * 1e-3 * hot)


def assess(m, current, drop, hot, worst, limit, modes, unsupported):
    """The IPC fit is local. The axial scenario is for the entire two-terminal path."""
    axial = None if unsupported else axial_rise(drop, hot)
    result = {
        "screen_limit_c": limit,
        "ipc_at_input_c": round(worst, 3),
        "axial_at_input_c": None if axial is None else round(axial, 3),
        "modes": [],
    }
    if axial and worst:
        result["screen_threshold_a"] = {
            "ipc": round(current * (limit / worst) ** 0.44, 5),
            "axial": round(current * math.sqrt(limit / axial), 5),
        }
    if unsupported:
        result["limitation"] = unsupported
    for mode, (spec, (lo, hi)) in modes.items():
        factors = [x / current if current else 0 for x in (lo, hi)]
        ipc = [worst * x ** (1 / 0.44) for x in factors]
        spread = [axial * x * x for x in factors] if axial is not None else None
        loss = [current * drop * 1000 * x * x for x in factors]
        if spread is None:
            state = "unverified"
        elif min(ipc[0], spread[0]) > limit:
            state = "sustained_risk"
        elif max(ipc[1], spread[1]) <= limit:
            state = "peak_sensitive" if max(worst, axial) > limit else "within_screen"
        elif ipc[1] <= limit < spread[0] or spread[1] <= limit < ipc[0]:
            state = "model_disagreement"
        else:
            state = "needs_waveform"
        result["modes"].append(
            dict(
                mode=mode,
                classification=state,
                input=spec,
                rms_a=[round(x, 6) for x in [lo, hi]],
                loss_mw=[round(x, 5) for x in loss],
                ipc_rise_c=[round(x, 4) for x in ipc],
                axial_rise_c=[round(x, 4) for x in spread] if spread else None,
            )
        )
    if unsupported:
        classification = "unverified"
    elif not modes:
        classification = (
            "needs_load_data" if max(worst, axial) > limit else "within_screen"
        )
    else:
        priority = [
            "sustained_risk",
            "needs_waveform",
            "model_disagreement",
            "peak_sensitive",
            "within_screen",
        ]
        classification = next(
            key
            for key in priority
            if any(row["classification"] == key for row in result["modes"])
        )
    result["classification"] = classification
    m["thermal"] = result
    return result


ACTIONS = {
    "sustained_risk": "Both screens exceed the limit under sustained load. Review copper and measure the hotspot in the enclosure.",
    "model_disagreement": "The width and whole-path screens disagree. Check pad temperatures, nearby copper and heat spreading.",
    "needs_waveform": "The RMS range crosses a screening threshold. Measure the current waveform and duration under load.",
    "needs_load_data": "Record continuous or RMS current for this operating mode and check the longest burst.",
    "peak_sensitive": "Only the peak screen flags this mode. Check long bursts and other operating modes before signoff.",
    "unverified": "Check load sharing, current limits, stack and plane resistance before judging heat.",
}


def finding(find, net, m, worst_piece):
    t = m["thermal"]
    if worst_piece:
        t["critical_section"] = worst_piece
    kind = t["classification"]
    if kind == "within_screen":
        return
    path = f"{net} {m['from']} to {m['to']}"
    message = f"{path}: {kind.replace('_', ' ')}. IPC-2221 screen at {m['amps']:g} A gives {t['ipc_at_input_c']:g} C rise"
    if t["axial_at_input_c"] is not None:
        message += f", axial scenario {t['axial_at_input_c']:g} C"
    if t["modes"]:
        message += ". " + ", ".join(
            f"{x['mode']} {x['classification'].replace('_', ' ')}" for x in t["modes"]
        )
    if worst_piece:
        find(
            "info" if kind == "peak_sensitive" else "warning",
            "power",
            message,
            net=net,
            layer=worst_piece["layer"],
            at_mm=worst_piece["at"],
            estimated=t["ipc_at_input_c"],
            limit=t["screen_limit_c"],
            classification=kind,
            action=ACTIONS[kind],
        )
    if kind != "peak_sensitive":
        find(
            "unverified",
            "thermal",
            message if not worst_piece else f"{path}: {ACTIONS[kind]}",
            net=net,
            classification=kind,
            action=ACTIONS[kind],
        )
    elif not worst_piece:
        find(
            "info",
            "thermal",
            message,
            net=net,
            classification=kind,
            action=ACTIONS[kind],
        )


def bench(cfg, evidence, board_hash, nets, find):
    """Independent readings. A cool measurement can never clear another mode or fault."""
    limits = cfg.get("max_temperature_c", {})
    if not isinstance(limits, dict):
        raise ValueError("max_temperature_c must map sites to limits")
    for site, maximum in limits.items():
        text(site, "site")
        number(maximum, "maximum temperature", -273.15)
    readings = []
    if evidence is not None:
        if (
            not isinstance(evidence, dict)
            or not board_hash
            or evidence.get("board_sha256") != board_hash
            or not isinstance(evidence.get("readings"), list)
            or not evidence["readings"]
        ):
            find(
                "unverified",
                "thermal",
                "Missing or mismatched PCB hash or readings in routing_thermal.",
                action="Supply measurements for this board revision.",
            )
        else:
            for index, row in enumerate(evidence["readings"]):
                try:
                    if not isinstance(row, dict):
                        raise ValueError("Expected an object")
                    site = text(row.get("site"), "site")
                    mode = text(row.get("mode"), "mode")
                    text(row.get("source"), "source")
                    net = text(row.get("net"), "net")
                    if net not in nets:
                        raise ValueError(f"Unknown net {net}")
                    hot = number(row.get("hotspot_c"), "hotspot_c", -273.15)
                    ambient = number(row.get("ambient_c"), "ambient_c", -273.15)
                    error = number(row.get("uncertainty_c"), "uncertainty_c")
                except ValueError as exc:
                    find(
                        "unverified",
                        "thermal",
                        f"Invalid thermal reading {index + 1}: {exc}",
                        action="Correct measurements.json.",
                    )
                    continue
                delta = hot - ambient
                if site in limits and hot - error > limits[site]:
                    kind, sev = "measured_over_limit", "error"
                elif site in limits and hot + error > limits[site]:
                    kind, sev = "inconclusive", "unverified"
                elif delta - error > cfg["temp_rise_c"]:
                    kind, sev = "measured_rise_exceeded", "unverified"
                elif delta + error > cfg["temp_rise_c"]:
                    kind, sev = "inconclusive", "unverified"
                elif site not in limits:
                    kind, sev = "no_site_limit", "unverified"
                else:
                    kind, sev = "within_measured_limits", "info"
                readings.append(
                    dict(
                        row,
                        classification=kind,
                        rise_c=round(delta, 3),
                        max_temperature_c=limits.get(site),
                    )
                )
                find(
                    sev,
                    "thermal",
                    f"{site} in {mode}: {hot:g} C +/- {error:g} C, {delta:g} C rise. {kind.replace('_', ' ')}.",
                    net=net,
                    classification=kind,
                    measured=hot,
                    limit=limits.get(site),
                    action="Review measured temperature, uncertainty and site limit."
                    if sev != "info"
                    else None,
                )
    for site in limits.keys() - {row["site"] for row in readings}:
        find(
            "unverified",
            "thermal",
            f"No valid reading for {site}.",
            action="Measure the specified thermal site.",
        )
    return readings


def summary(paths, readings):
    counts = Counter()
    for path in paths:
        seen = False
        for m in path["loads_measured"]:
            if m["to"] in path["taps"]:
                continue
            counts[m.get("thermal", {}).get("classification", "unverified")] += 1
            seen = True
        if not seen:
            counts["unverified"] += 1
    return {
        "path_counts": dict(counts),
        "readings": readings,
        "measurement_counts": dict(Counter(r["classification"] for r in readings)),
        "copper_w_mk": K_COPPER,
        "scope": "Steady copper self-heating scenarios only. Check long bursts, terminal temperatures and external heat separately.",
    }
