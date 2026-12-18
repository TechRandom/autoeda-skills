"""Electrical operating states for the firmware contract (see autoeda/firmware.py, docs/firmware.md).

Every check here reads the fitted netlist, the part pin models and the declarations in
`design["firmware"]`. Nothing is simulated: a level is either declared, held by a resistor to a
rail of known voltage, or unknown, and an unknown that matters is reported, never assumed.
"""

from __future__ import annotations

import re

from autoeda.checks.design_check import _kind
from autoeda.parts.units import parse

LEVELS = ("high", "low", "z")
PUSH, OD, MAYBE = "push", "od", "maybe"
HI_Z_TYPES = {"input", "analog", "nc"}
# parts whose bidirectional pins pass a signal through rather than drive it
PASS_KINDS = {"connector", "esd", "analog_switch", "usb_switch", "level_shifter", "ferrite"}


def ohms(part: dict) -> float | None:
    try:
        return parse(str(part.get("value", "")) + "Ω", "Ω")
    except (ValueError, TypeError):
        return None


def inactive(active: str | None) -> str | None:
    return {"high": "low", "low": "high"}.get(active or "")


class States:
    """Netlist, declarations and the per-mode level and rail model."""

    def __init__(self, net, fw: dict, controllers: list[str], find):
        self.n, self.fw, self.controllers, self.find = net, fw, controllers, find
        self.signals: dict = fw.get("signals") or {}
        self.rails: dict = fw.get("rails") or {}
        self.modes: dict = {"reset": {}} | (fw.get("modes") or {})
        self.modes["reset"] = {"note": "reset release until firmware configures its pins"} | self.modes["reset"]
        self.reset_states = {}
        for spec, lv in (fw.get("reset_states") or {}).items():
            try:
                for rp in self.resolve(spec):
                    self.reset_states[rp] = lv
            except ValueError as e:
                find("error", "declaration", f"reset_states: {e}")
        self.tolerant, self.tolerant_refs = set(), set()
        for spec in fw.get("tolerant") or []:
            if isinstance(spec, str) and "." not in spec:
                self.tolerant_refs.add(spec)
                continue
            try:
                self.tolerant |= set(self.resolve(spec))
            except ValueError as e:
                find("error", "declaration", f"tolerant: {e}")
        self._rails_off: dict[str, dict[str, str]] = {}

    # ---- netlist helpers ---------------------------------------------------------------
    def resolve(self, spec) -> list[tuple[str, str]]:
        """REF.PAD, REF.NAME or REF.ALIAS ('U1.IO1' for a pin named 'TXD0/IO1')."""
        try:
            return self.n.resolve(spec)
        except ValueError:
            if not isinstance(spec, str) or "." not in spec:
                raise
            ref, pin = spec.split(".", 1)
            pins = (self.n.models.get(ref) or {}).get("pins") or {}
            hits = [k for k, v in pins.items()
                    if pin.upper() in {a.strip().upper() for a in str(v.get("name", "")).split("/")}]
            if not hits:
                raise
            return [(ref, k) for k in sorted(hits)]

    def model_pin(self, ref, pad) -> dict:
        return ((self.n.models.get(ref) or {}).get("pins") or {}).get(pad) or {}

    def is_rail(self, net) -> bool:
        return net in self.n.meta and self.n.volt(net) is not None

    def supplies(self, ref) -> list[str]:
        p = self.n.by_ref[ref]
        return sorted({net for pad, net in p.get("pads", {}).items() if self.n.pin_type(ref, pad) == "power_in"})

    def owner(self, net) -> tuple[str, str] | None:
        """The controller pad (or declared owner pin) that firmware uses for a signal net."""
        sig = self.signals.get(net) or {}
        if sig.get("owner"):
            for r, pad in self.n.members.get(net, []):
                if r == sig["owner"]:
                    return r, pad
        for r, pad in self.n.members.get(net, []):
            if r in self.controllers:
                return r, pad
        return None

    def drivers(self, net) -> list[tuple[str, str, str]]:
        """Pins that can drive `net`: push-pull, open-drain or bidirectional (maybe)."""
        out = []
        sig = self.signals.get(net) or {}
        own = self.owner(net)
        for r, pad in self.n.members.get(net, []):
            if (r, pad) == own:
                d = sig.get("dir")
                if d in ("out", "bidir"):
                    out.append((r, pad, PUSH if d == "out" else MAYBE))
                elif d == "od":
                    out.append((r, pad, OD))
                continue
            t = self.n.pin_type(r, pad)
            if r in self.controllers:
                if t in ("bidir", "output", "tri_state"):
                    out.append((r, pad, MAYBE))
                continue
            if t == "output":
                out.append((r, pad, PUSH))
            elif t == "open_drain":
                out.append((r, pad, OD))
            elif t in ("bidir", "tri_state") and self.n.models.get(r) and self.n.models[r].get("kind") not in PASS_KINDS:
                out.append((r, pad, MAYBE))
        return out

    def switches(self, net) -> list[str]:
        out = []
        for r, _ in self.n.members.get(net, []):
            m = self.n.models.get(r) or {}
            if m.get("kind") == "switch" or r.startswith("SW"):
                out.append(r)
        return sorted(set(out))

    def pulls(self, net) -> list[dict]:
        """Resistors from `net` to a rail of declared voltage."""
        out = []
        for ref, other, v, _ in self.n.pulls(net):
            if v is None or not self.is_rail(other):
                continue
            out.append({"ref": ref, "rail": other, "volts": v, "ohms": ohms(self.n.by_ref[ref]),
                        "dir": "up" if v > 0 else "down"})
        return out

    def high_v(self, net) -> float | None:
        sig = self.signals.get(net) or {}
        if sig.get("rail") and self.n.volt(sig["rail"]) is not None:
            return self.n.volt(sig["rail"])
        ups = [p["volts"] for p in self.pulls(net) if p["dir"] == "up"]
        if ups:
            return max(ups)
        own = self.owner(net)
        if own:
            vs = [self.n.volt(s) for s in self.supplies(own[0]) if self.n.volt(s)]
            if vs:
                return min(vs)
        return None

    # ---- modes -------------------------------------------------------------------------
    def rails_off(self, mode: str) -> dict[str, str]:
        """{rail: why} for rails that are off in `mode`."""
        if mode in self._rails_off:
            return self._rails_off[mode]
        self._rails_off[mode] = {}  # guards recursion through enable levels
        m = self.modes.get(mode) or {}
        off = {r: f"listed off in {mode}" for r in m.get("rails_off", [])}
        for rail, spec in self.rails.items():
            if rail in off or not spec.get("enable"):
                continue
            lv, why = self.level(spec["enable"], mode, rails=off)
            act = spec.get("active", "high")
            if lv == inactive(act):
                off[rail] = f"enable {spec['enable']} is {lv} ({why})"
        changed = True
        while changed:  # a rail fed from an off rail is off
            changed = False
            for rail, spec in self.rails.items():
                if rail not in off and spec.get("from") in off:
                    off[rail] = f"fed from {spec['from']}, which is off"
                    changed = True
        self._rails_off[mode] = off
        return off

    def part_off(self, ref, off: dict) -> bool:
        s = self.supplies(ref)
        return bool(s) and all(x in off for x in s)

    def level(self, net, mode, rails=None) -> tuple[str | None, str]:
        """('high'|'low'|'float'|None, why) for `net` in `mode`. None = unknown."""
        if self.is_rail(net):
            off = rails if rails is not None else self.rails_off(mode)
            return ("low", "rail off") if net in off else ("high", "rail")
        m = self.modes.get(mode) or {}
        declared = (m.get("levels") or {}).get(net)
        sig = self.signals.get(net) or {}
        drv = self.drivers(net)
        if declared in ("high", "low"):
            return declared, f"declared for {mode}"
        if declared is None and mode == "reset":
            unknown = []
            for r, pad, kind in drv:
                if (r, pad) == self.owner(net) or r in self.controllers:
                    st = sig.get("reset_state", "z") if (r, pad) == self.owner(net) else self.reset_states.get((r, pad), "z")
                else:
                    st = self.reset_states.get((r, pad))
                    if st is None and kind in (MAYBE, OD):
                        st = "z"  # released at power-on unless declared; push-pull outputs must be declared
                if st in ("high", "low"):
                    return st, f"{r}.{self._pname(r, pad)} reset state {st}"
                if st is None:
                    unknown.append(f"{r}.{self._pname(r, pad)}")
            if unknown:
                return None, f"reset state of {', '.join(unknown)} not declared"
        elif declared is None:
            idle = sig.get("idle") or (inactive(sig.get("active")) if sig.get("dir") in ("out", "od") else None)
            if idle in ("high", "low"):
                return idle, "idle level"
            if any(k == PUSH for r, p, k in drv if (r, p) != self.owner(net)):
                return None, "driven by a peripheral; no idle level declared"
        return self._pulled(net, mode, rails)

    def _pulled(self, net, mode, rails=None) -> tuple[str | None, str]:
        off = rails if rails is not None else self.rails_off(mode)
        ps = self.pulls(net)
        ups = [p for p in ps if p["dir"] == "up" and p["rail"] not in off]
        downs = [p for p in ps if p["dir"] == "down" or p["rail"] in off]
        sig = self.signals.get(net) or {}
        if ups and downs:
            return None, "pulled both ways: " + ", ".join(p["ref"] for p in ps)
        if ups:
            return "high", f"{ups[0]['ref']} to {ups[0]['rail']}"
        if downs:
            return "low", f"{downs[0]['ref']} to {downs[0]['rail']}"
        if mode != "reset" and sig.get("pull") in ("up", "down"):
            return {"up": "high", "down": "low"}[sig["pull"]], f"internal pull-{sig['pull']}"
        return "float", "no driver or pull"

    def _pname(self, ref, pad) -> str:
        return self.model_pin(ref, pad).get("name") or pad


