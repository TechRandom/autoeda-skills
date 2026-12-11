"""What the generators need to know about a design: who is on each net, part models and simulation
data, component tolerances, and the voltage range of a net with where that range came from."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from autoeda.checks.design_check import MODELS, _kind, load_model
from autoeda.parts.units import parse

LIBRARY_PATH = Path(__file__).with_name("library.json")
USB_VBUS = (4.75, 5.25)
USB_VBUS_SOURCE = ("USB 2.0 spec 7.3.2 / Table 7-7: VBUS 4.75-5.25 V at a high-power port "
                   "(low-power ports and long cables can give down to 4.40 V)")
DEFAULT_AMBIENT_C = 40.0
DEFAULT_RAIL_RISE_S = 1e-3
ASSUMED_BAND = 0.05


def load_library() -> dict:
    return json.loads(LIBRARY_PATH.read_text(encoding="utf-8"))


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@dataclass
class Range:
    lo: float
    nom: float
    hi: float
    source: str
    assumed: bool = False

    def spec(self, unit: str = "V") -> dict:
        d = {"nom": self.nom, "min": self.lo, "max": self.hi, "unit": unit, "source": self.source}
        if self.assumed:
            d["review"] = True
        return d


@dataclass
class Circuit:
    design: dict
    lib: dict = field(default_factory=load_library)

    def __post_init__(self):
        self.sim = self.design.get("sim") or {}
        self.parts = [p for p in self.design.get("parts", []) if not p.get("dnp")]
        self.by_ref = {p["ref"]: p for p in self.parts}
        self.on: dict[str, list[tuple[dict, str]]] = {}
        for p in self.parts:
            for pad, net in p.get("pads", {}).items():
                self.on.setdefault(net, []).append((p, pad))
        self._models: dict[str, dict | None] = {}
        self.used_models: dict[str, str] = {}  # mpn -> sha256 of the part model file
        self.used_lib: set[str] = set()

    # ---- parts -------------------------------------------------------------------------------
    def model(self, part: dict) -> dict | None:
        mpn = part.get("mpn", "")
        if mpn not in self._models:
            self._models[mpn] = load_model(mpn)
            if self._models[mpn] is not None:
                self.used_models[mpn] = sha256(MODELS / f"{mpn}.json")
        return self._models[mpn]

    def simdata(self, part: dict) -> dict:
        mpn = part.get("mpn", "")
        if mpn in self.lib and not mpn.startswith("_"):
            self.used_lib.add(mpn)
            return self.lib[mpn]
        return {}

    def kind(self, part: dict) -> str:
        k = _kind(part)
        if k != "other":
            return k
        m = self.model(part)
        if m is None and part.get("footprint", "").split(":")[0] in ("LED_SMD", "LED_THT"):
            return "led"  # an LED with no part model: still found, then reported unverified
        return (m or {}).get("kind", "other")

    def pin(self, part: dict, pad: str) -> dict:
        return ((self.model(part) or {}).get("pins") or {}).get(pad, {})

    def pads_of_type(self, part: dict, kind: str) -> list[str]:
        m = self.model(part) or {}
        return [pad for pad, pin in (m.get("pins") or {}).items()
                if pin.get("type") == kind and part.get("pads", {}).get(pad)]

    def net_of(self, part: dict, pad: str) -> str | None:
        return part.get("pads", {}).get(pad)

    def other_net(self, part: dict, net: str) -> str | None:
        nets = [n for n in part.get("pads", {}).values() if n != net]
        return nets[0] if len(nets) == 1 else None

    def value(self, part: dict) -> float | None:
        unit = {"resistor": "Ω", "capacitor": "F"}.get(_kind(part))
        v = part.get("value", "")
        return parse(v + "Ω", "Ω") if unit == "Ω" and v and (v[-1].isdigit() or v[-1] in "kKmMR") \
            else parse(v, unit)

    def tolerance(self, part: dict) -> tuple[float, str, bool]:
        """(fraction, why, assumed)."""
        if "tolerance" in part:
            return float(part["tolerance"]), "tolerance given in the design", False
        mpn = part.get("mpn", "")
        k = _kind(part)
        if k == "resistor":
            m = re.match(r"^\d{4}W[A-Z0-9]([FJDG])", mpn) or re.match(r"^(?:RC|AC)\d{4}([FJD])", mpn) \
                or re.match(r"^RC-\d{2}[A-Z]\d+([FJD])", mpn) or re.match(r"^RLM\d{2}([FJD])", mpn)
            if m:
                code = m.group(1)
                return {"F": 0.01, "D": 0.005, "G": 0.02, "J": 0.05}[code], f"MPN {mpn}: code {code}", False
            return 0.05, f"no tolerance code found in {mpn or 'the part'}: 5 % assumed", True
        if k == "capacitor":
            m = re.match(r"^CL\d{2}[A-Z]\d{3}([KMJ])", mpn) or re.match(r"^CC\d{4}([KMJ])", mpn)
            if m:
                code = m.group(1)
                return {"K": 0.1, "M": 0.2, "J": 0.05}[code], f"MPN {mpn}: code {code}", False
            return 0.2, f"no tolerance code found in {mpn or 'the part'}: 20 % assumed", True
        return 0.0, "", False

    def package(self, part: dict) -> str | None:
        m = re.search(r":(R|C)_(\d{4})_", part.get("footprint", ""))
        return f"{m.group(1)}_{m.group(2)}" if m else None

    def resistor_rating(self, part: dict) -> tuple[float | None, float | None, str]:
        """(power W, jumper current A, source)."""
        if "power_w" in part:
            return part["power_w"], part.get("jumper_a"), "rating given in the design"
        pk = self.lib.get("_packages", {})
        row = pk.get(self.package(part) or "", {})
        return row.get("power_w"), row.get("jumper_a"), pk.get("source", "") + " (typical for the size)"

    # ---- nets --------------------------------------------------------------------------------
    def meta(self, net: str) -> dict:
        return (self.design.get("nets") or {}).get(net, {})

    def is_ground(self, net: str | None) -> bool:
        if net is None:
            return False
        m = self.meta(net)
        return m.get("voltage") == 0 or net in ("GND", "AGND", "PGND")

    def ambient(self) -> tuple[float, str]:
        if "ambient_c" in self.sim:
            return float(self.sim["ambient_c"]), "design sim.ambient_c"
        return DEFAULT_AMBIENT_C, "assumed 40 C inside a closed printed case (set sim.ambient_c)"

    def rail_rise(self) -> tuple[float, str]:
        if "rail_rise_s" in self.sim:
            return float(self.sim["rail_rise_s"]), "design sim.rail_rise_s"
        return DEFAULT_RAIL_RISE_S, "assumed 1 ms supply ramp (set sim.rail_rise_s after measuring it)"

    def load(self, net: str) -> tuple[float | None, str]:
        loads = self.sim.get("loads", {})
        if net in loads:
            return float(loads[net]["load_a"]), loads[net].get("source", "design sim.loads")
        m = self.meta(net)
        if "load_a" in m:
            return float(m["load_a"]), "design nets." + net + ".load_a" + (
                f" ({m['load_note']})" if m.get("load_note") else "")
        return None, f"no load_a on {net}"

    def copper(self, net: str, source: str = "", load: str = "") -> tuple[float, str, bool]:
        """Copper resistance from the regulator to the load on `net` (ohm, source, known)."""
        cu = self.sim.get("copper_ohm", {})
        if net in cu:
            v = cu[net]
            return (float(v["ohm"]), v.get("source", "design sim.copper_ohm"), True) if isinstance(v, dict) \
                else (float(v), "design sim.copper_ohm", True)
        path = self.sim.get("routed_paths", {}).get(f"{net}:{source}:{load}")
        if path:
            return float(path["ohm"]), path["source"], True
        return 0.0, "not included: routed copper resistance comes from the layout report", False

    def regulator_of(self, net: str) -> tuple[dict, str] | None:
        for p, pad in self.on.get(net, []):
            if self.pin(p, pad).get("type") == "power_out" and self.kind(p) in (
                    "ldo", "boost", "buck", "buck_boost", "buckboost", "charger", "load_switch"):
                return p, pad
        return None

    def supply_range(self, part: dict) -> Range | None:
        """Range of the first power_in net of a part (its VDD)."""
        for pad in self.pads_of_type(part, "power_in"):
            return self.net_range(self.net_of(part, pad))
        return None

    def net_range(self, net: str | None, current: float = 0.0, _seen: frozenset = frozenset()) -> Range | None:
        if net is None or net in _seen:
            return None
        if self.is_ground(net):
            return Range(0.0, 0.0, 0.0, "ground")
        seen = _seen | {net}
        over = (self.sim.get("nets") or {}).get(net)
        m = self.meta(net)
        if over:
            lo, hi = float(over["min"]), float(over["max"])
            return Range(lo, float(over.get("nom", m.get("voltage", (lo + hi) / 2))), hi,
                         over.get("source", f"design sim.nets.{net}"))
        if "min_voltage" in m:
            hi = float(m.get("max_voltage", m.get("voltage", m["min_voltage"])))
            return Range(float(m["min_voltage"]), float(m.get("voltage", hi)), hi,
                         f"design nets.{net}: min_voltage / voltage" + (f" ({m['note']})" if m.get("note") else ""))
        reg = self.regulator_of(net)
        if reg:
            r = self.regulator_range(*reg)
            if r:
                return r
        if re.fullmatch(r"V?BUS|VBUS\w*|USB_5V|VUSB", net):
            return Range(USB_VBUS[0], 5.0, USB_VBUS[1], USB_VBUS_SOURCE)
        path = self.power_path_range(net, current, seen)
        if path:
            return path
        if "voltage" in m:
            v = float(m["voltage"])
            return Range(v * (1 - ASSUMED_BAND), v, v * (1 + ASSUMED_BAND),
                         f"design nets.{net}.voltage {v:g} V with an assumed +-5 % (no tolerance known)",
                         assumed=True)
        return None

    def regulator_range(self, part: dict, pad: str) -> Range | None:
        data = self.simdata(part)
        nominal = self.pin(part, pad).get("voltage")
        if data.get("vout_v"):
            lo, hi = data["vout_v"]
            return Range(lo, nominal or (lo + hi) / 2, hi, f"{part['ref']} {part.get('mpn')}: {data['vout_source']}")
        if data.get("vout_tol") and nominal:
            t = data["vout_tol"]
            return Range(nominal * (1 - t), nominal, nominal * (1 + t),
                         f"{part['ref']} {part.get('mpn')}: {data['vout_source']}")
        if nominal:
            return Range(nominal * (1 - ASSUMED_BAND), nominal, nominal * (1 + ASSUMED_BAND),
                         f"{part['ref']} {part.get('mpn')} output {nominal:g} V; accuracy not in the simulation "
                         "library, +-5 % assumed", assumed=True)
        return None

    def power_path_range(self, net: str, current: float, seen: frozenset) -> Range | None:
        """A net fed through diodes (anode side) or P-MOSFETs (source/drain) from nets with known ranges:
        the low end is the weakest source less its drop at `current`, the high end the strongest."""
        sources = []
        for p, pad in self.on.get(net, []):
            k = self.kind(p)
            m = self.model(p) or {}
            if k == "diode" and self.pin(p, pad).get("type") == "cathode":
                anode = next((self.net_of(p, a) for a, pin in m["pins"].items() if pin.get("type") == "anode"), None)
                r = self.net_range(anode, current, seen)
                vf = (m.get("limits") or {}).get("vf_v_at_1a")
                if r and vf is not None:
                    sources.append((r.lo - vf, r.hi, f"{anode} through {p['ref']} (VF {vf:g} V at 1 A, "
                                                       "used as the drop at any current)"))
            if k == "pmos" and self.pin(p, pad).get("name") in ("S", "D"):
                other_pad = "3" if self.pin(p, pad).get("name") == "S" else "2"
                other_pad = next((pp for pp, pin in m["pins"].items()
                                  if pin.get("name") in ("S", "D") and pp != pad), other_pad)
                other = self.net_of(p, other_pad)
                r = self.net_range(other, current, seen)
                rds = next((v for k2, v in (m.get("limits") or {}).items() if k2.startswith("rds_on_ohm")), None)
                if r and rds is not None:
                    sources.append((r.lo - current * rds, r.hi,
                                    f"{other} through {p['ref']} ({rds:g} ohm x {current:g} A)"))
        if not sources:
            return None
        lo = min(s[0] for s in sources)
        hi = max(s[1] for s in sources)
        nom = self.meta(net).get("voltage", (lo + hi) / 2)
        return Range(lo, float(nom), hi, "power path: " + "; ".join(s[2] for s in sources))
