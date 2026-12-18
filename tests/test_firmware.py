"""Firmware contract and operating states on a small synthetic board with real pin models."""

import json
from pathlib import Path

import pytest

from autoeda import firmware

R = "Resistor_SMD:R_0603_1608Metric"


def res(ref, a, b, value):
    return {"ref": ref, "footprint": R, "value": value, "mpn": "", "pads": {"1": a, "2": b}}


def board() -> dict:
    """ESP32 module, a switched sensor rail, a battery gauge interrupt and a battery divider."""
    parts = [
        {"ref": "U1", "footprint": "RF_Module:ESP32-WROOM-32E", "mpn": "ESP32-WROOM-32E-N4",
         "pads": {"1": "GND", "2": "+3V3", "3": "EN", "25": "BOOT", "33": "I2C_SDA", "36": "I2C_SCL",
                  "26": "SENS_EN", "8": "GAUGE_ALRT", "7": "VBAT_SENSE", "35": "UART_TX", "34": "UART_RX"}},
        {"ref": "U2", "footprint": "Package_TO_SOT_SMD:SOT-23-5", "mpn": "RT9013-33GB",
         "pads": {"1": "+3V3", "2": "GND", "3": "SENS_EN", "5": "+3V3_SW"}},
        {"ref": "U3", "footprint": "Sensor_Humidity:Sensirion_DFN-4_1.5x1.5mm_P0.8mm_SHT4x_NoCentralPad",
         "mpn": "SHT40-CD1B-R3", "pads": {"1": "I2C_SDA", "2": "I2C_SCL", "3": "+3V3_SW", "4": "GND"}},
        {"ref": "U4", "footprint": "Package_DFN_QFN:TDFN-14-1EP_3x3mm_P0.4mm_EP1.78x2.35mm", "mpn": "MAX17260SETD+",
         "pads": {"6": "VBAT", "8": "GND", "12": "GAUGE_ALRT", "13": "I2C_SDA", "14": "I2C_SCL"}},
        res("R1", "I2C_SDA", "+3V3_SW", "4.7k"), res("R2", "I2C_SCL", "+3V3_SW", "4.7k"),
        res("R3", "SENS_EN", "GND", "100k"), res("R4", "GAUGE_ALRT", "+3V3", "100k"),
        res("R5", "BOOT", "+3V3", "10k"), res("R6", "EN", "+3V3", "10k"),
        res("R7", "VBAT", "VBAT_SENSE", "1M"), res("R8", "VBAT_SENSE", "GND", "1M"),
        {"ref": "SW1", "footprint": "Button_Switch_SMD:SW_SPST_TL3342", "pads": {"1": "BOOT", "2": "GND"}},
        {"ref": "SW2", "footprint": "Button_Switch_SMD:SW_SPST_TL3342", "pads": {"1": "EN", "2": "GND"}},
        {"ref": "J1", "footprint": "Connector_PinHeader_2.54mm:PinHeader_1x04_P2.54mm_Vertical",
         "pads": {"1": "UART_TX", "2": "UART_RX", "3": "+3V3", "4": "GND"}},
    ]
    fw = {
        "target": "sensor-fw 1.0",
        "board_id": {"method": "adc", "net": "VBAT_SENSE", "value": "rev A"},
        "signals": {
            "SENS_EN": {"dir": "out", "active": "high", "symbol": "PIN_SENS_EN"},
            "GAUGE_ALRT": {"dir": "in", "active": "low", "irq": "falling", "wake": ["deep_sleep"]},
            "VBAT_SENSE": {"dir": "analog", "function": "adc"},
            "BOOT": {"dir": "in", "function": "boot button", "active": "low"},
        },
        "ignore": {"EN": "hardware reset, not a GPIO"},
        "buses": {
            "i2c0": {"protocol": "i2c", "speed_hz": 100000, "nets": {"sda": "I2C_SDA", "scl": "I2C_SCL"},
                     "devices": [{"ref": "U3", "address": "0x44"}, {"ref": "U4", "address": "0x36"}]},
            "uart0": {"protocol": "uart", "speed_hz": 115200, "nets": {"tx": "UART_TX", "rx": "UART_RX"}},
        },
        "rails": {"+3V3_SW": {"enable": "SENS_EN", "active": "high", "reset": "off", "settle_ms": 1}},
        "modes": {"active": {"levels": {"SENS_EN": "high"}},
                  "deep_sleep": {"budget_ua": 20, "loads_ua": {"U1": 8}}},
        "straps": {"U1.IO0": {"boot": "high", "source": "ESP32-WROOM-32E datasheet p13"}},
        "capabilities": {"ESP32-WROOM-32E-N4": {"wake": {"deep_sleep": ["IO0", "IO2", "IO4", "IO12", "IO13", "IO14",
                                                                         "IO15", "IO25", "IO26", "IO27", "IO32",
                                                                         "IO33", "IO34", "IO35", "IO36", "IO39"]}}},
        "programming": {"interface": "uart", "pins": ["U1.TXD0", "U1.RXD0"], "boot": "U1.IO0", "reset": "U1.EN",
                        "enclosed": False},
        "expect": {"source": "fw/board_pins.h", "target": "sensor-fw 1.0",
                   "pins": {"SENS_EN": "GPIO4", "GAUGE_ALRT": 32, "VBAT_SENSE": "U1.IO35", "BOOT": "IO0",
                            "I2C_SDA": 21, "I2C_SCL": 22, "UART_TX": 1, "UART_RX": 3}},
    }
    return {"name": "fwtest", "nets": {"+3V3": {"voltage": 3.3}, "+3V3_SW": {"voltage": 3.3},
                                       "VBAT": {"voltage": 3.7}, "GND": {"voltage": 0}},
            "parts": parts, "firmware": fw}


