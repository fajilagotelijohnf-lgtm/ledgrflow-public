import math

import pytest

from security import money, positive_int


@pytest.mark.parametrize("raw,expected", [
    ("1234.56", 1234.56),
    ("1,234.56", 1234.56),
    ("  1,234.56  ", 1234.56),
    ("1,000,000", 1000000.0),
    (1234.56, 1234.56),
    (1234, 1234.0),
])
def test_money_parses_valid_input(raw, expected):
    assert money(raw) == expected


@pytest.mark.parametrize("raw", ["", None, "abc", "1.2.3", "--5", "₱500", [], {}])
def test_money_returns_default_on_garbage(raw):
    assert money(raw) == 0.0


@pytest.mark.parametrize("raw", ["nan", "NaN", "inf", "-inf", "Infinity", float("nan"), float("inf")])
def test_money_rejects_nan_and_infinity(raw):
    """A NaN balance poisons every later comparison and is unrecoverable."""
    result = money(raw)
    assert result == 0.0
    assert not math.isnan(result)
    assert math.isfinite(result)


def test_money_clamps_to_minimum():
    assert money("-500") == 0.0


def test_money_allows_negative_when_minimum_permits():
    assert money("-500", minimum=-1e12) == -500.0


def test_money_clamps_to_maximum():
    assert money("99999999999999") == 1e12


def test_money_honours_a_custom_default():
    assert money("", default=42.0) == 42.0


@pytest.mark.parametrize("raw,expected", [("12", 12), (" 7 ", 7), (3, 3), ("0", 0)])
def test_positive_int_parses_valid_input(raw, expected):
    assert positive_int(raw) == expected


@pytest.mark.parametrize("raw", ["", None, "abc", "1.5", -3, "-3"])
def test_positive_int_returns_default_on_garbage_or_negative(raw):
    assert positive_int(raw) == 0


def test_positive_int_clamps_to_maximum():
    assert positive_int("100000") == 600


def test_money_never_raises_on_any_input():
    for raw in [None, "", "x", object(), b"5", (), 1e400, "1e400"]:
        money(raw)
