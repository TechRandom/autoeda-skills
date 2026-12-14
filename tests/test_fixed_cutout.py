import json
from pathlib import Path

import pytest

from autoeda.mech import concept
from autoeda.place.placer import Placer
from autoeda.project import fingerprints


def example():
    return {"name": "recess", "parts": [], "nets": {},
            "board": {"origin_mm": [10, 20], "size_mm": [40, 30],
                      "cutouts": [{"fixed": True, "rect_mm": [10, 20, 25, 35], "why": "cell"}],
                      "mounting": {"screw": "M2"}}}


def test_corner_recess_is_preserved_and_keeps_screws_out():
    d = example()
    for _ in range(2):
        pl = Placer(d)
        report = pl.report()
        assert len(report["mounting"]["holes"]) == 3
        assert "cell" in report["mounting"]["skipped"][0]["why"]
        d = pl.write_back()
        assert d["board"]["cutouts"] == example()["board"]["cutouts"]


def test_generated_notches_are_recomputed():
    d = example()
    d["board"]["cutouts"].append({"rect_mm": [42, 20, 45, 23], "why": "old antenna"})
    assert Placer(d).write_back()["board"]["cutouts"] == example()["board"]["cutouts"]


@pytest.mark.parametrize("bad", [[10, 20, 50, 25], [10, 20, 20, 50], [11, 21, 14, 25],
                                 [10, 20, 10, 35], [9, 20, 22, 30]])
def test_bad_notches_are_rejected(bad):
    d = example()
    d["board"]["cutouts"][0]["rect_mm"] = bad
    with pytest.raises(ValueError, match="fixed cutout"):
        Placer(d)


def test_concept_flags_anchor_in_notch_and_skipped_extra(tmp_path):
    d = example()
    d["board"]["mounting"]["extra"] = [{"at_mm": [18, 27]}]
    d["parts"] = [{"ref": "D1", "pads": {}, "footprint": "LED_SMD:LED_0603_1608Metric"}]
    d["product"] = {"anchors": [{"refs": ["D1"], "face": "left", "at_mm": 7, "inset_mm": 3}]}
    assert "D1" in Placer(d).report()["outside"]
    assert any("D1" in msg for msg in concept.draw(d, tmp_path / "study.png")["problems"])


def test_recess_changes_concept_fingerprint(tmp_path):
    d = example()
    path = tmp_path / "design.json"
    path.write_text(json.dumps(d))
    first = fingerprints(tmp_path)
    d["board"]["cutouts"][0]["rect_mm"][2] += 1
    path.write_text(json.dumps(d))
    second = fingerprints(tmp_path)
    assert first["concept"] != second["concept"]
    assert first["spec"] == second["spec"]
