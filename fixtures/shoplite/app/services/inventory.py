"""Stock checks, reservation at checkout and release on cancellation."""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy.orm import Session

from app.models import Order, Product


class ProductUnavailableError(Exception):
    def __init__(self, product_id: int) -> None:
        super().__init__(f"product {product_id} is not available")
        self.product_id = product_id


class OutOfStockError(Exception):
    def __init__(self, product_id: int, requested: int, available: int) -> None:
        super().__init__(
            f"product {product_id}: requested {requested}, only {available} in stock"
        )
        self.product_id = product_id
        self.requested = requested
        self.available = available


def ensure_available(product: Product, quantity: int) -> None:
    if not product.is_active:
        raise ProductUnavailableError(product.id)
    if quantity > product.stock:
        raise OutOfStockError(product.id, quantity, product.stock)


def reserve_stock(items: Sequence[tuple[Product, int]]) -> None:
    for product, quantity in items:
        ensure_available(product, quantity)
        product.stock -= quantity


def release_stock(db: Session, order: Order) -> None:
    for item in order.items:
        product = db.get(Product, item.product_id)
        if product is not None:
            product.stock += item.quantity
