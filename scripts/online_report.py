"""Read-only report of tester conversations from the database it runs against.

Runs inside the deployed app so it uses the live database:

    railway ssh --service app -- python -m scripts.online_report
    railway ssh --service app -- python -m scripts.online_report --hours 6
    railway ssh --service app -- python -m scripts.online_report --conversation <id>

Locally (`python -m scripts.online_report`) it reads the local database.

List mode: one line per conversation (tester, customer, status, turns, cost,
rating) plus today's spend. Conversation mode: the same per-turn record the
chat page's timeline shows — messages, pipeline events (input guard,
classifier, tools, KB, output guard, escalation), latency, cost, errors — and
the tester's rating, tags and comment.

The whole run is one READ ONLY transaction: Postgres refuses any write.
LangSmith holds the full graph state per turn: scripts/online_runs.py.
"""
import argparse
import asyncio
import json
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select, text

from backend.db.models import Conversation, Customer, DailySpend, Message, Tester, Turn
from backend.db.session import AsyncSessionLocal


def _iso(dt):
    return dt.isoformat(timespec="seconds") if dt else None


def _money(value):
    return round(float(value), 4) if value is not None else None


async def _read_only(db):
    await db.execute(text("SET TRANSACTION READ ONLY"))


async def list_conversations(hours: float, tester_name: "str | None") -> dict:
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    async with AsyncSessionLocal() as db:
        await _read_only(db)
        query = (
            select(Conversation, Customer, Tester)
            .join(Customer, Conversation.customer_id == Customer.id)
            .outerjoin(Tester, Conversation.tester_id == Tester.id)
            .where(Conversation.started_at >= since)
            .order_by(Conversation.started_at)
        )
        if tester_name:
            query = query.where(Tester.username == tester_name.lower())
        rows = (await db.execute(query)).all()

        stats = {}
        if rows:
            ids = [c.id for c, _, _ in rows]
            for cid, turns, cost, errors, escalations in (await db.execute(
                select(Turn.conversation_id, func.count(), func.sum(Turn.cost_usd),
                       func.count(Turn.error), func.count(Turn.escalation_reason))
                .where(Turn.conversation_id.in_(ids)).group_by(Turn.conversation_id)
            )).all():
                stats[cid] = (turns, cost, errors, escalations)

        spend = (await db.execute(
            select(DailySpend).where(DailySpend.day >= since.date()).order_by(DailySpend.day)
        )).scalars().all()

    conversations = []
    for conv, customer, tester in rows:
        turns, cost, errors, escalations = stats.get(conv.id, (0, None, 0, 0))
        conversations.append({
            "conversation_id": conv.id,
            "started_at": _iso(conv.started_at),
            "tester": tester.username if tester else None,
            "customer": customer.name,
            "scenario": (customer.metadata_ or {}).get("scenario_id", ""),
            "status": conv.status,
            "turns": turns,
            "errors": errors,
            "escalations": escalations,
            "cost_usd": _money(cost),
            "csat": conv.csat_score,
            "csat_tags": conv.csat_tags,
            "csat_comment": conv.csat_comment,
        })
    return {
        "since": _iso(since),
        "conversations": conversations,
        "daily_spend": [{"day": str(d.day), "cost_usd": _money(d.cost_usd), "turns": d.turns} for d in spend],
    }


async def show_conversation(conversation_id: str) -> dict:
    async with AsyncSessionLocal() as db:
        await _read_only(db)
        conv = await db.get(Conversation, conversation_id)
        if conv is None:
            raise SystemExit(f"Conversation {conversation_id} not found.")
        customer = await db.get(Customer, conv.customer_id)
        tester = await db.get(Tester, conv.tester_id) if conv.tester_id else None
        messages = {m.id: m for m in (await db.execute(
            select(Message).where(Message.conversation_id == conversation_id)
        )).scalars().all()}
        turns = (await db.execute(
            select(Turn).where(Turn.conversation_id == conversation_id).order_by(Turn.index)
        )).scalars().all()

    def content(message_id):
        m = messages.get(message_id)
        return m.content if m else None

    return {
        "conversation_id": conv.id,
        "tester": tester.username if tester else None,
        "customer": customer.name if customer else None,
        "scenario": ((customer.metadata_ or {}).get("scenario_id", "") if customer else ""),
        "status": conv.status,
        "started_at": _iso(conv.started_at),
        "ended_at": _iso(conv.ended_at),
        "csat": conv.csat_score,
        "csat_tags": conv.csat_tags,
        "csat_comment": conv.csat_comment,
        "summary": conv.summary,
        "turns": [{
            "index": t.index,
            "started_at": _iso(t.started_at),
            "customer": content(t.customer_message_id),
            "agent": content(t.agent_message_id),
            "events": t.events or [],
            "latency_ms": t.latency_ms,
            "llm_calls": t.llm_calls,
            "cost_usd": _money(t.cost_usd),
            "escalation_reason": t.escalation_reason,
            "error": t.error,
        } for t in turns],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--conversation", help="Show one conversation in full")
    parser.add_argument("--hours", type=float, default=24, help="List conversations started in the last N hours")
    parser.add_argument("--tester", help="Only this tester's conversations")
    args = parser.parse_args()
    if args.conversation:
        result = asyncio.run(show_conversation(args.conversation))
    else:
        result = asyncio.run(list_conversations(args.hours, args.tester))
    print(json.dumps(result, indent=2, default=str))


if __name__ == "__main__":
    main()
