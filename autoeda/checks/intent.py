"""Electrical intent: assertions written from the spec and the datasheets, checked against the netlist.

The design check tests a netlist against the part models; a schematic made from the same netlist
and KiCad's parity check reproduce whatever mistake the netlist carries. These assertions are the
independent half: what the product must do electrically, written down before (or apart from) the
netlist, so a wrong connection in `design.json` shows up as a broken promise.

They live in `intent.json` beside the design (preferred: a generator that rewrites design.json,
such as boards/example/netlist.py, cannot touch it) or under `design["intent"]`; both
are read. The format and every kind are described in docs/electrical.md. In short:

    {"version": 1, "source": "spec.md section 3",
     "assertions": [
       {"kind": "net", "net": "+3V3", "voltage": 3.3, "source": "U1.VOUT", "why": "..."},
       {"kind": "connected", "pins": ["J1.A4", "U1.VIN"]},
       {"kind": "separate", "pins": ["J1.A4", "U1.VOUT"]},
       {"kind": "no_connect", "pins": ["J1.A8", "J1.B8"]},
       {"kind": "strap", "pin": "U1.IO0", "level": "high", "ohms_max": 100e3},
       {"kind": "domain", "parts": ["U2"], "supply": "+3V3"},
       {"kind": "test_access", "nets": ["+3V3", "GND"]},
       {"kind": "part", "ref": "U1", "mpn": "XC6206P332MR-G"}]}

A pin is "REF.PAD" (a KiCad footprint pad number) or "REF.NAME" (the part model's pin name; every
pad with that name). An assertion that names a part, pin or kind that does not exist is an error:
a promise that cannot be checked is not a passed promise.
"""

from __future__ import annotations

import json
from pathlib import Path

from autoeda.checks.design_check import Finding, _kind, load_model
from autoeda.parts.units import parse

FILE = "intent.json"
SIGNAL_TYPES = {"input", "output", "bidir", "open_drain", "analog"}
DOMAIN_MARGIN_V = 0.3   # a signal may sit this far above its part's supply (typical abs-max VDD + 0.3 V)
KINDS = ("net", "connected", "separate", "no_connect", "strap", "domain", "test_access", "part")
FIELDS = {  # required fields per kind
    "net": ("net",), "connected": ("pins",), "separate": ("pins",), "no_connect": ("pins",),
    "strap": ("pin", "level"), "domain": ("parts", "supply"), "test_access": ("nets",), "part": ("ref",),
}


def load(design_path: Path, design: dict | None = None) -> dict | None:
    """Assertions from `intent.json` beside the design and from `design["intent"]`, merged.
    None when there are none. A file that is not valid JSON raises ValueError."""
    if design is None:
        design = json.loads(Path(design_path).read_text(encoding="utf-8"))
    found = []
    meta: dict = {}
    f = Path(design_path).parent / FILE
    if f.exists():
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            raise ValueError(f"{f}: not valid JSON ({e})") from e
        meta = {k: v for k, v in data.items() if k != "assertions"} | {"file": str(f)}
        found += [a | {"_from": FILE} for a in data.get("assertions", [])]
    inline = design.get("intent")
    if isinstance(inline, dict):
        found += [a | {"_from": "design.json"} for a in inline.get("assertions", [])]
    elif isinstance(inline, list):
        found += [a | {"_from": "design.json"} for a in inline]
    return {**meta, "assertions": found} if found or meta else None