# ---- checks ------------------------------------------------------------------------------
def rails_at_reset(st: States) -> list[dict]:
    """State of every enable-controlled rail from reset until firmware takes control."""
    out = []
    for rail, spec in st.rails.items():
        en = spec.get("enable")
        if not en:
            out.append({"rail": rail, "state": "on" if rail not in st.rails_off("reset") else "off",
                        "why": spec.get("note", "no enable declared")})
            continue
        if en not in st.n.members:
            st.find("error", "rails", f"rail {rail}: enable net {en} is not in the netlist", nets=[rail, en])
            continue
        lv, why = st.level(en, "reset", rails={})
        act = spec.get("active", "high")
        state = {act: "on", inactive(act): "off"}.get(lv)
        if lv == "float" and spec.get("internal_pull") in ("up", "down"):
            lv = {"up": "high", "down": "low"}[spec["internal_pull"]]
            state = {act: "on", inactive(act): "off"}.get(lv)
            why = f"regulator internal pull-{spec['internal_pull']} ({spec.get('source', 'no source given')})"
        if lv == "float":
            st.find("error", "rails", f"rail {rail}: enable {en} floats from reset until firmware drives it, so the "
                    f"rail may turn on, off or oscillate", nets=[en, rail],
                    action=f"add a resistor holding {en} {spec.get('reset', 'off') == 'on' and act or inactive(act)} "
                           f"or declare the regulator's internal pull with its source")
        elif lv is None:
            st.find("unverified", "rails", f"rail {rail}: enable {en} at reset is unknown ({why})", nets=[en, rail],
                    action="declare the driver's reset state in firmware.reset_states")
        want = spec.get("reset")
        if want in ("on", "off") and state and state != want:
            st.find("error", "rails", f"rail {rail} is {state} at reset ({why}); the contract says {want}",
                    nets=[en, rail], action=f"change the pull on {en} or the declared reset state")
        out.append({"rail": rail, "enable": en, "level": lv, "state": state or "unknown", "why": why})
    return out