def run(tmp_path, design, baseline=None, name="b"):
    d = tmp_path / name
    d.mkdir()
    if any(p.get("mpn") == "EXAMPLE-BUFFER" for p in design["parts"]):
        models = d / "library/models"
        models.mkdir(parents=True)
        (models / "EXAMPLE-BUFFER.json").write_text(json.dumps({
            "mpn": "EXAMPLE-BUFFER", "kind": "logic", "pins": {
                "2": {"name": "A", "type": "input"}, "3": {"name": "GND", "type": "ground"},
                "4": {"name": "Y", "type": "output"}, "5": {"name": "VCC", "type": "power_in"}}}))
    (d / "design.json").write_text(json.dumps(design), encoding="utf-8")
    base = None
    if baseline is not None:
        base = tmp_path / (name + "_base")
        base.mkdir()
        (base / "design.json").write_text(json.dumps(baseline), encoding="utf-8")
    return firmware.run(d, baseline=base)


def part(d, ref):
    return next(p for p in d["parts"] if p["ref"] == ref)


def msgs(r, severity=None, check=None):
    return [f["message"] for f in r["findings"] if (severity is None or f["severity"] == severity)
            and (check is None or f["check"] == check)]


def test_good_board_passes_and_maps_pins(tmp_path):
    r = run(tmp_path, board())
    assert r["status"] == "passed", [f for f in r["findings"] if f["severity"] in ("error", "unverified")]
    fm = r["firmware_map"]
    assert fm["SENS_EN"] == {"controller": "U1", "pad": "26", "pin": "IO4", "gpio": 4, "symbol": "PIN_SENS_EN"}
    assert fm["UART_TX"]["gpio"] == 1 and fm["I2C_SDA"]["bus"] == "i2c0.sda"
    assert "#define PIN_SENS_EN 4" in r["pins_h"]
    assert {x["rail"]: x["state"] for x in r["rails_at_reset"]} == {"+3V3_SW": "off"}
    sleep = r["modes"]["deep_sleep"]
    assert "+3V3_SW" in sleep["rails_off"]  # derived from SENS_EN idling low
    assert sleep["total_ua"] == pytest.approx(9.85, abs=0.01)  # 1.85 µA divider + 8 µA declared module load
    assert all(x["match"] for x in r["expect"])
    steps = [s["step"] for s in r["handoff"]["init"]]
    assert steps.index("write low to PIN_SENS_EN before making it an output") < \
        steps.index("set SENS_EN high to power +3V3_SW, wait 1 ms")
    assert any("GAUGE_ALRT" in b for b in r["handoff"]["bench"])
    assert "## Bench checks" in r["handoff"]["markdown"]


def test_without_contract_the_map_is_derived_but_unverified(tmp_path):
    d = board()
    d.pop("firmware")
    r = run(tmp_path, d)
    assert r["status"] == "unverified"
    assert r["firmware_map"]["GAUGE_ALRT"]["gpio"] == 32
    assert any("no firmware block" in m for m in msgs(r, "unverified"))
    assert any("no required boot level" in m for m in msgs(r, "unverified", "straps"))


