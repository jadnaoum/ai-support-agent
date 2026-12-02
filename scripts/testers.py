"""Manage online-demo testers.

    python -m scripts.testers add <username> [--admin] [--note "who this is"]
    python -m scripts.testers reset <username>      # new password, logs out old sessions
    python -m scripts.testers disable <username>    # can't log in; logged out at once
    python -m scripts.testers enable <username>
    python -m scripts.testers list                  # usage today and in total

`add` and `reset` print a generated password ONCE. Hand it to the tester;
only its hash is stored. Runs against DATABASE_URL (on Railway: run it in the
app service's shell, e.g. `railway ssh`, so it reaches the private database).
"""
import argparse
import asyncio
import re
import sys

from sqlalchemy import func, select

from backend.auth.passwords import generate_password, hash_password
from backend.db.models import Conversation, Message, Tester, Turn
from backend.db.session import AsyncSessionLocal
from backend.limits import _day_start

_USERNAME = re.compile(r"^[a-z0-9][a-z0-9._-]{1,39}$")


async def _get(db, username: str) -> Tester:
    t = (await db.execute(select(Tester).where(Tester.username == username.lower()))).scalar_one_or_none()
    if t is None:
        sys.exit(f"No tester called {username!r}.")
    return t


async def add(username: str, admin: bool, note: "str | None") -> None:
    username = username.strip().lower()
    if not _USERNAME.match(username):
        sys.exit("Username: 2-40 characters, lower-case letters, digits, '.', '_' or '-'.")
    async with AsyncSessionLocal() as db:
        if (await db.execute(select(Tester.id).where(Tester.username == username))).first():
            sys.exit(f"{username!r} already exists. Use `reset` for a new password.")
        password = generate_password()
        db.add(Tester(username=username, password_hash=hash_password(password), is_admin=admin, note=note))
        await db.commit()
    print(f"Added {username}{' (admin)' if admin else ''}.\nPassword (shown once): {password}")


async def reset(username: str) -> None:
    async with AsyncSessionLocal() as db:
        t = await _get(db, username)
        password = generate_password()
        t.password_hash = hash_password(password)
        t.session_version += 1
        await db.commit()
    print(f"New password for {t.username} (shown once): {password}\nTheir old sessions are logged out.")


async def set_active(username: str, active: bool) -> None:
    async with AsyncSessionLocal() as db:
        t = await _get(db, username)
        t.is_active = active
        if not active:
            t.session_version += 1
        await db.commit()
    print(f"{t.username} {'enabled' if active else 'disabled (logged out)'}.")


async def list_testers() -> None:
    async with AsyncSessionLocal() as db:
        testers = (await db.execute(select(Tester).order_by(Tester.created_at))).scalars().all()
        if not testers:
            print("No testers yet. Add one with: python -m scripts.testers add <username>")
            return

        async def count(stmt):
            return {row[0]: row[1] for row in (await db.execute(stmt)).all()}

        msgs = select(Conversation.tester_id, func.count(Message.id)).join(
            Conversation, Conversation.id == Message.conversation_id).where(Message.role == "customer")
        today = await count(msgs.where(Message.created_at >= _day_start()).group_by(Conversation.tester_id))
        total = await count(msgs.group_by(Conversation.tester_id))
        cost = await count(select(Conversation.tester_id, func.sum(Turn.cost_usd)).join(
            Conversation, Conversation.id == Turn.conversation_id).group_by(Conversation.tester_id))

        print(f"{'username':<20} {'status':<9} {'admin':<6} {'msgs today':>10} {'msgs total':>10} {'cost':>8}  last login")
        for t in testers:
            last = t.last_login_at.strftime("%Y-%m-%d %H:%M") if t.last_login_at else "never"
            print(f"{t.username:<20} {'active' if t.is_active else 'disabled':<9} {'yes' if t.is_admin else '':<6} "
                  f"{today.get(t.id, 0):>10} {total.get(t.id, 0):>10} ${float(cost.get(t.id) or 0):>7.2f}  {last}"
                  + (f"  ({t.note})" if t.note else ""))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_add = sub.add_parser("add")
    p_add.add_argument("username")
    p_add.add_argument("--admin", action="store_true")
    p_add.add_argument("--note")
    for name in ("reset", "disable", "enable"):
        sub.add_parser(name).add_argument("username")
    sub.add_parser("list")
    args = parser.parse_args()

    if args.cmd == "add":
        coro = add(args.username, args.admin, args.note)
    elif args.cmd == "reset":
        coro = reset(args.username)
    elif args.cmd in ("disable", "enable"):
        coro = set_active(args.username, args.cmd == "enable")
    else:
        coro = list_testers()
    asyncio.run(coro)


if __name__ == "__main__":
    main()
