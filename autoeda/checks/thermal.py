"""Heat: which parts get warm, which parts mind, and how far apart they are kept.

Nothing here is specific to one board. Three questions, each answered from data:

  Who is hot?   Estimated per part from its kind (part model), the voltages of the nets on its pins
                and the average current each rail supplies (design["nets"][rail]["load_a"]):
                  ldo             (Vin - Vout) x load on its output rail
                  charger         (Vin - lowest battery voltage) x charge current; the current comes
                                  from the programming resistor when the model gives the formula
                                  (thermal.charge_a: {"prog_pin": "2", "k": 1100} means I = k / R)
                  diode           forward voltage x load on the rail it feeds
                  anything else   supply voltage x "draws_a" on the part, when the design gives it
                A part's own "heat_w" in the design overrides the estimate.
  Who minds?    Parts whose model says thermal.sensitive (a temperature sensor), and the battery of
                the product concept.
  How far?      Rules of thumb, the same for every board unless design["thermal"] changes them:
                  source_w          0.10   a part dissipating at least this is a heat source
                  keep_mm           12     edge-to-edge distance from every source to a sensitive part
                  battery_w         0.75   a source at least this strong may not sit over the cell
                  battery_margin_mm 2      nor this close beside it (plan view)
                They are starting points, not physics: the spec's thermal test decides.

The placer turns these into keep-away rules (autoeda.place.placer); the design check lists the
sources and says what it could not estimate.
"""

from __future__ import annotations

from autoeda.checks.design_check import _kind, load_model
from autoeda.parts.units import parse

DEFAULTS = {"source_w": 0.10, "keep_mm": 12.0, "battery_w": 0.75, "battery_margin_mm": 2.0}


def settings(design: dict) -> dict:
    return DEFAULTS | (design.get("thermal") or {})


def _volts(design: dict, net: str | None, lowest: bool = False) -> float | None:
    meta = design.get("nets", {}).get(net or "", {})
    return meta.get("min_voltage", meta.get("voltage")) if lowest else meta.get("voltage")


def _pin_nets(part: dict, model: dict, kind: str) -> list[str]:
    return [part.get("pads", {}).get(num) for num, pin in model.get("pins", {}).items()
            if pin.get("type") == kind and part.get("pads", {}).get(num)]


def _prog_resistor(design: dict, net: str) -> float | None:
    ground = {n for n, m in design.get("nets", {}).items() if m.get("voltage") == 0}
    for p in design["parts"]:
        nets = set(p.get("pads", {}).values())
        if _kind(p) == "resistor" and net in nets and nets & ground:
            return parse(p.get("value", "") + "Ω", "Ω")
    return None


def estimate(design: dict, part: dict) -> tuple[float | None, str]:
    """(watts or None, how it was worked out or why it could not be)."""
    if "heat_w" in part:
        return part["heat_w"], part.get("heat_why", "given in the design")
    model = load_model(part.get("mpn", ""))
    if not model:
        return None, ""
    kind = model.get("kind")
    nets = design.get("nets", {})
    vin_nets, vout_nets = _pin_nets(part, model, "power_in"), _pin_nets(part, model, "power_out")
    if kind == "ldo" and vin_nets and vout_nets:
        vin, vout, load = _volts(design, vin_nets[0]), _volts(design, vout_nets[0]), nets.get(vout_nets[0], {}).get("load_a")
        if None in (vin, vout, load):
            return None, f"needs voltages of {vin_nets[0]} and {vout_nets[0]} and load_a on {vout_nets[0]}"
        return (vin - vout) * load, f"({vin:g} - {vout:g}) V x {load:g} A"
    if kind == "charger" and vin_nets and vout_nets:
        # A power-path charger has two outputs (system and cell): the model names the cell's pin.
        bat_pin = model.get("thermal", {}).get("battery_pin")
        bat_net = part.get("pads", {}).get(bat_pin) if bat_pin else vout_nets[0]
        vin, vbat = _volts(design, vin_nets[0]), _volts(design, bat_net, lowest=True)
        amps = part.get("charge_a")
        rule = model.get("thermal", {}).get("charge_a")
        if amps is None and rule:
            r = _prog_resistor(design, part.get("pads", {}).get(rule["prog_pin"], ""))
            amps = rule["k"] / r if r else None
        if None in (vin, vbat, amps):
            return None, "needs the supply and battery voltages and the charge current"
        return (vin - vbat) * amps, f"({vin:g} - {vbat:g}) V x {amps:.2f} A charge current"
    if kind == "diode":
        pads = part.get("pads", {})
        cathode = next((pads.get(n) for n, pin in model["pins"].items() if pin.get("type") == "cathode"), None)
        load, vf = nets.get(cathode or "", {}).get("load_a"), model.get("limits", {}).get("vf_v_at_1a")
        if load is None or vf is None:
            return None, ""  # a signal diode: nothing to estimate
        return vf * load, f"{vf:g} V forward x {load:g} A"
    if "draws_a" in part and vin_nets:
        v = _volts(design, vin_nets[0])
        if v is not None:
            return v * part["draws_a"], f"{v:g} V x {part['draws_a']:g} A"
    return None, ""


def rules(design: dict) -> dict:
    """{"sources": {ref: {"w", "how"}}, "sensitive": {ref: reason}, "unknown": {ref: what is missing}, ...settings}."""
    cfg = settings(design)
    sources, sensitive, unknown = {}, {}, {}
    for p in design["parts"]:
        if p.get("dnp"):
            continue
        model = load_model(p.get("mpn", "")) or {}
        if model.get("thermal", {}).get("sensitive"):
            sensitive[p["ref"]] = model["thermal"]["sensitive"]
        w, how = estimate(design, p)
        if w is None:
            if how:
                unknown[p["ref"]] = how
        elif w >= cfg["source_w"]:
            sources[p["ref"]] = {"w": round(w, 3), "how": how}
    return {"sources": sources, "sensitive": sensitive, "unknown": unknown} | cfg


def findings(design: dict) -> list[tuple[str, str, list[str]]]:
    r = rules(design)
    out = []
    if r["sources"]:
        listing = "; ".join(f"{ref} {s['w']:.2f} W = {s['how']}" for ref, s in
                            sorted(r["sources"].items(), key=lambda kv: -kv[1]["w"]))
        tail = ""
        if r["sensitive"]:
            tail = f". Kept {r['keep_mm']:g} mm from {', '.join(sorted(r['sensitive']))}"
        if (design.get("product") or {}).get("battery"):
            hot = [ref for ref, s in r["sources"].items() if s["w"] >= r["battery_w"]]
            tail += f"; off the battery: {', '.join(sorted(hot)) or 'none above ' + format(r['battery_w'], 'g') + ' W'}"
        out.append(("info", f"heat sources (at least {r['source_w']:g} W): {listing}{tail}", sorted(r["sources"])))
    for ref, why in r["unknown"].items():
        out.append(("warning", f"cannot estimate the heat of {ref}: {why}", [ref]))
    return out