def straps(st: States) -> list[dict]:
    n, out = st.n, []
    declared = {}
    for spec, d in (st.fw.get("straps") or {}).items():
        try:
            for rp in st.resolve(spec):
                declared[rp] = d if isinstance(d, dict) else {"boot": d}
        except ValueError as e:
            st.find("error", "straps", f"straps: {e}")
    flagged = {}
    for ref in st.controllers:
        m = n.models.get(ref) or {}
        for pad, pin in (m.get("pins") or {}).items():
            if "strap" in (str(pin.get("note", "")) + str(pin.get("name", ""))).lower():
                flagged[(ref, pad)] = pin.get("note", "")
        for req in m.get("requires") or []:
            if req.get("kind") in ("no_pullup", "must_float") and (m["pins"].get(str(req["pin"])) or {}).get("type") != "nc":
                flagged.setdefault((ref, str(req["pin"])), req.get("source", req["kind"]))
    for (ref, pad) in sorted(set(flagged) | set(declared)):
        net = n.net_of(ref, pad) if ref in n.by_ref else None
        name = st._pname(ref, pad)
        d = declared.get((ref, pad))
        row = {"pin": f"{ref}.{name}", "pad": pad, "net": net, "model_note": flagged.get((ref, pad)),
               "boot": (d or {}).get("boot")}
        if net is None:
            row.update(level="internal default", why="unconnected")
            out.append(row)
            continue
        lv, why = st.level(net, "reset", rails={})
        peri = [f"{r}.{st._pname(r, p)}" for r, p, k in st.drivers(net) if r != ref and k in (PUSH, OD)
                and st.reset_states.get((r, p)) is None]
        row.update(level=lv, why=why)
        out.append(row)
        if peri:
            st.find("unverified", "straps", f"strap {ref}.{name} ({net}) can be driven during reset by "
                    f"{', '.join(peri)}, whose reset state is not declared", [ref], [net],
                    action="check the peripheral's power-on state on its datasheet and declare it in "
                           "firmware.reset_states, or isolate the strap")
        if d is None:
            st.find("unverified", "straps", f"strap {ref}.{name} carries {net} but the contract gives no required "
                    f"boot level ({flagged.get((ref, pad)) or 'model marks it a strap'})", [ref], [net],
                    action=f'declare firmware.straps["{ref}.{name}"] = {{"boot": "high|low|float", "source": ...}}')
            continue
        want = d.get("boot")
        if want == "float" and st.pulls(net):
            st.find("error", "straps", f"strap {ref}.{name} must float at boot but {net} has "
                    + ", ".join(p["ref"] for p in st.pulls(net)), [ref], [net], d.get("source"))
        elif want in ("high", "low"):
            got = lv
            if got == "float" and d.get("internal") in ("up", "down"):
                got = {"up": "high", "down": "low"}[d["internal"]]
            if got in ("high", "low") and got != want:
                st.find("error", "straps", f"strap {ref}.{name} must be {want} at boot; {net} is {got} ({why})",
                        [ref], [net], d.get("source"), action=f"change the resistor on {net}")
            elif got not in ("high", "low") and not peri:
                st.find("unverified", "straps", f"strap {ref}.{name} must be {want} at boot; {net} is {got or 'unknown'} "
                        f"({why})", [ref], [net], d.get("source"),
                        action="add a defined pull or declare the internal default with its source")
    return out