class _Net:
    """The netlist as the assertions see it."""

    def __init__(self, design: dict):
        self.design = design
        self.parts = design.get("parts", [])
        self.by_ref = {p["ref"]: p for p in self.parts}
        self.meta = design.get("nets", {})
        self.models = {p["ref"]: load_model(p.get("mpn", "")) for p in self.parts}
        self.members: dict[str, list[tuple[str, str]]] = {}
        for p in self.parts:
            for pad, net in p.get("pads", {}).items():
                self.members.setdefault(net, []).append((p["ref"], pad))

    def volt(self, net):
        return self.meta.get(net, {}).get("voltage") if net else None

    def net_of(self, ref, pad):
        return self.by_ref[ref].get("pads", {}).get(pad)

    def resolve(self, spec) -> list[tuple[str, str]]:
        """'U1.3' or 'U1.VIN' -> [(ref, pad), ...]. Raises ValueError with the reason."""
        if not isinstance(spec, str) or "." not in spec:
            raise ValueError(f"{spec!r} is not REF.PAD or REF.NAME")
        ref, pin = spec.split(".", 1)
        part = self.by_ref.get(ref)
        if part is None:
            raise ValueError(f"{spec}: no part {ref}")
        model = self.models.get(ref)
        pads = set(part.get("pads", {})) | set(part.get("no_connect", []))
        if model:
            pads |= set(model.get("pins", {}))
        if pin in pads:
            return [(ref, pin)]
        if model:
            hits = [k for k, s in model.get("pins", {}).items() if str(s.get("name", "")).upper() == pin.upper()]
            if hits:
                return [(ref, k) for k in sorted(hits)]
        raise ValueError(f"{spec}: {ref} has no pad or pin named {pin}")

    def pin_type(self, ref, pad):
        m = self.models.get(ref)
        return ((m or {}).get("pins", {}).get(pad) or {}).get("type")

    def is_resistor(self, p):
        return not p.get("dnp") and _kind(p) == "resistor" and len(p.get("pads", {})) == 2

    def pulls(self, net) -> list[tuple[str, str, float | None, float | None]]:
        """Resistors from `net` to a net of declared voltage: (ref, other net, volts, ohms)."""
        out = []
        for p in self.parts:
            if not self.is_resistor(p) or net not in p["pads"].values():
                continue
            nets = list(p["pads"].values())
            nets.remove(net)
            other = nets[0]
            if other == net:
                continue
            out.append((p["ref"], other, self.volt(other), parse(str(p.get("value", "")) + "Ω", "Ω")))
        return out

    def highest(self, net) -> tuple[float | None, str]:
        """The highest voltage a signal net can sit at: declared, or a rail it is pulled to."""
        v = self.volt(net)
        if v is not None:
            return v, f"{net} is declared {v} V"
        best, why = None, ""
        for ref, other, ov, _ in self.pulls(net):
            if ov is not None and (best is None or ov > best):
                best, why = ov, f"{ref} pulls {net} to {other} ({ov} V)"
        return best, why

    def drivers(self, net) -> list[tuple[str, str]]:
        return [(r, pad) for r, pad in self.members.get(net, []) if self.pin_type(r, pad) == "power_out"]

    def is_access(self, ref, pad) -> bool:
        p = self.by_ref[ref]
        lib = p.get("footprint", "").split(":", 1)[0]
        m = self.models.get(ref) or {}
        return (lib == "TestPoint" or ref.startswith("TP") or lib.startswith("Connector")
                or m.get("kind") == "connector" or ref.startswith("J"))


def check(design: dict, intent: dict | list | None) -> list[Finding]:
    """Findings (check "intent") for every assertion, plus a coverage summary."""
    if isinstance(intent, list):
        intent = {"assertions": intent}
    assertions = (intent or {}).get("assertions", [])
    f: list[Finding] = []
    if not assertions:
        f.append(Finding("warning", "intent",
                         "no intent assertions (intent.json): connections are only checked against the part "
                         "models, so a mistake shared by the netlist and its schematic would pass"))
        return f
    n = _Net(design)
    for i, a in enumerate(assertions):
        f += _one(n, a, i)
    f += coverage_findings(design, assertions, n)
    return f


def _label(a: dict, i: int) -> str:
    return f"intent {a.get('id') or i + 1} ({a.get('kind', '?')})"


