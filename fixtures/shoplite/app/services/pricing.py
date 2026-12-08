"""Order pricing: subtotal, loyalty and coupon discounts, tax and shipping (integer cents)."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date

from app.models import Coupon, CouponKind

TAX_RATE_BPS = 800  # 8.00 %
FREE_SHIPPING_THRESHOLD_CENTS = 5_000
FLAT_SHIPPING_CENTS = 599
LOYALTY_DISCOUNT_BPS = {
    "standard": 0,
    "gold": 500,
    "platinum": 1_000,
}


class CouponError(ValueError):
    """The coupon cannot be applied to this order."""


@dataclass(frozen=True)
class PriceBreakdown:
    subtotal_cents: int
    discount_cents: int
    tax_cents: int
    shipping_cents: int
    total_cents: int


def line_total_cents(unit_price_cents: int, quantity: int) -> int:
    if quantity <= 0:
        raise ValueError("quantity must be positive")
    if unit_price_cents < 0:
        raise ValueError("unit price cannot be negative")
    return unit_price_cents * quantity


def subtotal_cents(lines: Iterable[tuple[int, int]]) -> int:
    """Sum of line totals for (unit_price_cents, quantity) pairs."""
    return sum(line_total_cents(price, qty) for price, qty in lines)


def loyalty_discount_cents(tier: str, subtotal: int) -> int:
    bps = LOYALTY_DISCOUNT_BPS.get(tier)
    if bps is None:
        raise ValueError(f"unknown loyalty tier: {tier}")
    return subtotal * bps // 10_000


def validate_coupon(coupon: Coupon, subtotal: int, today: date) -> None:
    if not coupon.is_active:
        raise CouponError("coupon is not active")
    if coupon.expires_on is not None and today > coupon.expires_on:
        raise CouponError("coupon has expired")
    if coupon.usage_limit is not None and coupon.times_used >= coupon.usage_limit:
        raise CouponError("coupon usage limit reached")
    if subtotal < coupon.min_subtotal_cents:
        raise CouponError(
            f"order subtotal must be at least {coupon.min_subtotal_cents} cents for this coupon"
        )


def coupon_discount_cents(coupon: Coupon, amount_cents: int) -> int:
    """Discount the coupon grants on `amount_cents` (never more than the amount itself)."""
    if coupon.kind == CouponKind.PERCENT.value:
        if not 0 < coupon.value <= 100:
            raise CouponError("percent coupon value must be between 1 and 100")
        discount = amount_cents * coupon.value // 100
        if coupon.max_discount_cents is not None:
            discount = min(discount, coupon.max_discount_cents)
    elif coupon.kind == CouponKind.FIXED.value:
        discount = coupon.value
    else:
        raise CouponError(f"unknown coupon kind: {coupon.kind}")
    return min(discount, amount_cents)


def tax_cents(taxable_cents: int) -> int:
    """Sales tax on a taxable amount, in cents."""
    return taxable_cents * TAX_RATE_BPS // 10_000


def shipping_cents(discounted_subtotal: int) -> int:
    if discounted_subtotal >= FREE_SHIPPING_THRESHOLD_CENTS:
        return 0
    return FLAT_SHIPPING_CENTS


def price_order(
    lines: Iterable[tuple[int, int]],
    tier: str,
    coupon: Coupon | None = None,
    today: date | None = None,
) -> PriceBreakdown:
    subtotal = subtotal_cents(lines)
    discount = loyalty_discount_cents(tier, subtotal)
    if coupon is not None:
        validate_coupon(coupon, subtotal - discount, today or date.today())
        discount += coupon_discount_cents(coupon, subtotal - discount)
    discount = min(discount, subtotal)
    discounted = subtotal - discount
    tax = tax_cents(discounted)
    shipping = shipping_cents(discounted)
    return PriceBreakdown(
        subtotal_cents=subtotal,
        discount_cents=discount,
        tax_cents=tax,
        shipping_cents=shipping,
        total_cents=discounted + tax + shipping,
    )
