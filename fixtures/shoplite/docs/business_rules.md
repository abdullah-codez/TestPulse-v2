# ShopLite Business Rules

This document is the source of truth for how ShopLite prices orders, manages carts and
stock, and moves orders through their lifecycle. All money amounts are integer cents.

## Pricing

### Order subtotal

The subtotal is the sum of `unit price × quantity` for every line. A line with a quantity
of zero or less is invalid, and a negative unit price is invalid; both are rejected with an
error rather than silently ignored.

### Discount order of operations

Discounts are applied in a fixed order:

1. **Loyalty discount** is taken from the subtotal first.
2. **Coupon discount** is then calculated on the amount remaining after the loyalty discount.
3. The total discount can never exceed the subtotal (an order never goes below zero).

### Loyalty tiers

| Tier      | Discount |
|-----------|----------|
| standard  | 0 %      |
| gold      | 5 %      |
| platinum  | 10 %     |

Loyalty discounts round down to the whole cent. An unrecognised tier is a data error and
must raise instead of defaulting to 0 %.

### Sales tax

Sales tax is **8 %** and is charged on the **discounted subtotal** (subtotal minus all
discounts). Shipping is never taxed. Tax is rounded half-up to the nearest cent, so a
taxable amount of 1 006 cents produces 80 cents of tax (80.48 → 80) and 1 007 cents
produces 81 cents (80.56 → 81).

### Shipping

Shipping is a flat **$5.99** (599 cents). Orders whose discounted subtotal is **$50.00 or
more** (5 000 cents or more) ship free. The threshold uses the discounted subtotal, so a
coupon can push an order below the free-shipping line.

### Order total

`total = discounted subtotal + tax + shipping`.

## Coupons

### Coupon validity

A coupon can be applied only when all of the following hold:

- it is active;
- today is **on or before** its expiry date (a coupon expiring on 2025-03-31 can still be
  used on 2025-03-31; it stops working on 2025-04-01). Coupons without an expiry date never
  expire;
- it has been used fewer times than its usage limit (no limit means unlimited);
- the order **subtotal before any discount** meets the coupon's minimum subtotal.

Coupon codes are case-insensitive; they are stored upper-case. An unknown code is rejected.

### Coupon amounts

- **Percent coupons** take a whole percentage (1–100) off the amount they apply to. When the
  coupon has a `max_discount_cents` cap, a percent coupon never discounts more than that
  cap. Example: `SAVE20` (20 %, cap $15.00) on a $100.00 amount gives $15.00 off, not $20.00.
- **Fixed coupons** take a fixed number of cents off, but never more than the amount they
  apply to.

A coupon's `times_used` counter is incremented once per successful checkout.

## Cart

- Only active products can be added to a cart; unknown or inactive products return 404.
- Adding a product that is already in the cart **increases** the existing quantity by the
  requested amount. The **combined** quantity must not exceed available stock; otherwise
  the request is rejected with 409 and the cart is left unchanged.
- Setting a line's quantity to 0 removes the line.
- Per-line quantity is limited to 1–99 per request.

## Stock

- Stock is reserved (decremented) at checkout, not when items are added to a cart.
- Reservation is all-or-nothing: if any line is short, no stock changes and checkout fails
  with 409.
- Cancelling an order returns its quantities to stock.
- Refunds do **not** restock automatically; returned goods are inspected manually.

## Orders

### Order lifecycle

Orders start as `pending`. Allowed transitions:

| From       | To                       |
|------------|--------------------------|
| pending    | paid, cancelled          |
| paid       | shipped, cancelled       |
| shipped    | delivered                |
| delivered  | refunded                 |
| cancelled  | (terminal)               |
| refunded   | (terminal)               |

An order can be cancelled **only while it is pending or paid**. Once shipped it cannot be
cancelled; it can only be delivered and then refunded. Any other transition is rejected
with 409.

### Refund window

A delivered order can be refunded within **30 days** of its delivery date (day 30 is still
allowed; day 31 is not).

### Order visibility and ownership

Customers can only see and cancel **their own** orders. Requesting another customer's order
returns **404** (not 403), so order ids cannot be probed. Admins change order status through
the admin status endpoint.

## Accounts

- Emails are case-insensitive and unique; registering an existing email returns 409.
- Passwords are 8–128 characters and are stored as salted PBKDF2-SHA256 hashes.
- Access tokens expire after one hour. An expired, tampered or malformed token returns 401.
- Admin-only endpoints return 403 for authenticated non-admin users.
