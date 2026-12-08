import pytest
from app.services.pricing import line_total_cents, loyalty_discount_cents, subtotal_cents


def test_line_total_multiplies_price_by_quantity():
    assert line_total_cents(1999, 3) == 5997


def test_line_total_rejects_zero_quantity():
    with pytest.raises(ValueError):
        line_total_cents(1999, 0)


def test_subtotal_sums_lines():
    assert subtotal_cents([(1000, 2), (250, 4)]) == 3000


def test_gold_tier_gets_five_percent():
    assert loyalty_discount_cents("gold", 10_000) == 500
