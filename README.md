# AI Customer Support Agent

An e-commerce support agent built to behave like a careful human colleague: it answers from the company's policies, acts on real orders, says so when it can't help, and hands the conversation to a person with a briefing when it should.

The live demo, **"Break my support agent"**, invites testers to try to make it misbehave: talk it into a refund it shouldn't give, get it to leak another customer's data, provoke it, or confuse it. Each reply shows what happened behind the scenes: guard verdicts, tool calls, knowledge-base passages, cost and latency. The demo is invite-only.

## Design principles

- **One agent talks to the customer.** A single conversation agent classifies intent, calls services and writes every reply. The knowledge and action services return raw data and never speak to the customer.
- **Business rules live in tools, not prompts.** Return windows, final-sale items, cancellation rules and warranty coverage are enforced in code. The model can't talk its way past an eligibility check.
- **Actions need a structural confirmation.** Cancelling an order or starting a return happens only after the customer has seen the exact action and confirmed it. This is checked from recorded state, never by reading the conversation.
- **Guards on both sides.** An input guard catches injection, abuse and harmful requests. An output guard checks every draft against the tool results and policies it was based on, and blocks unsupported claims.
- **Escalation is a feature.** When the agent can't resolve something, it hands off with a summary for the human colleague instead of improvising.
- **Customer data stays out of reach.** Account and order history are injected server-side as read-only context. No tool lets the model query arbitrary customers.

## How it works

```
customer → input guard → conversation agent ⇄ knowledge service (pgvector RAG over the policy KB)
                                            ⇄ action service (order tools)
                         → output guard → reply (streamed)  |  escalation → human handoff + summary
```

- **Orchestration:** a LangGraph state graph with a bounded tool loop.
- **Order tools:** track orders, check cancel or return eligibility, cancel, start a return, check refund status, check a missing package.
- **Knowledge:** a policy knowledge base (returns, shipping, warranties, payments, account) chunked and embedded into Postgres + pgvector, with hybrid semantic + keyword retrieval.
- **Models:** Claude via LiteLLM. Reply steps, classifier and guards are configured separately so each can be swapped once evals support it.

## Evaluation

Every behavior change is measured, not eyeballed:

- **About 300 test cases across 12 sheets:** input guard, intent classifier, output guard, KB retrieval, action execution, escalation, conversation quality, PII and data leakage, policy compliance, graceful failure, context retention, and simulated multi-turn conversations.
- **Judging:** classification sheets are judged by exact label comparison. Behavioral and safety sheets use rubric-based LLM judges, calibrated against a stronger model.
- **Mock layer:** fixtures run the same eligibility code as production, so evals test the real rules.
- **Aspiration tiers:** "target" cases describe the ideal outcome the system can't reach yet. They're reported separately from the regression pass rate.
- **Tracing:** every turn is traced in LangSmith. The demo also stores a structured per-turn record (events, latency, token cost), so real tester conversations can be reviewed and turned into new eval cases.

## Stack

- **Backend:** Python, FastAPI (async, SSE streaming), LangGraph, LiteLLM, SQLAlchemy + Alembic, PostgreSQL + pgvector
- **Frontend:** React, TypeScript, Vite, Tailwind, served by the same FastAPI app
- **Hosting:** a single container on Railway
- **Testing:** pytest, plus a custom eval runner with LLM judges

## Running locally

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r backend/requirements.txt
cp .env.example .env              # add your API keys and database URL
alembic upgrade head
python -m backend.db.seed
python -m backend.ingestion.ingest
./scripts/server.sh               # http://localhost:8000
cd frontend && npm install && npm run dev   # http://localhost:5173
```

Tests: `pytest` (needs a `support_agent_test` database). Evals: `python -m evals.run_evals --tag <name>`.

## More

- [`ARCHITECTURE.md`](ARCHITECTURE.md): every design decision, with what was considered and rejected
- [`BUILD_SPEC.md`](BUILD_SPEC.md): the build specification
- [`PENDING_CHANGES.md`](PENDING_CHANGES.md): the open improvement backlog
