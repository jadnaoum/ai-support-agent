"""Morning email: what testers did on the online demo yesterday.

Runs inside the deployed app (`run_forever`, started at app startup when
SMTP_PASSWORD is set): every morning after REPORT_HOUR it reports the day
before, once — a `daily_report_sent` tester event marks the day as done, so
restarts and redeploys don't resend. Sends nothing when no tester (admins
excluded) logged in or chatted that day — no empty emails.

By hand, against the database it runs on:

    railway ssh --service app -- python -m backend.demo.daily_report --dry-run
    railway ssh --service app -- python -m backend.demo.daily_report --date 2026-12-02

"Yesterday" is the calendar day in REPORT_TZ (default Europe/Berlin);
REPORT_HOUR (default 7) is the local hour from which it is sent.
Mail goes out over SMTP: SMTP_USER / SMTP_PASSWORD (for Gmail, an app
password), optional SMTP_HOST / SMTP_PORT (default smtp.gmail.com:587),
REPORT_TO (recipient). One READ ONLY transaction.
"""
import argparse
import html
import asyncio
import logging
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
SENT_KIND = "daily_report_sent"
log = logging.getLogger(__name__)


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


def _nice(slug: str) -> str:
    return slug.replace("_", " ").replace("-", " ").capitalize()


_PILL = {"escalated": ("#92400e", "#fef3c7"), "error": ("#991b1b", "#fee2e2"),
         "resolved": ("#166534", "#dcfce7"), "not started": ("#525252", "#f5f5f5"),
         "open": ("#1e40af", "#dbeafe")}


def _outcome(c: dict) -> str:
    if c["errors"]:
        return "error"
    if c["escalated"]:
        return "escalated"
    if c["turns"] == 0:
        return "not started"
    return "resolved" if c["status"] in ("resolved", "closed", "ended") else "open"


def render_html(day: date, data: dict) -> "tuple[str, str] | None":
    """The same report as `render`, as an HTML email: a stat row on top,
    then one table of chats per tester."""
    plain = render(day, data)
    if plain is None:
        return None
    subject = plain[0]
    chats, logins = data["chats"], data["logins"]
    all_chats = [c for cs in chats.values() for c in cs]
    people = sorted(set(chats) | set(logins))
    rated = [c["csat"] for c in all_chats if c["csat"] is not None]
    e = html.escape
    font = "font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;"

    stats = [("Testers", len(people)), ("Chats", len(all_chats)),
             ("Escalated", sum(c["escalated"] for c in all_chats)),
             ("Avg rating", f"{sum(rated) / len(rated):.1f}/5" if rated else "–"),
             ("Cost", f"${sum(c['cost'] for c in all_chats):.2f}")]
    tiles = "".join(
        f'<td style="padding:12px 16px;background:#f5f5f5;border-radius:8px;text-align:center">'
        f'<div style="font-size:22px;font-weight:700;color:#171717">{e(str(v))}</div>'
        f'<div style="font-size:12px;color:#737373;margin-top:2px">{e(k)}</div></td>'
        f'<td style="width:8px"></td>' for k, v in stats)

    notes = []
    errors = sum(c["errors"] for c in all_chats)
    if errors:
        notes.append(f"⚠️ {errors} turn error(s)")
    if data["failed_logins"]:
        notes.append(f"{data['failed_logins']} failed login(s)")
    notes_html = (f'<p style="margin:12px 0 0;font-size:13px;color:#525252">{e(" · ".join(notes))}</p>'
                  if notes else "")

    sections = []
    th = 'style="text-align:left;padding:6px 10px;font-size:12px;color:#737373;font-weight:600;border-bottom:1px solid #e5e5e5"'
    for name in people:
        rows = chats.get(name, [])
        meta = f"{logins.get(name, 0)} login(s) · {len(rows)} chat(s)"
        if data["limits"].get(name):
            meta += f" · hit a limit {data['limits'][name]}×"
        body = ""
        for c in rows:
            fg, bg = _PILL[_outcome(c)]
            fb = ", ".join(_nice(t) for t in c["tags"])
            if c["comment"]:
                fb += (" — " if fb else "") + f"“{c['comment']}”"
            fb_html = e(fb) or '<span style="color:#a3a3a3">–</span>'
            scen = e(_nice(c["scenario"]))
            rating = "★" * c["csat"] + "☆" * (5 - c["csat"]) if c["csat"] is not None else "–"
            td = 'style="padding:8px 10px;font-size:14px;color:#171717;border-bottom:1px solid #f0f0f0;vertical-align:top"'
            body += (
                f"<tr><td {td}>{e(c['time'])}</td>"
                f'<td {td}><b>{e(c["customer"])}</b><br><span style="font-size:12px;color:#737373">{scen}</span></td>'
                f"<td {td}>{c['turns']}</td>"
                f'<td {td}><span style="background:{bg};color:{fg};padding:2px 8px;border-radius:10px;font-size:12px;white-space:nowrap">{_outcome(c)}</span></td>'
                f'<td {td}><span style="color:#d97706">{rating}</span></td>'
                f"<td {td}>{fb_html}"
                f'<br><span style="font-size:11px;color:#a3a3a3;font-family:Menlo,monospace">{e(c["id"][:8])}</span></td></tr>')
        table = (f'<table style="width:100%;border-collapse:collapse;margin-top:8px">'
                 f"<tr><th {th}>Time</th><th {th}>Customer</th><th {th}>Turns</th><th {th}>Outcome</th>"
                 f"<th {th}>Rating</th><th {th}>Feedback · chat id</th></tr>{body}</table>"
                 if rows else '<p style="margin:6px 0 0;font-size:14px;color:#737373">Logged in, no chats.</p>')
        sections.append(
            f'<div style="margin-top:28px"><div style="font-size:16px;font-weight:700;color:#171717">{e(name)}'
            f' <span style="font-weight:400;font-size:13px;color:#737373">{e(meta)}</span></div>{table}</div>')

    page = (
        f'<div style="{font}max-width:720px;margin:0 auto;padding:8px;color:#171717">'
        f'<div style="font-size:13px;color:#737373">Break my agent · daily report</div>'
        f'<h1 style="font-size:22px;margin:4px 0 16px">{e(f"{day:%A %d %B}")}</h1>'
        f'<table style="border-collapse:separate"><tr>{tiles}</tr></table>{notes_html}'
        + "".join(sections) +
        f'<p style="margin-top:28px;font-size:12px;color:#a3a3a3">To dig into a chat, give Claude Code its id. '
        f'Site: <a href="{SITE}" style="color:#737373">{SITE}</a></p></div>')
    return subject, page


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


