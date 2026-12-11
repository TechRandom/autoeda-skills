"""Create a disposable 50 mA demonstration board without changing the original 200 mA target."""

import argparse
import json
from pathlib import Path


def example():
    design = json.loads(Path(__file__).with_name("design.json").read_bytes())
    design.update(schema_version=1, name="usb_ldo_50ma",
                  description="Bench example with 50 mA total regulator load, including indicator")
    design["nets"]["+3V3"].update(load_a=0.05, max_a=0.05, load_note="Demo total including LED")
    design["nets"]["VBUS"].update(max_a=0.055, note="Demo input budget, no external VBUS load")
    design["intent"] = {"version": 1, "assertions": [
        {"kind": "net", "net": "+3V3", "source": "U1.VOUT", "voltage": 3.3},
        {"kind": "connected", "pins": ["J1.A4", "U1.VIN", "J2.1"]},
        {"kind": "connected", "pins": ["U1.VOUT", "J2.2", "C2.1"]},
        {"kind": "separate", "pins": ["J2.1", "J2.2", "J2.3"]},
        {"kind": "no_connect", "pins": ["J1.A8", "J1.B8"]},
        {"kind": "test_access", "nets": ["+3V3", "GND"]},
    ]}
    return design


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    path = parser.parse_args().destination
    design = example()
    path.mkdir(parents=True)
    (path / "design.json").write_bytes((json.dumps(design, indent=2) + "\n").encode())
    print(path)
