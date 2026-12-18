"""Firmware contract and electrical operating states.

    from autoeda import firmware
    r = firmware.run(Path("boards/x"), baseline=Path("boards/x/out/runs/<id>"))
    r["status"]        # "passed" | "failed" | "unverified"
    r["pin_map"]       # every controller pad: pin name, GPIO, type, net, firmware declaration
    r["firmware_map"]  # signal -> controller pin, the machine-readable map firmware builds against
    r["changes"]       # against the baseline: moved pins, protocol changes, binary compatibility
    r["handoff"]       # ordered initialization steps and bench checks, plus a Markdown rendering

`board` is a board folder, a run folder or a design.json. The contract is the optional
`design["firmware"]` block; docs/firmware.md describes it. Without it the pad map is still derived
and the result is unverified. Nothing is written unless `out` is given.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from autoeda.checks.intent import _Net
from autoeda import firmware_states as fs

SCHEMA = "autoeda.firmware/1"
CONTROLLER_KINDS = {"mcu", "mcu_module", "gpio_expander", "io_expander"}
TOP_KEYS = {"target", "source", "controllers", "signals", "buses", "rails", "modes", "straps", "shared",
            "reset_states", "tolerant", "capabilities", "expect", "programming", "board_id", "ignore", "note"}
SIGNAL_KEYS = {"function", "dir", "active", "idle", "pull", "pull_retained", "irq", "wake", "reset_state", "owner",
               "rail", "symbol", "retained", "note", "source"}
ENUMS = {"dir": {"in", "out", "bidir", "od", "analog", "peripheral"}, "active": {"high", "low"},
         "idle": {"high", "low", "z"}, "pull": {"up", "down", "none"}, "reset_state": {"high", "low", "z"},
         "irq": {"rising", "falling", "both", "low", "high", "none"}}
PROTOCOL_KEYS = ("function", "dir", "active", "idle", "pull", "irq", "wake", "reset_state")
POWER_TYPES = {"power_in", "power_out", "ground", "shield"}
LIMITS = [
    "Levels come from declarations and from resistors to rails of declared voltage. Nothing is simulated: "
    "input thresholds, leakage, diode and LED conduction, and IC quiescent current (unless given in loads_ua) "
    "are not modelled.",
    "A part counts as unpowered when every power_in pin of its model sits on a rail that is off; a part with one "
    "of several supplies off is not flagged.",
    "Wake capability, strap levels, reset states and power-off tolerance come from the contract or the pin model. "
    "Where neither gives them the result is unverified, not assumed.",
    "Each side uses its own project library. Models absent on either side use the installed library.",
    "A clean report is not bench evidence: measure the reset rails, sleep current and every wake source on hardware.",
]


def _design_file(path: Path) -> Path:
    p = Path(path)
    f = p / "design.json" if p.is_dir() else p
    if not f.is_file():
        raise FileNotFoundError(f"no design.json at {p}")
    return f


def _fitted(design: dict) -> dict:
    return {**design, "parts": [p for p in design.get("parts", []) if not p.get("dnp")]}


class _Find(list):
    def __call__(self, severity, check, message, refs=(), nets=(), source=None, action=None):
        f = {"severity": severity, "check": check, "message": message, "refs": sorted(set(refs)),
             "nets": sorted({x for x in nets if x})}
        if source:
            f["source"] = source
        if action:
            f["action"] = action
        if f not in self:
            self.append(f)


def controllers(net: _Net, fw: dict) -> list[str]:
    if fw.get("controllers"):
        return [r for r in fw["controllers"] if r in net.by_ref]
    return sorted(r for r, m in net.models.items() if m and m.get("kind") in CONTROLLER_KINDS)


def _validate(fw: dict, net: _Net, find) -> None:
    for k in sorted(set(fw) - TOP_KEYS):
        find("warning", "declaration", f"firmware.{k} is not a known field (known: {', '.join(sorted(TOP_KEYS))})")
    for name, sig in (fw.get("signals") or {}).items():
        if not isinstance(sig, dict):
            find("error", "declaration", f"firmware.signals.{name} is not an object")
            continue
        for k in sorted(set(sig) - SIGNAL_KEYS):
            find("warning", "declaration", f"firmware.signals.{name}.{k} is not a known field")
        for k, allowed in ENUMS.items():
            if k in sig and sig[k] not in allowed:
                find("error", "declaration", f"firmware.signals.{name}.{k} is {sig[k]!r}; use one of "
                     f"{', '.join(sorted(allowed))}")
        if name not in net.members:
            find("error", "signals", f"firmware.signals.{name}: no pad is on net {name}", nets=[name],
                 action="rename the declaration to the net it describes or wire the pin")
    for mode, m in (fw.get("modes") or {}).items():
        for net_name, lv in (m.get("levels") or {}).items():
            if lv not in fs.LEVELS:
                find("error", "declaration", f"firmware.modes.{mode}.levels.{net_name} is {lv!r}; use high, low or z")
            if net_name not in net.members:
                find("error", "declaration", f"firmware.modes.{mode}.levels names {net_name}, which is not a net")
        for rail in m.get("rails_off") or []:
            if rail not in net.members:
                find("error", "declaration", f"firmware.modes.{mode}.rails_off names {rail}, which is not a net")


def build_pin_map(st: fs.States, ctrl: list[str]) -> dict:
    n, out = st.n, {}
    buses = {}
    for bus, b in (st.fw.get("buses") or {}).items():
        for role, net_name in (b.get("nets") or {}).items():
            buses[net_name] = f"{bus}.{role}"
    for ref in ctrl:
        part, model = n.by_ref[ref], n.models.get(ref)
        pads = sorted(set(part.get("pads", {})) | set(part.get("no_connect", [])) | set((model or {}).get("pins", {})),
                      key=lambda p: (len(p), p))
        rows = []
        for pad in pads:
            mp = st.model_pin(ref, pad)
            gpio, aliases = fs.gpio_name(mp.get("name", ""))
            net_name = part.get("pads", {}).get(pad)
            sig = st.signals.get(net_name) or {}
            row = {"pad": pad, "pin": mp.get("name"), "gpio": gpio, "type": mp.get("type"), "net": net_name}
            if net_name in buses:
                row["bus"] = buses[net_name]
            for k in ("function", "dir", "active", "pull", "irq", "wake", "reset_state"):
                if k in sig:
                    row[k] = sig[k]
            if "strap" in str(mp.get("note", "")).lower():
                row["strap"] = mp["note"]
            rows.append(row)
        out[ref] = {"mpn": part.get("mpn"), "model": bool(model), "kind": (model or {}).get("kind"), "pads": rows}
    return out


def _is_signal_pad(st: fs.States, row: dict) -> bool:
    return bool(row["net"]) and row["type"] not in POWER_TYPES and not st.is_rail(row["net"])


def build_firmware_map(st: fs.States, pin_map: dict) -> dict:
    out = {}
    for ref, c in pin_map.items():
        for row in c["pads"]:
            if not _is_signal_pad(st, row):
                continue
            net_name = row["net"]
            entry = {"controller": ref, "pad": row["pad"], "pin": row["pin"], "gpio": row["gpio"]}
            sig = st.signals.get(net_name) or {}
            if sig.get("symbol"):
                entry["symbol"] = sig["symbol"]
            if row.get("bus"):
                entry["bus"] = row["bus"]
            if net_name in out:
                prev = out[net_name]
                prev.setdefault("also", []).append(entry)
                continue
            out[net_name] = entry
    return out


def _check_signals(st: fs.States, pin_map: dict, fmap: dict, find) -> dict:
    declared = set(st.signals)
    bus_nets = {x for b in (st.fw.get("buses") or {}).values() for x in (b.get("nets") or {}).values()}
    ignore = st.fw.get("ignore") or {}
    undeclared = []
    for net_name, e in sorted(fmap.items()):
        if e.get("also"):
            where = ", ".join(f"{x['controller']}.{x['pin']}" for x in [e] + e["also"])
            find("warning", "signals", f"{net_name} reaches several controller pins ({where}); firmware must "
                 f"leave all but one as inputs", [e["controller"]], [net_name])
        if net_name not in declared and net_name not in bus_nets and net_name not in ignore:
            undeclared.append(net_name)
    for net_name, sig in st.signals.items():
        own = st.owner(net_name)
        if net_name in st.n.members and own is None:
            find("error", "signals", f"firmware.signals.{net_name} is not on a controller pin"
                 + (f" of owner {sig['owner']}" if sig.get("owner") else ""), nets=[net_name])
            continue
        if own is None:
            continue
        t = st.n.pin_type(*own)
        if sig.get("dir") in ("out", "od", "bidir") and t == "input":
            find("error", "signals", f"{net_name} is a firmware output but {own[0]}.{st._pname(*own)} is input-only "
                 f"in the pin model", [own[0]], [net_name], action="move the signal to an output-capable pin")
        drv = [(r, p) for r, p, k in st.drivers(net_name) if (r, p) != own and k == fs.PUSH]
        if sig.get("dir") == "out" and drv:
            find("error", "signals", f"{net_name}: firmware drives it and so does "
                 + ", ".join(f"{r}.{st._pname(r, p)}" for r, p in drv), [own[0]] + [r for r, _ in drv], [net_name])
        if sig.get("owner") and sig["owner"] not in st.controllers:
            find("warning", "signals", f"{net_name}: owner {sig['owner']} is not a controller", [sig["owner"]])
        if (st.n.models.get(own[0]) or {}).get("kind") in {"gpio_expander", "io_expander"} and sig.get("dir") == "out" \
                and not sig.get("retained"):
            find("warning", "signals", f"{net_name} comes from expander {own[0]}, which keeps its output across a "
                 f"controller reset or brownout", [own[0]], [net_name],
                 action="tie the expander reset to the controller reset, or declare retained: true once reviewed")
    if undeclared:
        find("unverified", "coverage", f"controller signals with no firmware declaration: {', '.join(undeclared)}",
             nets=undeclared, action="declare each in firmware.signals (or a bus, or firmware.ignore with a reason)")
    return {"declared": sorted(declared & set(fmap)), "undeclared": undeclared,
            "ignored": sorted(set(ignore) & set(fmap))}


def _check_buses(st: fs.States, find) -> list[dict]:
    out = []
    for bus, b in (st.fw.get("buses") or {}).items():
        proto, nets = b.get("protocol"), b.get("nets") or {}
        row = {"bus": bus, "protocol": proto, "speed_hz": b.get("speed_hz"), "nets": nets,
               "devices": [{"ref": d.get("ref"), "mpn": (st.n.by_ref.get(d.get("ref")) or {}).get("mpn"),
                            **{k: d[k] for k in ("address", "cs", "max_hz") if k in d}}
                           for d in b.get("devices") or []]}
        out.append(row)
        for role, net_name in nets.items():
            if net_name not in st.n.members:
                find("error", "buses", f"{bus}.{role}: net {net_name} does not exist", nets=[net_name])
            elif st.owner(net_name) is None:
                find("error", "buses", f"{bus}.{role}: {net_name} is not on a controller pin", nets=[net_name])
        if proto in ("i2c", "smbus"):
            for role in ("sda", "scl"):
                net_name = nets.get(role)
                if net_name in st.n.members and not [p for p in st.pulls(net_name) if p["dir"] == "up"]:
                    find("error" if b.get("pullups") != "internal" else "warning", "buses",
                         f"{bus}: {role.upper()} ({net_name}) has no pull-up resistor", nets=[net_name],
                         action=f"fit a pull-up on {net_name} sized for {b.get('speed_hz', 'the bus')} Hz")
            addrs = {}
            for d in b.get("devices") or []:
                if "address" in d:
                    addrs.setdefault(str(d["address"]).lower(), []).append(d.get("ref"))
            for a, refs in addrs.items():
                if len(refs) > 1:
                    find("error", "buses", f"{bus}: {', '.join(refs)} share address {a}", refs, nets.values())
        cs_seen = {}
        for d in b.get("devices") or []:
            ref = d.get("ref")
            if ref not in st.n.by_ref:
                find("error", "buses", f"{bus}: device {ref} is not on the board", [ref] if ref else [])
                continue
            on = set(st.n.by_ref[ref].get("pads", {}).values())
            if nets and not on & set(nets.values()):
                find("error", "buses", f"{bus}: {ref} has no pad on {', '.join(nets.values())}", [ref])
            if d.get("max_hz") and b.get("speed_hz") and b["speed_hz"] > d["max_hz"]:
                find("error", "buses", f"{bus} runs at {b['speed_hz']} Hz; {ref} is rated {d['max_hz']} Hz", [ref],
                     source=d.get("source"))
            if d.get("cs"):
                cs_seen.setdefault(d["cs"], []).append(ref)
                if d["cs"] not in on:
                    find("error", "buses", f"{bus}: {ref} select {d['cs']} does not reach {ref}", [ref], [d["cs"]])
                cs_sig = st.signals.get(d["cs"]) or {}
                if cs_sig.get("active", "low") == "low":
                    lv, why = st.level(d["cs"], "reset")
                    if lv != "high":
                        find("warning", "buses", f"{bus}: select {d['cs']} for {ref} is {lv or 'unknown'} at reset "
                             f"({why}), so {ref} may be selected before firmware runs", [ref], [d["cs"]],
                             action=f"fit a pull-up on {d['cs']}")
        for cs, refs in cs_seen.items():
            if len(refs) > 1:
                find("error", "buses", f"{bus}: {', '.join(refs)} share select {cs}", refs, [cs],
                     action="give each device its own select")
    return out


def _capability(st: fs.States):
    caps = st.fw.get("capabilities") or {}

    def look(ref, pad, mode):
        mp = st.model_pin(ref, pad)
        if isinstance(mp.get("wake"), list):
            return mode in mp["wake"]
        part = st.n.by_ref[ref]
        c = caps.get(ref) or caps.get(part.get("mpn", ""))
        if not c or mode not in (c.get("wake") or {}):
            return None
        allowed = c["wake"][mode]
        if allowed == "all":
            return True
        _, aliases = fs.gpio_name(mp.get("name", ""))
        names = {x.upper() for x in aliases} | {pad}
        return bool(names & {str(x).upper() for x in allowed})
    return look


def _check_expect(fmap: dict, fw: dict, find) -> list[dict]:
    exp = fw.get("expect") or {}
    rows = []
    if exp.get("target") and fw.get("target") and exp["target"] != fw["target"]:
        find("error", "expect", f"firmware target is {fw['target']!r}; the independent definition is for "
             f"{exp['target']!r}", source=exp.get("source"))
    for sig, want in (exp.get("pins") or {}).items():
        e = fmap.get(sig)
        if e is None:
            rows.append({"signal": sig, "expected": want, "actual": None, "match": False})
            find("error", "expect", f"firmware expects {sig} on {want}; no controller pin carries {sig}", nets=[sig],
                 source=exp.get("source"))
            continue
        ok = _matches(e, want)
        rows.append({"signal": sig, "expected": want, "actual": f"{e['controller']}.{e['pin']}", "match": ok})
        if not ok:
            find("error", "expect", f"firmware expects {sig} on {want}; the board has it on {e['controller']}."
                 f"{e['pin']} (pad {e['pad']})", [e["controller"]], [sig], exp.get("source"),
                 action="change the firmware pin definition or the netlist, then record which one is right")
    if exp.get("pins"):
        extra = sorted(set(fmap) - set(exp["pins"]) - set(fw.get("ignore") or {}))
        if extra:
            find("warning", "expect", f"board signals the firmware definition does not mention: {', '.join(extra)}",
                 nets=extra, source=exp.get("source"))
    return rows


def _matches(entry: dict, want) -> bool:
    w = str(want).strip().upper()
    if "." in w:
        ref, w = w.split(".", 1)
        if ref != entry["controller"].upper():
            return False
    names = {entry["pad"].upper(), *(a.upper() for a in fs.gpio_name(entry.get("pin") or "")[1])}
    if isinstance(entry.get("gpio"), int):
        g = entry["gpio"]
        names |= {str(g), f"GPIO{g}", f"IO{g}"}
    elif entry.get("gpio"):
        names.add(str(entry["gpio"]).upper())
    return w in names


def _check_programming(st: fs.States, find) -> dict | None:
    prog = st.fw.get("programming")
    if not prog:
        find("unverified", "programming", "no programming or recovery path is declared",
             action='declare firmware.programming {"interface", "pins", "boot", "reset", "enclosed"}')
        return None
    n, row = st.n, {"interface": prog.get("interface"), "access": {}}
    specs = [("pin", s) for s in prog.get("pins") or []] + [(k, prog[k]) for k in ("boot", "reset") if prog.get(k)]
    for role, spec in specs:
        try:
            pins = st.resolve(spec)
        except ValueError as e:
            find("error", "programming", f"programming {role}: {e}")
            continue
        for r, p in pins:
            net_name = n.net_of(r, p)
            if net_name is None:
                find("error", "programming", f"programming {role} {spec} is unconnected", [r])
                continue
            access = sorted({f"{x}.{q}" for x, q in n.members[net_name] if x != r and n.is_access(x, q)})
            sw = st.switches(net_name) if role in ("boot", "reset") else []
            row["access"][spec] = access + sw
            if not access and not sw:
                find("error", "programming", f"programming {role} {spec} ({net_name}) reaches no connector, test "
                     f"point or button", [r], [net_name], action=f"add a test pad or button on {net_name}")
    if prog.get("enclosed") is None:
        find("warning", "programming", "say whether flashing and recovery work with the enclosure closed "
             "(programming.enclosed)")
    return row


# ---- baseline comparison ------------------------------------------------------------------
def compare(cur: dict, base: dict, find) -> dict:
    """Pin and protocol changes between two analysed designs."""
    pins, signals, protocol, contention = [], [], [], []
    st, bst = cur["states"], base["states"]
    for ref, c in cur["pin_map"].items():
        b = base["pin_map"].get(ref)
        if b is None:
            protocol.append({"what": f"controller {ref} added", "impact": "incompatible"})
            continue
        if b["mpn"] != c["mpn"]:
            protocol.append({"what": f"controller {ref} {b['mpn']} -> {c['mpn']}", "impact": "incompatible"})
        bpads = {r["pad"]: r for r in b["pads"]}
        for row in c["pads"]:
            old = bpads.get(row["pad"])
            was, now = (old or {}).get("net"), row["net"]
            if was == now:
                continue
            kind = "moved"
            if was and now and _members(bst, was, ref) == _members(st, now, ref):
                kind = "renamed"
            pins.append({"controller": ref, "pad": row["pad"], "pin": row["pin"], "before": was, "after": now,
                         "kind": kind, "impact": "none" if kind == "renamed" else "incompatible"})
            if was and _was_output(bst, base["fw"], was, ref, row["pad"]) and now:
                ext = [f"{r}.{st._pname(r, p)}" for r, p, k in st.drivers(now)
                       if r != ref and k in (fs.PUSH, fs.OD)]
                if ext:
                    contention.append({"controller": ref, "pad": row["pad"], "before": was, "after": now,
                                       "drivers": ext})
    for ref in base["pin_map"]:
        if ref not in cur["pin_map"]:
            protocol.append({"what": f"controller {ref} removed", "impact": "incompatible"})
    before_of = {p["after"]: p["before"] for p in pins if p["kind"] == "renamed"}
    loc = lambda e: e and f"{e['controller']}.{e['pin']}"  # noqa: E731
    for sig in sorted(set(cur["firmware_map"]) | (set(base["firmware_map"]) - set(before_of.values()))):
        a, b = base["firmware_map"].get(before_of.get(sig, sig)), cur["firmware_map"].get(sig)
        if a and b and loc(a) == loc(b):
            continue
        signals.append({"signal": sig, "before": loc(a), "after": loc(b),
                        "kind": "added" if not a else "removed" if not b else "moved"})
    cf, bf = cur["fw"], base["fw"]
    if cf.get("target") != bf.get("target"):
        protocol.append({"what": f"firmware target {bf.get('target')!r} -> {cf.get('target')!r}", "impact": "info"})
    for sig in sorted(set(cf.get("signals") or {}) & set(bf.get("signals") or {})):
        a, b = bf["signals"][sig], cf["signals"][sig]
        for k in PROTOCOL_KEYS:
            if a.get(k) != b.get(k):
                protocol.append({"what": f"{sig}.{k} {a.get(k)!r} -> {b.get(k)!r}", "impact": "update"})
    cb, bb = cf.get("buses") or {}, bf.get("buses") or {}
    for bus in sorted(set(cb) | set(bb)):
        a, b = bb.get(bus), cb.get(bus)
        if not a or not b:
            protocol.append({"what": f"bus {bus} {'added' if b else 'removed'}", "impact": "update"})
            continue
        for k in ("protocol", "speed_hz", "mode", "nets"):
            if a.get(k) != b.get(k):
                protocol.append({"what": f"{bus}.{k} {a.get(k)!r} -> {b.get(k)!r}", "impact": "update"})
        da = {d.get("ref"): d for d in a.get("devices") or []}
        db = {d.get("ref"): d for d in b.get("devices") or []}
        for ref in sorted(set(da) | set(db)):
            if ref not in da or ref not in db:
                protocol.append({"what": f"{bus}: device {ref} {'added' if ref in db else 'removed'}",
                                 "impact": "update"})
            elif {k: v for k, v in da[ref].items() if k != "source"} != {k: v for k, v in db[ref].items() if k != "source"}:
                protocol.append({"what": f"{bus}: device {ref} {da[ref]} -> {db[ref]}", "impact": "update"})
    # parts touching controller signal nets: a new peripheral or MPN behind an unchanged pin
    cn, bn = st.n, bst.n
    sig_nets = set(cur["firmware_map"])
    for ref in sorted({r for net_name in sig_nets for r, _ in cn.members.get(net_name, [])} - set(cur["pin_map"])):
        p, q = cn.by_ref[ref], bn.by_ref.get(ref)
        if not (cn.models.get(ref) or bn.models.get(ref)):
            continue
        if q is None or q.get("dnp"):
            protocol.append({"what": f"{ref} ({p.get('mpn')}) added on controller signals", "impact": "update"})
        elif q.get("mpn") != p.get("mpn"):
            protocol.append({"what": f"{ref} {q.get('mpn')} -> {p.get('mpn')} on controller signals",
                             "impact": "check"})
    # Include a shared peripheral behind a buffer even if no controller pad moves.
    from autoeda.compare import shared_device_changes
    changes = shared_device_changes(bn.design, cn.design, set(cur["pin_map"]) | set(base["pin_map"]))
    for change in changes:
        protocol.append({"what": change["item"], "nets": change["nets"], "impact": "check"})
    incompatible = [x for x in pins + protocol if x.get("impact") == "incompatible"] + \
        [s for s in signals if s["kind"] == "moved"]
    updates = [x for x in protocol if x["impact"] in ("update", "check")]
    for c in contention:
        find("error" if cf.get("target") == bf.get("target") else "warning", "changes",
             f"{c['controller']} pad {c['pad']} was output {c['before']} and is now {c['after']}, driven by "
             f"{', '.join(c['drivers'])}: the previous firmware would fight it", [c["controller"]], [c["after"]],
             action="flash the new firmware before connecting that driver, or keep the pad as an input by default")
    if incompatible or updates:
        what = (f"{len(incompatible)} pin-map change(s)" if incompatible else "no pin-map change") + \
            (f" and {len(updates)} protocol change(s)" if updates else "")
        if not cf.get("target") or not bf.get("target"):
            find("unverified", "changes", f"{what} against the baseline, and no firmware target to tie them to",
                 action="set firmware.target in both designs")
        elif cf.get("target") == bf.get("target"):
            find("error", "changes", f"{what} against the baseline, but firmware target {cf['target']!r} is "
                 "unchanged: the old binary does not fit this board", action="bump firmware.target and update the "
                 "firmware pin definitions")
        else:
            find("warning", "changes", f"{what}; firmware target {bf['target']!r} -> {cf['target']!r}")
        if not incompatible and updates:
            find("warning", "changes", "no pin moved, but protocol behaviour changed; firmware still needs review",
                 action="review: " + "; ".join(u["what"] for u in updates[:4]))
        if (cf.get("board_id") or None) == (bf.get("board_id") or None):
            find("warning", "changes", "firmware cannot tell this board from the baseline: board_id is "
                 f"{'unchanged' if cf.get('board_id') else 'not declared'} (an unchanged bus address is no ID)",
                 action="add or change an ID strap, EEPROM or ADC divider and declare it in firmware.board_id")
    return {"pins": pins, "signals": signals, "protocol": protocol, "contention": contention,
            "binary_compatible": False if incompatible or contention else
            True if cf and bf and not updates and not signals else None}


def _members(st: fs.States, net_name: str, ctrl: str) -> set:
    return {(r, p) for r, p in st.n.members.get(net_name, []) if r != ctrl}


def _was_output(st: fs.States, fw: dict, net_name: str, ref: str, pad: str) -> bool:
    sig = (fw.get("signals") or {}).get(net_name)
    if sig and sig.get("dir"):
        return sig["dir"] in ("out", "bidir")
    others = [(r, p, k) for r, p, k in st.drivers(net_name) if r != ref]
    receivers = [(r, p) for r, p in st.n.members.get(net_name, []) if r != ref
                 and st.n.pin_type(r, p) == "input"]
    return not others and bool(receivers)


# ---- handoff ------------------------------------------------------------------------------
def handoff(r: dict) -> dict:
    st, fw = r["states"], r["fw"]
    init, bench = [], []
    for row in r["rails_at_reset"]:
        init.append({"phase": "reset", "step": f"{row['rail']} is {row['state']} before firmware runs "
                     f"({row.get('why')})"})
    for row in r["straps"]:
        if row.get("net"):
            init.append({"phase": "reset", "step": f"strap {row['pin']} on {row['net']}: {row.get('level')} "
                         f"({row.get('why')}), boot needs {row.get('boot') or 'undeclared'}"})
    outs = [(k, s) for k, s in st.signals.items() if s.get("dir") in ("out", "od")]
    for k, s in sorted(outs):
        lv = s.get("idle") or fs.inactive(s.get("active"))
        if lv:
            init.append({"phase": "init", "step": f"write {lv} to {s.get('symbol') or k} before making it an output"})
    for rail, spec in sorted(st.rails.items(), key=lambda kv: (kv[1].get("order", 99), kv[0])):
        if spec.get("enable"):
            settle = f", wait {spec['settle_ms']} ms" if spec.get("settle_ms") else ""
            init.append({"phase": "init", "step": f"set {spec['enable']} {spec.get('active', 'high')} to power "
                         f"{rail}{settle}"})
    for k, s in sorted(st.signals.items()):
        if s.get("pull") in ("up", "down"):
            init.append({"phase": "init", "step": f"enable internal pull-{s['pull']} on {s.get('symbol') or k}"})
    for b in r["buses"]:
        devs = ", ".join(f"{d['ref']}" + (f"@{d['address']}" if "address" in d else "")
                         + (f" cs={d['cs']}" if "cs" in d else "") for d in b["devices"])
        nets = " ".join(f"{role}={net_name}" for role, net_name in b["nets"].items())
        init.append({"phase": "init", "step": f"start {b['bus']} ({b['protocol']}"
                     + (f", {b['speed_hz']} Hz" if b.get("speed_hz") else "") + f") on {nets}; devices {devs}"})
    for k, s in sorted(st.signals.items()):
        if s.get("irq") and s["irq"] != "none":
            init.append({"phase": "init", "step": f"attach a {s['irq']} interrupt to {s.get('symbol') or k}"})
    for mode, m in st.modes.items():
        if mode == "reset":
            continue
        cur = r["states_by_mode"].get(mode, {})
        for net_name, lv in sorted((m.get("levels") or {}).items()):
            init.append({"phase": mode, "step": f"set {net_name} {lv}"})
        for rail in sorted(cur.get("rails_off", {})):
            init.append({"phase": mode, "step": f"{rail} off ({cur['rails_off'][rail]})"})
        wakes = sorted(set(m.get("wake") or []) | {k for k, s in st.signals.items() if mode in (s.get("wake") or [])})
        if wakes:
            init.append({"phase": mode, "step": f"arm wake on {', '.join(wakes)}"})
        if cur.get("budget_ua") is not None or cur.get("total_ua"):
            bench.append(f"{mode}: measure supply current; model predicts {cur.get('total_ua', 0)} µA of bias and "
                         f"declared loads" + (f" (budget {cur['budget_ua']} µA)" if cur.get("budget_ua") is not None
                                              else "") + (", excluding " + ", ".join(cur['unknown'][:4])
                                                          if cur.get("unknown") else ""))
        for w in wakes:
            bench.append(f"{mode}: wake the board from {w} ten times; record any missed or spurious wake")
    for row in r["rails_at_reset"]:
        if row.get("enable"):
            bench.append(f"hold the controller in reset and measure {row['rail']}: expect {row['state']}")
    for row in r["straps"]:
        if row.get("net"):
            bench.append(f"scope {row['net']} through reset release: expect {row.get('boot') or row.get('level')}")
    for row in r["drivers"]:
        if row.get("covered_by"):
            bench.append(f"scope {row['net']} while switching between its drivers ({row['covered_by']}); no overlap")
    if r.get("programming"):
        p = r["programming"]
        bench.append(f"first flash over {p.get('interface')} and a forced recovery"
                     + (" with the enclosure closed" if fw.get("programming", {}).get("enclosed") else ""))
    if r.get("changes"):
        for s in r["changes"]["signals"]:
            if s["kind"] == "moved":
                bench.append(f"toggle {s['signal']} from firmware and confirm it at {s['after']} (was {s['before']})")
    md = ["# Firmware handoff", ""]
    if fw.get("target"):
        md.append(f"Target: `{fw['target']}`  ")
    md.append(f"Status: **{r['status']}**")
    phases = []
    for s in init:
        if s["phase"] not in phases:
            phases.append(s["phase"])
    titles = {"reset": "Before firmware runs", "init": "Initialization order"}
    for ph in phases:
        md += ["", f"## {titles.get(ph, 'Before ' + ph)}", ""]
        md += [f"{i}. {s['step']}" for i, s in enumerate((x for x in init if x["phase"] == ph), 1)]
    if bench:
        md += ["", "## Bench checks", ""] + [f"- [ ] {b}" for b in bench]
    open_items = [f for f in r["findings"] if f["severity"] in ("error", "unverified")]
    if open_items:
        md += ["", "## Open items", ""] + [f"- **{f['severity']}** {f['message']}" for f in open_items]
    return {"init": init, "bench": bench, "markdown": "\n".join(md) + "\n"}


def pins_header(fmap: dict, fw: dict) -> str:
    def comment(raw):
        return re.sub(r"[^a-zA-Z0-9_. +:/-]", "_", str(raw))

    seen = set()
    lines = ["/* Generated by autoeda.firmware from design.json; edit the design, not this file. */"]
    if fw.get("target"):
        lines.append(f"/* firmware target: {comment(fw['target'])} */")
    for net_name, e in sorted(fmap.items()):
        sym = e.get("symbol") or "PIN_" + re.sub(r"[^A-Z0-9]+", "_", net_name.upper()).strip("_")
        if not isinstance(sym, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", sym) or sym in seen:
            raise ValueError(f"Invalid or duplicate pin symbol for {net_name}. Set firmware.signals.<net>.symbol")
        seen.add(sym)
        e = {k: comment(v) if isinstance(v, str) else v for k, v in e.items()}
        if e["gpio"] is not None:
            lines.append(f"#define {sym} {e['gpio']}  /* {e['controller']} pad {e['pad']} {e['pin']} */")
        else:
            lines.append(f"/* {sym}: {e['controller']} pad {e['pad']} {e['pin']} */")
    return "\n".join(lines) + "\n"


# ---- entry point --------------------------------------------------------------------------
def analyse(design: dict) -> dict:
    """All checks on one design (no baseline). Internal objects are kept under `states`/`fw`."""
    find = _Find()
    fw = design.get("firmware") or {}
    net = _Net(_fitted(design))
    _validate(fw, net, find)
    ctrl = controllers(net, fw)
    st = fs.States(net, fw, ctrl, find)
    if not ctrl:
        find("unverified", "coverage", "no controller found: declare firmware.controllers or add a pin model of "
             f"kind {', '.join(sorted(CONTROLLER_KINDS))}")
    for ref in ctrl:
        if not net.models.get(ref):
            find("unverified", "coverage", f"controller {ref} has no pin model, so pins, types and straps are "
                 "unknown", [ref], action="add a pin model under autoeda/library/models")
    if not fw:
        find("unverified", "coverage", "design.json has no firmware block; the pad map is derived but nothing "
             "about modes, wake, straps or firmware expectations is checked", action="add design['firmware']")
    pin_map = build_pin_map(st, ctrl)
    fmap = build_firmware_map(st, pin_map)
    cover = _check_signals(st, pin_map, fmap, find)
    r = {"fw": fw, "states": st, "pin_map": pin_map, "firmware_map": fmap}
    r["buses"] = _check_buses(st, find)
    r["rails_at_reset"] = fs.rails_at_reset(st)
    r["straps"] = fs.straps(st)
    r["drivers"] = fs.shared_drivers(st)
    r["wake"] = fs.wake_and_irq(st, _capability(st))
    r["states_by_mode"] = fs.currents(st)
    r["back_power"] = fs.back_power(st)
    r["expect"] = _check_expect(fmap, fw, find)
    r["programming"] = _check_programming(st, find) if fw else None
    gaps = []
    if fw and not fw.get("modes"):
        gaps.append("modes: only reset is analysed; declare sleep/off modes with rails_off, levels and budget_ua")
    if fw and not fw.get("expect"):
        gaps.append("expect: no independent firmware pin definition to compare against")
    if fw and not fw.get("rails"):
        gaps.append("rails: no switched rails declared, so enable defaults and power-off injection are not checked")
    if fw and not fw.get("target"):
        gaps.append("target: no firmware target, so revisions cannot be tied to a binary")
    for g in gaps:
        find("warning", "coverage", g)
    r["coverage"] = {**cover, "controllers": ctrl, "gaps": gaps,
                     "checked": ["pin_map", "signals", "buses", "rails_at_reset", "straps", "drivers", "wake",
                                 "currents", "back_power", "expect", "programming"]}
    r["findings"] = find
    return r


def run(board: Path, *, baseline: Path | None = None, out: Path | None = None) -> dict:
    """Analyse `board` (board folder, run folder or design.json), compare with `baseline` if given.
    Returns a JSON-ready report. With `out`, also writes report.json, pinmap.json, pins.h and handoff.md."""
    path = _design_file(board)
    design = json.loads(path.read_text(encoding="utf-8"))
    from autoeda.project_library import scope
    with scope(path.parent):
        r = analyse(design)
    find = r["findings"]
    r["changes"] = None
    base_path = None
    if baseline is not None:
        base_path = _design_file(baseline)
        with scope(base_path.parent):
            base = analyse(json.loads(base_path.read_text(encoding="utf-8")))
        r["changes"] = compare(r, base, find)
    order = {"error": 0, "unverified": 1, "warning": 2, "info": 3}
    findings = sorted(find, key=lambda f: order.get(f["severity"], 9))
    r["findings"] = findings
    counts = {k: sum(1 for f in findings if f["severity"] == k) for k in order}
    status = "failed" if counts["error"] else "unverified" if counts["unverified"] else "passed"
    r["status"] = status
    actions = []
    for f in findings:
        if f.get("action") and f["severity"] in ("error", "unverified") and f["action"] not in actions:
            actions.append(f["action"])
    r["handoff"] = handoff(r)
    fw = r["fw"]
    report = {
        "schema": SCHEMA, "status": status, "design": str(path), "baseline": str(base_path) if base_path else None,
        "target": fw.get("target"), "counts": counts, "findings": findings, "next_actions": actions,
        "pin_map": r["pin_map"], "firmware_map": r["firmware_map"], "buses": r["buses"],
        "rails_at_reset": r["rails_at_reset"], "straps": r["straps"], "drivers": r["drivers"], "wake": r["wake"],
        "modes": r["states_by_mode"], "back_power": r["back_power"], "expect": r["expect"],
        "programming": r["programming"], "changes": r["changes"], "coverage": r["coverage"],
        "handoff": r["handoff"], "pins_h": pins_header(r["firmware_map"], fw), "limits": LIMITS,
    }
    if out is not None:
        out = Path(out)
        out.mkdir(parents=True, exist_ok=True)
        (out / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        (out / "pinmap.json").write_text(json.dumps({"schema": SCHEMA, "target": fw.get("target"),
                                                     "signals": r["firmware_map"]}, indent=2) + "\n", encoding="utf-8")
        (out / "pins.h").write_text(report["pins_h"], encoding="utf-8")
        (out / "handoff.md").write_text(report["handoff"]["markdown"], encoding="utf-8")
    return report


if __name__ == "__main__":  # pragma: no cover - convenience only; the CLI owns the real command
    import sys
    rep = run(Path(sys.argv[1]), baseline=Path(sys.argv[2]) if len(sys.argv) > 2 else None)
    print(json.dumps({k: rep[k] for k in ("status", "counts", "findings", "next_actions")}, indent=2))
    sys.exit({"passed": 0, "failed": 1, "unverified": 2}[rep["status"]])
