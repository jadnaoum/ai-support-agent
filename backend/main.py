from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
import os

from backend.config import get_settings
from backend.routers import chat, admin, webhooks, demo, auth
from backend.auth.deps import current_tester, require_admin
from backend.tracing.setup import init_tracing
from backend.demo import usage as turn_usage

settings = get_settings()


def check_deploy_settings() -> None:
    """Refuse to start with settings that would expose the online deploy."""
    on_railway = bool(os.getenv("RAILWAY_ENVIRONMENT_ID"))
    if on_railway and not settings.is_production:
        # APP_ENV=test would switch on /api/chat/test, which runs the agent
        # with no login and no limits.
        raise RuntimeError(f"APP_ENV must be 'production' on Railway (got {settings.app_env!r})")
    if settings.auth_required and len(settings.session_secret) < 32:
        raise RuntimeError("SESSION_SECRET must be set (at least 32 characters) when logins are on")


check_deploy_settings()
init_tracing()
turn_usage.install()  # per-turn LLM usage/cost via a LiteLLM callback (backend/demo/usage.py)

app = FastAPI(
    title="AI Customer Support Agent",
    description="Multi-agent AI customer support system for e-commerce.",
    version="0.1.0",
    # No API docs online: they list every route for anyone who finds them.
    docs_url=None if settings.is_production else "/docs",
    redoc_url=None if settings.is_production else "/redoc",
    openapi_url=None if settings.is_production else "/openapi.json",
)

# The frontend is served from this app, so production needs no CORS at all.
# In development the Vite dev server (another port) is allowed.
if not settings.is_production:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[o.strip() for o in settings.cors_origins.split(",") if o.strip()],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

# Every API route needs a logged-in tester when logins are on (current_tester
# is a no-op otherwise); the admin routes also need the admin flag. Only
# /health and /api/auth/* are open.
app.include_router(auth.router)
app.include_router(chat.router, dependencies=[Depends(current_tester)])
app.include_router(admin.router, dependencies=[Depends(require_admin)])
app.include_router(webhooks.router, dependencies=[Depends(current_tester)])
app.include_router(demo.router, dependencies=[Depends(current_tester)])


@app.on_event("startup")
async def start_daily_report() -> None:
    """Morning traffic email (backend/demo/daily_report.py) — online only:
    it needs SMTP_PASSWORD, which only the Railway service has."""
    if settings.is_production and os.getenv("SMTP_PASSWORD"):
        import asyncio
        from backend.demo.daily_report import run_forever
        app.state.daily_report_task = asyncio.create_task(run_forever())


@app.get("/health")
async def health_check():
    return {"status": "ok", "service": "ai-support-agent"}


# Serve React frontend static files (built in Phase 4)
frontend_dist = os.path.join(os.path.dirname(__file__), "..", "frontend", "dist")
if os.path.isdir(frontend_dist):
    app.mount("/assets", StaticFiles(directory=os.path.join(frontend_dist, "assets")), name="assets")

    @app.get("/{full_path:path}")
    async def serve_spa(full_path: str):
        """Serve the React SPA for all non-API routes."""
        index_path = os.path.join(frontend_dist, "index.html")
        return FileResponse(index_path)
