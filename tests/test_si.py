"""Independent analytic limits and end-to-end checks for channel screening."""

import hashlib

import pytest

from autoeda.checks.field import cross_section
from autoeda.kicad import audit, sections
from autoeda.sim import si, touchstone

np = pytest.importorskip("numpy")
pytest.importorskip("scipy")


def test_sparse_long_route_matches_single_transmission_line():
    def transfer(segments):
        network = object.__new__(si.Network)
        n = segments + 1
        network.nodes = list(range(2 * n))
        network.inputs = [0, n]
        network.outputs = [n - 1, 2 * n - 1]
        network.source = network.load = 45
        network.shunts = network.links = []
        network.lines = [
            (base + i, base + i + 1, 45, 250e-12 / segments)
            for base in (0, n)
            for i in range(segments)
        ]
        return network.transfer(np.array([5e6, 50e6, 480e6, 1.1e9]))

    np.testing.assert_allclose(transfer(30), transfer(1), rtol=1e-8)


def test_homogeneous_twin_line_and_mesh_convergence():
    # Vacuum and uniform dielectric must differ by sqrt(er). A different
    # edge gap or distance to a reference must change the result.
    def z(gap, er=4, top=0.3, n=12):
        return cross_section(0.16, 0.16, gap, 0.015, 0.3, top, er, resolution=n)

    ohm, delay = z(0.2)
    assert z(0.2, 1)[0] == pytest.approx(2 * ohm)
    assert delay == pytest.approx(2 / 0.299792458)
    assert z(0.1)[0] < ohm < z(0.5)[0]
    assert z(0.2, top=0.1)[0] < ohm
    assert z(0.2, n=20)[0] == pytest.approx(ohm, rel=0.025)
    assert (
        85
        < cross_section(0.16, 0.16, 0.20, 0.035, 0.0994, None, 4.1, resolution=12)[0]
        < 103
    )
    with pytest.raises(ValueError):
        z(-0.1)


