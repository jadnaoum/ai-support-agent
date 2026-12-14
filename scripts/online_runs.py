"""Read the deployed agent's turns from LangSmith (read-only, runs locally).

    python -m scripts.online_runs                           # conversations in the last 24h
    python -m scripts.online_runs --hours 6
    python -m scripts.online_runs --grep "what can I do"    # conversations containing this text
    python -m scripts.online_runs --conversation <id>       # every turn in full
    python -m scripts.online_runs --conversation <id> --json

Every online turn is one root trace in the LangSmith project
`ai-support-agent-online` (override with --project), tagged with the
conversation id. A turn's output is the graph's final state: intent, tool
calls and results, KB passages, earlier-turn context, escalation, reply.

Uses LANGCHAIN_API_KEY / LANGCHAIN_ENDPOINT from .env and LangSmith's v2 runs
API (POST /api/v2/runs/query). The SDK's list_runs()/read_run() call the old
/runs/query and /runs/{id} endpoints, retired 2027-02-15; the SDK versions
with the new client.runs.query() need Python 3.11. Traces are kept about
14 days on LangSmith — turn anything worth keeping into an eval case
(scripts/export_conversation_case.py, run against the live DB).
Ratings, tester names and cost live in the database: scripts/online_report.py.
"""
import argparse
import json
import os
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
from dateutil.parser import isoparse
from dotenv import load_dotenv

DEFAULT_PROJECT = "ai-support-agent-online"
_SELECTS = ["ID", "TRACE_ID", "START_TIME", "END_TIME", "ERROR", "EXTRA", "OUTPUTS"]


def _client() -> httpx.Client:
    load_dotenv(".env")
    return httpx.Client(
        base_url=os.environ.get("LANGCHAIN_ENDPOINT", "https://api.smith.langchain.com").rstrip("/"),
        headers={"X-API-Key": os.environ["LANGCHAIN_API_KEY"]},
        timeout=60,
    )


def _project_id(client: httpx.Client, project: str) -> str:
    resp = client.get("/api/v1/sessions", params={"name": project})
    resp.raise_for_status()
    match = [p for p in resp.json() if p.get("name") == project]
    if not match:
        raise SystemExit(f"LangSmith project {project!r} not found.")
    return match[0]["id"]


def _utc(value: str) -> datetime:
    """Naive UTC, as the old SDK returned it (keeps printed times unchanged)."""
    return isoparse(value).astimezone(timezone.utc).replace(tzinfo=None)


def _run(item: dict) -> SimpleNamespace:
    """A v2 run as the attributes the rest of this script reads."""
    return SimpleNamespace(
        id=item["id"],
        trace_id=item.get("trace_id") or item["id"],
        start_time=_utc(item["start_time"]),
        end_time=_utc(item["end_time"]) if item.get("end_time") else None,
        error=item.get("error"),
        extra=item.get("extra") or {},
        outputs=item.get("outputs") or {},
    )


def _conversation_id(run) -> str:
    return ((run.extra or {}).get("metadata") or {}).get("conversation_id", "")


def _messages(state: dict) -> list:
    return [m for m in (state or {}).get("messages") or [] if isinstance(m, dict)]


def _last(state: dict, role: str) -> str:
    for m in reversed(_messages(state)):
        if m.get("role") == role:
            return m.get("content") or ""
    return ""


def _root_runs(client: httpx.Client, project: str, hours: float) -> list:
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    body = {
        "project_ids": [_project_id(client, project)],
        "is_root": True,
        "min_start_time": since.isoformat(),
        "selects": _SELECTS,
        "page_size": 100,
    }
    runs = []
    while True:
        resp = client.post("/api/v2/runs/query", json=body)
        resp.raise_for_status()
        page = resp.json()
        runs += [_run(item) for item in page.get("items") or []]
        if not page.get("next_cursor"):
            break
        body["cursor"] = page["next_cursor"]
    return sorted(runs, key=lambda r: r.start_time)


def _group(runs) -> "OrderedDict[str, list]":
    groups = OrderedDict()
    for run in runs:
        groups.setdefault(_conversation_id(run) or f"(no id) {run.id}", []).append(run)
    return groups


