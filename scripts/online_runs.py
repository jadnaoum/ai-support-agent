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

Uses LANGCHAIN_API_KEY / LANGCHAIN_ENDPOINT from .env. Traces are kept about
14 days on LangSmith — turn anything worth keeping into an eval case
(scripts/export_conversation_case.py, run against the live DB).
Ratings, tester names and cost live in the database: scripts/online_report.py.
"""
import argparse
import json
from collections import OrderedDict
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv

DEFAULT_PROJECT = "ai-support-agent-online"


def _client():
    load_dotenv(".env")
    from langsmith import Client
    return Client()


def _conversation_id(run) -> str:
    return ((run.extra or {}).get("metadata") or {}).get("conversation_id", "")


def _messages(state: dict) -> list:
    return [m for m in (state or {}).get("messages") or [] if isinstance(m, dict)]


def _last(state: dict, role: str) -> str:
    for m in reversed(_messages(state)):
        if m.get("role") == role:
            return m.get("content") or ""
    return ""


def _root_runs(client, project: str, hours: float) -> list:
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    return sorted(
        client.list_runs(project_name=project, is_root=True, start_time=since),
        key=lambda r: r.start_time,
    )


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
