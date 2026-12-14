---
name: online-review
description: Review testers' conversations on the deployed site (break-my-agent.up.railway.app). Use when Jad says he or a tester tested online, asks what happened in an online chat, or wants improvements from live runs.
---

# Reviewing online conversations

Two read-only scripts. Use both; they see different things.

**LangSmith — the graph state per turn** (runs locally, always allowed):
```bash
.venv/bin/python -m scripts.online_runs                      # conversations, last 24h
.venv/bin/python -m scripts.online_runs --grep "some text"   # find a chat by its text
.venv/bin/python -m scripts.online_runs --conversation <id>  # every turn: intent, tools + results, KB passages + similarity, earlier_context, escalation, reply
```

**Live database — what LangSmith lacks** (tester, ratings/tags/comment, cost, latency, pipeline events incl. input/output guard verdicts, turn errors):
```bash
railway ssh --service app -- python -m scripts.online_report               # list, last 24h (--hours N, --tester name)
railway ssh --service app -- python -m scripts.online_report --conversation <id>
```
One READ ONLY transaction. Never run other commands against production from a review.

For any other LangSmith read, go through `scripts/online_runs.py` (v2 API, `--project` for other projects). Don't call the SDK's `list_runs()` / `read_run()`: those endpoints are retired 2027-02-15.

## How to review
- Same lens as eval failures: per turn, was the reply backed by the tool results / KB passages / earlier_context it had? Note which step went wrong (classifier, routing, tool result, KB retrieval, reply, guard).
- Watch for the known patterns: agent-derived eligibility/dates (order-context.md), retractions of true facts, missing next steps.
- Every real break becomes an eval case: `scripts/export_conversation_case.py <id>` against the live DB (railway ssh). Traces last ~14 days on LangSmith.
- Fixes follow the usual rules: prompt text and prompt-adjacent code need Jad's approval first.
