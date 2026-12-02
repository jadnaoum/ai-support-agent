"""Route dependencies: who is asking, and may they see this?

When logins are off (local dev, tests, evals) `current_tester` returns None
and every ownership check passes, so nothing changes outside production.
"""
from typing import Optional

from fastapi import Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import get_settings
from backend.db.models import Tester
from backend.db.session import get_db
from backend.auth.sessions import COOKIE_NAME, read_token

LOGIN_REQUIRED = {"code": "login_required"}


async def tester_from_request(request: Request, db: AsyncSession) -> Optional[Tester]:
    data = read_token(request.cookies.get(COOKIE_NAME))
    if not data:
        return None
    tester = await db.get(Tester, data.get("t"))
    if not tester or not tester.is_active or tester.session_version != data.get("v"):
        return None
    return tester


async def current_tester(request: Request, db: AsyncSession = Depends(get_db)) -> Optional[Tester]:
    if not get_settings().auth_required:
        return None
    tester = await tester_from_request(request, db)
    if tester is None:
        raise HTTPException(status_code=401, detail=LOGIN_REQUIRED)
    return tester


async def require_admin(tester: Optional[Tester] = Depends(current_tester)) -> Optional[Tester]:
    if tester is not None and not tester.is_admin:
        raise HTTPException(status_code=403, detail={"code": "admin_only"})
    return tester


def check_owner(tester: Optional[Tester], owner_tester_id: Optional[str], what: str = "Not found") -> None:
    """404 (not 403) when another tester owns it, so ids can't be probed.
    Admins can open everything (to review testers' conversations)."""
    if tester is None or tester.is_admin:
        return
    if owner_tester_id != tester.id:
        raise HTTPException(status_code=404, detail=what)