def _one(n: _Net, a: dict, i: int) -> list[Finding]:
    lab = _label(a, i)
    src = a.get("cite") or a.get("why")
    kind = a.get("kind")

    def bad(msg, refs=()):
        return [Finding("error", "intent", f"{lab}: {msg}", sorted(set(refs)), src)]

    if kind not in KINDS:
        return bad(f"unknown kind {kind!r}; known: {', '.join(KINDS)}")
    missing = [k for k in FIELDS[kind] if k not in a]
    if missing:
        return bad(f"missing {', '.join(missing)}")
    try:
        if kind == "part":
            p = n.by_ref.get(a["ref"])
            if p is None:
                return bad(f"no part {a['ref']}")
            errs = [f"{k} is {p.get(k)!r}, intent says {a[k]!r}" for k in ("mpn", "value", "footprint", "lcsc")
                    if k in a and str(p.get(k, "")) != str(a[k])]
            if "dnp" in a and bool(p.get("dnp")) != bool(a["dnp"]):
                errs.append(f"dnp is {bool(p.get('dnp'))}, intent says {bool(a['dnp'])}")
            return bad("; ".join(errs), [a["ref"]]) if errs else []

        if kind in ("connected", "separate", "no_connect"):
            pins = [rp for s in _list(a["pins"]) for rp in n.resolve(s)]
            refs = [r for r, _ in pins]
            nets = {(r, p): n.net_of(r, p) for r, p in pins}
            if kind == "connected":
                on = {v for v in nets.values()}
                want = a.get("net")
                if None in on:
                    loose = [f"{r}.{p}" for (r, p), v in nets.items() if v is None]
                    return bad(f"{', '.join(loose)} unconnected; should be joined"
                               + (f" on {want}" if want else ""), refs)
                if len(on) > 1:
                    return bad("pins on different nets: " + ", ".join(f"{r}.{p}={v}" for (r, p), v in nets.items()), refs)
                if want and on != {want}:
                    return bad(f"pins share {on.pop()}, intent says {want}", refs)
                return []
            if kind == "separate":  # entries apart from each other (pads of one named pin may share a net)
                seen: dict[str, str] = {}
                for s in _list(a["pins"]):
                    for v in {n.net_of(r, p) for r, p in n.resolve(s)} - {None}:
                        if v in seen:
                            return bad(f"{seen[v]} and {s} are both on {v}; they must stay apart", refs)
                        seen[v] = s
                return []
            out = []
            for (r, p), v in nets.items():
                if v is not None:
                    out += bad(f"{r}.{p} must be left unconnected; it is on {v}", [r])
                elif p not in n.by_ref[r].get("no_connect", []):
                    out.append(Finding("warning", "intent", f"{lab}: {r}.{p} is unwired but not listed in "
                                                            f"no_connect", [r], src))
            return out

        if kind == "net":
            net = a["net"]
            if net not in n.members:
                return bad(f"no pad is on {net}")
            out = []
            if "voltage" in a:
                v = n.volt(net)
                tol = a.get("tolerance", 0.05)
                if v is None:
                    out += bad(f"{net} has no declared voltage; intent says {a['voltage']} V")
                elif abs(v - a["voltage"]) > tol:
                    out += bad(f"{net} is declared {v} V; intent says {a['voltage']} V")
                for r, pad in n.drivers(net):
                    mv = (n.models[r]["pins"][pad] or {}).get("voltage")
                    if mv is not None and abs(mv - a["voltage"]) > tol:
                        out += bad(f"{r}.{pad} drives {mv} V onto {net}; intent says {a['voltage']} V", [r])
            if "source" in a:
                drv = set(n.drivers(net))
                if a["source"] == "external":
                    drv = {(r, p) for r, p in drv if not n.is_access(r, p)}  # a connector's supply pins bring it in
                    ext = n.meta.get(net, {}).get("driven_by") or [
                        f"{r}.{p}" for r, p in n.members[net] if n.is_access(r, p) and not n.pin_type(r, p) == "power_out"]
                    if not ext:
                        out += bad(f"{net} should come from outside (a connector or `driven_by`); none found")
                    if drv:
                        out += bad(f"{net} should come from outside but "
                                   + ", ".join(f"{r}.{p}" for r, p in sorted(drv)) + " drives it", [r for r, _ in drv])
                else:
                    want = {rp for s in _list(a["source"]) for rp in n.resolve(s)}
                    off = [f"{r}.{p}" for r, p in sorted(want) if n.net_of(r, p) != net]
                    if off:
                        out += bad(f"source {', '.join(off)} is not on {net}", [r for r, _ in want])
                    extra = drv - want
                    if extra:
                        out += bad(f"{net} is also driven by " + ", ".join(f"{r}.{p}" for r, p in sorted(extra)),
                                   [r for r, _ in extra])
            return out

        if kind == "strap":
            pins = n.resolve(a["pin"])
            out = []
            for r, p in pins:
                out += _strap(n, a, lab, src, r, p)
            return out

        if kind == "domain":
            supplies = _list(a["supply"])
            sv = [n.volt(s) for s in supplies]
            if any(v is None for v in sv):
                return bad(f"supply {', '.join(s for s, v in zip(supplies, sv) if v is None)} has no declared voltage")
            vmax = max(sv) + a.get("margin_v", DOMAIN_MARGIN_V)
            out = []
            for ref in _list(a["parts"]):
                p = n.by_ref.get(ref)
                if p is None:
                    out += bad(f"no part {ref}")
                    continue
                m = n.models.get(ref)
                if not m:
                    out += bad(f"{ref} has no part model; its pin types are unknown", [ref])
                    continue
                for pad, spec in m["pins"].items():
                    net = p.get("pads", {}).get(pad)
                    if not net:
                        continue
                    if spec.get("type") == "power_in" and net not in supplies and not a.get("other_supplies_ok"):
                        out += bad(f"{ref}.{pad} ({spec.get('name')}) is powered from {net}, outside the "
                                   f"{'/'.join(supplies)} domain", [ref])
                    if spec.get("type") in SIGNAL_TYPES:
                        hv, why = n.highest(net)
                        if hv is not None and hv > vmax:
                            out += bad(f"{ref}.{pad} ({spec.get('name')}) can see {hv} V, above the "
                                       f"{'/'.join(supplies)} domain ({max(sv)} V + {vmax - max(sv):.1f} V): {why}",
                                       [ref])
            return out

        if kind == "test_access":
            out = []
            for net in _list(a["nets"]):
                mem = n.members.get(net, [])
                if not mem:
                    out += bad(f"no pad is on {net}")
                    continue
                if not any(n.is_access(r, p) for r, p in mem):
                    out += bad(f"{net} has no test point or connector pin to probe it", [r for r, _ in mem][:6])
            return out
    except ValueError as e:
        return bad(str(e))
    return []


