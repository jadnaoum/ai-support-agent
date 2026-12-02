"""Online-demo limits (docs/launch_plan.md, Phase 4) and the who-did-what log.

- Per-tester daily caps on conversations and messages (UTC day; admins exempt).
- A site-wide daily dollar budget, fed by each turn's measured cost.
Both apply only when logins are on (production), so dev, tests and evals are
unchanged; spend is recorded everywhere.
"""
from datetime import date, datetime, time, timezone
from decimal import Decimal
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import get_settings
from backend.db.models import Conversation, DailySpend, Message, Tester, TesterEvent


def utc_today() -> date:
    return datetime.now(timezone.utc).date()


def _day_start() -> datetime:
    return datetime.combine(utc_today(), time.min, tzinfo=timezone.utc)


def log_event(db: AsyncSession, kind: str, tester: Optional[Tester] = None,
              tester_id: Optional[str] = None, ip_hash: Optional[str] = None, **detail) -> None:
    """Queue a who-did-what row; the caller commits."""
    tid = tester.id if tester is not None else tester_id
    if tid is None and kind not in ("login_failed",):
        return  # logins off: nobody to attribute it to
    db.add(TesterEvent(tester_id=tid, kind=kind, ip_hash=ip_hash, detail=detail))


async def _refuse(db: AsyncSession, tester: Optional[Tester], code: str, **detail) -> None:
    log_event(db, "limit_hit", tester=tester, code=code, **detail)
    await db.commit()
    raise HTTPException(status_code=429, detail={"code": code, **detail})


# ── daily budget ────────────────────────────────────────────────────────────

def turn_cost(payload: dict) -> Decimal:
    """What a turn counts toward the budget: its measured cost, or an estimate
    when it made LLM calls that weren't priced."""
    cost = payload.get("cost_usd")
    if cost is not None:
        return Decimal(str(cost))
    if payload.get("llm_calls"):
        return Decimal(str(get_settings().unmeasured_turn_cost_usd))
    return Decimal("0")


async def add_spend(db: AsyncSession, cost: Decimal) -> None:
    """Add one turn to today's row (the caller commits)."""
    stmt = pg_insert(DailySpend).values(day=utc_today(), cost_usd=cost, turns=1)
    stmt = stmt.on_conflict_do_update(
        index_elements=[DailySpend.day],
        set_={"cost_usd": DailySpend.cost_usd + cost, "turns": DailySpend.turns + 1,
              "updated_at": func.now()},
    )
    await db.execute(stmt)


async def spent_today(db: AsyncSession) -> Decimal:
    row = await db.get(DailySpend, utc_today(), populate_existing=True)
    return Decimal(row.cost_usd) if row else Decimal("0")


async def check_budget(db: AsyncSession, tester: Optional[Tester]) -> None:
    settings = get_settings()
    if not settings.auth_required:
        return
    if await spent_today(db) >= Decimal(str(settings.daily_budget_usd)):
        await _refuse(db, tester, "demo_paused")


# ── per-tester daily caps ───────────────────────────────────────────────────

async def check_conversation_cap(db: AsyncSession, tester: Optional[Tester]) -> None:
    if tester is None or tester.is_admin:
        return
    started = await db.execute(
        select(func.count(Conversation.id)).where(
            Conversation.tester_id == tester.id, Conversation.started_at >= _day_start(),
        )
    )
    cap = get_settings().tester_max_conversations_per_day
    if int(started.scalar() or 0) >= cap:
        await _refuse(db, tester, "tester_conversation_cap", max_per_day=cap)


async def check_message_cap(db: AsyncSession, tester: Optional[Tester]) -> None:
    if tester is None or tester.is_admin:
        return
    sent = await db.execute(
        select(func.count(Message.id))
        .join(Conversation, Conversation.id == Message.conversation_id)
        .where(
            Conversation.tester_id == tester.id,
            Message.role == "customer",
            Message.created_at >= _day_start(),
        )
    )
    cap = get_settings().tester_max_messages_per_day
    if int(sent.scalar() or 0) >= cap:
        await _refuse(db, tester, "tester_message_cap", max_per_day=cap)
