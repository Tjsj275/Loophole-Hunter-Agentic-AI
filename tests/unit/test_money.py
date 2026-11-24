"""Money: strict parsing, exact round trips, Indian formatting."""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from lh.core.money import format_inr, parse_rupees, to_rupee_str


@pytest.mark.parametrize(
    "text, paise",
    [("8000", 800000), ("8000.00", 800000), ("5000.99", 500099), ("5000.5", 500050), ("0.01", 1)],
)
def test_parse_valid_amounts(text, paise):
    assert parse_rupees(text) == paise


@pytest.mark.parametrize("text", ["", "-50.00", "100.005", "1e3", "1,000", "NaN", "0", "0.00", " ", "₹500"])
def test_parse_rejects_invalid_amounts(text):
    with pytest.raises(ValueError):
        parse_rupees(text)


@pytest.mark.parametrize(
    "paise, shown",
    [
        (1, "₹0.01"),
        (500099, "₹5,000.99"),
        (1000000, "₹10,000.00"),
        (15000000, "₹1,50,000.00"),
        (123456789, "₹12,34,567.89"),
        (-100000, "-₹1,000.00"),
    ],
)
def test_format_inr_uses_indian_grouping(paise, shown):
    assert format_inr(paise) == shown


@given(st.integers(min_value=1, max_value=10**13))
def test_round_trip_is_exact(paise):
    assert parse_rupees(to_rupee_str(paise)) == paise


@given(st.integers(min_value=-(10**13), max_value=10**13))
def test_format_inr_keeps_every_digit(paise):
    shown = format_inr(paise)
    assert shown.replace("₹", "").replace(",", "") == to_rupee_str(paise)
