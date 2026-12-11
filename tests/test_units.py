import pytest

from autoeda.parts.units import fmt, parse


@pytest.mark.parametrize("text,unit,expected", [
    ("5.1kΩ", "Ω", 5100.0),
    ("1kΩ", "Ω", 1000.0),
    ("51kΩ", "Ω", 51000.0),
    ("450mΩ", "Ω", 0.45),
    ("1MΩ", "Ω", 1e6),
    ("1uF", "F", 1e-6),
    ("100nF", "F", 1e-7),
    ("4.7µF", "F", 4.7e-6),
    ("22pF", "F", 22e-12),
    ("50V", "V", 50.0),
    ("6.3V", "V", 6.3),
    ("±10%", "%", 0.10),
    ("±1%", "%", 0.01),
    ("62.5mW", "W", 0.0625),
    ("600Ω@100MHz", "Ω", 600.0),
    ("200mA", "A", 0.2),
])
def test_parse(text, unit, expected):
    assert parse(text, unit) == pytest.approx(expected)


def test_parse_rejects_wrong_unit():
    assert parse("50V", "F") is None
    assert parse("10uF", "Ω") is None
    assert parse(None) is None
    assert parse("n/a") is None


def test_fmt():
    assert fmt(5100, "Ω") == "5.1kΩ"
    assert fmt(1e-6, "F") == "1uF"
    assert fmt(1e-7, "F") == "100nF"
