# ShopLite REST API

All endpoints return JSON. Authenticated endpoints expect `Authorization: Bearer <token>`.
Missing or invalid tokens return 401.

## Auth

| Method | Path             | Body                                  | Success | Errors |
|--------|------------------|---------------------------------------|---------|--------|
| POST   | /auth/register   | `{email, password, full_name}`        | 201 user | 409 duplicate email, 422 invalid input |
| POST   | /auth/login      | `{email, password}`                   | 200 `{access_token, token_type, expires_in}` | 401 bad credentials |
| GET    | /auth/me         | –                                     | 200 user | 401 |

## Products

| Method | Path                     | Notes | Success | Errors |
|--------|--------------------------|-------|---------|--------|
| GET    | /products                | `q` (name search), `category`, `limit` 1–100 (default 20), `offset`. Active products only. | 200 list | 422 bad paging |
| GET    | /products/{id}           | Inactive products are hidden. | 200 | 404 |
| POST   | /products                | Admin only. SKU is stored upper-case and must be unique. | 201 | 403, 409 duplicate SKU, 422 |
| PATCH  | /products/{id}/stock     | Admin only. `{stock}` ≥ 0. | 200 | 403, 404 |

## Cart

| Method | Path                      | Body | Success | Errors |
|--------|---------------------------|------|---------|--------|
| GET    | /cart                     | – | 200 `{items, subtotal_cents}` | 401 |
| POST   | /cart/items               | `{product_id, quantity}` (1–99) | 201 cart | 404 unknown/inactive product, 409 not enough stock |
| PATCH  | /cart/items/{product_id}  | `{quantity}` (0 removes) | 200 cart | 404 not in cart, 409 not enough stock |
| DELETE | /cart/items/{product_id}  | – | 204 | 404 not in cart |

## Orders

| Method | Path                       | Body | Success | Errors |
|--------|----------------------------|------|---------|--------|
| POST   | /orders/checkout           | `{coupon_code?}` | 201 order (status `pending`), cart emptied | 400 empty cart, 409 stock, 422 coupon rejected |
| GET    | /orders                    | – | 200 the caller's orders, newest first | 401 |
| GET    | /orders/{id}               | – | 200 | 404 unknown id **or another customer's order** |
| POST   | /orders/{id}/cancel        | – | 200 order (status `cancelled`) | 404 (as above), 409 not cancellable |
| PATCH  | /orders/{id}/status        | Admin only. `{status}` | 200 | 403, 404, 409 invalid transition or refund window closed |

## Health

`GET /health` → `{"status": "ok"}`.
