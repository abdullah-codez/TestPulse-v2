# ShopLite

A small e-commerce REST API built with FastAPI, SQLAlchemy 2.0 and SQLite.

Features: registration and token login, product catalogue with admin management, a
per-user shopping cart, checkout with loyalty tiers, coupons, tax and shipping, and an
order lifecycle (pay, ship, deliver, cancel, refund).

## Layout

```
app/
  main.py            FastAPI app and router registration
  config.py          environment settings (DATABASE_URL, SHOPLITE_SECRET_KEY, ...)
  database.py        engine, session factory, get_db dependency
  models.py          ORM models (money in integer cents)
  schemas.py         request/response models
  security.py        password hashing, access tokens, auth dependencies
  services/
    pricing.py       subtotal, discounts, tax, shipping
    inventory.py     stock checks and reservation
    cart.py          cart operations
    orders.py        checkout and order lifecycle
  routers/           HTTP layer (auth, products, cart, orders)
docs/
  business_rules.md  pricing, coupon, cart, stock and order rules
  api.md             endpoint reference
```

## Running

```bash
pip install -r requirements.txt
uvicorn app.main:app --reload
```

Set `DATABASE_URL` to point at another database (default `sqlite:///./shoplite.db`).