def test_undeclared_signal_is_a_coverage_gap(tmp_path):
    d = board()
    part(d, "U1")["pads"]["9"] = "SPARE"
    part(d, "J1")["pads"]["5"] = "SPARE"
    r = run(tmp_path, d)
    assert r["status"] == "unverified" and "SPARE" in r["coverage"]["undeclared"]


def test_floating_enable_at_reset_fails(tmp_path):
    d = board()
    d["parts"] = [p for p in d["parts"] if p["ref"] != "R3"]
    r = run(tmp_path, d)
    assert r["status"] == "failed"
    assert any("enable SENS_EN floats" in m for m in msgs(r, "error", "rails"))


def test_enable_pull_contradicting_the_contract_fails(tmp_path):
    d = board()
    part(d, "R3")["pads"]["2"] = "+3V3"
    r = run(tmp_path, d)
    assert any("+3V3_SW is on at reset" in m for m in msgs(r, "error", "rails"))


def test_strap_pulled_the_wrong_way_fails(tmp_path):
    d = board()
    part(d, "R5")["pads"]["2"] = "GND"
    r = run(tmp_path, d)
    assert any("must be high at boot" in m for m in msgs(r, "error", "straps"))


def test_strap_driven_by_peripheral_of_unknown_reset_state(tmp_path):
    d = board()
    d["parts"].append({"ref": "U5", "footprint": "Package_TO_SOT_SMD:SOT-353_SC-70-5", "mpn": "EXAMPLE-BUFFER",
                       "pads": {"2": "SENS_EN", "3": "GND", "4": "BOOT", "5": "+3V3"}})
    r = run(tmp_path, d)
    assert any("U5.Y" in m and "reset state is not declared" in m for m in msgs(r, "unverified", "straps"))
    d["firmware"]["reset_states"] = {"U5.Y": "low"}
    r = run(tmp_path, d, name="c")
    assert any("must be high at boot; BOOT is low" in m for m in msgs(r, "error", "straps"))


def test_wake_source_on_a_rail_that_is_off_in_sleep(tmp_path):
    d = board()
    part(d, "U4")["pads"]["6"] = "+3V3_SW"
    part(d, "R4")["pads"]["2"] = "+3V3_SW"
    r = run(tmp_path, d)
    errs = msgs(r, "error", "wake")
    assert any("source U4 is unpowered" in m for m in errs)
    assert any("pull-up R4 goes to +3V3_SW, off in deep_sleep" in m for m in errs)


def test_open_drain_interrupt_without_pull_up(tmp_path):
    d = board()
    d["parts"] = [p for p in d["parts"] if p["ref"] != "R4"]
    r = run(tmp_path, d)
    assert any("needs a pull-up" in m for m in msgs(r, "error", "wake"))


def test_wake_capability_unknown_then_wrong(tmp_path):
    d = board()
    d["firmware"].pop("capabilities")
    r = run(tmp_path, d)
    assert r["status"] == "unverified" and any("can wake deep_sleep is not declared" in m for m in msgs(r))
    d["firmware"]["capabilities"] = {"U1": {"wake": {"deep_sleep": ["IO0"]}}}
    r = run(tmp_path, d, name="c")
    assert any("cannot wake deep_sleep" in m for m in msgs(r, "error", "wake"))


def test_level_wake_held_active_fires_at_once(tmp_path):
    d = board()
    d["firmware"]["signals"]["GAUGE_ALRT"]["irq"] = "low"
    d["firmware"]["modes"]["deep_sleep"]["levels"] = {"GAUGE_ALRT": "low"}
    r = run(tmp_path, d)
    assert any("fires at once" in m for m in msgs(r, "error", "wake"))


def test_pull_up_into_unpowered_sensor_and_driven_line(tmp_path):
    d = board()
    part(d, "R1")["pads"]["2"] = "+3V3"
    r = run(tmp_path, d)
    warn = msgs(r, "warning", "power-off")
    assert any("R1 pulls I2C_SDA to +3V3 while U3.SDA is unpowered" in m for m in warn)
    d["firmware"]["modes"]["deep_sleep"]["levels"] = {"I2C_SCL": "high"}
    r = run(tmp_path, d, name="c")
    assert any("I2C_SCL is high" in m and "U3.SCL" in m for m in msgs(r, "error", "power-off"))
    d["firmware"]["tolerant"] = ["U3"]
    r = run(tmp_path, d, name="t")
    assert not msgs(r, "error", "power-off")


