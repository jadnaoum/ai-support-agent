# Launch plan: putting the support agent online for testers

Drafted 2026-12-01. **Phases 1–4 are done** (Phase 1 by Jad; Phases 2–4 built 2026-12-01 on branch `launch-tester-logins`, see "Build status" below). Phases 5–7 are not started.

**Goal:** a small group of invited testers can use the demo (Setup page → chat) on a public URL. Secrets stay safe, spend has a hard cap, every action is tied to a named tester, and abuse can't run up the bill or expose other people's data.

**Already in place:** `railway.toml` (build, migrations, health check), and demo rails in `backend/config.py`:
- at most 2 agent turns running at once
- 10 messages per conversation
- 500 characters per message
- 20 demo customers per IP per day

The test endpoint is off unless `APP_ENV=test`, and `.env` has never been committed.

**Gaps that block a launch:**
- **No login.**
- **The admin endpoints are open to anyone.** `/customers`, `/conversations` and `/metrics` list every customer and conversation.
- **The browser picks the `customer_id`.** Anyone with another customer's id can chat as them.
- **The per-IP cap doesn't work behind Railway's proxy.** Uvicorn sees the proxy's IP, so every visitor shares one cap.

Steps marked **(Jad)** are account or console tasks only you can do. The rest is code.

## Build status (2026-12-01)

Built on `launch-tester-logins` (not committed or deployed yet). Logins, caps and the budget switch on automatically when `APP_ENV=production`; locally they stay off unless `AUTH_ENABLED=true`, so dev, tests and evals are unchanged.

**Phase 2: security**
- Done: in production `/docs`, `/redoc` and `/openapi.json` are off, and CORS is off (the frontend is served by the app itself).
- Done: the app refuses to start on Railway unless `APP_ENV=production`, and refuses to start with logins on and no `SESSION_SECRET` of at least 32 characters.
- Done differently: the visitor's IP comes from Railway's `X-Real-IP` header in `client_ip()` in `backend/demo/rails.py`, not from uvicorn's `--proxy-headers`. Checked on the live site 2026-12-02: the last `X-Forwarded-For` entry is an internal Railway proxy address shared by every visitor, and a visitor-sent `X-Real-IP` is overwritten by Railway's edge.
- Done differently: the secret scan used a key-pattern search over every file and the whole git history (no keys found) instead of gitleaks. A test (`test_frontend_reads_no_build_time_env`) fails the suite if the frontend ever reads `import.meta.env`.

**Phase 3: tester logins**
- Done: migration 007 adds `testers`, `tester_events` (who did what), `daily_spend`, and `tester_id` on customers and conversations.
- Done: `python -m scripts.testers add|reset|disable|enable|list`. `add` and `reset` print a generated password once. `list` shows messages today and in total, cost and last login.
- Done: `/api/auth/login`, `/api/auth/logout`, `/api/auth/me`, and a signed HttpOnly cookie (Secure in production, SameSite=Lax, 7 days). A reset or disable logs out old sessions.
- Done: every API route needs a login except `/health` and `/api/auth/*`. Admin routes (`/api/customers`, `/api/conversations`, `/api/metrics`) also need the admin flag.
- Done: customers and conversations belong to the tester who created them. Another tester's id gets "not found". Admins can open everything.
- Done: events logged are login, failed login, customer created, conversation started, and limit hit. Guard blocks are already in each conversation's audit rows, which are now tied to a tester through the conversation.
- Done: 5 failed logins per username or per IP lock that username or IP for 15 minutes.
- Done differently: passwords use PBKDF2-SHA256 with 600,000 iterations (standard library), not argon2. The local Python has no scrypt, and argon2 would be a new dependency.
- Done: a login page with the notice from Phase 6.1 (fake orders, no real personal details, messages go to Anthropic and are logged, no real person behind a handoff), and a "Logged in as … / Log out" pill.

**Phase 4: limits**
- Done: per tester per UTC day, 50 messages and 10 conversations (admins exempt).
- Done: a site-wide budget of $15 per UTC day. Each turn's measured cost (or $0.03 if a turn made LLM calls that weren't priced) is added to `daily_spend`. At the limit, new chats and messages are refused with "the demo is paused until midnight UTC". No agent message is involved.
- Added: re-opening the chat stream for a message that was already answered is refused. Before, it re-ran (and re-billed) the agent outside every message cap.
- The frontend shows a readable message for each limit.