def _strap(n: _Net, a, lab, src, r, p) -> list[Finding]:
    """A pin that must sit at a level (boot or mode strap, enable) with no software help."""
    def bad(msg):
        return [Finding("error", "intent", f"{lab}: {r}.{p} {msg}", [r], src)]

    level = a["level"]
    if level not in ("high", "low"):
        return bad(f"level must be 'high' or 'low', not {level!r}")
    net = n.net_of(r, p)
    if net is None:
        if a.get("internal"):
            return []
        return bad(f"is unconnected; it must be {level}")
    v = n.volt(net)
    via = a.get("via", "any")
    if v is not None:  # tied straight to a rail
        is_high = v > 0
        if is_high != (level == "high"):
            return bad(f"is tied to {net} ({v} V); it must be {level}")
        if via == "resistor":
            return bad(f"is tied straight to {net}; intent wants it through a resistor")
        return []
    pulls = n.pulls(net)
    up = [x for x in pulls if x[2] is not None and x[2] > 0]
    down = [x for x in pulls if x[2] is not None and x[2] == 0]
    want, against = (up, down) if level == "high" else (down, up)
    if against:
        return bad(f"is pulled the other way by {', '.join(x[0] for x in against)}; it must be {level}")
    if not want:
        if a.get("internal"):
            return []
        return bad(f"has no pull {'up' if level == 'high' else 'down'} on {net}; it must be {level}")
    if via == "direct":
        return bad(f"is pulled by {', '.join(x[0] for x in want)}; intent wants a direct tie")
    lo, hi = a.get("ohms_min", 0.0), a.get("ohms_max", float("inf"))
    ok = [x for x in want if x[3] is not None and lo <= x[3] <= hi]
    if not ok:
        return bad(f"pull {', '.join(f'{x[0]}={x[3]}' for x in want)} ohm is outside {lo:g}-{hi:g} ohm")
    return []


def _list(v) -> list:
    return list(v) if isinstance(v, (list, tuple)) else [v]


def mentioned(design: dict, assertions: list[dict]) -> tuple[set[str], set[str]]:
    """Refs and nets the assertions talk about (only what resolves)."""
    n = _Net(design)
    refs, nets = set(), set()
    for a in assertions:
        for key in ("pins", "pin", "source"):
            for s in _list(a.get(key, [])):
                try:
                    for r, p in n.resolve(s):
                        refs.add(r)
                        if n.net_of(r, p):
                            nets.add(n.net_of(r, p))
                except ValueError:
                    pass
        for key in ("net", "nets", "supply"):
            nets |= {x for x in _list(a.get(key, [])) if isinstance(x, str)}
        refs |= {x for x in _list(a.get("parts", [])) if isinstance(x, str)}
        if isinstance(a.get("ref"), str):
            refs.add(a["ref"])
    return refs, nets


def coverage(design: dict, assertions: list[dict]) -> dict:
    """What the assertions leave unsaid: power rails with no `net` assertion, parts with a model
    that no assertion names, and the share of nets named at all."""
    n = _Net(design)
    refs, nets = mentioned(design, assertions)
    rails = sorted(net for net in n.members if (n.volt(net) or 0) > 0 or n.drivers(net))
    rails_asserted = {a.get("net") for a in assertions if a.get("kind") == "net"}
    active = sorted(p["ref"] for p in n.parts if not p.get("dnp") and n.models.get(p["ref"])
                    and _kind(p) == "other")
    return {
        "assertions": len(assertions),
        "rails_without_assertion": [r for r in rails if r not in rails_asserted],
        "parts_not_mentioned": [r for r in active if r not in refs],
        "nets_mentioned": len(nets & set(n.members)),
        "nets_total": len(n.members),
    }


def coverage_findings(design: dict, assertions: list[dict], n: _Net | None = None) -> list[Finding]:
    c = coverage(design, assertions)
    out = []
    if c["rails_without_assertion"]:
        out.append(Finding("warning", "intent",
                           f"power rails with no `net` assertion (source and voltage unchecked against the spec): "
                           f"{', '.join(c['rails_without_assertion'])}"))
    if c["parts_not_mentioned"]:
        out.append(Finding("info", "intent",
                           f"{len(c['parts_not_mentioned'])} modelled part(s) no assertion names: "
                           f"{', '.join(c['parts_not_mentioned'][:20])}"
                           + (" ..." if len(c["parts_not_mentioned"]) > 20 else "")))
    out.append(Finding("info", "intent", f"{c['assertions']} assertions name {c['nets_mentioned']} of "
                                         f"{c['nets_total']} nets"))
    return out
