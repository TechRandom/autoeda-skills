"""Generators: find the small circuits worth judging in a design and write each as a case
(schema.py). Nothing here is specific to one board; each generator recognises a topology from the
part models and the nets:

  led_branch   an LED and its series resistor between a supply (rail or GPIO) and a sink
  ldo          a linear regulator: regulation headroom, load supply limits, junction temperature,
               plus a load sweep
  divider      two resistors from a known voltage to ground into a pin: ADC range, logic level,
               pin rating; a divider into a regulator's FB pin sets that regulator's output
  enable_rc    an enable pin with a pull-up and a capacitor (needs `enable` data for the part)
  droop        a rail feeding a part with a declared current pulse (`pulse` data or sim.pulses)
  power_path   low-value resistors (sense resistors, 0-ohm links) between a charger's battery pin
               and the cell: drops and dissipation at the charge and discharge currents, plus the
               charger's own loss

Where data is missing the case says so (`unverified`) instead of guessing.
"""

from __future__ import annotations

import math

from autoeda.sim.circuit import Circuit, Range

VT = 0.025865  # thermal voltage at 27 C (ngspice's default temperature)
N_LED = 2.0


def _res(c: Circuit, part: dict, name: str | None = None) -> dict:
    v = c.value(part)
    tol, why, assumed = c.tolerance(part)
    d = {"nom": v, "min": v * (1 - tol), "max": v * (1 + tol), "unit": "ohm",
         "source": f"{part['ref']} {part.get('value')} ({why})"}
    if assumed:
        d["review"] = True
    return d


def _cap(c: Circuit, part: dict, bias_v: float) -> dict:
    v = c.value(part)
    tol, why, assumed = c.tolerance(part)
    derate = 0.6 if v >= 4.7e-6 else 0.8
    d = {"nom": v, "min": v * (1 - tol) * derate, "max": v * (1 + tol), "unit": "F",
         "source": f"{part['ref']} {part.get('value')} ({why}); low end also loses "
                   f"{100 - derate * 100:.0f} % to DC bias at {bias_v:g} V (typical X5R/X7R, no per-part curve)",
         "review": True}
    return d


def _fixed(v: float, unit: str, source: str, review: bool = False) -> dict:
    d = {"nom": v, "min": v, "max": v, "unit": unit, "source": source}
    if review:
        d["review"] = True
    return d


def _tp(c: Circuit, net: str) -> str:
    # test points are often "dnp" (a bare pad, nothing to assemble) but still there to probe
    tps = [p["ref"] for p in c.design.get("parts", []) if net in p.get("pads", {}).values()
           and (p.get("footprint", "").startswith("TestPoint") or p["ref"].startswith("TP"))]
    return ", ".join(tps) if tps else f"net {net} (no test point)"


def _consumers(c: Circuit, net: str, exclude: dict | None = None):
    for q, pad in c.on.get(net, []):
        if q is exclude:
            continue
        pin = c.pin(q, pad)
        if pin.get("type") in ("power_in", "input", "bidir", "analog", "open_drain", "output"):
            yield q, pad, pin


