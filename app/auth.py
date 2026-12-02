"""Password hashing and session-based authentication helpers."""

import logging

import bcrypt
from fastapi import HTTPException, Request

from .db import SessionLocal, User

logger = logging.getLogger("transcryber.auth")


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))
    except (ValueError, TypeError):
        return False


def authenticate(username: str, password: str) -> dict | None:
    """Return a plain dict for the user on success, else None."""
    with SessionLocal() as session:
        user = session.query(User).filter(User.username == username).first()
        if user and verify_password(password, user.password_hash):
            return {"id": user.id, "username": user.username}
    return None


def current_user(request: Request) -> dict:
    """FastAPI dependency: require a logged-in user or raise 401."""
    uid = request.session.get("user_id")
    if uid:
        with SessionLocal() as session:
            user = session.get(User, uid)
            if user:
                return {"id": user.id, "username": user.username, "is_admin": bool(user.is_admin)}
    raise HTTPException(status_code=401, detail="Not authenticated")


def require_admin(request: Request) -> dict:
    """FastAPI dependency: require a logged-in admin (401 / 403 otherwise)."""
    user = current_user(request)
    if not user["is_admin"]:
        raise HTTPException(status_code=403, detail="Only an admin can do this")
    return user
