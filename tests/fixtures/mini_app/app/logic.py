MAX_QUANTITY = 10


def order_total(price_cents: int, quantity: int) -> int:
    """Total price of an order line in cents."""
    if quantity > MAX_QUANTITY:
        raise ValueError("quantity too large")
    return price_cents * quantity
