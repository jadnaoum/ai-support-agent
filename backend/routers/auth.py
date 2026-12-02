"""Tester login / logout / who-am-I. The only API routes open without a login."""
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import get_settings
from backend.db.models import Tester
from backend.db.session import get_db
from backend.auth import lockout
from backend.auth.deps import tester_from_request
from backend.auth.passwords import DUMMY_HASH, verify_password
from backend.auth.sessions import COOKIE_NAME, make_token, max_age_seconds
from backend.demo.rails import client_ip, hash_ip
from backend.limits import log_event

router = APIRouter(prefix="/api/auth", tags=["auth"])


class LoginRequest(BaseModel):
    username: str = Field(..., max_length=100)
    password: str = Field(..., max_length=200)


def _tester_view(t: Tester) -> dict:
    return {"username": t.username, "is_admin": t.is_admin}


@router.post("/login")
async def login(body: LoginRequest, request: Request, response: Response,
                db: AsyncSession = Depends(get_db)):
    username = body.username.strip().lower()
    ip_hash = hash_ip(client_ip(request))
    keys = [f"user:{username}", f"ip:{ip_hash}"]

    wait = lockout.locked_for(keys)
    if wait:
        raise HTTPException(status_code=429, detail={"code": "login_locked", "retry_after_seconds": wait})

    result = await db.execute(select(Tester).where(Tester.username == username))
    tester = result.scalar_one_or_none()
    ok = verify_password(body.password, tester.password_hash if tester else DUMMY_HASH)
    if not (tester and ok and tester.is_active):
        lockout.record_failure(keys)
        log_event(db, "login_failed", tester_id=tester.id if tester else None, ip_hash=ip_hash,
                  username=username if not tester else None,
                  reason="inactive" if tester and ok else "bad_credentials")
        await db.commit()
        raise HTTPException(status_code=401, detail={"code": "bad_login"})

    lockout.clear([f"user:{username}"])
    tester.last_login_at = datetime.now(timezone.utc)
    log_event(db, "login", tester=tester, ip_hash=ip_hash)
    await db.commit()

    response.set_cookie(
        COOKIE_NAME, make_token(tester.id, tester.session_version),
        max_age=max_age_seconds(), httponly=True, samesite="lax",
        secure=get_settings().is_production, path="/",
    )
    return _tester_view(tester)


@router.post("/logout")
async def logout(response: Response):
    response.delete_cookie(COOKIE_NAME, path="/")
    return {"ok": True}


@router.get("/me")
async def me(request: Request, db: AsyncSession = Depends(get_db)):
    """`auth_required: false` means logins are off (local dev): no login page."""
    if not get_settings().auth_required:
        return {"auth_required": False, "tester": None}
    tester = await tester_from_request(request, db)
    if tester is None:
        raise HTTPException(status_code=401, detail={"code": "login_required"})
    return {"auth_required": True, "tester": _tester_view(tester)}