def test_stack_dimensions():
    d = {
        "board": {
            "stack": {
                "dielectric_mm": [0.12, 0.4, 0.11],
                "copper_mm": [0.035, 0.015, 0.015, 0.035],
            }
        }
    }
    stack = audit.stack_for(d, ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"])
    assert sections._geometry(stack, ["In1.Cu", "In2.Cu"], "F.Cu")[2:] == (0.12, None)
    assert stack.barrel_mm("In1.Cu", "In2.Cu") == pytest.approx(0.415)
    with pytest.raises(ValueError):
        audit.stack_for(d, ["F.Cu", "B.Cu"])


def make_model(path):
    m = np.zeros((6, 6))
    m[0, 4] = m[4, 0] = m[2, 5] = m[5, 2] = 0.92
    row = " ".join(f"{v} 0" for v in m.ravel())
    path.write_text(f"! sample\n# MHz S RI R 50\n1 {row}\n2400 {row}\n")


def test_switch_selection_and_frequency_range(tmp_path):
    path = tmp_path / "device.s6p"
    make_model(path)
    model, meta = touchstone.read(path, [1, 3, 5, 6])
    assert meta["unused_ports_matched"] == 2
    assert meta["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert model[1][0, 0, 2] == pytest.approx(0.92)
    y = touchstone.admittance(model, np.array([2e8]))[0]
    assert y[0, 2].real < 0 and abs(y[1, 2]) < 1e-10
    with pytest.raises(ValueError):
        touchstone.admittance(model, np.array([0.0]))
    with pytest.raises(ValueError):
        touchstone.read(path, [1, 1, 3, 4])
    with pytest.raises(ValueError):
        touchstone.filename("../bad.s6p")
    path.write_text("# MHz S RI R 50\n1 0 1")
    with pytest.raises(ValueError):
        touchstone.read(path, [1, 3, 5, 6])


def setup():
    stack = audit.stack_for({"board": {}}, ["F.Cu", "B.Cu"])
    spec = dict(
        name="test",
        orientations={"A": ["J1.1", "J1.2"]},
        legs=[dict(nets=["P", "N"], to=["U1.1", "U1.2"])],
        speed_mbps=480,
        si={"connector_pf": 0, "via_pf": 0, "load_pf": 0, "pad_pf": 0},
    )
    dump = dict(tracks=[], vias=[], pads=[], copper_layers=stack.layers)
    for i, n in enumerate(("P", "N")):
        dump["tracks"].append(
            dict(net=n, layer="F.Cu", id=n, start=[0, i], end=[25, i], w=0.16)
        )
        for x, r in [(0, "J1"), (25, "U1")]:
            dump["pads"].append(
                dict(net=n, ref=r, num=str(i + 1), at=[x, i], layers=["F.Cu"])
            )
    return spec, dump, stack


def test_one_nanometre_pad_rounding_preserves_loading_and_rejects_ambiguity(tmp_path):
    spec, dump, stack = setup()
    spec["si"]["pad_pf"] = 1.0
    before = si.Network(spec, "A", stack, {}, dump, tmp_path)
    dump["pads"][1]["at"][0] += 0.000001
    after = si.Network(spec, "A", stack, {}, dump, tmp_path)
    assert after.shunts == before.shunts
    dump["pads"][1]["at"][0] += 0.000001
    with pytest.raises(ValueError, match="pad centre"):
        si.Network(spec, "A", stack, {}, dump, tmp_path)
    with pytest.raises(ValueError, match="Ambiguous"):
        si._pad_node({("P","F.Cu",0,0):0, ("P","F.Cu",0.000002,0):1},
                     "P", "F.Cu", [0.000001,0])


def test_matched_line_and_loaded_eye(tmp_path):
    spec, dump, stack = setup()
    net = si.Network(spec, "A", stack, {}, dump, tmp_path)
    f = np.array([1.0e8, 3.0e8, 8.0e8])
    assert np.allclose(
        net.transfer(f), 0.5 * np.exp(-2j * np.pi * f * 25 * 5.6e-12), atol=1e-7
    )
    metrics, rows = si.eye(net)
    assert rows.shape == (127, 128) and metrics["height_v"] == pytest.approx(
        0.8, abs=0.012
    )
    spec["si"]["load_pf"] = 100
    bad, _ = si.eye(si.Network(spec, "A", stack, {}, dump, tmp_path))
    assert bad["height_v"] < metrics["height_v"] * 0.7


def test_simulation_evidence_and_stale_inputs(tmp_path, monkeypatch):
    spec, dump, stack = setup()
    design = {"routing": {"channels": [spec]}, "board": {}}
    pcb = tmp_path / "test.kicad_pcb"
    pcb.write_bytes(b"board")
    rep = {
        "board": {"sha256": hashlib.sha256(pcb.read_bytes()).hexdigest()},
        "signals": {"impedance": []},
    }
    monkeypatch.setattr(audit, "kicad_dump", lambda path: dump)
    run = lambda: si.run(tmp_path, design, pcb, rep)
    res = run()
    assert (
        res["status"] == "unverified" and res["cases"][0]["metrics"]["height_v"] > 0.7
    )
    spec["si"]["min_eye_v"] = 1
    assert run()["status"] == "failed"
    assert list((tmp_path / "out/si").glob("eye-*.svg"))
    pcb.write_bytes(b"different")
    assert "does not match" in run()["reason"]
    assert not list((tmp_path / "out/si").glob("eye-*.svg"))


def test_switched_eye_and_model_provenance(tmp_path, monkeypatch):
    from autoeda import project, stages
    import json

    spec, dump, _ = setup()
    spec["legs"].append(
        {"from": ["U1.3", "U1.4"], "nets": ["Q", "R"], "to": ["U2.1", "U2.2"]}
    )
    for i, n in enumerate(("Q", "R")):
        dump["tracks"].append(
            dict(net=n, layer="F.Cu", id=n, start=[26, i], end=[30, i], w=0.16)
        )
        for x, r, pin in [(26, "U1", 3 + i), (30, "U2", 1 + i)]:
            dump["pads"].append(
                dict(net=n, ref=r, num=str(pin), at=[x, i], layers=["F.Cu"])
            )
    link = {"file": "device.s6p", "ports": [1, 3, 5, 6]}
    spec["si"]["switch"] = link
    design = {"name": "demo", "board": {}, "parts": [], "routing": {"channels": [spec]}}
    project.validate(design)
    (tmp_path / "design.json").write_text(json.dumps(design))
    pcb = tmp_path / "out/demo.kicad_pcb"
    pcb.parent.mkdir()
    pcb.write_bytes(b"board")
    rep = {
        "status": "unverified",
        "board": {"sha256": project.sha(pcb)},
        "signals": {"impedance": []},
    }
    monkeypatch.setattr(audit, "kicad_dump", lambda path: dump)
    monkeypatch.setattr(audit, "run", lambda *a, **k: rep)
    assert stages.sequence("si", True) == ["si"]
    with pytest.raises(ValueError):
        stages.sequence("si", False)
    original = project.fingerprints(tmp_path)
    missing = si.run(tmp_path, design, pcb, rep)["cases"][0]
    assert "reason" in missing and "eye" not in missing
    model = tmp_path / "si-models/device.s6p"
    model.parent.mkdir()
    make_model(model)
    assert project.fingerprints(tmp_path)["layout"] != original["layout"]
    case = si.run(tmp_path, design, pcb, rep)["cases"][0]
    assert 0.68 < case["metrics"]["height_v"] < 0.8
    assert case["models"][0]["sha256"] == project.sha(model)
    assert case["metrics"]["band_hz"] == [1e6, 2.4e9]
    link["file"] = "../external.s6p"
    with pytest.raises(ValueError):
        project.validate(design)


def test_routed_geometry_coverage_and_missing_plane():
    spec, dump, _ = setup()
    design = {
        "routing": {"channels": [spec], "audit": {"er": 4.1}},
        "board": {"planes": {"In1.Cu": "GND"}},
    }
    stack = audit.stack_for(design, ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"])
    region = dict(outline=[[-2, -2], [27, -2], [27, 3], [-2, 3]], holes=[])
    dump["zones"] = [{"net": "GND", "fills": {"In1.Cu": [region]}}]

    def traces():
        return sections.analyze(design, dump, stack, lambda *a, **kw: None)[0]["traces"]

    for result in traces().values():
        assert result["estimated_mm"] == 25 and result["profiles"][0]["gap_mm"] == 0.84
    dump["zones"] = []
    for result in traces().values():
        assert (
            result["estimated_mm"] == 0
            and result["cautions_mm"]["reference void"] == 25
        )