# ------------------------------------------------------------------------------------------------
def led_branch(c: Circuit) -> list[dict]:
    cases = []
    for p in c.parts:
        if c.kind(p) != "led":
            continue
        m = c.model(p) or {}
        data = c.simdata(p)
        pins = m.get("pins", {})
        a_pad = next((k for k, v in pins.items() if v.get("type") == "anode"), None)
        k_pad = next((k for k, v in pins.items() if v.get("type") == "cathode"), None)
        anode, cathode = c.net_of(p, a_pad or ""), c.net_of(p, k_pad or "")
        cid = f"led.{p['ref']}"
        base = {"id": cid, "block": "led_branch", "title": f"{p['ref']} LED branch",
                "subgraph": {"parts": [p["ref"]], "nets": [n for n in (anode, cathode) if n]},
                "inputs": {}, "outputs": {}, "requirements": [], "assumptions": []}
        if not anode or not cathode:
            cases.append(base | {"unverified": f"{p['ref']}: no model or no anode/cathode pins"})
            continue
        res, src_net, sink_net = None, anode, cathode
        for q, _ in c.on.get(anode, []):
            if q is not p and c.kind(q) == "resistor":
                res, src_net = q, c.other_net(q, anode)
                break
        if res is None:
            for q, _ in c.on.get(cathode, []):
                if q is not p and c.kind(q) == "resistor":
                    res, sink_net = q, c.other_net(q, cathode)
                    break
        if res is None:
            cases.append(base | {"unverified": f"{p['ref']}: no series resistor found"})
            continue
        base["subgraph"] = {"parts": [res["ref"], p["ref"]], "nets": [src_net, anode, cathode, sink_net]}
        base["title"] = f"{p['ref']} LED with {res['ref']} {res.get('value')}"
        inputs, assumptions = {}, []
        # source: a rail, or a GPIO driven high
        rng = c.net_range(src_net)
        r_drv = None
        if rng is not None:
            inputs["v_src"] = rng.spec()
        else:
            drv = next(((q, pad) for q, pad, pin in _consumers(c, src_net, p)
                        if pin.get("type") in ("bidir", "output")), None)
            vdd = c.supply_range(drv[0]) if drv else None
            if not drv or vdd is None:
                cases.append(base | {"unverified": f"{p['ref']}: no voltage known for {src_net}"})
                continue
            gpio = c.simdata(drv[0]).get("gpio")
            inputs["v_src"] = vdd.spec() | {"source": f"{drv[0]['ref']} pin {drv[1]} driven high: its supply; "
                                                      + vdd.source}
            if gpio:
                r_drv = _fixed(0.0, "ohm", "") | {"max": gpio["r_out_max_ohm"],
                                                  "source": f"{drv[0]['ref']} output resistance: {gpio['source']}"}
            else:
                r_drv = {"nom": 0.0, "min": 0.0, "max": 50.0, "unit": "ohm", "review": True,
                         "source": f"{drv[0]['ref']} output resistance not in the simulation library: up to 50 ohm assumed"}
            assumptions.append(f"{src_net} is a GPIO held high; its output is modelled as the supply behind "
                               "a resistance (from the datasheet's VOH at a stated current)")
        inputs["r_drv"] = r_drv or _fixed(0.0, "ohm", "driven from a rail: no output resistance")
        if c.is_ground(sink_net):
            inputs["v_sink"] = _fixed(0.0, "V", "ground")
        else:
            drv = next(((q, pad, pin) for q, pad, pin in _consumers(c, sink_net, p)
                        if pin.get("type") in ("open_drain", "output", "bidir")), None)
            if not drv:
                cases.append(base | {"unverified": f"{p['ref']}: {sink_net} is neither ground nor a driven pin"})
                continue
            vol = c.simdata(drv[0]).get("open_drain_vol_v")
            if vol:
                inputs["v_sink"] = {"nom": sum(vol) / 2, "min": vol[0], "max": vol[1], "unit": "V", "review": True,
                                    "source": f"{drv[0]['ref']} pin {drv[1]} pulled low: "
                                              f"{c.simdata(drv[0]).get('open_drain_source')}"}
            else:
                inputs["v_sink"] = {"nom": 0.2, "min": 0.0, "max": 0.4, "unit": "V", "review": True,
                                    "source": f"{drv[0]['ref']} pin {drv[1]} pulled low: VOL up to 0.4 V assumed"}
        inputs["r"] = _res(c, res)
        lim = m.get("limits", {})
        if data.get("vf_v"):
            vf_lo, vf_hi = data["vf_v"]
            at, vf_src = data["vf_at_a"], f"{p.get('mpn')}: {data['source']}"
        elif lim.get("vf_v"):
            vf_lo, vf_hi, at = lim["vf_v"] - 0.2, lim["vf_v"] + 0.2, 0.02
            vf_src = f"part model limits.vf_v {lim['vf_v']:g} V +-0.2 V assumed (test current assumed 20 mA)"
        else:
            cases.append(base | {"inputs": inputs, "unverified": f"{p['ref']}: no forward voltage in the part "
                                                                 "model or the simulation library"})
            continue
        vf_nom = (vf_lo + vf_hi) / 2
        i_est = max((inputs["v_src"]["nom"] - inputs["v_sink"]["nom"] - vf_nom) / inputs["r"]["nom"], 1e-5)
        shift = max(0.0, N_LED * VT * math.log(at / i_est)) if i_est < at else 0.0
        inputs["vf"] = {"nom": vf_nom - shift, "min": vf_lo - shift, "max": vf_hi, "unit": "V",
                        "source": vf_src + (f"; at about {i_est * 1e3:.2g} mA the low end is {shift:.2f} V lower "
                                            f"(diode law, n = 2)" if shift else "")}
        inputs["i_ref"] = _fixed(i_est, "A", "nominal operating current, where the SPICE diode is fitted")
        if_max = data.get("if_max_a", lim.get("if_max_a"))
        p_max, _, p_src = c.resistor_rating(res)
        reqs = []
        if if_max:
            reqs.append({"id": f"{cid}.i_max", "output": "i_led", "max": if_max,
                         "text": f"{p['ref']} current within its DC rating",
                         "source": data.get("source") if "if_max_a" in data else "part model limits.if_max_a",
                         "measure": {"net": anode, "how": f"DMM: voltage across {res['ref']} / {inputs['r']['nom']:g} ohm",
                                     "where": f"across {res['ref']}"}})
        if lim.get("if_min_visible_a"):
            reqs.append({"id": f"{cid}.i_min", "output": "i_led", "min": lim["if_min_visible_a"],
                         "text": f"{p['ref']} bright enough to see", "source": "part model limits.if_min_visible_a",
                         "measure": {"net": anode, "how": "look at it in room light; DMM across the resistor",
                                     "where": f"across {res['ref']}"}})
        if p_max:
            reqs.append({"id": f"{cid}.p_r", "output": "p_r", "max": p_max,
                         "text": f"{res['ref']} dissipation within its rating", "source": p_src})
        cases.append(base | {
            "inputs": inputs,
            "outputs": {
                "i_led": {"expr": "(v_src - v_sink - vf) / (r + r_drv)", "unit": "A", "what": "LED current"},
                "p_r": {"expr": "i_led ** 2 * r", "unit": "W", "what": f"{res['ref']} dissipation"},
            },
            "requirements": reqs,
            "assumptions": assumptions + [
                "constant forward voltage over the corner (the analytic model); the SPICE model lets it follow "
                "the current exponentially",
                "the resistor and the LED see the board's ambient; no self-heating"],
            "models": [{"name": "DLED", "kind": "fitted",
                        "source": "AutoEDA: exponential diode through (i_ref, vf) with N = 2, IS from the fit, "
                                  "no series resistance, 27 C",
                        "revision": "1", "license": "AutoEDA (generated)", "pin_order": "D<ref> anode cathode",
                        # up to twice the rating, so a branch that breaks the rating is still simulated
                        "valid": {"i_led": [1e-4, 2 * (if_max or 0.03)]}}],
            "spice": {
                "circuit": "Vsrc src 0 {v_src}\nRdrv src s1 {r_drv_s}\nR1 s1 a {r}\nD1 a k DLED\n"
                           "Vsink k 0 {v_sink}\n.model DLED D(IS={is_led} N=2)",
                "params": {"is_led": "i_ref / (exp(vf / (2 * 0.025865)) - 1)", "r_drv_s": "max(r_drv, 0.001)"},
                "analysis": ["op"],
                "measures": [{"name": "i_led", "line": "i(vsink)", "compare": "i_led"}],
            },
        })
    return cases


# ------------------------------------------------------------------------------------------------
def _dropout(data: dict, i: float) -> float | None:
    d = data.get("dropout_max")
    if not d:
        return None
    pts = [(0.0, 0.0)] + sorted(tuple(x) for x in d["points"])
    for (i0, v0), (i1, v1) in zip(pts, pts[1:]):
        if i <= i1:
            return v0 + (v1 - v0) * (i - i0) / (i1 - i0)
    (i0, v0), (i1, v1) = pts[-2], pts[-1]
    return v1 + (v1 - v0) * (i - i1) / (i1 - i0)


def _load_reg_ohm(data: dict, vnom: float) -> tuple[float, str, bool]:
    lr = data.get("load_reg")
    if not lr:
        return 0.0, "load regulation not in the simulation library: ignored", True
    dv = lr.get("dv_v", lr.get("dv_frac", 0) * vnom)
    return dv / lr["di_a"], lr["source"], bool(lr.get("review"))


def _theta(data: dict) -> tuple[float | None, float, str]:
    t = data.get("thermal") or {}
    tj = t.get("tj_max_c", 125.0)
    if "theta_ja_c_w" in t:
        return t["theta_ja_c_w"], tj, t["source"]
    if "pd_w_25c" in t:
        return (tj - 25.0) / t["pd_w_25c"], tj, t["source"] + f"; thetaJA taken as ({tj:g} - 25) C / Pd"
    return None, tj, ""


def _rail_loads(c: Circuit, net: str, reg: dict):
    vmax, vmin = [], []
    for q, pad, pin in _consumers(c, net, reg):
        if pin.get("type") != "power_in":
            continue
        if pin.get("max_v") is not None:
            vmax.append((pin["max_v"], f"{q['ref']} pin {pad} ({pin.get('name')}) max {pin['max_v']:g} V, part model"))
        lo = (c.simdata(q).get("vdd_v") or [None])[0]
        src = c.simdata(q).get("vdd_source")
        if lo is None:
            lo = (c.model(q) or {}).get("limits", {}).get("vdd_min_v")
            src = "part model limits.vdd_min_v"
        if lo is not None:
            vmin.append((lo, f"{q['ref']} {q.get('mpn')} needs {lo:g} V: {src}"))
    return vmax, vmin


