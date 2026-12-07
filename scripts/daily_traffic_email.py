"""Morning email: what testers did on the online demo yesterday.

Runs as a Railway cron job against the live database. Sends nothing when no
tester (admins excluded) logged in or chatted that day — no empty emails.

    python -m scripts.daily_traffic_email --dry-run          # print, don't send
    python -m scripts.daily_traffic_email --date 2026-12-02  # a specific day

"Yesterday" is the calendar day in REPORT_TZ (default Europe/Berlin).
Mail goes out over SMTP: SMTP_USER / SMTP_PASSWORD (for Gmail, an app
password), optional SMTP_HOST / SMTP_PORT (default smtp.gmail.com:587),
REPORT_TO (recipient). One READ ONLY transaction.
"""
import argparse
import asyncio
import os
import smtplib
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from email.message import EmailMessage
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, text

from backend.db.models import Conversation, Customer, Tester, TesterEvent, Turn
from backend.db.session import AsyncSessionLocal

SITE = "https://break-my-agent.up.railway.app"


async def collect(day: date, tz: ZoneInfo) -> dict:
    start = datetime.combine(day, time.min, tzinfo=tz)
    end = start + timedelta(days=1)
    async with AsyncSessionLocal() as db:
        await db.execute(text("SET TRANSACTION READ ONLY"))
        testers = {t.id: t for t in (await db.execute(select(Tester))).scalars().all()}
        events = (await db.execute(
            select(TesterEvent).where(TesterEvent.created_at >= start, TesterEvent.created_at < end)
        )).scalars().all()
        rows = (await db.execute(
            select(Conversation, Customer)
            .join(Customer, Conversation.customer_id == Customer.id)
            .where(Conversation.started_at >= start, Conversation.started_at < end)
            .order_by(Conversation.started_at)
        )).all()
        stats = {}
        if rows:
            for cid, n, cost, errors, escalations in (await db.execute(
                select(Turn.conversation_id, func.count(), func.sum(Turn.cost_usd),
                       func.count(Turn.error), func.count(Turn.escalation_reason))
                .where(Turn.conversation_id.in_([c.id for c, _ in rows]))
                .group_by(Turn.conversation_id)
            )).all():
                stats[cid] = (n, float(cost or 0), errors, escalations)

    def is_tester(tester_id):
        t = testers.get(tester_id)
        return t is not None and not t.is_admin

    logins = defaultdict(int)
    failed_logins = 0
    limits = defaultdict(int)
    for e in events:
        if e.kind == "login_failed":
            failed_logins += 1
        elif is_tester(e.tester_id) and e.kind == "login":
            logins[testers[e.tester_id].username] += 1
        elif is_tester(e.tester_id) and e.kind == "limit_hit":
            limits[testers[e.tester_id].username] += 1

    chats = defaultdict(list)
    for conv, customer in rows:
        if not is_tester(conv.tester_id):
            continue
        n, cost, errors, escalations = stats.get(conv.id, (0, 0.0, 0, 0))
        chats[testers[conv.tester_id].username].append({
            "id": conv.id,
            "time": conv.started_at.astimezone(tz).strftime("%H:%M"),
            "customer": customer.name,
            "scenario": (customer.metadata_ or {}).get("scenario_id") or "free chat",
            "status": conv.status,
            "turns": n, "cost": cost, "errors": errors, "escalated": escalations > 0,
            "csat": conv.csat_score, "tags": conv.csat_tags or [], "comment": conv.csat_comment,
        })
    return {"logins": dict(logins), "failed_logins": failed_logins,
            "limits": dict(limits), "chats": dict(chats)}


def render(day: date, data: dict) -> "tuple[str, str] | None":
    chats, logins = data["chats"], data["logins"]
    if not chats and not logins:
        return None
    all_chats = [c for cs in chats.values() for c in cs]
    people = sorted(set(chats) | set(logins))
    rated = [c["csat"] for c in all_chats if c["csat"] is not None]
    subject = (f"Break my agent — {day:%a %d %b}: {len(people)} tester(s), "
               f"{len(all_chats)} chat(s)")
    lines = [
        f"Yesterday ({day:%A %d %B}) on {SITE}",
        "",
        f"Testers active: {len(people)}  ·  chats: {len(all_chats)}  ·  "
        f"turns: {sum(c['turns'] for c in all_chats)}  ·  "
        f"escalated: {sum(c['escalated'] for c in all_chats)}  ·  "
        f"errors: {sum(c['errors'] for c in all_chats)}  ·  "
        f"cost: ${sum(c['cost'] for c in all_chats):.2f}",
    ]
    if rated:
        lines.append(f"Ratings: {len(rated)} given, average {sum(rated) / len(rated):.1f}/5")
    if data["failed_logins"]:
        lines.append(f"Failed logins: {data['failed_logins']}")
    for name in people:
        lines += ["", f"{name} — {logins.get(name, 0)} login(s), {len(chats.get(name, []))} chat(s)"
                  + (f", hit a limit {data['limits'][name]}×" if data["limits"].get(name) else "")]
        for c in chats.get(name, []):
            outcome = "escalated" if c["escalated"] else c["status"]
            rating = f", rated {c['csat']}/5" if c["csat"] is not None else ""
            lines.append(f"  {c['time']}  {c['customer']} · {c['scenario']} · {c['turns']} turn(s) · "
                         f"{outcome}{rating}" + (f" · {c['errors']} error(s)" if c["errors"] else ""))
            if c["tags"] or c["comment"]:
                lines.append(f"         feedback: {', '.join(c['tags'])}"
                             + (f" — \"{c['comment']}\"" if c["comment"] else ""))
            lines.append(f"         {c['id']}")
    lines += ["", "Review a chat in Claude Code: ask it to look at the conversation id above."]
    return subject, "\n".join(lines)


def send(subject: str, body: str) -> None:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = os.environ["SMTP_USER"]
    msg["To"] = os.environ["REPORT_TO"]
    msg.set_content(body)
    host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    port = int(os.environ.get("SMTP_PORT", "587"))
    with smtplib.SMTP(host, port, timeout=30) as smtp:
        smtp.starttls()
        smtp.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
        smtp.send_message(msg)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--date", help="Day to report (YYYY-MM-DD); default yesterday")
    parser.add_argument("--dry-run", action="store_true", help="Print the email instead of sending")
    args = parser.parse_args()
    tz = ZoneInfo(os.environ.get("REPORT_TZ", "Europe/Berlin"))
    day = date.fromisoformat(args.date) if args.date else datetime.now(tz).date() - timedelta(days=1)
    email = render(day, asyncio.run(collect(day, tz)))
    if email is None:
        print(f"No tester traffic on {day}: nothing sent.")
        return
    subject, body = email
    if args.dry_run:
        print(f"Subject: {subject}\n\n{body}")
        return
    send(subject, body)
    print(f"Sent: {subject}")


if __name__ == "__main__":
    main()