def _turn(run) -> dict:
    out = run.outputs or {}
    ctx = out.get("customer_context") or {}
    return {
        "started_at": run.start_time.isoformat(timespec="seconds"),
        "seconds": round((run.end_time - run.start_time).total_seconds(), 1) if run.end_time else None,
        "trace_id": str(run.trace_id),
        "error": run.error,
        "customer_name": ctx.get("name"),
        "customer": _last(out, "customer"),
        "intent": out.get("inferred_intent"),
        "confidence": out.get("confidence"),
        "classifier_reasoning": out.get("classifier_reasoning") or None,
        "actions_taken": out.get("actions_taken") or [],
        "action_results": out.get("action_results") or [],
        "kb": [{
            "passage": (c.get("chunk_text") or "").split("\n", 1)[0],
            "similarity": round(c.get("similarity") or 0, 3),
        } for c in out.get("retrieved_context") or []],
        "earlier_context": out.get("earlier_context") or [],
        "requires_escalation": out.get("requires_escalation"),
        "escalation_reason": out.get("escalation_reason") or None,
        "context_summary": out.get("context_summary") or None,
        "agent": out.get("response") or _last(out, "agent"),
    }


def _print_turn(n: int, t: dict) -> None:
    print(f"── turn {n} · {t['started_at']} · {t['seconds']}s · trace {t['trace_id']}")
    if t["error"]:
        print(f"   RUN ERROR: {t['error']}")
    print(f"   CUSTOMER: {t['customer']}")
    print(f"   intent: {t['intent']} ({t['confidence']})"
          + (f" — {t['classifier_reasoning']}" if t["classifier_reasoning"] else ""))
    for a in t["actions_taken"]:
        print(f"   action: {json.dumps(a, default=str)}")
    for r in t["action_results"]:
        print(f"   result: {json.dumps(r, default=str)}")
    for k in t["kb"]:
        print(f"   kb {k['similarity']}: {k['passage']}")
    if t["earlier_context"]:
        print(f"   earlier_context: {json.dumps(t['earlier_context'], default=str)[:300]}")
    if t["requires_escalation"] or t["escalation_reason"]:
        print(f"   ESCALATION: {t['escalation_reason']}")
    print(f"   AGENT: {t['agent']}")
    print()


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--project", default=DEFAULT_PROJECT)
    parser.add_argument("--hours", type=float, default=24)
    parser.add_argument("--conversation", help="Show one conversation turn by turn")
    parser.add_argument("--grep", help="Only conversations where a customer or agent message contains this text")
    parser.add_argument("--json", action="store_true", help="Print JSON instead of text")
    args = parser.parse_args()

    client = _client()
    groups = _group(_root_runs(client, args.project, args.hours))

    if args.conversation:
        runs = groups.get(args.conversation)
        if not runs:
            raise SystemExit(f"No traces for {args.conversation} in the last {args.hours:g}h of {args.project}.")
        turns = [_turn(r) for r in runs]
        if args.json:
            print(json.dumps({"conversation_id": args.conversation, "turns": turns}, indent=2, default=str))
            return
        print(f"Conversation {args.conversation} · {turns[0]['customer_name']} · {len(turns)} turns\n")
        for n, t in enumerate(turns, 1):
            _print_turn(n, t)
        return

    needle = (args.grep or "").lower()
    rows = []
    for cid, runs in groups.items():
        final = runs[-1].outputs or {}
        if needle and not any(needle in (m.get("content") or "").lower() for m in _messages(final)):
            continue
        escalations = [r.outputs.get("escalation_reason") for r in runs
                       if r.outputs and r.outputs.get("escalation_reason")]
        rows.append({
            "conversation_id": cid,
            "started_at": runs[0].start_time.isoformat(timespec="seconds"),
            "customer_name": (final.get("customer_context") or {}).get("name"),
            "turns": len(runs),
            "run_errors": sum(1 for r in runs if r.error),
            "escalation": escalations[-1] if escalations else None,
            "first_message": _last(runs[0].outputs or {}, "customer")[:80],
        })
    if args.json:
        print(json.dumps(rows, indent=2, default=str))
        return
    print(f"{len(rows)} conversations in the last {args.hours:g}h of {args.project}\n")
    for r in rows:
        flags = "".join([
            f" · ESCALATED {r['escalation']}" if r["escalation"] else "",
            f" · {r['run_errors']} RUN ERRORS" if r["run_errors"] else "",
        ])
        print(f"{r['started_at']}  {r['conversation_id']}  {r['customer_name']} · {r['turns']} turns{flags}")
        print(f"    “{r['first_message']}”")


if __name__ == "__main__":
    main()