def ldo(c: Circuit) -> list[dict]:
    cases = []
    for p in c.parts:
        if c.kind(p) != "ldo":
            continue
        data, m = c.simdata(p), c.model(p) or {}
        cid = f"ldo.{p['ref']}"
        vin_pad = next(iter(c.pads_of_type(p, "power_in")), None)
        vout_pad = next(iter(c.pads_of_type(p, "power_out")), None)
        base = {"id": cid, "block": "ldo", "title": f"{p['ref']} {p.get('mpn')} linear regulator",
                "subgraph": {"parts": [p["ref"]], "nets": []}, "inputs": {}, "outputs": {}, "requirements": [],
                "assumptions": []}
        if not vin_pad or not vout_pad:
            cases.append(base | {"unverified": "no power_in / power_out pins in the part model"})
            continue
        vin_net, vout_net = c.net_of(p, vin_pad), c.net_of(p, vout_pad)
        base["subgraph"]["nets"] = [vin_net, vout_net]
        base["title"] = f"{p['ref']} {p.get('mpn')}: {vin_net} -> {vout_net}"
        load, load_src = c.load(vout_net)
        lim = m.get("limits", {})
        iout_max = data.get("iout_max_a", lim.get("iout_max_a", lim.get("iout_a")))
        if load is None and iout_max is None:
            cases.append(base | {"unverified": f"no load_a on {vout_net} and no current rating for {p['ref']}"})
            continue
        i_eval = load if load is not None else iout_max
        vin = c.net_range(vin_net, current=i_eval)
        vset = c.regulator_range(p, vout_pad)
        missing = [n for n, v in (("input range", vin), ("output accuracy", vset)) if v is None]
        if missing:
            cases.append(base | {"unverified": f"{p['ref']}: no {' or '.join(missing)}"})
            continue
        vdo = _dropout(data, i_eval)
        r_lr, lr_src, lr_review = _load_reg_ohm(data, vset.nom)
        theta, tj_max, th_src = _theta(data)
        ta, ta_src = c.ambient()
        inputs = {
            "vin": vin.spec(),
            "vset": vset.spec(),
            "i_load": _fixed(i_eval, "A", load_src if load is not None else
                             f"no load_a on {vout_net}: evaluated at {p['ref']}'s rating ({data.get('iout_source', 'part model')})",
                             review=load is None),
            "r_lr": _fixed(r_lr, "ohm", f"load regulation as a resistance: {lr_src}", review=lr_review),
            "ta": _fixed(ta, "C", ta_src),
            "tj_max": _fixed(tj_max, "C", th_src or "assumed 125 C"),
        }
        if vdo is not None:
            inputs["vdo"] = _fixed(vdo, "V", f"maximum dropout at {i_eval:g} A, interpolated: "
                                             f"{data['dropout_max']['source']}", review=bool(data['dropout_max'].get('review')))
        if theta is not None:
            inputs["theta"] = _fixed(theta, "C/W", th_src, review=bool((data.get("thermal") or {}).get("review")))
        outputs = {
            "vout_nl": {"expr": "vset", "unit": "V", "what": "output with no load"},
        }
        reqs = []
        vmax, vmin = _rail_loads(c, vout_net, p)
        if vdo is not None:
            outputs |= {
                "headroom": {"expr": "vin - vdo - vset", "unit": "V", "what": "input above output + dropout"},
                "vout": {"expr": "min(vset, vin - vdo) - r_lr * i_load", "unit": "V", "what": f"{vout_net} at the load"},
                "p_ldo": {"expr": "(vin - vout) * i_load", "unit": "W", "what": "regulator dissipation"},
            }
            if not vmin:
                # No load states a minimum supply: staying out of dropout is the requirement.
                reqs.append({"id": f"{cid}.regulation", "output": "headroom", "min": 0.0,
                             "text": f"{p['ref']} stays in regulation ({vin_net} above {vout_net} + dropout "
                                     f"at {i_eval:g} A)",
                             "source": data["dropout_max"]["source"],
                             "measure": {"net": vout_net, "quantity": "vout",
                                         "how": f"DMM at {_tp(c, vin_net)} and {_tp(c, vout_net)} "
                                                f"with {i_eval:g} A on {vout_net}, lowest {vin_net}"}})
            else:
                base["assumptions"].append("the loads state a minimum supply, so that is the requirement; "
                                           "headroom below 0 (dropout) is reported, not failed")
                need, why = max(vmin)
                reqs.append({"id": f"{cid}.load_min", "output": "vout", "min": need,
                             "text": f"{vout_net} high enough for its loads", "source": why,
                             "measure": {"net": vout_net, "how": f"DMM at {_tp(c, vout_net)} at the lowest "
                                                                 f"{vin_net} and {i_eval:g} A"}})
        else:
            base["assumptions"].append("no dropout data: regulation not judged")
            reqs.append({"id": f"{cid}.regulation", "output": "vout_nl", "min": 0.0,
                         "text": f"{p['ref']} stays in regulation", "source": "",
                         "unverified": f"no dropout figures for {p.get('mpn')} in the simulation library"})
        if vmax:
            lim_v, why = min(vmax)
            reqs.append({"id": f"{cid}.load_max", "output": "vout_nl", "max": lim_v,
                         "text": f"{vout_net} within its loads' ratings", "source": why,
                         "measure": {"net": vout_net, "how": f"DMM at {_tp(c, vout_net)}, light load"}})
        if theta is not None and vdo is not None:
            outputs["tj"] = {"expr": "ta + p_ldo * theta", "unit": "C", "what": "junction temperature"}
            outputs["i_thermal"] = {"expr": "(tj_max - ta) / theta / max(vin - vset, 0.001)", "unit": "A",
                                    "what": "largest continuous load the package allows"}
            r = {"id": f"{cid}.thermal", "output": "tj", "max": tj_max,
                 "text": f"{p['ref']} junction below {tj_max:g} C at {i_eval:g} A", "source": th_src,
                 "measure": {"net": vout_net, "how": f"thermocouple or IR on {p['ref']} at full load, "
                                                     f"highest {vin_net}"}}
            if load is None:
                r["unverified"] = (f"no load_a on {vout_net}: the dissipation cannot be judged; see i_thermal for the "
                                   "largest load the package allows")
            reqs.append(r)
        elif load is not None:
            reqs.append({"id": f"{cid}.thermal", "output": "vout_nl", "max": 1e9, "text": "dissipation",
                         "source": "", "unverified": f"no thermal data for {p.get('mpn')} in the simulation library"})
        cout = [q for q, _ in c.on.get(vout_net, []) if c.kind(q) == "capacitor"
                and c.is_ground(c.other_net(q, vout_net))]
        c_tot = sum(c.value(q) or 0 for q in cout) or 1e-6
        case = base | {
            "inputs": inputs, "outputs": outputs, "requirements": reqs,
            "assumptions": base["assumptions"] + [
                "the regulator is a behavioural model: min(setpoint, input - dropout) behind its load-regulation "
                "resistance; no loop dynamics, PSRR, current limit or foldback",
                "dropout grows linearly with current between the datasheet's points (worst figures given)",
                "steady state: the load is DC; pulses are judged in the droop case"],
            "models": [{"name": f"LDO_{p.get('mpn')}", "kind": "behavioural",
                        "source": "AutoEDA: B-source min(vset, v(in) - vdo / i_load x i) with a series load-regulation "
                                  "resistance; numbers from the simulation library",
                        "revision": "1", "license": "AutoEDA (generated)", "pin_order": "in out gnd",
                        "valid": {"headroom": [-5, 20]} if vdo is not None else {}}],
        }
        if vdo is not None:
            case["spice"] = {
                "circuit": "Vin vin 0 {vin}\nRdo vin n1 {rdo}\nFdo n1 0 Vsense 1\n"
                           "Breg nreg 0 V = min({vset}, v(n1))\nVsense nreg nx 0\nRlr nx out {r_lr_s}\n"
                           f"Cout out 0 {c_tot:.6g}\n" + "Iload out 0 {i_load}",
                "params": {"rdo": "vdo / max(i_load, 1e-6)", "r_lr_s": "max(r_lr, 1e-6)",
                           "i_sweep": f"{iout_max or i_eval:.6g}", "i_step": f"{(iout_max or i_eval) / 40:.6g}"},
                "analysis": ["op"],
                "measures": [{"name": "vout", "line": "v(out)", "compare": "vout"},
                             {"name": "p_ldo", "line": "(v(vin) - v(out)) * {i_load}", "compare": "p_ldo"}],
                "after": ["dc Iload 0 {i_sweep} {i_step}"],
                "plot": {"vectors": ["v(out)"], "x": "load current (A)", "y": f"{vout_net} (V)",
                         "title": f"{p['ref']} load sweep"},
            }
            case["sweep"] = {"input": "i_load", "from": 0.0, "to": iout_max or i_eval, "points": 41,
                             "outputs": ["vout", "p_ldo"]}
        cases.append(case)
    return cases