def test_sleep_budget_exceeded_by_divider(tmp_path):
    d = board()
    part(d, "R7")["value"] = part(d, "R8")["value"] = "10k"
    r = run(tmp_path, d)
    sleep = r["modes"]["deep_sleep"]
    assert sleep["contributors"][0] == {"refs": ["R7", "R8"], "path": "divider via VBAT_SENSE", "ua": 185.0}
    assert any("over the 20 µA budget" in m for m in msgs(r, "error", "current"))


def test_shared_push_pull_drivers_need_distinct_selects(tmp_path):
    d = board()
    part(d, "U1")["pads"].update({"9": "BUSY", "10": "SEL_A", "11": "SEL_B"})
    for ref, sel in (("U5", "SEL_A"), ("U6", "SEL_B")):
        d["parts"].append({"ref": ref, "footprint": "Package_TO_SOT_SMD:SOT-353_SC-70-5", "mpn": "EXAMPLE-BUFFER",
                           "pads": {"2": sel, "3": "GND", "4": "BUSY", "5": "+3V3"}})
    d["firmware"]["signals"].update({"BUSY": {"dir": "in"}, "SEL_A": {"dir": "out", "active": "high"},
                                     "SEL_B": {"dir": "out", "active": "high"}})
    d["firmware"]["expect"]["pins"].update({"BUSY": 33, "SEL_A": 25, "SEL_B": 26})
    r = run(tmp_path, d)
    assert any("BUSY: push-pull drivers U5.Y, U6.Y can fight" in m for m in msgs(r, "error", "drivers"))
    d["firmware"]["shared"] = [{"net": "BUSY", "select": {"U5.Y": "SEL_A", "U6.Y": "SEL_B"}, "why": "OE"}]
    r = run(tmp_path, d, name="ok")
    assert not msgs(r, "error", "drivers")
    d["firmware"]["shared"][0]["select"]["U6.Y"] = "SEL_A"
    r = run(tmp_path, d, name="same")
    assert any("share select SEL_A" in m for m in msgs(r, "error", "drivers"))


def test_spi_devices_on_one_select_and_floating_select(tmp_path):
    d = board()
    part(d, "U1")["pads"].update({"9": "SPI_CS", "10": "SPI_MISO"})
    for ref in ("U5", "U6"):
        d["parts"].append({"ref": ref, "footprint": "Package_TO_SOT_SMD:SOT-353_SC-70-5", "mpn": "EXAMPLE-BUFFER",
                           "pads": {"2": "SPI_CS", "3": "GND", "4": "SPI_MISO", "5": "+3V3"}})
    d["firmware"]["buses"]["spi0"] = {"protocol": "spi", "speed_hz": 8000000,
                                      "nets": {"miso": "SPI_MISO", "cs": "SPI_CS"},
                                      "devices": [{"ref": "U5", "cs": "SPI_CS"}, {"ref": "U6", "cs": "SPI_CS"}]}
    r = run(tmp_path, d)
    assert any("U5, U6 share select SPI_CS" in m for m in msgs(r, "error", "buses"))
    assert any("may be selected before firmware runs" in m for m in msgs(r, "warning", "buses"))


def test_i2c_without_pull_ups_and_duplicate_address(tmp_path):
    d = board()
    d["parts"] = [p for p in d["parts"] if p["ref"] != "R2"]
    d["firmware"]["buses"]["i2c0"]["devices"][1]["address"] = "0x44"
    r = run(tmp_path, d)
    assert any("SCL (I2C_SCL) has no pull-up" in m for m in msgs(r, "error", "buses"))
    assert any("share address 0x44" in m for m in msgs(r, "error", "buses"))


def test_firmware_definition_disagrees_with_board(tmp_path):
    d = board()
    d["firmware"]["expect"]["pins"]["SENS_EN"] = "GPIO5"
    d["firmware"]["expect"]["pins"]["DISP_BUSY"] = 18
    r = run(tmp_path, d)
    errs = msgs(r, "error", "expect")
    assert any("expects SENS_EN on GPIO5; the board has it on U1.IO4" in m for m in errs)
    assert any("DISP_BUSY" in m for m in errs)


def test_output_on_input_only_pin(tmp_path):
    d = board()
    d["firmware"]["signals"]["VBAT_SENSE"]["dir"] = "out"
    r = run(tmp_path, d)
    assert any("input-only" in m for m in msgs(r, "error", "signals"))