def shared_drivers(st: States) -> list[dict]:
    n, out = st.n, []
    covered: dict[str, dict] = {}
    for bus, b in (st.fw.get("buses") or {}).items():
        nets = b.get("nets") or {}
        if b.get("protocol") in ("i2c", "smbus", "onewire"):
            for net in nets.values():
                covered[net] = {"by": f"{bus} ({b['protocol']}, open drain)", "od": True}
        elif b.get("protocol") in ("spi", "qspi", "sdio", "i2s", "parallel"):
            sel = {d.get("ref"): d.get("cs") for d in b.get("devices") or []}
            for net in nets.values():
                covered[net] = {"by": f"{bus} ({b['protocol']})", "select": sel}
    for s in st.fw.get("shared") or []:
        covered[s.get("net")] = {"by": "firmware.shared", "select": {k.split(".")[0]: v for k, v in
                                                                      (s.get("select") or {}).items()},
                                 "source": s.get("why")}
    for net in sorted(n.members):
        if st.is_rail(net):
            continue
        drv = st.drivers(net)
        push = [(r, p) for r, p, k in drv if k == PUSH]
        od = [(r, p) for r, p, k in drv if k == OD]
        maybe = [(r, p) for r, p, k in drv if k == MAYBE]
        label = lambda rs: ", ".join(dict.fromkeys(f"{r}.{st._pname(r, p)}" for r, p in rs))
        cov = covered.get(net)
        if len({r for r, _ in push + od + maybe}) < 2:
            continue
        row = {"net": net, "push": label(push), "open_drain": label(od), "bidir": label(maybe),
               "covered_by": (cov or {}).get("by")}
        out.append(row)
        # On a time-multiplexed output the physical strap assigns the slot.
        # Never let an abstract select declaration override an actual short.
        slots = {}
        for ref, pad in maybe:
            pin = ((n.models.get(ref) or {}).get("pins") or {}).get(pad, {})
            if pin.get("type") != "tri_state" or "slot_pin" not in pin:
                continue
            strap = n.net_of(ref, str(pin["slot_pin"]))
            if not strap:
                st.find("unverified", "drivers", f"{net}: {ref} has an unconnected slot strap", [ref], [net])
                continue
            slots.setdefault(strap, []).append(ref)
            claimed = (cov or {}).get("select", {}).get(ref)
            if claimed and claimed != strap:
                st.find("error", "drivers", f"{ref}: slot strap on {strap}, expected {claimed}", [ref], [net])
        for strap, refs in slots.items():
            if len(set(refs)) > 1:
                st.find("error", "drivers", f"{net}: simultaneous drivers on slot strap {strap}", refs, [net])
        if cov and cov.get("select") is not None:
            sel = cov["select"]
            parts = {r for r, _ in push + maybe if r not in st.controllers}
            missing = sorted(r for r in parts if not sel.get(r))
            dup = {}
            for r in parts:
                if sel.get(r):
                    dup.setdefault(sel[r], []).append(r)
            for cs, rs in dup.items():
                if len(rs) > 1:
                    st.find("error", "drivers", f"{net}: {', '.join(sorted(rs))} share select {cs}, so both drive "
                            f"{net} at once", sorted(rs), [net, cs], action="give each driver its own select")
            if missing:
                st.find("error" if any(r in missing for r, _ in push) else "warning", "drivers",
                        f"{net}: {', '.join(missing)} can drive it but no select is declared ({cov['by']})",
                        missing, [net], action="add the device's select to the bus or firmware.shared")
            for cs in {v for v in sel.values() if v}:
                if cs not in n.members:
                    st.find("error", "drivers", f"{net}: select {cs} is not a net", nets=[net, cs])
            continue
        if cov and cov.get("od"):
            if push:
                st.find("error", "drivers", f"{net} is an open-drain bus ({cov['by']}) but {label(push)} drives "
                        f"push-pull", [r for r, _ in push], [net])
            continue
        if len({r for r, _ in push}) >= 2 or (push and od):
            st.find("error", "drivers", f"{net}: push-pull drivers {label(push)}"
                    + (f" and open-drain {label(od)}" if od else "") + " can fight", [r for r, _ in push + od], [net],
                    action="declare the mutually exclusive selects in firmware.shared or remove a driver")
        elif od and not push and not st.pulls(net) and (st.signals.get(net) or {}).get("pull") != "up":
            st.find("error", "drivers", f"{net}: open-drain drivers {label(od)} have no pull-up", nets=[net],
                    action=f"add a pull-up on {net}")
        elif maybe and not cov:
            st.find("warning", "drivers", f"{net}: bidirectional pins {label(maybe + push + od)} share it with no bus "
                    f"or firmware.shared declaration", [r for r, _ in maybe + push + od], [net],
                    action="declare the bus or ownership so contention can be checked")
    return out