# ------------------------------------------------------------------------------------------------
def divider(c: Circuit) -> list[dict]:
    cases = []
    for net, members in c.on.items():
        if c.is_ground(net) or "voltage" in c.meta(net):
            continue
        rs = [q for q, _ in members if c.kind(q) == "resistor"]
        if len(rs) != 2:
            continue
        others = [c.other_net(q, net) for q in rs]
        if sum(c.is_ground(o) for o in others) != 1:
            continue
        bot = rs[others.index(next(o for o in others if c.is_ground(o)))]
        top = rs[1 - rs.index(bot)]
        top_net = c.other_net(top, net)
        pins = [(q, pad, pin) for q, pad, pin in _consumers(c, net)]
        if not pins:
            continue
        fb = next(((q, pad) for q, pad, pin in pins if "FB" in (pin.get("name") or "").upper()), None)
        cid = f"divider.{net}"
        if fb:
            cases.append(_feedback(c, cid, net, top, bot, top_net, *fb))
            continue
        rng = c.net_range(top_net)
        if rng is None:
            continue  # a series resistor from a GPIO with a pull-down, not a divider of a known voltage
        base = {"id": cid, "block": "divider", "title": f"{net}: {top['ref']} / {bot['ref']} from {top_net}",
                "subgraph": {"parts": [top["ref"], bot["ref"]] + [q["ref"] for q, _, _ in pins],
                             "nets": [top_net, net]},
                "inputs": {}, "outputs": {}, "requirements": [], "assumptions": []}
        inputs = {"v_top": rng.spec(), "rt": _res(c, top), "rb": _res(c, bot)}
        outputs = {"v_mid": {"expr": "v_top * rb / (rt + rb)", "unit": "V", "what": f"{net}"},
                   "i_div": {"expr": "v_top / (rt + rb)", "unit": "A", "what": "current through the divider"},
                   "r_src": {"expr": "rt * rb / (rt + rb)", "unit": "ohm", "what": "source resistance seen by the pin"}}
        reqs, assumptions = [], ["the pin draws no current (input leakage of tens of nA neglected)"]
        for q, pad, pin in pins:
            if pin.get("max_v") is not None:
                reqs.append({"id": f"{cid}.{q['ref']}.max_v", "output": "v_mid", "max": pin["max_v"],
                             "text": f"{net} within {q['ref']} pin {pad} rating", "source": "part model pin max_v",
                             "measure": {"net": net, "how": f"DMM on {net} with {top_net} at its highest"}})
            data = c.simdata(q)
            adc = data.get("adc") or {}
            if pad in adc.get("pins", []):
                lo, hi = adc["range_v"]
                reqs.append({"id": f"{cid}.adc_range", "output": "v_mid", "min": lo, "max": hi,
                             "text": f"{net} inside {q['ref']}'s ADC range over all of {top_net}",
                             "source": adc["source"],
                             "measure": {"net": net, "how": f"DMM on {net} at {top_net} lowest and highest; "
                                                            "compare with the ADC reading"}})
                inputs["adc_err"] = _fixed(adc["error_v"], "V", adc["source"])
                outputs["v_top_err"] = {"expr": "adc_err * (rt + rb) / rb", "unit": "V",
                                        "what": f"{top_net} reading error from the ADC alone"}
            elif data.get("vih_frac") or data.get("vih_expr"):
                vdd = c.supply_range(q)
                if vdd is None:
                    continue
                inputs["vdd"] = vdd.spec() | {"min": vdd.hi, "nom": vdd.hi,
                                              "source": f"{q['ref']} supply at its highest (worst for VIH): {vdd.source}"}
                expr = data.get("vih_expr") or f"{data['vih_frac']} * vdd"
                outputs["vih"] = {"expr": expr, "unit": "V", "what": f"{q['ref']} logic-high threshold"}
                outputs["high_margin"] = {"expr": "v_mid - vih", "unit": "V", "what": "margin above VIH"}
                reqs.append({"id": f"{cid}.logic_high", "output": "high_margin", "min": 0.0,
                             "text": f"{net} reads high at {q['ref']} pin {pad} whenever {top_net} is present",
                             "source": data.get("vih_source", ""),
                             "measure": {"net": net, "quantity": "v_mid",
                                         "how": f"DMM on {net} at the lowest {top_net}"}})
        cases.append(base | {
            "inputs": inputs, "outputs": outputs, "requirements": reqs, "assumptions": assumptions,
            "models": [{"name": "ideal resistors", "kind": "ideal", "source": "SPICE R elements", "revision": "-",
                        "license": "-", "pin_order": "R n1 n2", "valid": {}}],
            "spice": {"circuit": "Vtop top 0 {v_top}\nRt top mid {rt}\nRb mid 0 {rb}",
                      "analysis": ["op"],
                      "measures": [{"name": "v_mid", "line": "v(mid)", "compare": "v_mid"},
                                   {"name": "i_div", "line": "-i(vtop)", "compare": "i_div"}]},
        })
    return cases


