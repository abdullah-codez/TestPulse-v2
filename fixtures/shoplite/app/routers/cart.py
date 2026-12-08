from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import User
from app.schemas import CartItemIn, CartLineOut, CartOut, CartQuantityUpdate
from app.security import get_current_user
from app.services import cart as cart_service
from app.services.inventory import OutOfStockError, ProductUnavailableError
from app.services.pricing import line_total_cents

router = APIRouter(prefix="/cart", tags=["cart"])


def _cart_view(db: Session, user: User) -> CartOut:
    items = cart_service.get_cart_items(db, user.id)
    lines = [
        CartLineOut(
            product_id=i.product_id,
            name=i.product.name,
            unit_price_cents=i.product.price_cents,
            quantity=i.quantity,
            line_total_cents=line_total_cents(i.product.price_cents, i.quantity),
        )
        for i in items
    ]
    return CartOut(items=lines, subtotal_cents=cart_service.cart_subtotal_cents(items))


@router.get("", response_model=CartOut)
def view_cart(db: Session = Depends(get_db), user: User = Depends(get_current_user)) -> CartOut:
    return _cart_view(db, user)


@router.post("/items", response_model=CartOut, status_code=status.HTTP_201_CREATED)
def add_item(
    payload: CartItemIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> CartOut:
    try:
        cart_service.add_to_cart(db, user, payload.product_id, payload.quantity)
    except (cart_service.ProductNotFoundError, ProductUnavailableError):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found") from None
    except OutOfStockError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
    return _cart_view(db, user)


@router.patch("/items/{product_id}", response_model=CartOut)
def change_quantity(
    product_id: int,
    payload: CartQuantityUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> CartOut:
    try:
        cart_service.update_quantity(db, user, product_id, payload.quantity)
    except cart_service.CartItemNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Item not in cart") from None
    except OutOfStockError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
    return _cart_view(db, user)


@router.delete("/items/{product_id}", status_code=status.HTTP_204_NO_CONTENT)
def remove_item(
    product_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Response:
    try:
        cart_service.remove_from_cart(db, user, product_id)
    except cart_service.CartItemNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Item not in cart") from None
    return Response(status_code=status.HTTP_204_NO_CONTENT)