def test_programming_without_access(tmp_path):
    d = board()
    d["parts"] = [p for p in d["parts"] if p["ref"] != "SW2"]
    r = run(tmp_path, d)
    assert any("programming reset U1.EN (EN) reaches no connector" in m for m in msgs(r, "error", "programming"))


def test_expander_output_retained_across_reset(tmp_path):
    d = board()
    d["parts"].append({"ref": "U7", "footprint": "Package_SO:TSSOP-16_4.4x5mm_P0.65mm", "mpn": "TCA9538PWR",
                       "pads": {"16": "+3V3", "8": "GND", "15": "I2C_SDA", "14": "I2C_SCL", "4": "LED_EN"}})
    d["parts"].append(res("R9", "LED_EN", "GND", "100k"))
    d["firmware"]["signals"]["LED_EN"] = {"dir": "out", "active": "high", "owner": "U7"}
    d["firmware"]["expect"]["pins"]["LED_EN"] = "U7.P0"
    r = run(tmp_path, d)
    assert r["firmware_map"]["LED_EN"]["controller"] == "U7"
    assert any("keeps its output across a controller reset" in m for m in msgs(r, "warning", "signals"))


# ---- revision comparison -------------------------------------------------------------------
def test_moved_pin_with_unchanged_target_fails(tmp_path):
    base, cur = board(), board()
    pads = part(cur, "U1")["pads"]
    pads.pop("26")
    pads["29"] = "SENS_EN"  # IO4 -> IO5
    cur["firmware"]["expect"]["pins"]["SENS_EN"] = "IO5"
    r = run(tmp_path, cur, base)
    ch = r["changes"]
    assert {"signal": "SENS_EN", "before": "U1.IO4", "after": "U1.IO5", "kind": "moved"} in ch["signals"]
    assert ch["binary_compatible"] is False
    assert any("old binary does not fit" in m for m in msgs(r, "error", "changes"))
    assert any("cannot tell this board from the baseline" in m for m in msgs(r, "warning", "changes"))
    assert any("IO5" in b and "was U1.IO4" in b for b in r["handoff"]["bench"])
    cur["firmware"]["target"] = cur["firmware"]["expect"]["target"] = "sensor-fw 1.1"
    cur["firmware"]["board_id"]["value"] = "rev B"
    r = run(tmp_path, cur, base, name="bumped")
    assert not msgs(r, "error", "changes") and r["status"] == "passed"


def test_former_output_now_driven_by_a_device(tmp_path):
    """The SD-enable output pad becomes a display BUSY input: old firmware would fight the new driver."""
    base, cur = board(), board()
    part(base, "U1")["pads"]["9"] = "SD_EN"
    base["parts"].append(res("R10", "SD_EN", "GND", "100k"))
    base["firmware"]["signals"]["SD_EN"] = {"dir": "out", "active": "high"}
    part(cur, "U1")["pads"]["9"] = "DISP_BUSY"
    cur["parts"].append({"ref": "U5", "footprint": "Package_TO_SOT_SMD:SOT-353_SC-70-5", "mpn": "EXAMPLE-BUFFER",
                         "pads": {"2": "SENS_EN", "3": "GND", "4": "DISP_BUSY", "5": "+3V3"}})
    cur["firmware"]["signals"]["DISP_BUSY"] = {"dir": "in", "active": "high"}
    cur["firmware"]["expect"]["pins"]["DISP_BUSY"] = 33
    r = run(tmp_path, cur, base)
    assert r["changes"]["contention"][0]["drivers"] == ["U5.Y"]
    assert any("was output SD_EN and is now DISP_BUSY" in m for m in msgs(r, "error", "changes"))


def test_protocol_change_without_pin_change(tmp_path):
    base, cur = board(), board()
    cur["firmware"]["buses"]["i2c0"]["speed_hz"] = 400000
    cur["parts"].append({"ref": "U8", "footprint": "Sensor_Humidity:Sensirion_DFN-4_1.5x1.5mm_P0.8mm_SHT4x_NoCentralPad",
                         "mpn": "SHT40-CD1B-R3", "pads": {"1": "I2C_SDA", "2": "I2C_SCL", "3": "+3V3", "4": "GND"}})
    r = run(tmp_path, cur, base)
    ch = r["changes"]
    assert not ch["pins"] and not ch["signals"]
    whats = [p["what"] for p in ch["protocol"]]
    assert "i2c0.speed_hz 100000 -> 400000" in whats
    assert any(w.startswith("U8 (SHT40-CD1B-R3) added") for w in whats)
    assert any("no pin moved, but protocol behaviour changed" in m for m in msgs(r, "warning", "changes"))
    assert any("target 'sensor-fw 1.0' is unchanged" in m for m in msgs(r, "error", "changes"))