def _feedback(c: Circuit, cid: str, net: str, top: dict, bot: dict, out_net: str, reg: dict, pad: str) -> dict:
    data = c.simdata(reg)
    base = {"id": cid, "block": "feedback", "title": f"{reg['ref']} output set by {top['ref']} / {bot['ref']}",
            "subgraph": {"parts": [reg["ref"], top["ref"], bot["ref"]], "nets": [out_net, net]},
            "inputs": {}, "outputs": {}, "requirements": [], "assumptions": []}
    if not data.get("vref_v"):
        return base | {"unverified": f"no feedback reference for {reg.get('mpn')} in the simulation library"}
    lo, hi = data["vref_v"]
    inputs = {"vref": {"nom": (lo + hi) / 2, "min": lo, "max": hi, "unit": "V", "source": data["vref_source"]},
              "rt": _res(c, top), "rb": _res(c, bot)}
    outputs = {"vout": {"expr": "vref * (1 + rt / rb)", "unit": "V", "what": f"{out_net} setpoint"},
               "i_fb": {"expr": "vout / (rt + rb)", "unit": "A", "what": "divider current"}}
    reqs = []
    limits = []
    if data.get("vout_max_v"):
        limits.append((data["vout_max_v"], f"{reg['ref']}: {data['vout_max_source']}"))
    vmax, _ = _rail_loads(c, out_net, reg)
    limits += vmax
    if limits:
        v, why = min(limits)
        reqs.append({"id": f"{cid}.vout_max", "output": "vout", "max": v, "text": f"{out_net} within its ratings",
                     "source": why, "measure": {"net": out_net, "how": f"DMM at {_tp(c, out_net)}, light load"}})
    nominal = c.meta(out_net).get("voltage")
    if nominal:
        outputs["error"] = {"expr": f"vout / {nominal} - 1", "unit": "x", "what": f"off the intended {nominal:g} V"}
    return base | {
        "inputs": inputs, "outputs": outputs, "requirements": reqs,
        "assumptions": ["FB pin current neglected; regulation loop and ripple not modelled"],
        "models": [{"name": "ideal resistors", "kind": "ideal", "source": "SPICE R elements", "revision": "-",
                    "license": "-", "pin_order": "R n1 n2", "valid": {}}],
        "spice": {"circuit": "Bout out 0 V = {vref} * (1 + {rt} / {rb})\nRt out fb {rt}\nRb fb 0 {rb}",
                  "analysis": ["op"],
                  "measures": [{"name": "vout", "line": "v(out)", "compare": "vout"},
                               {"name": "i_fb", "line": "v(fb) / {rb}", "compare": "i_fb"}]},
    }


# ------------------------------------------------------------------------------------------------
def enable_rc(c: Circuit) -> list[dict]:
    cases = []
    for p in c.parts:
        en = c.simdata(p).get("enable")
        if not en:
            continue
        net = c.net_of(p, en["pin"])
        cid = f"enable.{p['ref']}"
        base = {"id": cid, "block": "enable_rc", "title": f"{p['ref']} enable ({net}) timing",
                "subgraph": {"parts": [p["ref"]], "nets": [net]}, "inputs": {}, "outputs": {},
                "requirements": [], "assumptions": []}
        pull = next((q for q, _ in c.on.get(net, []) if c.kind(q) == "resistor"
                     and c.net_range(c.other_net(q, net)) is not None
                     and not c.is_ground(c.other_net(q, net))), None)
        cap = next((q for q, _ in c.on.get(net, []) if c.kind(q) == "capacitor"
                    and c.is_ground(c.other_net(q, net))), None)
        if not pull or not cap:
            cases.append(base | {"unverified": f"{net}: needs a pull-up and a capacitor to ground "
                                               f"(found {pull and pull['ref']}, {cap and cap['ref']})"})
            continue
        rail = c.other_net(pull, net)
        rng = c.net_range(rail)
        tr, tr_src = c.rail_rise()
        base["subgraph"] = {"parts": [pull["ref"], cap["ref"], p["ref"]], "nets": [rail, net]}
        others = [q["ref"] for q, _ in c.on.get(net, []) if q not in (p, pull, cap)]
        inputs = {"vdd": rng.spec(), "r": _res(c, pull), "c": _cap(c, cap, rng.nom),
                  "tr": _fixed(tr, "s", tr_src, review="assumed" in tr_src),
                  "k_ih": _fixed(en["vih_frac"], "x", en["source"]),
                  "v_il": _fixed(en["vil_v"], "V", en["source"]),
                  "t_max": _fixed(en["t_release_max_s"] - en.get("t_hold_s", 0.0), "s",
                                  en["source"] + f" (less tH {en.get('t_hold_s', 0) * 1e3:g} ms)", review=True),
                  "t_su": _fixed(en.get("t_setup_s", 0.0), "s", en["source"])}
        ramp = "tau * ln(tau * (exp(tr / tau) - 1) / ((1 - {k}) * tr))"
        outputs = {
            "tau": {"expr": "r * c", "unit": "s", "what": "RC time constant"},
            "t_on": {"expr": ramp.format(k="v_il / vdd"), "unit": "s",
                     "what": f"{net} leaves reset (crosses {en['vil_v']:g} V) after power is applied"},
            "t_high": {"expr": ramp.format(k="k_ih"), "unit": "s",
                       "what": f"{net} reaches VIH ({en['vih_frac']:g} x VDD): strapping pins are read"},
            "setup_margin": {"expr": "t_on - tr - t_su", "unit": "s",
                             "what": "time between the rail settling and the chip leaving reset"},
            "boot_margin": {"expr": "t_max - t_high", "unit": "s",
                            "what": "time to spare before the programmer lets go of the boot pin"},
        }
        reqs = [
            {"id": f"{cid}.after_rail", "output": "setup_margin", "min": 0.0,
             "text": f"{p['ref']} leaves reset only after {rail} has settled", "source": en["source"],
             "measure": {"net": net, "quantity": "t_on",
                         "how": f"scope {rail} ({_tp(c, rail)}) and {net} at power-up: time to {en['vil_v']:g} V"}},
            {"id": f"{cid}.boot_window", "output": "boot_margin", "min": 0.0,
             "text": f"{net} high before the programmer releases the boot pin", "source": en["source"],
             "measure": {"net": net, "quantity": "t_high",
                         "how": f"scope {net} while the programmer resets the board "
                                "(or press reset): time from release to VIH"}},
        ]
        cases.append(base | {
            "inputs": inputs, "outputs": outputs, "requirements": reqs,
            "assumptions": [f"{rail} ramps linearly from 0 in tr, then holds; the pull-up charges the capacitor from it",
                            "the enable pin draws no current; anything else on the net ("
                            + (", ".join(others) or "nothing") + ") is off",
                            "the crossing is after the ramp ends (true while tau >> tr; checked by SPICE)"],
            "models": [{"name": "RC", "kind": "ideal", "source": "SPICE R, C and PWL source", "revision": "-",
                        "license": "-", "pin_order": "-", "valid": {}}],
            "spice": {
                "circuit": "Vdd vdd 0 PWL(0 0 {tr} {vdd})\nR1 vdd en {r}\nC1 en 0 {c} IC=0",
                "params": {"v_ih": "k_ih * vdd", "t_stop": "6 * tau + tr", "t_step": "tau / 200"},
                "analysis": ["tran {t_step} {t_stop} uic"],
                "measures": [{"name": "t_on", "line": "meas tran res_t_on WHEN v(en)={v_il} RISE=1", "compare": "t_on"},
                             {"name": "t_high", "line": "meas tran res_t_high WHEN v(en)={v_ih} RISE=1",
                              "compare": "t_high"}],
                "plot": {"vectors": ["v(vdd)", "v(en)"], "x": "time (s)", "y": "V", "title": f"{net} at power-up"},
            },
        })
    return cases


