"""Password hashing, signed access tokens and the authentication dependencies."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models import User


class InvalidTokenError(Exception):
    pass


def hash_password(password: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode(), salt.encode(), settings.password_iterations
    )
    return f"{salt}${digest.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        salt, expected = stored_hash.split("$", 1)
    except ValueError:
        return False
    candidate = hash_password(password, salt).split("$", 1)[1]
    return hmac.compare_digest(candidate, expected)


def _sign(payload: str) -> str:
    mac = hmac.new(settings.secret_key.encode(), payload.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode().rstrip("=")


def create_access_token(user_id: int, now: float | None = None) -> str:
    issued = int(now if now is not None else time.time())
    expires_at = issued + settings.token_ttl_seconds
    payload = f"{user_id}.{expires_at}"
    return f"{payload}.{_sign(payload)}"


def decode_access_token(token: str, now: float | None = None) -> int:
    """Returns the user id encoded in a valid, unexpired token."""
    parts = token.split(".")
    if len(parts) != 3:
        raise InvalidTokenError("malformed token")
    user_id_raw, expires_raw, signature = parts
    payload = f"{user_id_raw}.{expires_raw}"
    if not hmac.compare_digest(signature, _sign(payload)):
        raise InvalidTokenError("bad signature")
    try:
        user_id, expires_at = int(user_id_raw), int(expires_raw)
    except ValueError as exc:
        raise InvalidTokenError("malformed token") from exc
    current = now if now is not None else time.time()
    if current >= expires_at:
        raise InvalidTokenError("token expired")
    return user_id


def get_current_user(
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> User:
    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Not authenticated",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if not authorization or not authorization.lower().startswith("bearer "):
        raise unauthorized
    try:
        user_id = decode_access_token(authorization.split(" ", 1)[1].strip())
    except InvalidTokenError:
        raise unauthorized from None
    user = db.get(User, user_id)
    if user is None:
        raise unauthorized
    return user


def require_admin(user: User = Depends(get_current_user)) -> User:
    if not user.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")
    return user
