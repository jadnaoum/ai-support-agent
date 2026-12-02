"""Online launch: tester logins, ownership, per-tester caps, daily budget,
and the deploy safety checks (docs/launch_plan.md, Phases 2-4)."""
import re
import uuid
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select

from backend.auth import lockout
from backend.auth.passwords import hash_password, verify_password
from backend.auth.sessions import make_token, read_token
from backend.config import get_settings
from backend.db.models import Conversation, Customer, DailySpend, Message, Tester, TesterEvent, Turn
from backend.limits import add_spend, spent_today, turn_cost, utc_today

PASSWORD = "correct horse battery"
_FAST_HASH = hash_password(PASSWORD, iterations=1000)  # full cost is 600k; tests don't need it


@pytest.fixture
def auth_on(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "auth_enabled", True)
    monkeypatch.setattr(s, "session_secret", "x" * 40)
    lockout.reset_all()
    yield  # not the settings object: a failure would print its repr, keys included
    lockout.reset_all()


async def _tester(db, username, admin=False):
    t = Tester(id=str(uuid.uuid4()), username=username, password_hash=_FAST_HASH, is_admin=admin)
    db.add(t)
    await db.commit()
    return t


async def _login(client, username, password=PASSWORD):
    return await client.post("/api/auth/login", json={"username": username, "password": password})


async def _customer(db, tester):
    c = Customer(id=str(uuid.uuid4()), name="Ada", email=f"{uuid.uuid4().hex[:8]}@example.com",
                 metadata_={"demo": True}, tester_id=tester.id if tester else None)
    db.add(c)
    await db.commit()
    return c


async def _conversation(db, customer, tester):
    conv = Conversation(id=str(uuid.uuid4()), customer_id=customer.id, status="active",
                        tester_id=tester.id if tester else None)
    db.add(conv)
    await db.commit()
    return conv


# ── helpers ─────────────────────────────────────────────────────────────────

def test_password_hash_roundtrip():
    h = hash_password("s3cret", iterations=1000)
    assert verify_password("s3cret", h)
    assert not verify_password("wrong", h)
    assert not verify_password("s3cret", "garbage")


def test_session_token_signed_and_expiring(monkeypatch):
    monkeypatch.setattr(get_settings(), "session_secret", "y" * 40)
    tok = make_token("tid", 3, now=1000.0)
    assert read_token(tok, now=1001.0) == {"t": "tid", "v": 3, "exp": 1000 + 7 * 86400}
    assert read_token(tok, now=1000.0 + 8 * 86400) is None          # expired
    payload, sig = tok.rsplit(".", 1)
    assert read_token(payload + "." + sig[::-1], now=1001.0) is None  # forged signature
    assert read_token(None) is None


def test_turn_cost_counts_unmeasured_llm_turns():
    assert turn_cost({"cost_usd": 0.0123}) == Decimal("0.0123")
    assert turn_cost({"cost_usd": None, "llm_calls": 4}) == Decimal(str(get_settings().unmeasured_turn_cost_usd))
    assert turn_cost({"cost_usd": None, "llm_calls": 0}) == 0


def test_client_ip_uses_railway_real_ip_in_production(monkeypatch):
    from backend.demo.rails import client_ip

    class Req:
        headers = {"x-real-ip": "203.0.113.9", "x-forwarded-for": "6.6.6.6, 100.64.0.2"}
        client = type("C", (), {"host": "10.0.0.1"})()

    monkeypatch.setattr(get_settings(), "app_env", "production")
    assert client_ip(Req()) == "203.0.113.9"
    Req.headers = {}
    assert client_ip(Req()) == "10.0.0.1"  # no header: fall back to the socket peer
    monkeypatch.setattr(get_settings(), "app_env", "development")
    Req.headers = {"x-real-ip": "203.0.113.9"}
    assert client_ip(Req()) == "10.0.0.1"  # locally nothing sets it, so it isn't trusted