def wake_and_irq(st: States, capability) -> list[dict]:
    n, out = st.n, []
    mode_wake = {}
    for mode, m in st.modes.items():
        for net in m.get("wake") or []:
            mode_wake.setdefault(net, set()).add(mode)
    for net in sorted(set(mode_wake) | {k for k, s in st.signals.items() if s.get("irq") or s.get("wake")}):
        sig = st.signals.get(net) or {}
        modes = sorted(set(sig.get("wake") or []) | mode_wake.get(net, set()))
        own = st.owner(net)
        if net not in n.members or own is None:
            st.find("error", "wake", f"{net} is declared as an interrupt or wake source but is not on a controller",
                    nets=[net])
            continue
        ref, pad = own
        drv = [(r, p, k) for r, p, k in st.drivers(net) if (r, p) != own]
        sw = st.switches(net)
        row = {"net": net, "pin": f"{ref}.{st._pname(ref, pad)}", "irq": sig.get("irq"), "wake": modes,
               "source": ", ".join([f"{r}.{st._pname(r, p)}" for r, p, _ in drv] + sw) or None}
        out.append(row)
        if not drv and not sw:
            st.find("warning", "wake", f"{net}: nothing on the board drives this interrupt", [ref], [net])
        needs_up = any(k == OD for *_, k in drv) or (sw and not any(k == PUSH for *_, k in drv))
        ups = [p for p in st.pulls(net) if p["dir"] == "up"]
        if needs_up and not ups and sig.get("pull") != "up":
            st.find("error", "wake", f"{net}: an open-drain or switch source needs a pull-up; none fitted or "
                    f"declared", [ref], [net], action=f"fit a pull-up on {net} or declare pull: up")
        act = sig.get("active") or ("low" if needs_up else None)
        if needs_up and act == "high":
            st.find("warning", "wake", f"{net}: an open-drain or switch source asserts low, but the contract says "
                    f"active high", [ref], [net])
        elif sig.get("irq") in ("rising", "high") and act == "low" or sig.get("irq") in ("falling", "low") and act == "high":
            st.find("warning", "wake", f"{net}: asserts {act} but the interrupt is {sig['irq']}", [ref], [net])
        for mode in modes:
            if mode not in st.modes:
                st.find("error", "wake", f"{net} wakes from {mode}, which is not a declared mode", nets=[net])
                continue
            off = st.rails_off(mode)
            for r, _pad, _ in drv:
                if st.part_off(r, off):
                    st.find("error", "wake", f"{net} must wake {mode} but its source {r} is unpowered there "
                            f"({', '.join(st.supplies(r))} off)", [r, ref], [net])
            for u in ups:
                if u["rail"] in off:
                    st.find("error", "wake", f"{net}: pull-up {u['ref']} goes to {u['rail']}, off in {mode}, so the "
                            f"line sits low", [u["ref"]], [net, u["rail"]])
            if st.part_off(ref, off):
                st.find("error", "wake", f"{net}: controller {ref} is unpowered in {mode}", [ref], [net])
            if not ups and sig.get("pull") in ("up", "down") and not sig.get("pull_retained"):
                st.find("warning", "wake", f"{net}: relies on the internal pull-{sig['pull']} in {mode}; firmware "
                        f"must keep it enabled (hold or retention)", [ref], [net],
                        action="enable pull hold before sleeping, or fit an external resistor")
            lv, why = st.level(net, mode)
            if act and lv == act and (sig.get("irq") in ("low", "high", None)):
                st.find("error", "wake", f"{net} sits at its active level ({lv}, {why}) in {mode}, so a level wake "
                        f"fires at once", [ref], [net])
            cap = capability(ref, pad, mode)
            if cap is None:
                st.find("unverified", "wake", f"{net}: whether {ref}.{st._pname(ref, pad)} can wake {mode} is not "
                        f"declared", [ref], [net],
                        action=f'declare firmware.capabilities["{ref}"]["wake"]["{mode}"] from the datasheet')
            elif not cap:
                st.find("error", "wake", f"{net}: {ref}.{st._pname(ref, pad)} cannot wake {mode} (declared capability)",
                        [ref], [net], action="move the signal to a wake-capable pin")
    return out


