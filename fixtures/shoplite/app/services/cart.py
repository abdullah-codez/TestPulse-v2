"""Shopping cart operations for the authenticated user."""

from __future__ import annotations

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.models import CartItem, Product, User
from app.services.inventory import ensure_available
from app.services.pricing import line_total_cents


class ProductNotFoundError(Exception):
    pass


class CartItemNotFoundError(Exception):
    pass


def get_cart_items(db: Session, user_id: int) -> list[CartItem]:
    stmt = select(CartItem).where(CartItem.user_id == user_id).order_by(CartItem.id)
    return list(db.scalars(stmt))


def _find_item(db: Session, user_id: int, product_id: int) -> CartItem | None:
    stmt = select(CartItem).where(CartItem.user_id == user_id, CartItem.product_id == product_id)
    return db.scalar(stmt)


def add_to_cart(db: Session, user: User, product_id: int, quantity: int) -> CartItem:
    product = db.get(Product, product_id)
    if product is None or not product.is_active:
        raise ProductNotFoundError(product_id)

    item = _find_item(db, user.id, product_id)
    if item is None:
        ensure_available(product, quantity)
        item = CartItem(user_id=user.id, product_id=product_id, quantity=quantity)
        db.add(item)
    else:
        ensure_available(product, item.quantity + quantity)
        item.quantity += quantity
    db.commit()
    db.refresh(item)
    return item


def update_quantity(db: Session, user: User, product_id: int, quantity: int) -> CartItem:
    item = _find_item(db, user.id, product_id)
    if item is None:
        raise CartItemNotFoundError(product_id)
    ensure_available(item.product, quantity)
    item.quantity = quantity
    db.commit()
    db.refresh(item)
    return item


def remove_from_cart(db: Session, user: User, product_id: int) -> None:
    item = _find_item(db, user.id, product_id)
    if item is None:
        raise CartItemNotFoundError(product_id)
    db.delete(item)
    db.commit()


def clear_cart(db: Session, user_id: int) -> None:
    db.execute(delete(CartItem).where(CartItem.user_id == user_id))


def cart_subtotal_cents(items: list[CartItem]) -> int:
    return sum(line_total_cents(i.product.price_cents, i.quantity) for i in items)