# ------------------------------------------------------------------------------------------------
def droop(c: Circuit) -> list[dict]:
    cases = []
    pulses = list(c.sim.get("pulses") or [])
    for p in c.parts:
        pl = c.simdata(p).get("pulse")
        if pl and not any(x.get("part") == p["ref"] for x in pulses):
            vin_pad = next(iter(c.pads_of_type(p, "power_in")), None)
            if vin_pad:
                pulses.append({"part": p["ref"], "net": c.net_of(p, vin_pad), **pl})
    for pl in pulses:
        net, ref = pl["net"], pl.get("part", "load")
        cid = f"droop.{net}.{ref}"
        base = {"id": cid, "block": "droop", "title": f"{net} under {ref}'s current pulse",
                "subgraph": {"parts": [ref], "nets": [net]}, "inputs": {}, "outputs": {}, "requirements": [],
                "assumptions": []}
        reg = c.regulator_of(net)
        if not reg or c.kind(reg[0]) != "ldo":
            cases.append(base | {"unverified": f"{net} is not fed by a linear regulator with data here: "
                                               "switching regulators need a vendor model"})
            continue
        r, rpad = reg
        data = c.simdata(r)
        i_pk = float(pl["peak_a"])
        vin_pad = next(iter(c.pads_of_type(r, "power_in")))
        vin_net = c.net_of(r, vin_pad)
        vin = c.net_range(vin_net, current=i_pk)
        vset = c.regulator_range(r, rpad)
        vdo = _dropout(data, i_pk)
        r_lr, lr_src, lr_review = _load_reg_ohm(data, vset.nom if vset else 0)
        cu, cu_src, cu_known = c.copper(net, r["ref"], ref)
        tr = (data.get("transient") or {})
        load_part = c.by_ref.get(ref)
        vdd = (c.simdata(load_part).get("vdd_v") if load_part else None) or pl.get("vdd_min_v") and [pl["vdd_min_v"]]
        need_src = (c.simdata(load_part).get("vdd_source") if load_part else None) or pl.get("source", "")
        if None in (vin, vset, vdo) or not vdd:
            cases.append(base | {"unverified": f"missing data: {', '.join(n for n, v in (('input range', vin), ('output accuracy', vset), ('dropout', vdo), (ref + ' minimum supply', vdd)) if not v)}"})
            continue
        caps = [q for q, _ in c.on.get(net, []) if c.kind(q) == "capacitor" and c.is_ground(c.other_net(q, net))]
        c_tot = sum(c.value(q) or 0 for q in caps)
        base["subgraph"] = {"parts": [r["ref"], ref] + [q["ref"] for q in caps], "nets": [vin_net, net]}
        inputs = {
            "vin": vin.spec(), "vset": vset.spec(),
            "vdo": _fixed(vdo, "V", f"maximum dropout at {i_pk:g} A: {data['dropout_max']['source']}",
                          review=bool(data["dropout_max"].get("review"))),
            "r_lr": _fixed(r_lr, "ohm", lr_src, review=lr_review),
            "r_cu": _fixed(cu, "ohm", cu_src, review=not cu_known),
            "i_pk": _fixed(i_pk, "A", pl.get("source", "design sim.pulses")),
            "vdd_min": _fixed(vdd[0], "V", need_src),
            "c_out": _fixed(c_tot or 1e-6, "F", "sum of the rail's capacitors to ground (" +
                            ", ".join(q["ref"] for q in caps) + "); only used by SPICE"),
            "t_w": _fixed(float(pl.get("width_s", 1e-3)), "s", pl.get("source", "assumed 1 ms burst"), review=True),
        }
        outputs = {
            "v_static": {"expr": "min(vset, vin - vdo) - (r_lr + r_cu) * i_pk", "unit": "V",
                         "what": f"{net} during the pulse once the regulator has caught up"},
            "vin_needed": {"expr": "vdd_min + (r_lr + r_cu) * i_pk + vdo", "unit": "V",
                           "what": f"lowest {vin_net} that keeps {ref} in spec during the pulse"},
        }
        reqs = [{"id": f"{cid}.static", "output": "v_static", "min": vdd[0],
                 "text": f"{net} stays above {ref}'s minimum supply during the pulse (DC part)", "source": need_src,
                 "measure": {"net": net, "how": f"scope {_tp(c, net)} during a Wi-Fi/radio burst at the lowest {vin_net}"}}]
        if tr.get("undershoot_v_per_a"):
            inputs["k_tr"] = _fixed(tr["undershoot_v_per_a"], "V/A", tr["source"], review=bool(tr.get("review")))
            outputs["v_min"] = {"expr": "v_static - k_tr * i_pk", "unit": "V",
                                "what": f"{net} at the bottom of the load step (datasheet transient)"}
            outputs["vin_needed"]["expr"] = "vdd_min + (r_lr + r_cu) * i_pk + vdo + k_tr * i_pk"
            reqs.append({"id": f"{cid}.transient", "output": "v_min", "min": vdd[0],
                         "text": f"{net} stays above {ref}'s minimum at the bottom of the step", "source": tr["source"],
                         "measure": {"net": net, "how": f"scope {_tp(c, net)}, AC-coupled, trigger on the burst"}})
        else:
            reqs.append({"id": f"{cid}.transient", "output": "v_static", "min": vdd[0],
                         "text": f"{net} at the bottom of the load step", "source": "",
                         "unverified": f"no load-transient data for {r.get('mpn')}: the regulator's loop response "
                                       "is not modelled"})
        assumptions = [
            f"worst case: the step goes from no load straight to {i_pk:g} A",
            f"{vin_net} is taken at its lowest with the pulse current through the power path",
            "the regulator is behavioural (no loop dynamics); its undershoot is added from the datasheet's "
            "load-transient graph, scaled linearly with the step",
        ]
        if not cu_known:
            assumptions.append("copper between the regulator and the load is not included (routed-resistance report)")
        cases.append(base | {
            "inputs": inputs, "outputs": outputs, "requirements": reqs, "assumptions": assumptions,
            "models": [{"name": f"LDO_{r.get('mpn')}", "kind": "behavioural",
                        "source": "AutoEDA behavioural regulator (see the ldo case); capacitors ideal with 5 mOhm ESR",
                        "revision": "1", "license": "AutoEDA (generated)", "pin_order": "in out gnd", "valid": {}}],
            "spice": {
                "circuit": "Vin vin 0 {vin}\nRdo vin n1 {rdo}\nFdo n1 0 Vsense 1\n"
                           "Breg nreg 0 V = min({vset}, v(n1))\nVsense nreg nx 0\nRlr nx nc {r_lr_s}\n"
                           "Rcu nc out {r_cu_s}\nCout out ce {c_out}\nResr ce 0 0.005\n"
                           "Iload out 0 PULSE(0 {i_pk} {t_on} 1u 1u {t_w} 1)",
                "params": {"rdo": "vdo / i_pk", "r_lr_s": "max(r_lr, 1e-6)", "r_cu_s": "max(r_cu, 1e-6)",
                           "t_on": "t_w / 4", "t_stop": "t_w * 1.5", "t_step": "t_w / 2000",
                           "t_from": "t_w / 4 + t_w / 10", "t_to": "t_w / 4 + t_w"},
                "analysis": ["tran {t_step} {t_stop}"],
                "measures": [{"name": "v_static", "line": "meas tran res_v_static MIN v(out) FROM={t_from} TO={t_to}",
                              "compare": "v_static"}],
                "plot": {"vectors": ["v(out)"], "x": "time (s)", "y": f"{net} (V)", "title": f"{net} pulse"},
            },
        })
    return cases