def test_renamed_net_is_compatible(tmp_path):
    base, cur = board(), board()
    text = json.dumps(cur).replace("GAUGE_ALRT", "FG_ALERT")
    cur = json.loads(text)
    r = run(tmp_path, cur, base)
    assert [p["kind"] for p in r["changes"]["pins"]] == ["renamed"]
    assert r["changes"]["signals"] == []
    assert r["changes"]["binary_compatible"] is True
    assert not msgs(r, "error", "changes")


def test_run_folder_input_and_written_outputs(tmp_path):
    run_dir = tmp_path / "out" / "runs" / "20261217T000000-abcdef12"
    run_dir.mkdir(parents=True)
    (run_dir / "design.json").write_text(json.dumps(board()), encoding="utf-8")
    r = firmware.run(run_dir, out=tmp_path / "fw")
    assert r["schema"] == firmware.SCHEMA and r["status"] == "passed"
    pm = json.loads((tmp_path / "fw" / "pinmap.json").read_text(encoding="utf-8"))
    assert pm["signals"]["GAUGE_ALRT"]["gpio"] == 32
    assert (tmp_path / "fw" / "pins.h").read_text(encoding="utf-8").count("#define") == 8  # EN has no GPIO number
    assert (tmp_path / "fw" / "handoff.md").read_text(encoding="utf-8").startswith("# Firmware handoff")
    json.dumps(r)  # JSON-ready


def test_unknown_fields_and_bad_enums_are_reported(tmp_path):
    d = board()
    d["firmware"]["signals"]["SENS_EN"]["irq"] = "sideways"
    d["firmware"]["sleep"] = {}
    d["firmware"]["signals"]["NOPE"] = {"dir": "in"}
    r = run(tmp_path, d)
    assert any("irq is 'sideways'" in m for m in msgs(r, "error", "declaration"))
    assert any("firmware.sleep is not a known field" in m for m in msgs(r, "warning"))
    assert any("no pad is on net NOPE" in m for m in msgs(r, "error", "signals"))


def test_example_without_controller_is_unverified():
    r = firmware.run(Path(__file__).parents[1] / "spike/usb_ldo")
    assert r["status"] == "unverified"
    json.dumps(r)


def test_physical_slot_straps_and_project_models(tmp_path):
    d = board()
    part(d, "U1")["pads"]["9"] = "BUSY"
    d["firmware"]["signals"]["BUSY"] = {"dir": "in"}
    d["firmware"]["shared"] = [{"net": "BUSY", "select": {"U5.Y": "GND", "U6.Y": "+3V3"}}]
    for ref in ("U5", "U6"):
        d["parts"].append({"ref": ref, "mpn": "SLOT", "footprint": "Test:Slot", "pads": {"1": "BUSY", "2": "GND"}})
    p = tmp_path / "library/models"
    p.mkdir(parents=True)
    (p / "SLOT.json").write_text(json.dumps({"mpn": "SLOT", "kind": "sensor", "pins": {
        "1": {"name": "Y", "type": "tri_state", "slot_pin": "2"}, "2": {"name": "LR", "type": "input"}}}))
    (tmp_path / "design.json").write_text(json.dumps(d))
    r = firmware.run(tmp_path)
    assert any("simultaneous drivers" in m for m in msgs(r, "error", "drivers"))
    part(d, "U6")["pads"]["2"] = "+3V3"
    (tmp_path / "design.json").write_text(json.dumps(d))
    assert not msgs(firmware.run(tmp_path), "error", "drivers")

def test_device_behind_buffer_requires_protocol_review(tmp_path):
    base = board()
    def sensor(ref):
        return {"ref": ref, "footprint": "Test:Sensor", "mpn": "DEMO", "pads": {"1": "STREAM", "2": "GND"}}
    base["parts"].append(sensor("U7"))
    cur = json.loads(json.dumps(base))
    cur["parts"].append(sensor("U8"))
    r = run(tmp_path, cur, base)
    assert not r["changes"]["pins"]
    assert any("U8 added on shared" in p["what"] for p in r["changes"]["protocol"])
    assert r["changes"]["binary_compatible"] is None
