"""Checkout and the order lifecycle."""

from __future__ import annotations

from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Coupon, Order, OrderItem, OrderStatus, User
from app.services.cart import clear_cart, get_cart_items
from app.services.inventory import release_stock, reserve_stock
from app.services.pricing import CouponError, price_order

REFUND_WINDOW_DAYS = 30

ALLOWED_TRANSITIONS: dict[OrderStatus, set[OrderStatus]] = {
    OrderStatus.PENDING: {OrderStatus.PAID, OrderStatus.CANCELLED},
    OrderStatus.PAID: {OrderStatus.SHIPPED, OrderStatus.CANCELLED},
    OrderStatus.SHIPPED: {OrderStatus.DELIVERED},
    OrderStatus.DELIVERED: {OrderStatus.REFUNDED},
    OrderStatus.CANCELLED: set(),
    OrderStatus.REFUNDED: set(),
}


class EmptyCartError(Exception):
    pass


class OrderNotFoundError(Exception):
    pass


class InvalidTransitionError(Exception):
    def __init__(self, current: OrderStatus, requested: OrderStatus) -> None:
        super().__init__(f"cannot move order from {current.value} to {requested.value}")
        self.current = current
        self.requested = requested


class RefundWindowExpiredError(Exception):
    pass


def can_transition(current: OrderStatus, requested: OrderStatus) -> bool:
    return requested in ALLOWED_TRANSITIONS.get(current, set())


def find_coupon(db: Session, code: str) -> Coupon:
    normalized = code.strip().upper()
    coupon = db.scalar(select(Coupon).where(Coupon.code == normalized))
    if coupon is None:
        raise CouponError("unknown coupon code")
    return coupon


def checkout(db: Session, user: User, coupon_code: str | None = None, today: date | None = None) -> Order:
    """Turns the user's cart into a PENDING order, reserving stock and consuming the coupon."""
    cart = get_cart_items(db, user.id)
    if not cart:
        raise EmptyCartError()

    coupon = find_coupon(db, coupon_code) if coupon_code else None
    breakdown = price_order(
        [(item.product.price_cents, item.quantity) for item in cart],
        user.loyalty_tier,
        coupon,
        today,
    )
    reserve_stock([(item.product, item.quantity) for item in cart])

    order = Order(
        user_id=user.id,
        status=OrderStatus.PENDING.value,
        subtotal_cents=breakdown.subtotal_cents,
        discount_cents=breakdown.discount_cents,
        tax_cents=breakdown.tax_cents,
        shipping_cents=breakdown.shipping_cents,
        total_cents=breakdown.total_cents,
        coupon_code=coupon.code if coupon else None,
        items=[
            OrderItem(
                product_id=item.product_id,
                product_name=item.product.name,
                unit_price_cents=item.product.price_cents,
                quantity=item.quantity,
            )
            for item in cart
        ],
    )
    if coupon is not None:
        coupon.times_used += 1
    db.add(order)
    clear_cart(db, user.id)
    db.commit()
    db.refresh(order)
    return order


def get_order_for_user(db: Session, order_id: int, user: User) -> Order:
    order = db.get(Order, order_id)
    if order is None or order.user_id != user.id:
        raise OrderNotFoundError(order_id)
    return order


def list_orders_for_user(db: Session, user: User) -> list[Order]:
    stmt = select(Order).where(Order.user_id == user.id).order_by(Order.created_at.desc())
    return list(db.scalars(stmt))


def transition_order(
    db: Session, order: Order, requested: OrderStatus, today: date | None = None
) -> Order:
    current = OrderStatus(order.status)
    if not can_transition(current, requested):
        raise InvalidTransitionError(current, requested)

    today = today or date.today()
    if requested is OrderStatus.REFUNDED and (
        order.delivered_on is None or (today - order.delivered_on).days > REFUND_WINDOW_DAYS
    ):
        raise RefundWindowExpiredError(order.id)
    if requested in (OrderStatus.CANCELLED, OrderStatus.REFUNDED):
        release_stock(db, order)
    if requested is OrderStatus.DELIVERED:
        order.delivered_on = today

    order.status = requested.value
    db.commit()
    db.refresh(order)
    return order


def cancel_order(db: Session, order: Order) -> Order:
    return transition_order(db, order, OrderStatus.CANCELLED)