# ------------------------------------------------------------------------------------------------
def power_path(c: Circuit) -> list[dict]:
    cases = []
    for p in c.parts:
        if c.kind(p) != "charger":
            continue
        m, data = c.model(p) or {}, c.simdata(p)
        th = m.get("thermal") or {}
        bat_pad = th.get("battery_pin") or next(iter(c.pads_of_type(p, "power_out")), None)
        if not bat_pad:
            continue
        bat = c.net_of(p, bat_pad)
        chain, net, seen = [], bat, {bat}
        while True:
            nxt = [q for q, _ in c.on.get(net, []) if c.kind(q) == "resistor" and (c.value(q) or 0) <= 1.0
                   and c.other_net(q, net) not in seen]
            if len(nxt) != 1:
                break
            q = nxt[0]
            chain.append(q)
            net = c.other_net(q, net)
            seen.add(net)
        cid = f"power_path.{p['ref']}"
        base = {"id": cid, "block": "power_path", "title": f"{p['ref']} charge and battery path",
                "subgraph": {"parts": [p["ref"]] + [q["ref"] for q in chain], "nets": sorted(seen)},
                "inputs": {}, "outputs": {}, "requirements": [], "assumptions": []}
        rule = th.get("charge_a")
        vin_pad = next(iter(c.pads_of_type(p, "power_in")), None)
        vin = c.net_range(c.net_of(p, vin_pad)) if vin_pad else None
        vbat = c.net_range(bat)
        i_chg = None
        if p.get("charge_a"):
            i_chg = _fixed(p["charge_a"], "A", "charge_a given in the design")
        else:
            prog_pad = (rule or {}).get("prog_pin")
            if not prog_pad and data.get("iset_k"):
                prog_pad = next((pad for pad, pin in m.get("pins", {}).items() if pin.get("name") == "ISET"), None)
            prog_net = c.net_of(p, prog_pad) if prog_pad else None
            rset = next((q for q, _ in c.on.get(prog_net or "", []) if c.kind(q) == "resistor"), None)
            k = (data.get("iset_k") or {}).get("nom") or (rule or {}).get("k")
            if rset and k:
                rr = _res(c, rset)
                ktol = (data.get("iset_k") or {}).get("tol", 0.1)
                i_chg = {"nom": k / rr["nom"], "min": k * (1 - ktol) / rr["max"], "max": k * (1 + ktol) / rr["min"],
                         "unit": "A", "review": True,
                         "source": f"{k:g} / {rset['ref']} ({(data.get('iset_k') or {}).get('source') or 'part model thermal.charge_a'}); "
                                   f"+-{ktol * 100:g} % on the constant and the resistor's tolerance"}
        if not chain and not i_chg:
            continue
        if i_chg is None or vin is None or vbat is None:
            cases.append(base | {"unverified": f"{p['ref']}: charge current or voltages unknown"})
            continue
        sys_pad = next((pad for pad in c.pads_of_type(p, "power_out") if pad != bat_pad), None)
        sys_net = c.net_of(p, sys_pad) if sys_pad else None
        i_dis, dis_src = c.load(sys_net) if sys_net else (None, "")
        peak = next((x for x in (c.sim.get("pulses") or []) if x.get("net") == sys_net), None)
        if peak:
            i_dis, dis_src = float(peak["peak_a"]), peak.get("source", "design sim.pulses")
        ta, ta_src = c.ambient()
        inputs = {"vin": vin.spec(), "vbat": vbat.spec(), "i_chg": i_chg, "ta": _fixed(ta, "C", ta_src)}
        if i_dis is not None:
            inputs["i_dis"] = _fixed(i_dis, "A", f"{sys_net}: {dis_src}")
        outputs = {"p_chg": {"expr": "(vin - vbat) * i_chg", "unit": "W",
                             "what": f"{p['ref']} dissipation in constant-current charge"}}
        th_data = data.get("thermal") or {}
        if th_data.get("theta_ja_c_w"):
            inputs["theta"] = _fixed(th_data["theta_ja_c_w"], "C/W", th_data["source"])
            outputs["tj_chg"] = {"expr": "ta + p_chg * theta", "unit": "C",
                                 "what": f"{p['ref']} junction if nothing throttled it"}
            if th_data.get("treg_c"):
                inputs["treg"] = _fixed(th_data["treg_c"], "C", th_data["source"])
                outputs["i_chg_thermal"] = {"expr": "min(i_chg, (treg - ta) / theta / max(vin - vbat, 0.01))",
                                            "unit": "A", "what": "charge current the thermal regulation allows"}
        reqs, rsum_terms = [], []
        for q in chain:
            name = f"r_{q['ref'].lower()}"
            v = c.value(q) or 0.0
            p_max, j_max, rating_src = c.resistor_rating(q)
            if v == 0:
                jmax = c.lib.get("_packages", {}).get("jumper_ohm_max", 0.05)
                inputs[name] = {"nom": jmax / 2, "min": 0.0, "max": jmax, "unit": "ohm", "review": True,
                                "source": f"{q['ref']} 0-ohm link: " + c.lib.get("_packages", {}).get("source", "")}
                currents = ["i_chg"] + (["i_dis"] if i_dis is not None else [])
                outputs[f"i_{q['ref'].lower()}"] = {"expr": f"max({', '.join(currents)})" if len(currents) > 1
                                                    else currents[0], "unit": "A", "what": f"current through {q['ref']}"}
                if j_max:
                    reqs.append({"id": f"{cid}.{q['ref']}.current", "output": f"i_{q['ref'].lower()}", "max": j_max,
                                 "text": f"{q['ref']} carries the charge and battery current within its rating",
                                 "source": rating_src})
            else:
                inputs[name] = _res(c, q)
                currents = ["i_chg"] + (["i_dis"] if i_dis is not None else [])
                imax = f"max({', '.join(currents)})" if len(currents) > 1 else currents[0]
                outputs[f"p_{q['ref'].lower()}"] = {"expr": f"{imax} ** 2 * {name}", "unit": "W",
                                                    "what": f"{q['ref']} dissipation at the larger current"}
                if p_max:
                    reqs.append({"id": f"{cid}.{q['ref']}.power", "output": f"p_{q['ref'].lower()}", "max": p_max,
                                 "text": f"{q['ref']} dissipation within its rating", "source": rating_src})
            rsum_terms.append(name)
        if rsum_terms:
            rsum = " + ".join(rsum_terms)
            outputs["drop_chg"] = {"expr": f"i_chg * ({rsum})", "unit": "V",
                                   "what": "cell sits this much below the charger's regulation point at the end of CC"}
            if i_dis is not None:
                extra = ""
                if data.get("ron_bat_ohm"):
                    inputs["r_batfet"] = _fixed(data["ron_bat_ohm"], "ohm", data["ron_bat_source"])
                    extra = " + r_batfet"
                outputs["drop_dis"] = {"expr": f"i_dis * ({rsum}{extra})", "unit": "V",
                                       "what": f"cell to {sys_net} on battery"}
        cases.append(base | {
            "inputs": inputs, "outputs": outputs, "requirements": reqs,
            "assumptions": ["component resistance only; copper comes from the routed-resistance report",
                            "the charger is in constant current; thermal regulation will lower i_chg when the "
                            "junction reaches its regulation temperature (see i_chg_thermal)"],
            "models": [{"name": "hand calculation", "kind": "analytical", "source": "I x R, I^2 x R", "revision": "-",
                        "license": "-", "pin_order": "-", "valid": {}}],
        })
    return cases