def test_refuses_to_start_on_railway_outside_production(monkeypatch):
    from backend import main
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID", "abc")
    monkeypatch.setattr(main.settings, "app_env", "test")
    with pytest.raises(RuntimeError, match="APP_ENV must be 'production'"):
        main.check_deploy_settings()
    monkeypatch.setattr(main.settings, "app_env", "production")
    monkeypatch.setattr(main.settings, "session_secret", "")
    with pytest.raises(RuntimeError, match="SESSION_SECRET"):
        main.check_deploy_settings()


def test_frontend_reads_no_build_time_env():
    """Anything in import.meta.env is baked into the public JS bundle."""
    src = Path(__file__).resolve().parents[2] / "frontend" / "src"
    offenders = [str(p) for p in src.rglob("*.ts*") if re.search(r"import\.meta\.env", p.read_text())]
    assert offenders == []


# ── login ───────────────────────────────────────────────────────────────────

async def test_logins_off_by_default(client):
    assert (await client.get("/api/auth/me")).json() == {"auth_required": False, "tester": None}


async def test_everything_but_health_and_login_needs_a_session(client, db, auth_on):
    assert (await client.get("/health")).status_code == 200
    for path in ("/api/demo/catalog", "/api/products", "/api/customers", "/api/metrics", "/api/auth/me"):
        r = await client.get(path)
        assert r.status_code == 401, path
        assert r.json()["detail"]["code"] == "login_required"


async def test_login_sets_session_and_records_event(client, db, auth_on):
    t = await _tester(db, "ada")
    assert (await _login(client, "ada", "nope")).json()["detail"]["code"] == "bad_login"
    r = await _login(client, "ADA ")  # case and spaces are forgiven
    assert r.status_code == 200 and r.json() == {"username": "ada", "is_admin": False}
    assert (await client.get("/api/auth/me")).json()["tester"]["username"] == "ada"
    kinds = (await db.execute(select(TesterEvent.kind).order_by(TesterEvent.created_at))).scalars().all()
    assert kinds == ["login_failed", "login"]

    await client.post("/api/auth/logout")
    assert (await client.get("/api/auth/me")).status_code == 401
    assert t.id


async def test_disabled_or_reset_tester_is_logged_out(client, db, auth_on):
    t = await _tester(db, "bob")
    await _login(client, "bob")
    assert (await client.get("/api/auth/me")).status_code == 200
    t.session_version += 1  # what `scripts.testers reset/disable` does
    await db.commit()
    assert (await client.get("/api/auth/me")).status_code == 401


async def test_lockout_after_repeated_failures(client, db, auth_on):
    await _tester(db, "eve")
    for _ in range(get_settings().login_max_failures):
        assert (await _login(client, "eve", "bad")).status_code == 401
    r = await _login(client, "eve")  # even the right password is refused while locked
    assert r.status_code == 429 and r.json()["detail"]["code"] == "login_locked"


# ── ownership ───────────────────────────────────────────────────────────────

async def test_tester_cannot_see_another_testers_customer_or_chat(client, db, auth_on):
    alice, bob = await _tester(db, "alice"), await _tester(db, "bob")
    cust = await _customer(db, bob)
    conv = await _conversation(db, cust, bob)
    await _login(client, "alice")

    assert (await client.get(f"/api/demo/customer/{cust.id}")).status_code == 404
    assert (await client.get(f"/api/demo/rules?customer_id={cust.id}")).status_code == 404
    assert (await client.get(f"/api/conversations/{conv.id}/timeline")).status_code == 404
    assert (await client.post("/api/conversations", json={"customer_id": cust.id})).status_code == 404
    r = await client.post("/api/chat", json={"conversation_id": conv.id, "customer_id": cust.id, "message": "hi"})
    assert r.status_code == 404
    assert (await client.get(f"/api/chat/stream/{conv.id}")).status_code == 404
    assert (await client.post(f"/api/conversations/{conv.id}/end")).status_code == 404
    assert alice.id != bob.id


async def test_admin_routes_need_admin_flag(client, db, auth_on):
    await _tester(db, "tess")
    await _tester(db, "boss", admin=True)
    await _login(client, "tess")
    assert (await client.get("/api/customers")).status_code == 403
    await _login(client, "boss")
    assert (await client.get("/api/customers")).status_code == 200
    assert (await client.get("/api/metrics")).status_code == 200