**Tests:** 451 pass, including 19 new ones in `tests/test_demo/test_tester_logins.py`. Migration 007 was checked up, down and up again on a throwaway database. The login, chat start and logout were checked in the browser with logins on.

**Settings** (all optional; the defaults are the values above): `TESTER_MAX_MESSAGES_PER_DAY`, `TESTER_MAX_CONVERSATIONS_PER_DAY`, `DAILY_BUDGET_USD`, `UNMEASURED_TURN_COST_USD`, `LOGIN_MAX_FAILURES`, `LOGIN_LOCKOUT_MINUTES`, `SESSION_MAX_AGE_DAYS`.

---

## Phase 0: decisions (Jad)

1. **Login style: DECIDED (Jad, 2026-12-01): tester accounts in the app.** You hand out usernames and passwords, and every conversation is stamped with the tester. Cloudflare Access was the alternative and was not chosen.
2. **Limits.**
   - *Suggested starting values:*
     - 50 messages per tester per day
     - 10 conversations per tester per day
     - $15/day for the whole site
     - $150/month spend limit on the API key
3. **Models for the online version.** The current baseline (Sonnet 5.5 replies, 4.6 elsewhere) is about $0.023 per message. A Haiku output guard (#17) would make it about $0.014.
4. **How many testers, and for how long.** This decides whether a Tier-1 API account is enough. Tier 1 supports roughly 3–6 customer messages per minute across *all* testers.

## Phase 1: secrets and accounts (Jad, about 1 hour)

1. **Create a separate Anthropic workspace** called `online-demo`. Give it its own API key and a **monthly spend limit**, and turn on the email spend alerts. Whatever goes wrong in the code, this cap holds.
2. **OpenAI:** reuse the existing key (embeddings only), with a monthly budget on its project.
3. **Railway:**
   - Create the project and add **Postgres with pgvector**: a new database, not your local one.
   - Put every secret in Railway's environment variables (never in the repo):
     - API keys: Anthropic, OpenAI, LangSmith
     - `DATABASE_URL`
     - `APP_ENV=production`
     - `SESSION_SECRET`
     - the limits from Phase 0
4. **LangSmith:** use a separate project, `ai-support-agent-online`, so tester traces don't mix with your evals.

Step-by-step walkthrough of these four tasks: see "Phase 1 walkthrough" at the end of this file.

## Phase 2: security fixes (code)

1. **Scan the git history for secrets** (gitleaks). Replace any key that was ever committed.
2. **Check that no secret reaches the browser.** The frontend uses no `import.meta.env` today; add a check to the build so it stays that way.
3. **Lock down the server:**
   - turn off `/docs` and `/openapi.json` in production
   - restrict CORS to the site's own domain
   - give uvicorn `--proxy-headers --forwarded-allow-ips` so per-IP caps see the visitor's real IP
4. **The test endpoint:** a startup check that refuses to boot if `APP_ENV` is `test` while running on Railway.

## Phase 3: tester logins (code)

1. **A `testers` table:** username, password hash (argon2), active flag, admin flag, created and last-login dates. Migration 007.
2. **A script to manage testers:** `python -m scripts.testers add|disable|reset|list`. It prints a generated password once; you hand it out.
3. **Login and logout endpoints:**
   - a session cookie: HttpOnly, Secure, SameSite=Lax, signed with `SESSION_SECRET`, expires after 7 days
   - a small login page in the frontend
4. **Every API route requires a logged-in tester,** except `/health` and `/login`. Admin routes also require the admin flag.
5. **The customer comes from the session, never from the browser.**
   - A demo customer is created *by* a tester and belongs to that tester.
   - `/chat`, `/chat/stream` and `/demo/customer/{id}` check that the customer belongs to the tester asking.
   - This closes the "chat as someone else" hole.
6. **Record who did what:**
   - `tester_id` on customers and conversations
   - an `audit_log` table: login, customer created, conversation started, limit hit, guard block
7. **Login brute-force protection:** a short lockout after 5 failed attempts per username or IP.

## Phase 4: limits and the budget (code)

1. **Per-tester daily caps** on messages and conversations, counted in the database and reset at midnight UTC. These replace the per-IP customer cap as the main control; keep the IP cap as a backstop.
2. **A global daily dollar budget.**
   - Add up each turn's measured cost (`TurnUsage`, already built) in a `daily_spend` row.
   - At the limit, the chat answers "the demo is paused until tomorrow" and makes no LLM call.
3. **Keep the existing rails:** 500 characters per message, 10 messages per conversation, 2 turns at once. The frontend shows a friendly message when a limit is hit, not a raw error.
4. **The input guard already blocks abuse and injection attempts.** Repeated blocks from one tester go in the audit log so you can see them.

## Phase 5: visibility for you (code)

1. **A simple admin page** behind the admin login:
   - testers, with messages today, total cost and last activity
   - conversations, filterable by tester, each opening the transcript and timeline the demo already shows
   - limits that were hit, guard blocks and escalations
2. **Feedback:** a thumbs up/down (with an optional comment) on each agent reply, stored with tester, conversation and message. The existing CSAT endpoint can be reused.
3. **Alerts:**
   - an uptime check on `/health` (Railway or a free monitor)
   - an email when the daily budget reaches 80%

## Phase 6: data and testers' expectations

1. **A short notice on the login page:**
   - This is a demo with fake orders.
   - Don't type real personal details.
   - Messages go to Anthropic and are logged for review.
   - "Handing you to a colleague" doesn't reach a real person.
2. **Retention:** schedule the purge (PENDING #27) as a daily Railway cron. It deletes demo customers and conversations older than N days (suggest 14 for testers, so you have time to review).
3. **Seed the online database:** run migrations, then ingest the KB. Don't load the dev seed customers; testers create their own.

## Phase 7: release

1. **Get the branch ready:**
   - commit the current work from both sessions
   - merge to `main`
   - ~~run the full suite with the guard on~~: **skipped for this release (Jad, 2026-12-01)**. The launch work doesn't change agent behaviour, and evals run with logins off.
2. **Deploy to Railway from `main`.**
   - In `app` → **Settings → Source**, connect `jadnaoum/ai-support-agent` on `main`. The first deploy runs the migrations.
   - Open a shell in the app service (`railway ssh`, or the service's shell in the dashboard) and run:
     - `python -m backend.ingestion.ingest` (loads the KB; uses the OpenAI key)
     - `python -m backend.db.seed --products-only` (the catalog the demo scenarios use; no dev customers or conversations)
     - `python -m scripts.testers add jad --admin`, then one `add` per tester.
   - **Settings → Networking → Generate domain.**
3. **Smoke test online:**
   - log in as a test tester and run one conversation per scenario
   - check that the limits trigger
   - check that another tester's customer id is refused
   - check that `/docs` and the admin routes refuse a normal tester
   - check that traces land in the online LangSmith project
4. **Invite 2–3 testers first,** look at cost and logs after a day, then widen.

---

## Cost guide

| Testers | Messages per tester per day | Per day | Per month (30 days) |
|---|---|---|---|
| 10 | 30 | ~$7 | ~$210 |
| 20 | 50 | ~$23 | ~$690 |
| 20 | 50, Haiku output guard | ~$14 | ~$420 |

Real use is usually far below the caps. The daily budget and the workspace spend limit bound the worst case.

## Effort (rough)

| Phase | Who | Size |
|---|---|---|
| 0–1 | Jad | 1–2 hours |
| 2 | code | small |
| 3 | code | the biggest piece (backend, migration, login page, tests) |
| 4 | code | medium |
| 5 | code | medium (feedback and alerts can come after launch) |
| 6–7 | both | small, plus one full eval run (~$9) |

**Can come after the first testers:** the admin page polish, feedback and alerts (Phase 5). **Must not:** Phases 1–4, 6.1 and the deploy checks.

---

## Phase 1 walkthrough (Jad)

Console menus change. If a label differs, look for the nearest match.

### A. Anthropic: a separate workspace, key and spend limit (~15 min)
1. Sign in at **platform.claude.com**, then go to **Settings → Workspaces → Create workspace**. Name it `online-demo`.
2. Open the new workspace and find its **Limits** settings. Set a **monthly spend limit** ($150 to start). The workspace then stops working at that amount, whatever the code does.
3. Go to **Settings → API keys → Create key**, and pick the **`online-demo`** workspace (not Default). Name it `railway-online-demo`. Copy it once into a password manager; you can't see it again. Never paste it into a file in the repo or into a chat.
4. Under **Settings → Billing**, turn on **spend notifications** (an email at about 50% and 80% of what you expect to spend per month).
5. Optional: under **Settings → Limits**, check your tier and how much headroom it leaves. Tier 1 is only a few messages per minute in total. Reaching higher tiers depends on credit purchased.

### B. OpenAI: reuse the existing key, with a budget (decided 2026-12-01)
Jad reuses the existing OpenAI key; it's only used for embeddings.
1. Sign in at **platform.openai.com**. In the project the existing key belongs to, open **Limits** and set a **monthly budget** (e.g. $10), with alerts on. A leaked key works for any OpenAI model, so the budget is the real protection.
2. If the key ever has to be revoked, update it in both the local `.env` and Railway.

### C. Railway: project and database (~20 min). Don't deploy yet.
The code still has open admin routes and no login, so **don't connect the GitHub repo yet**. Railway deploys immediately once it's connected.
1. Sign in at **railway.com**, choose **New Project → Empty project**, and name it `support-agent-online`.
2. In the project, **+ Create → Template**, search for **pgvector**, and deploy the Postgres-with-pgvector template. Railway's plain Postgres doesn't include the pgvector extension the KB search needs.
3. **+ Create → Empty service**, named `app`. This is where the code goes later. Open its **Variables** tab and add the variables below. Each `${{pgvector.X}}` is a reference to the database service. Use your database service's actual name if it isn't `pgvector`; Railway's autocomplete helps.
   - `DATABASE_URL` = `postgresql+asyncpg://${{pgvector.PGUSER}}:${{pgvector.PGPASSWORD}}@${{pgvector.PGHOST_PRIVATE}}:${{pgvector.PGPORT_PRIVATE}}/${{pgvector.PGDATABASE}}` (the `_PRIVATE` host and port: in this template, `PGHOST`/`PGPORT` are the public proxy)
   - `DATABASE_URL_SYNC` = the same with `postgresql+pg8000://` at the start
   - `ANTHROPIC_API_KEY` = the key from A
   - `OPENAI_API_KEY` = your existing OpenAI key (see B)
   - `LITELLM_MODEL` = `claude-sonnet-5-5`
   - `LITELLM_EMBEDDING_MODEL` = `text-embedding-3-small`
   - `APP_ENV` = `production`
   - `LANGCHAIN_TRACING_V2` = `true`
   - `LANGCHAIN_ENDPOINT` = `https://eu.api.smith.langchain.com`
   - `LANGCHAIN_API_KEY` = see D
   - `LANGCHAIN_PROJECT` = `ai-support-agent-online`
   - `SESSION_SECRET` = a long random string. Generate one in Terminal: `python3 -c "import secrets; print(secrets.token_urlsafe(48))"`
4. The pgvector template (image `pgvector/pgvector:pg18`) turns on a public TCP proxy. Once it's running, open `pgvector` → **Settings → Networking** and delete the TCP proxy, so the database is reachable only from inside the project. Add it back for a moment if you ever need to connect from the Mac.
5. Under **Project settings → Usage**, set a Railway **usage limit** (e.g. $20/month) so hosting can't run away either.
6. Later, when the build is done: in `app` → **Settings → Source**, connect `jadnaoum/ai-support-agent` on `main`, then **Settings → Networking → Generate domain**.

The variables for limits and budget get added when the code that reads them exists. Their names will be listed here.

### D. LangSmith: separate project (~5 min)
1. At **eu.smith.langchain.com**, go to **Settings → API keys** and create a key named `online-demo`. Put it in Railway as `LANGCHAIN_API_KEY`.
2. Nothing else to do: the project `ai-support-agent-online` is created by the first trace.
3. Optional: set the trace retention to 14 days, matching the data-deletion plan.

### When you're done
Tell me "Phase 1 done". Don't send the keys: they only go into Railway. I'll check the variable names against the code once the build is ready.
