"""User-level authorization checks; identity is always resolved from a session."""

from fastapi import HTTPException


def require_owner(user: dict, owner_id: str | None):
    if not owner_id or owner_id != user.get("user_id"):
        # 404 avoids confirming another user's private resource exists.
        raise HTTPException(404, "Resource not found.")


def user_id(user: dict) -> str:
    value = user.get("user_id") if isinstance(user, dict) else None
    if not value:
        raise HTTPException(401, "Authentication required.")
    return value