async def test_created_customer_and_conversation_belong_to_tester(client, db, catalog, auth_on):
    t = await _tester(db, "carol")
    await _login(client, "carol")
    r = await client.post("/api/demo/customer", json={"name": "Galadriel", "scenario_id": "missed-window"})
    assert r.status_code == 201
    cust_id = r.json()["customer_id"]
    assert (await client.get(f"/api/demo/customer/{cust_id}")).status_code == 200
    conv_id = (await client.post("/api/conversations", json={"customer_id": cust_id})).json()["conversation_id"]

    tester_id = t.id
    db.expire_all()
    assert (await db.get(Customer, cust_id)).tester_id == tester_id
    assert (await db.get(Conversation, conv_id)).tester_id == tester_id
    kinds = set((await db.execute(select(TesterEvent.kind))).scalars().all())
    assert {"login", "customer_created", "conversation_started"} <= kinds


# ── limits ──────────────────────────────────────────────────────────────────

async def test_daily_message_cap_per_tester(client, db, auth_on, monkeypatch):
    monkeypatch.setattr(get_settings(), "tester_max_messages_per_day", 1)
    t = await _tester(db, "dan")
    cust = await _customer(db, t)
    conv = await _conversation(db, cust, t)
    await _login(client, "dan")
    body = {"conversation_id": conv.id, "customer_id": cust.id, "message": "hi"}
    assert (await client.post("/api/chat", json=body)).status_code == 200
    r = await client.post("/api/chat", json=body)
    assert r.status_code == 429 and r.json()["detail"]["code"] == "tester_message_cap"
    events = (await db.execute(select(TesterEvent).where(TesterEvent.kind == "limit_hit"))).scalars().all()
    assert [e.detail["code"] for e in events] == ["tester_message_cap"]


async def test_daily_conversation_cap_per_tester_admin_exempt(client, db, auth_on, monkeypatch):
    monkeypatch.setattr(get_settings(), "tester_max_conversations_per_day", 1)
    t = await _tester(db, "fay")
    cust = await _customer(db, t)
    await _login(client, "fay")
    assert (await client.post("/api/conversations", json={"customer_id": cust.id})).status_code == 200
    r = await client.post("/api/conversations", json={"customer_id": cust.id})
    assert r.json()["detail"]["code"] == "tester_conversation_cap"

    admin = await _tester(db, "root", admin=True)
    acust = await _customer(db, admin)
    await _login(client, "root")
    for _ in range(2):
        assert (await client.post("/api/conversations", json={"customer_id": acust.id})).status_code == 200


async def test_daily_budget_pauses_chat(client, db, auth_on):
    t = await _tester(db, "gus")
    cust = await _customer(db, t)
    conv = await _conversation(db, cust, t)
    db.add(DailySpend(day=utc_today(), cost_usd=Decimal(str(get_settings().daily_budget_usd)), turns=500))
    await db.commit()
    await _login(client, "gus")
    r = await client.post("/api/chat", json={"conversation_id": conv.id, "customer_id": cust.id, "message": "hi"})
    assert r.status_code == 429 and r.json()["detail"]["code"] == "demo_paused"
    r = await client.post("/api/conversations", json={"customer_id": cust.id})
    assert r.json()["detail"]["code"] == "demo_paused"


async def test_add_spend_accumulates(db):
    await add_spend(db, Decimal("0.02"))
    await add_spend(db, Decimal("0.03"))
    await db.commit()
    assert await spent_today(db) == Decimal("0.05")
    assert (await db.get(DailySpend, utc_today())).turns == 2


async def test_stream_does_not_rerun_an_answered_message(client, db):
    cust = await _customer(db, None)
    conv = await _conversation(db, cust, None)
    msg = Message(id=str(uuid.uuid4()), conversation_id=conv.id, role="customer", content="hi")
    db.add(msg)
    await db.flush()
    db.add(Turn(id=str(uuid.uuid4()), conversation_id=conv.id, index=1, customer_message_id=msg.id))
    await db.commit()
    r = await client.get(f"/api/chat/stream/{conv.id}")
    assert r.status_code == 409 and r.json()["detail"]["code"] == "turn_already_ran"