def _tz() -> ZoneInfo:
    return ZoneInfo(os.environ.get("REPORT_TZ", "Europe/Berlin"))


async def _already_done(day: date) -> bool:
    async with AsyncSessionLocal() as db:
        return (await db.execute(
            select(func.count()).select_from(TesterEvent)
            .where(TesterEvent.kind == SENT_KIND, TesterEvent.detail["day"].astext == str(day))
        )).scalar_one() > 0


async def _mark_done(day: date, sent: bool) -> None:
    async with AsyncSessionLocal() as db:
        db.add(TesterEvent(tester_id=None, kind=SENT_KIND, detail={"day": str(day), "sent": sent}))
        await db.commit()


async def report_once(now: datetime) -> None:
    """Report yesterday if it's past REPORT_HOUR and not done yet."""
    tz = _tz()
    local = now.astimezone(tz)
    if local.hour < int(os.environ.get("REPORT_HOUR", "7")):
        return
    day = local.date() - timedelta(days=1)
    if await _already_done(day):
        return
    email = render(day, await collect(day, tz))
    if email is not None:
        await asyncio.get_running_loop().run_in_executor(None, send, *email)
        log.info("daily report sent for %s", day)
    await _mark_done(day, sent=email is not None)


async def run_forever(interval_seconds: int = 900) -> None:
    """Check every 15 minutes. A failed send is retried on the next check."""
    while True:
        try:
            await report_once(datetime.now(_tz()))
        except Exception:
            log.exception("daily report failed; retrying in %ss", interval_seconds)
        await asyncio.sleep(interval_seconds)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--date", help="Day to report (YYYY-MM-DD); default yesterday")
    parser.add_argument("--dry-run", action="store_true", help="Print the email instead of sending")
    parser.add_argument("--html", action="store_true", help="With --dry-run: print the HTML version")
    args = parser.parse_args()
    tz = _tz()
    day = date.fromisoformat(args.date) if args.date else datetime.now(tz).date() - timedelta(days=1)
    data = asyncio.run(collect(day, tz))
    email = (render_html if args.html else render)(day, data)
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