def currents(st: States) -> dict:
    """Bias current through pulls and dividers in every mode, compared with declared budgets."""
    n, res = st.n, {}
    resistors = [p for p in n.parts if n.is_resistor(p)]
    for mode, m in st.modes.items():
        off = st.rails_off(mode)
        rows, unknown, done = [], [], set()

        def v_of(net, off=off, mode=mode):
            if st.is_rail(net):
                return 0.0 if net in off else n.volt(net)
            if any(n.pin_type(r, p) in ("anode", "cathode") for r, p in n.members.get(net, [])):
                return None  # a diode or LED conducts: not modelled
            lv, _ = st.level(net, mode)
            return 0.0 if lv == "low" else st.high_v(net) if lv == "high" else None

        for p in resistors:
            if id(p) in done:
                continue
            r = ohms(p)
            a, b = list(p["pads"].values())
            if not r or a == b:
                continue
            va, vb = v_of(a), v_of(b)
            if va is not None and vb is not None:
                i = abs(va - vb) / r
                if i > 0:
                    rows.append({"refs": [p["ref"]], "path": f"{a}–{b}", "ua": round(i * 1e6, 2)})
                for rail, sig in ((a, b), (b, a)):
                    if st.is_rail(rail) and rail in off and not st.is_rail(sig) and v_of(sig):
                        st.find("warning", "power-off", f"{mode}: {sig} is high and back-feeds {rail} (off) through "
                                f"{p['ref']} (≤{i * 1e6:.0f} µA)", [p["ref"]], [sig, rail],
                                action=f"drive {sig} low before {rail} turns off, or move the pull to an on rail")
                continue
            node, vk = (b, va) if va is not None else (a, vb) if vb is not None else (None, None)
            if node and _high_z(st, node):
                chain = [q for q in resistors if q is not p and node in q["pads"].values()]
                if len(chain) == 1:
                    q = chain[0]
                    far = [x for x in q["pads"].values() if x != node]
                    vo, r2 = (v_of(far[0]) if far else None), ohms(q)
                    if vo is not None and r2:
                        done |= {id(p), id(q)}
                        i = abs(vk - vo) / (r + r2)
                        if i > 0:
                            rows.append({"refs": [p["ref"], q["ref"]], "path": f"divider via {node}",
                                         "ua": round(i * 1e6, 2)})
                        continue
            unknown.append(f"{p['ref']} ({a}–{b})")
        for ref, ua in (m.get("loads_ua") or {}).items():
            rows.append({"refs": [ref], "path": "declared load", "ua": ua})
        total = round(sum(r["ua"] for r in rows), 2)
        res[mode] = {"rails_off": off, "contributors": sorted(rows, key=lambda r: -r["ua"]), "total_ua": total,
                     "budget_ua": m.get("budget_ua"), "unknown": sorted(set(unknown))}
        if m.get("budget_ua") is not None:
            if total > m["budget_ua"]:
                top = ", ".join(f"{'+'.join(r['refs'])} {r['ua']} µA" for r in res[mode]["contributors"][:3])
                st.find("error", "current", f"{mode}: bias and declared loads total {total} µA, over the "
                        f"{m['budget_ua']} µA budget ({top})", action="raise resistor values, switch the bias "
                        "network with its rail, or park the lines at their pull level before this mode")
            if unknown:
                st.find("unverified", "current", f"{mode}: current through {', '.join(sorted(set(unknown))[:6])} is "
                        f"not known (a line level is undeclared or a diode is in the path)",
                        action=f"declare levels for {mode} or a loads_ua entry")
    return res


