"""A charger setting must not relax checks on other designs."""
from autoeda.checks.design_check import check, load_model
from autoeda.project import fingerprints, save
from autoeda.schematic import flag_nets


def circuit(*values, setting="ILIM500_4V2"):
    mpn = "BQ25185DLHR"
    charger = {"ref": "U1", "mpn": mpn, "footprint": load_model(mpn)["footprint"],
               "pads": {"7": "VSET", "5": "GND"}}
    if setting is not None:
        charger["resistor_setting"] = setting
    resistors = [{"ref": f"R{i}", "footprint": "Resistor_SMD:R_0603_1608Metric",
                  "value": value, "pads": {"1": "VSET", "2": "GND"}}
                 for i, value in enumerate(values, 1)]
    return {"parts": [charger, *resistors], "nets": {"VSET": {}, "GND": {"voltage": 0}}}


def programming_errors(*values, **kwargs):
    # Other charger pins are intentionally absent in this minimal fixture.
    return [x.message for x in check(circuit(*values, **kwargs)) if x.severity == "error"
            and ("ILIM/VSET" in x.message or "programming resistor" in x.message)]


def test_setting_is_local_and_exclusive():
    assert not programming_errors("18k")
    assert programming_errors("13k")
    assert programming_errors("18k", "100k")
    assert programming_errors()
    assert programming_errors("18k", setting="invalid")
    assert not programming_errors("13k", setting=None)
    assert programming_errors("18k", setting=None)


def test_setting_invalidates_parts_and_circuit_only_downstream(tmp_path):
    path = tmp_path / "design.json"
    save(path, circuit("18k", setting=None))
    old = fingerprints(tmp_path)
    save(path, circuit("18k"))
    new = fingerprints(tmp_path)
    for key in ("spec", "concept"):
        assert old[key] == new[key]
    for key in ("parts", "schematic", "layout", "order"):
        assert old[key] != new[key]


def test_connector_data_does_not_acquire_power_drivers():
    design = {"parts": [{"ref": "J1", "pads": {"1": "VCC", "2": "DATA", "3": "VIN"}},
                        {"ref": "U1", "pads": {"1": "VIN", "2": "DATA"}}],
              "nets": {"VCC": {"voltage": 3.3}, "VIN": {}, "DATA": {}}}
    models = {"U1": {"pins": {"1": {"type": "power_in"}, "2": {"type": "bidir"}}}}
    assert set(flag_nets(design, models)) == {"VCC", "VIN"}
    models["U1"]["pins"]["1"]["type"] = "power_out"
    assert flag_nets(design, models) == ["VCC"]
