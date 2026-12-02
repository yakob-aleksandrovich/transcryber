"""Admin CLI for user management.

Usage (inside the container):
  docker compose exec transcryber python -m app.cli create-user alice [--admin] [--telegram-id N]
  docker compose exec transcryber python -m app.cli list-users
  docker compose exec transcryber python -m app.cli set-password alice
  docker compose exec transcryber python -m app.cli delete-user alice
"""

import argparse
import getpass
import sys

from . import users
from .auth import hash_password
from .db import SessionLocal, User, init_db


def _prompt_password() -> str:
    pw1 = getpass.getpass("Password: ")
    pw2 = getpass.getpass("Confirm password: ")
    if pw1 != pw2:
        print("Passwords do not match.", file=sys.stderr)
        sys.exit(1)
    if not pw1:
        print("Password cannot be empty.", file=sys.stderr)
        sys.exit(1)
    return pw1


def _resolve_password(args) -> str:
    """Password from --password-stdin, then --password, else an interactive prompt."""
    if args.password_stdin and args.password:
        print("Use either --password or --password-stdin, not both.", file=sys.stderr)
        sys.exit(1)
    if args.password_stdin:
        # Read from the pipe; drop only the trailing newline a shell may add.
        pw = sys.stdin.read().rstrip("\r\n")
        if not pw:
            print("No password received on stdin.", file=sys.stderr)
            sys.exit(1)
        return pw
    if args.password:
        return args.password
    return _prompt_password()


def _fail(message: str):
    print(message, file=sys.stderr)
    sys.exit(1)


def cmd_create_user(args):
    password = _resolve_password(args)
    try:
        users.create_user(args.username, password, args.telegram_id, args.admin)
    except users.UserError as exc:
        _fail(str(exc))
    print(f"Created {'admin' if args.admin else 'user'} '{args.username}'.")


def cmd_list_users(_args):
    rows = users.list_users()
    if not rows:
        print("(no users)")
        return
    for u in rows:
        role = "admin" if u["is_admin"] else "user"
        tg = u["telegram_id"] or "-"
        created = (u["created_at"] or "")[:16].replace("T", " ")
        print(f"{u['id']}\t{u['username']}\t{role}\ttelegram:{tg}\t{created}")


def cmd_set_password(args):
    password = _resolve_password(args)
    try:
        users.check_password(password)
    except users.UserError as exc:
        _fail(str(exc))
    with SessionLocal() as session:
        user = session.query(User).filter(User.username == args.username).first()
        if not user:
            _fail(f"User '{args.username}' not found.")
        user.password_hash = hash_password(password)
        session.commit()
    print(f"Updated password for '{args.username}'.")


def cmd_hash_password(args):
    """Print a bcrypt hash to paste into config.yaml (no DB access)."""
    password = _resolve_password(args)
    try:
        users.check_password(password)
    except users.UserError as exc:
        _fail(str(exc))
    print(hash_password(password))


def cmd_delete_user(args):
    with SessionLocal() as session:
        user = session.query(User).filter(User.username == args.username).first()
        user_id = user.id if user else None
    if user_id is None:
        _fail(f"User '{args.username}' not found.")
    try:
        users.delete_user(user_id)  # cascades to the user's transcripts
    except users.UserError as exc:
        _fail(str(exc))
    print(f"Deleted user '{args.username}' and their transcripts.")


def main():
    parser = argparse.ArgumentParser(prog="app.cli", description="Transcryber admin")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("create-user", help="Create a new user")
    p.add_argument("username")
    p.add_argument("--admin", action="store_true", help="Make the user an admin")
    p.add_argument("--telegram-id", help="Telegram user ID that may use the bot")
    p.add_argument("--password", help="Set non-interactively (visible in ps/history)")
    p.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read the password from stdin (no shell-history/ps exposure)",
    )
    p.set_defaults(func=cmd_create_user)

    p = sub.add_parser("list-users", help="List users")
    p.set_defaults(func=cmd_list_users)

    p = sub.add_parser("set-password", help="Change a user's password")
    p.add_argument("username")
    p.add_argument("--password", help="Set non-interactively (visible in ps/history)")
    p.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read the password from stdin (no shell-history/ps exposure)",
    )
    p.set_defaults(func=cmd_set_password)

    p = sub.add_parser("delete-user", help="Delete a user and their transcripts")
    p.add_argument("username")
    p.set_defaults(func=cmd_delete_user)

    p = sub.add_parser(
        "hash-password",
        help="Print a bcrypt hash for the admin entry in config.yaml (no database access)",
    )
    p.add_argument("--password", help="Hash non-interactively (visible in ps/history)")
    p.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read the password from stdin (no shell-history/ps exposure)",
    )
    p.set_defaults(func=cmd_hash_password, needs_db=False)

    args = parser.parse_args()
    if getattr(args, "needs_db", True):
        init_db()  # ensure tables exist before any DB command
    args.func(args)


if __name__ == "__main__":
    main()