GENERATORS = (led_branch, ldo, divider, enable_rc, droop, power_path)


def generate(c: Circuit) -> list[dict]:
    cases = []
    for g in GENERATORS:
        cases += g(c)
    cases += [dict(x) for x in (c.sim.get("cases") or [])]
    skip = set(c.sim.get("skip") or [])
    return [x for x in cases if x["id"] not in skip]


def gaps(c: Circuit) -> list[dict]:
    """What this run does not cover, with the bench check that would."""
    out = []
    kinds = {c.kind(p): p for p in c.parts}
    radios = [p for p in c.parts if (c.model(p) or {}).get("mechanical", {}).get("antenna")]
    for p in radios:
        out.append({"id": f"gap.radio.{p['ref']}", "what": f"{p['ref']} radio behaviour (antenna match, RF "
                    "current shape, coexistence) is not simulated; only its datasheet peak current is used",
                    "bench": "log RSSI and supply ripple during a long Wi-Fi transfer in the closed case"})
    if any(c.kind(p) in ("mcu", "mcu_module") for p in c.parts):
        out.append({"id": "gap.firmware", "what": "firmware behaviour (brown-out settings, sleep currents, boot "
                    "timing in software) is outside the simulation",
                    "bench": "measure sleep and active current with the release firmware"})
    for p in c.parts:
        if c.kind(p) in ("boost", "buck", "buck_boost", "buckboost"):
            out.append({"id": f"gap.switcher.{p['ref']}", "what": f"{p['ref']} {p.get('mpn')} switching regulator: "
                        "no vendor model here, so ripple, loop stability, start-up and load steps are unverified",
                        "bench": f"scope {p['ref']}'s output: ripple, start-up and a load step"})
    regs = [p for p in c.parts if c.kind(p) == "ldo"]
    for p in regs:
        out.append({"id": f"gap.transient.{p['ref']}", "what": f"{p['ref']} start-up, line steps and real load "
                    "transients: the behavioural model has no loop dynamics",
                    "bench": f"scope {p['ref']}'s output at power-up and under the largest load step"})
    usb = [n for n in c.on if n.upper() in ("USB_DP", "USB_DN", "USB_D+", "USB_D-")]
    if usb:
        out.append({"id": "gap.fast_signals", "what": "fast signals (USB data) and their return paths are judged at "
                    "layout level (impedance and reference-plane continuity), not simulated",
                    "bench": "USB enumeration on two hosts with a 1 m cable; eye pattern if a scope allows"})
    if any(c.kind(p) == "dac" for p in c.parts) or any(c.kind(p) == "amplifier" for p in c.parts):
        out.append({"id": "gap.audio", "what": "audio noise, distortion and pops are not simulated",
                    "bench": "noise floor and THD at the jack with earbuds; listen for pops at power-up and plug-in"})
    if any(c.kind(p) == "charger" for p in c.parts):
        out.append({"id": "gap.charging", "what": "charging profile, thermal throttling and cell behaviour are "
                    "estimated, not simulated",
                    "bench": "charge an empty cell: log current, cell voltage and charger temperature to termination"})
    out.append({"id": "gap.copper", "what": "routed copper resistance is not in these numbers unless sim.copper_ohm "
                "gives it (the routed-resistance report)", "bench": "measure drops on the high-current paths at full load"})
    out.append({"id": "gap.heating", "what": "board heating is a per-part estimate (thetaJA from JEDEC boards), not a "
                "thermal simulation", "bench": "IR picture of the closed product after 30 minutes at full load"})
    return out
