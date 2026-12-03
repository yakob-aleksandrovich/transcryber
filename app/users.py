"""User management: the rules, shared by the web API and the admin CLI.

The database is the only place where users live. At startup, two things come
from config.yaml:

- `admin:` (username + password hash): this user is created if missing, and
  always made an admin. An existing user's password is never changed.
- `users:` (old style): copied into the database ONCE (missing users created,
  telegram_id copied), then ignored. A note in app_meta records that it was done.

Rules that keep the app usable: you can't delete yourself, can't remove your
own admin role, and there is always at least one admin.
"""

import logging

from sqlalchemy import func

from .auth import hash_password, verify_password
from .db import AppMeta, SessionLocal, Transcript, User

logger = logging.getLogger("transcryber.users")

MIN_PASSWORD_CHARS = 12
MAX_PASSWORD_BYTES = 72  # bcrypt ignores everything after 72 bytes
MAX_USERNAME_CHARS = 255
CONFIG_USERS_IMPORTED = "config_users_imported"


class UserError(ValueError):
    """A request that breaks a rule. The message is shown to the user as-is."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# ---- Checks ------------------------------------------------------------
def check_username(username) -> str:
    username = (username or "").strip()
    if not username:
        raise UserError("A username is required.")
    if len(username) > MAX_USERNAME_CHARS:
        raise UserError(f"A username can have at most {MAX_USERNAME_CHARS} characters.")
    return username


def check_password(password) -> str:
    password = password or ""
    if len(password) < MIN_PASSWORD_CHARS:
        raise UserError(f"A password needs at least {MIN_PASSWORD_CHARS} characters.")
    missing = [
        name
        for name, ok in (
            ("an uppercase letter", any(c.isupper() for c in password)),
            ("a lowercase letter", any(c.islower() for c in password)),
            ("a digit", any(c.isdigit() for c in password)),
        )
        if not ok
    ]
    if missing:
        raise UserError(
            "A password needs at least one uppercase letter, one lowercase "
            f"letter and one digit. Missing: {', '.join(missing)}."
        )
    if len(password.encode("utf-8")) > MAX_PASSWORD_BYTES:
        raise UserError("This password is too long (at most 72 bytes).")
    return password


def parse_telegram_id(value) -> int | None:
    """Empty means "no Telegram ID". Otherwise it must be a whole number."""
    if value is None or str(value).strip() == "":
        return None
    try:
        tg_id = int(str(value).strip())
    except ValueError:
        raise UserError("A Telegram ID is a number, like 123456789.") from None
    if tg_id <= 0:
        raise UserError("A Telegram ID is a positive number.")
    return tg_id


def _public(user: User, transcripts: int | None = None) -> dict:
    out = {
        "id": user.id,
        "username": user.username,
        "is_admin": bool(user.is_admin),
        "telegram_id": user.telegram_id,
        "created_at": user.created_at.isoformat() if user.created_at else None,
    }
    if transcripts is not None:
        out["transcripts"] = transcripts
    return out


def _admin_count(session) -> int:
    return session.query(User).filter(User.is_admin.is_(True)).count()


def _telegram_id_taken(session, tg_id: int | None, except_id: int | None = None) -> None:
    if tg_id is None:
        return
    q = session.query(User).filter(User.telegram_id == tg_id)
    if except_id is not None:
        q = q.filter(User.id != except_id)
    other = q.first()
    if other:
        raise UserError(
            f"Telegram ID {tg_id} already belongs to '{other.username}'.", status=409
        )


# ---- Queries -----------------------------------------------------------
def list_users() -> list[dict]:
    with SessionLocal() as session:
        counts = dict(
            session.query(Transcript.user_id, func.count(Transcript.id))
            .group_by(Transcript.user_id)
            .all()
        )
        users = session.query(User).order_by(func.lower(User.username)).all()
        return [_public(u, counts.get(u.id, 0)) for u in users]


def by_telegram_id(tg_id: int) -> dict | None:
    with SessionLocal() as session:
        user = session.query(User).filter(User.telegram_id == tg_id).first()
        return _public(user) if user else None


def telegram_user_count() -> int:
    with SessionLocal() as session:
        return session.query(User).filter(User.telegram_id.isnot(None)).count()


# ---- Changes -----------------------------------------------------------
def create_user(username, password, telegram_id=None, is_admin=False) -> dict:
    username = check_username(username)
    password = check_password(password)
    tg_id = parse_telegram_id(telegram_id)
    with SessionLocal() as session:
        if session.query(User).filter(User.username == username).first():
            raise UserError(f"User '{username}' already exists.", status=409)
        _telegram_id_taken(session, tg_id)
        user = User(
            username=username,
            password_hash=hash_password(password),
            telegram_id=tg_id,
            is_admin=bool(is_admin),
        )
        session.add(user)
        session.commit()
        logger.info("User '%s' created%s.", username, " (admin)" if is_admin else "")
        return _public(user, 0)


_UNSET = object()


def update_user(
    user_id: int,
    acting_user_id: int,
    *,
    telegram_id=_UNSET,
    password: str | None = None,
    is_admin: bool | None = None,
) -> dict:
    """Admin changes to a user. Fields left out are not changed."""
    with SessionLocal() as session:
        user = session.get(User, user_id)
        if not user:
            raise UserError("User not found.", status=404)
        is_self = user.id == acting_user_id
        if telegram_id is not _UNSET:
            tg_id = parse_telegram_id(telegram_id)
            _telegram_id_taken(session, tg_id, except_id=user.id)
            user.telegram_id = tg_id
        if password:
            if is_self:
                raise UserError("Change your own password under Account → Settings.")
            user.password_hash = hash_password(check_password(password))
        if is_admin is not None and bool(is_admin) != bool(user.is_admin):
            if not is_admin:
                if is_self:
                    raise UserError("You can't remove your own admin role.")
                if _admin_count(session) <= 1:
                    raise UserError("There must always be at least one admin.")
            user.is_admin = bool(is_admin)
        session.commit()
        logger.info("User '%s' updated.", user.username)
        return _public(user)


def delete_user(user_id: int, acting_user_id: int | None = None) -> str:
    """Delete a user and all their transcripts. Returns the username."""
    with SessionLocal() as session:
        user = session.get(User, user_id)
        if not user:
            raise UserError("User not found.", status=404)
        if user.id == acting_user_id:
            raise UserError("You can't delete your own account.")
        if user.is_admin and _admin_count(session) <= 1:
            raise UserError("There must always be at least one admin.")
        username = user.username
        session.delete(user)  # cascades to the user's transcripts
        session.commit()
        logger.info("User '%s' deleted, with their transcripts.", username)
        return username


def change_own_password(user_id: int, old_password: str, new_password: str) -> None:
    new_password = check_password(new_password)
    with SessionLocal() as session:
        user = session.get(User, user_id)
        if not user:
            raise UserError("User not found.", status=404)
        if not verify_password(old_password or "", user.password_hash):
            raise UserError("Your current password is not correct.", status=403)
        user.password_hash = hash_password(new_password)
        session.commit()
        logger.info("User '%s' changed their password.", user.username)


# ---- Startup: config.yaml ----------------------------------------------
def _looks_like_bcrypt(value) -> bool:
    return str(value or "").startswith("$2")


def import_config_users(entries: list) -> None:
    """Copy the old `users:` list from config.yaml into the database, once."""
    with SessionLocal() as session:
        if session.get(AppMeta, CONFIG_USERS_IMPORTED):
            if entries:
                logger.warning(
                    "config.yaml still has a 'users:' list. It is no longer used: "
                    "users are managed in the web app (Admin → Users) or with the CLI. "
                    "You can remove the list."
                )
            return
        created = updated = skipped = 0
        for entry in entries or []:
            entry = entry or {}
            username = str(entry.get("username") or "").strip()
            if not username:
                logger.warning("Import: skipping a 'users:' entry without a username.")
                skipped += 1
                continue
            try:
                tg_id = parse_telegram_id(entry.get("telegram_id"))
            except UserError:
                logger.warning(
                    "Import: user '%s' has telegram_id %r, which is not a number; "
                    "importing without it.", username, entry.get("telegram_id"),
                )
                tg_id = None
            if tg_id is not None:
                other = session.query(User).filter(User.telegram_id == tg_id).first()
                if other and other.username != username:
                    logger.warning(
                        "Import: telegram_id %s of '%s' already belongs to '%s'; "
                        "importing without it.", tg_id, username, other.username,
                    )
                    tg_id = None
            user = session.query(User).filter(User.username == username).first()
            if user is None:
                password_hash = entry.get("password_hash")
                if not _looks_like_bcrypt(password_hash):
                    logger.warning(
                        "Import: user '%s' has no valid bcrypt password_hash; skipping.",
                        username,
                    )
                    skipped += 1
                    continue
                session.add(User(username=username, password_hash=password_hash, telegram_id=tg_id))
                created += 1
            elif tg_id is not None and user.telegram_id is None:
                user.telegram_id = tg_id
                updated += 1
            session.flush()
        session.add(AppMeta(key=CONFIG_USERS_IMPORTED, value="1"))
        session.commit()
    if entries:
        logger.info(
            "Imported the 'users:' list from config.yaml: %d created, %d updated, "
            "%d skipped. From now on it is ignored; you can remove it.",
            created, updated, skipped,
        )


def ensure_admin(entry: dict) -> None:
    """Make sure the `admin:` user from config.yaml exists and is an admin."""
    entry = entry or {}
    username = str(entry.get("username") or "").strip()
    with SessionLocal() as session:
        if not username:
            if _admin_count(session) == 0:
                logger.warning(
                    "There is no admin. Set 'admin:' (username + password_hash) in "
                    "config.yaml to manage users in the web app."
                )
            return
        user = session.query(User).filter(User.username == username).first()
        if user is None:
            password_hash = entry.get("password_hash")
            if not _looks_like_bcrypt(password_hash):
                logger.error(
                    "Admin '%s' does not exist and config.yaml has no valid bcrypt "
                    "password_hash for it; not created.", username,
                )
                return
            session.add(User(username=username, password_hash=password_hash, is_admin=True))
            session.commit()
            logger.info("Admin '%s' created from config.yaml.", username)
        elif not user.is_admin:
            user.is_admin = True
            session.commit()
            logger.info("User '%s' is now an admin (from config.yaml).", username)
