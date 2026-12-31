"""Opaque, database-backed browser/API sessions and password hashing."""

import hashlib
import hmac
import re
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, Request

from services.user_store import UserStore, get_user_store

SESSION_COOKIE = "agentx_session"
SESSION_TTL_SECONDS = 12 * 60 * 60
EMAIL_PATTERN = re.compile(r"^[^\s@]{1,64}@[^\s@]{1,190}\.[^\s@]{2,63}$")
SCRYPT_N = 1 << 15
SCRYPT_R = 8
SCRYPT_P = 1


def hash_password(password: str) -> str:
    if not isinstance(password, str) or not 12 <= len(password) <= 1024:
        raise ValueError("Password must be 12–1024 characters.")
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=32,
        maxmem=64 * 1024 * 1024,
    )
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${derived.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        scheme, n, r, p, salt_hex, expected_hex = encoded.split("$", 5)
        if scheme != "scrypt" or (int(n), int(r), int(p)) != (
            SCRYPT_N,
            SCRYPT_R,
            SCRYPT_P,
        ):
            return False
        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=bytes.fromhex(salt_hex),
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=32,
            maxmem=64 * 1024 * 1024,
        )
        return hmac.compare_digest(actual.hex(), expected_hex)
    except (AttributeError, TypeError, ValueError):
        return False


def create_session(user_id: str, store: UserStore | None = None) -> tuple[str, int]:
    raw = secrets.token_urlsafe(32)
    digest = hashlib.sha256(raw.encode()).hexdigest()
    expires = datetime.now(timezone.utc) + timedelta(seconds=SESSION_TTL_SECONDS)
    (store or get_user_store()).create_session(digest, user_id, expires.isoformat())
    return raw, SESSION_TTL_SECONDS


def authenticate_request(request: Request, store: UserStore | None = None) -> dict:
    raw = request.cookies.get(SESSION_COOKIE)
    auth = request.headers.get("authorization", "")
    if not raw and auth.startswith("Bearer "):
        raw = auth[7:].strip()
    if not raw or len(raw) > 256:
        raise HTTPException(401, "Authentication required.")
    digest = hashlib.sha256(raw.encode()).hexdigest()
    user = (store or get_user_store()).user_for_session(digest)
    if not user:
        raise HTTPException(401, "Session expired or invalid.")
    return user


def clear_session(request: Request, store: UserStore | None = None):
    raw = request.cookies.get(SESSION_COOKIE)
    auth = request.headers.get("authorization", "")
    if not raw and auth.startswith("Bearer "):
        raw = auth[7:].strip()
    if raw and len(raw) <= 256:
        (store or get_user_store()).delete_session(
            hashlib.sha256(raw.encode()).hexdigest()
        )