def _high_z(st: States, net) -> bool:
    if st.is_rail(net) or (st.signals.get(net) or {}).get("dir", "in") not in ("in", "analog"):
        return False
    for r, pad in st.n.members.get(net, []):
        p = st.n.by_ref[r]
        if st.n.is_resistor(p) or _kind(p) == "capacitor":
            continue
        if st.n.pin_type(r, pad) not in HI_Z_TYPES:
            return False
    return True


def back_power(st: States) -> list[dict]:
    """Signals that hold a pin of an unpowered part high in some mode."""
    n, out = st.n, []
    for mode in st.modes:
        off = st.rails_off(mode)
        if not off:
            continue
        for net in sorted(n.members):
            if st.is_rail(net):
                continue
            victims = [(r, p) for r, p in n.members[net] if st.part_off(r, off)
                       and n.pin_type(r, p) in ("input", "bidir", "open_drain", "output", "analog")
                       and (r, p) not in st.tolerant and r not in st.tolerant_refs
                       and not st.model_pin(r, p).get("tolerant")]
            if not victims:
                continue
            lv, why = st.level(net, mode)
            ups = [u for u in st.pulls(net) if u["dir"] == "up" and u["rail"] not in off]
            vic = ", ".join(f"{r}.{st._pname(r, p)}" for r, p in victims)
            if lv == "high" and not (ups and why.startswith(ups[0]["ref"])):
                st.find("error", "power-off", f"{mode}: {net} is high ({why}) into {vic}, whose supply is off; the "
                        f"pin's clamp back-powers it", [r for r, _ in victims], [net],
                        action=f"drive {net} low or hi-z before entering {mode}, or declare the pin power-off "
                               f"tolerant in firmware.tolerant with its source")
                out.append({"mode": mode, "net": net, "victims": vic, "why": why})
            elif ups:
                u = ups[0]
                i = f"≤{u['volts'] / u['ohms'] * 1e6:.0f} µA" if u["ohms"] else "unknown current"
                st.find("warning", "power-off", f"{mode}: {u['ref']} pulls {net} to {u['rail']} while {vic} is "
                        f"unpowered ({i} into its clamp)", [u["ref"]] + [r for r, _ in victims], [net],
                        action=f"move {u['ref']} to the switched rail, or declare the pin tolerant with its source")
                out.append({"mode": mode, "net": net, "victims": vic, "why": f"pull-up {u['ref']}"})
    return out


def gpio_name(pin_name: str) -> tuple[str | int | None, list[str]]:
    """'TXD0/IO1' -> (1, ['TXD0', 'IO1']); 'PA5' -> ('PA5', [...])."""
    aliases = [a.strip() for a in str(pin_name or "").split("/") if a.strip()]
    for a in aliases:
        m = re.fullmatch(r"(?:GPIO|IO)(\d+)", a, re.I)
        if m:
            return int(m.group(1)), aliases
    for a in aliases:
        if re.fullmatch(r"P[A-Z]\d+|P\d+(?:_\d+)?", a, re.I):
            return a.upper(), aliases
    return None, aliases
