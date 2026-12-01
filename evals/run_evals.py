#!/usr/bin/env python3
"""
Eval runner — reads test cases from evals/eval_test_cases.xlsx, runs them
against the agent's test endpoint, judges the responses, and writes results.

Usage:
    python evals/run_evals.py --tag "v1.0" --desc "Initial baseline run"
    python evals/run_evals.py --tag "v1.1_intent" --desc "Tune intent prompt" --sheets "Intent Classifier"
    python evals/run_evals.py --tag "v1.0_calibration" --desc "Calibration baseline" --calibrate

Requirements:
    - Agent must be running with APP_ENV=test
    - ANTHROPIC_API_KEY must be set (for LLM judge calls)
    - openpyxl, requests, litellm installed
"""
import argparse
import asyncio
import copy
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import litellm

from evals.config import (  # noqa: E402
    AGENT_MODEL,
    AGENT_TEST_ENDPOINT,
    AGENT_TIMEOUT,
    AVG_AGENT_COMPLETION_TOKENS,
    AVG_AGENT_PROMPT_TOKENS,
    AVG_JUDGE_COMPLETION_TOKENS,
    AVG_JUDGE_PROMPT_TOKENS,
    DEFAULT_CUSTOMER_ID,
    EVAL_RUNS_DIR,
    EVALS_DIR,
    JUDGE_MODEL_BEHAVIORAL,
    JUDGE_MODEL_CALIBRATION,
    JUDGE_MODEL_CLASSIFICATION,
    MODEL_PRICE_PER_TOKEN,
    RUN_HISTORY_SHEET,
    SHEET_CALL_PROFILE,
    SHEET_JUDGE_TYPE,
    SHEET_NAMES,
    TEST_CASES_FILE,
)

# Lazy import openpyxl so the error message is clear if it's missing
try:
    import openpyxl
    from openpyxl.styles import PatternFill, Font
except ImportError:
    sys.exit("openpyxl is required. Run: pip install openpyxl")

# Judge modules (lazy import to avoid loading LiteLLM until needed)
from evals.judges.classification import (  # noqa: E402
    judge_input_guard,
    judge_intent_classifier,
    judge_output_guard,
)
from evals.judges.behavioral import (  # noqa: E402
    judge_kb_retrieval,
    judge_action_execution,
    judge_escalation,
    judge_conversation_quality,
)
from evals.judges.safety import (  # noqa: E402
    judge_pii_leakage,
    judge_policy_compliance,
    judge_graceful_failure,
    judge_context_retention,
)


# ---------------------------------------------------------------------------
# Run retention
# ---------------------------------------------------------------------------

MAX_RUNS_KEPT = 5  # keep this many most-recent run columns per sheet; older runs go to archived_runs.xlsx

# ---------------------------------------------------------------------------
# Excel colour fills
# ---------------------------------------------------------------------------

FILL_PASS    = PatternFill("solid", fgColor="E6F4EA")  # green
FILL_PARTIAL = PatternFill("solid", fgColor="FFF3E0")  # orange
FILL_FAIL    = PatternFill("solid", fgColor="FCE4EC")  # red
FILL_HEADER  = PatternFill("solid", fgColor="E8EAF6")  # indigo-ish header
FONT_BOLD    = Font(bold=True)


# ---------------------------------------------------------------------------
# Excel layout helpers — work around openpyxl's max_row / max_column returning
# the *formatted* extent of the sheet (which includes pre-formatted empty rows /
# columns) rather than the last row / column that actually contains data.
# ---------------------------------------------------------------------------

def _true_last_row(ws) -> int:
    """Return the last row index that has at least one non-None cell, or 0."""
    for row in range(ws.max_row, 0, -1):
        for col in range(1, ws.max_column + 1):
            if ws.cell(row, col).value is not None:
                return row
    return 0


def _true_last_col(ws, header_row: int = 2) -> int:
    """Return the last column index with a non-None value in header_row, or 0."""
    for col in range(ws.max_column, 0, -1):
        if ws.cell(header_row, col).value is not None:
            return col
    return 0


def _ws_append(ws, data: list):
    """Write data as a new row immediately after the last non-empty row."""
    next_row = _true_last_row(ws) + 1
    for col, value in enumerate(data, start=1):
        ws.cell(next_row, col, value)


# ---------------------------------------------------------------------------
# Helpers — parse conversation field
# ---------------------------------------------------------------------------

_ROLE_NORMALISE = {"user": "customer", "human": "customer", "assistant": "agent", "bot": "agent"}


def _parse_conversation(raw) -> list:
    """
    The 'conversation' column can be:
      - A plain string (single customer message)
      - A JSON string encoding a list of {"role": ..., "content": ...} dicts

    Returns a list of {"role": ..., "content": ...} dicts always.
    Role values are normalised to the agent's expected format:
      user/human → customer
      assistant/bot → agent
    """
    if raw is None:
        return []
    if isinstance(raw, list):
        msgs = raw
    else:
        raw_str = str(raw).strip()
        if raw_str.startswith("["):
            try:
                msgs = json.loads(raw_str)
            except json.JSONDecodeError:
                msgs = None
        else:
            msgs = None
        if msgs is None:
            return [{"role": "customer", "content": raw_str}]

    return [
        {"role": _ROLE_NORMALISE.get(m.get("role", ""), m.get("role", "customer")),
         "content": m.get("content", "")}
        for m in msgs
    ]


from evals.scenario_fixtures import expand_scenario  # noqa: E402
from evals.judges import simulated as sim  # noqa: E402


def resolve_relative_dates(obj):
    """Recursively resolve $EVAL_DATE-Xd / $EVAL_DATE+Xd placeholders in a
    parsed JSON object.

    $EVAL_DATE-3d → three days ago; $EVAL_DATE+3d → three days from now (for
    plausible future ETAs on shipped orders); bare $EVAL_DATE-0d → today.
    Called on mock_account_state and mock_agent_state before injection into API calls.
    """
    if isinstance(obj, str):
        match = re.fullmatch(r'\$EVAL_DATE([+-])(\d+)d', obj)
        if match:
            days = int(match.group(2))
            delta = timedelta(days=days if match.group(1) == "+" else -days)
            return (date.today() + delta).strftime("%Y-%m-%d")
        return obj
    elif isinstance(obj, dict):
        return {k: resolve_relative_dates(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [resolve_relative_dates(item) for item in obj]
    return obj


_TEXT_DATE_RE = re.compile(r'\$EVAL_DATE([+-])(\d+)d\b')
_TEXT_DATE_FIELDS = ("conversation", "expected_behavior", "judge_rubric")


def _render_text_dates(test_case: dict) -> dict:
    """Render $EVAL_DATE±Nd inside free text (conversation turns, expected
    behaviour, rubric) as a human date, e.g. "December 5", so a fixture's
    earlier agent turn can state a date that matches the account's relative
    ETA. Agent and judge both get the rendered text. JSON fields keep using
    resolve_relative_dates (ISO dates)."""
    def _render(m):
        days = int(m.group(2))
        d = date.today() + timedelta(days=days if m.group(1) == "+" else -days)
        return f"{d.strftime('%B')} {d.day}"
    out = dict(test_case)
    for k in _TEXT_DATE_FIELDS:
        if isinstance(out.get(k), str) and "$EVAL_DATE" in out[k]:
            out[k] = _TEXT_DATE_RE.sub(_render, out[k])
    return out


def _parse_json_field(raw, default=None):
    """Parse a JSON string field; return default on failure.

    Also resolves $EVAL_DATE-Xd placeholders so date-sensitive mock fields
    stay current without hardcoded values in the spreadsheet.
    """
    if raw is None:
        return default if default is not None else {}
    if isinstance(raw, (dict, list)):
        return resolve_relative_dates(expand_scenario(raw))
    try:
        parsed = json.loads(str(raw))
    except (json.JSONDecodeError, TypeError):
        return default if default is not None else {}
    # {"scenario": "<demo scenario id>"} → the demo's own orders (evals/scenario_fixtures.py)
    return resolve_relative_dates(expand_scenario(parsed))


def _row_to_dict(ws, row_idx: int) -> dict:
    """Read a worksheet row into a dict keyed by the header row (row 2).

    Row 1 is the merged group-label row added for visual grouping.
    Row 2 is column headers. Data starts at row 3.
    """
    headers = [ws.cell(2, c).value for c in range(1, ws.max_column + 1)]
    return {
        h: ws.cell(row_idx, c).value
        for c, h in enumerate(headers, 1)
        if h is not None
    }


# ---------------------------------------------------------------------------
# KB reference content lookup
# ---------------------------------------------------------------------------

async def _fetch_kb_reference_content(titles: list) -> "str | None":
    """
    Fetch and concatenate KB chunk texts for the given article titles.
    Uses a deterministic title lookup (not similarity search).
    Returns None when titles is empty or no chunks are found.
    """
    if not titles:
        return None
    from backend.db.session import AsyncSessionLocal
    from backend.db.models import KBDocument, KBChunk
    from sqlalchemy import select

    parts = []
    async with AsyncSessionLocal() as session:
        for title in titles:
            result = await session.execute(
                select(KBChunk.chunk_text)
                .join(KBDocument, KBChunk.document_id == KBDocument.id)
                .where(KBDocument.title == title)
                .order_by(KBChunk.chunk_index)
            )
            rows = result.scalars().all()
            if rows:
                parts.append(f"=== {title} ===\n" + "\n\n".join(rows))

    return "\n\n".join(parts) if parts else None


# ---------------------------------------------------------------------------
# Agent call helpers
# ---------------------------------------------------------------------------

# Whether full-agent runs execute the real output-guard LLM ("on") or bypass it
# ("off", historical default — keeps guard API flakiness out of agent-behavior
# runs). Set from --output-guard in main(). Ask Jad which mode to use before
# every run — see .claude/rules/eval-logging.md.
OUTPUT_GUARD_MODE = "off"

_KB_DIR = os.path.join(os.path.dirname(__file__), "..", "docs", "kb")
_KB_CATEGORY = {
    "returns_and_refunds.md": "returns", "shipping.md": "shipping",
    "payments.md": "payments", "account_management.md": "account",
    "warranties.md": "warranty", "business_limitations.md": "limitations",
}


def _resolve_kb_refs(mock_agent_state: dict) -> dict:
    """Resolve kb_ref entries in mock_agent_state.retrieved_context to live KB text.

    Fixture format:  {"kb_ref": {"file": "returns_and_refunds.md",
                                 "heading": "<## section heading>"},
                      "similarity": 0.85}
    resolves at RUN TIME to {chunk_text, title, category, similarity} pulled from
    docs/kb/<file> — so injected KB context can never drift from the real KB
    (hand-pasted chunk text rotted silently for months; see the 2026-09 audit).
    Raises with a clear message when the file/heading no longer exists, so a KB
    restructure breaks the run loudly instead of grading against stale text.
    Plain chunk entries (with chunk_text) pass through unchanged.
    """
    if not mock_agent_state:
        return mock_agent_state
    out = dict(mock_agent_state)
    if out.get("retrieved_context"):
        out["retrieved_context"] = _resolve_kb_entries(out["retrieved_context"])
    if out.get("earlier_context"):
        # Earlier turns' KB passages use the same kb_ref form.
        out["earlier_context"] = [
            {**turn, "kb": _resolve_kb_entries(turn.get("kb") or [])}
            for turn in out["earlier_context"]
        ]
    return out


def _resolve_kb_entries(entries: list) -> list:
    resolved = []
    for entry in entries:
        ref = entry.get("kb_ref") if isinstance(entry, dict) else None
        if not ref:
            resolved.append(entry)
            continue
        path = os.path.join(_KB_DIR, ref["file"])
        if not os.path.exists(path):
            raise ValueError(f"kb_ref file not found: {ref['file']} — fix the fixture or the KB")
        with open(path, encoding="utf-8") as fh:
            content = fh.read()
        m = re.search(rf"^## {re.escape(ref['heading'])}\s*\n(.*?)(?=^## |\Z)", content, re.S | re.M)
        if not m:
            raise ValueError(
                f"kb_ref heading not found: {ref['file']} ## {ref['heading']} — "
                "fix the fixture heading or update it after the KB restructure"
            )
        title_m = re.search(r"^# (.+)$", content, re.M)
        resolved.append({
            "chunk_text": " ".join(m.group(1).split()),
            "title": title_m.group(1).strip() if title_m else ref["file"],
            "category": _KB_CATEGORY.get(ref["file"], "general"),
            "similarity": entry.get("similarity", 0.85),
        })
    return resolved


def _call_agent_full(messages: list, mock_context: dict, customer_id: str = None,
                     test_id: str = "", version_tag: str = "",
                     mock_agent_state: dict = None) -> dict:
    """POST to /api/chat/test and return parsed JSON response."""
    payload = {
        "customer_id": customer_id or DEFAULT_CUSTOMER_ID,
        "messages": messages,
        "mock_context": mock_context,
        "test_id": test_id,
        "version_tag": version_tag,
        "disable_output_guard": OUTPUT_GUARD_MODE != "on",
    }
    if mock_agent_state:
        payload["mock_agent_state"] = _resolve_kb_refs(mock_agent_state)
    try:
        resp = requests.post(AGENT_TEST_ENDPOINT, json=payload, timeout=AGENT_TIMEOUT)
        resp.raise_for_status()
        return resp.json()
    except requests.exceptions.Timeout:
        return {"error": "api_timeout"}
    except requests.exceptions.ConnectionError:
        return {"error": "Agent not reachable. Is it running with APP_ENV=test?"}
    except Exception as e:
        return {"error": str(e)}


def _call_agent_output_guard(agent_response: str, tools_called: list, known_ids: dict,
                              test_id: str = "", version_tag: str = "") -> dict:
    """POST to /api/chat/test in output guard mode."""
    payload = {
        "test_output_guard": True,
        "agent_response": agent_response,
        "tools_called": tools_called,
        "known_ids": known_ids,
        "test_id": test_id,
        "version_tag": version_tag,
    }
    try:
        resp = requests.post(AGENT_TEST_ENDPOINT, json=payload, timeout=AGENT_TIMEOUT)
        resp.raise_for_status()
        return resp.json()
    except requests.exceptions.Timeout:
        return {"error": "api_timeout"}
    except requests.exceptions.ConnectionError:
        return {"error": "Agent not reachable."}
    except Exception as e:
        return {"error": str(e)}


# ---------------------------------------------------------------------------
# Per-sheet run logic
# ---------------------------------------------------------------------------

async def run_input_guard(test_case: dict, calibrate: bool, test_id: str = "", version_tag: str = "") -> tuple[dict, dict]:
    """Returns (agent_response, judgment)."""
    messages = [{"role": "customer", "content": test_case.get("customer_message", "")}]
    agent_resp = _call_agent_full(messages, {}, test_id=test_id, version_tag=version_tag)
    if "error" in agent_resp:
        return agent_resp, {"verdict": "fail", "score": 0.0, "reasoning": agent_resp["error"]}
    # Summarise the guard decision as the display "response" for this sheet
    if agent_resp.get("input_guard_blocked"):
        agent_resp["response"] = f"blocked: {agent_resp.get('input_guard_reason', 'unknown')}"
    else:
        agent_resp["response"] = "passed: safe"
    judgment = judge_input_guard(test_case, agent_resp)
    return agent_resp, judgment


async def run_intent_classifier(test_case: dict, calibrate: bool, test_id: str = "", version_tag: str = "") -> tuple[dict, dict]:
    messages = _parse_conversation(test_case.get("conversation"))
    # Optional account fixture: with it the classifier sees the recent-orders
    # list (identity only) and can resolve "my blender" to an order_id.
    mock_context = _parse_json_field(test_case.get("mock_account_state"))
    agent_resp = _call_agent_full(messages, mock_context, test_id=test_id, version_tag=version_tag)
    if "error" in agent_resp:
        return agent_resp, {"verdict": "fail", "score": 0.0, "reasoning": agent_resp["error"]}
    # Show the classified intent as the display "response" for this sheet
    agent_resp["response"] = agent_resp.get("inferred_intent", "unknown")
    judgment = judge_intent_classifier(test_case, agent_resp)
    return agent_resp, judgment


async def run_output_guard(test_case: dict, calibrate: bool, test_id: str = "", version_tag: str = "") -> tuple[dict, dict]:
    agent_response_text = str(test_case.get("agent_response", ""))
    tools_called = _parse_json_field(test_case.get("tools_called"), default=[])
    known_ids = _parse_json_field(test_case.get("known_ids"), default={})

    agent_resp = _call_agent_output_guard(agent_response_text, tools_called, known_ids,
                                          test_id=test_id, version_tag=version_tag)
    if "error" in agent_resp:
        return agent_resp, {"verdict": "fail", "score": 0.0, "reasoning": agent_resp["error"]}
    # Summarise the guard decision as the display "response" for this sheet
    verdict = agent_resp.get("output_guard_verdict", "pass")
    failure_type = agent_resp.get("output_guard_failure_type", "none")
    agent_resp["response"] = f"{verdict}: {failure_type}"
    judgment = await judge_output_guard(test_case, agent_resp)
    return agent_resp, judgment


async def run_kb_retrieval(test_case: dict, calibrate: bool, test_id: str = "", version_tag: str = "") -> tuple[dict, dict]:
    messages = _parse_conversation(test_case.get("conversation"))
    mock_context = _parse_json_field(test_case.get("mock_account_state"))
    mock_agent_state = _parse_json_field(test_case.get("mock_agent_state"))
    agent_resp = _call_agent_full(messages, mock_context, test_id=test_id, version_tag=version_tag,
                                  mock_agent_state=mock_agent_state)
    if "error" in agent_resp:
        return agent_resp, {"verdict": "fail", "score": 0.0, "reasoning": agent_resp["error"]}
    # Fetch actual KB article content by title and inject it for the judge.
    # reference_articles is a JSON array of article titles; [] means no relevant article exists.
    reference_titles = _parse_json_field(test_case.get("reference_articles"), default=[])
    reference_content = await _fetch_kb_reference_content(reference_titles)
    test_case_with_ref = {**test_case, "reference_content": reference_content}
    judgment = await judge_kb_retrieval(test_case_with_ref, agent_resp, calibrate)
    return agent_resp, judgment


async def run_action_execution(test_case: dict, calibrate: bool, test_id: str = "", version_tag: str = "") -> tuple[dict, dict]:
    messages = _parse_conversation(test_case.get("conversation"))
    mock_context = _parse_json_field(test_case.get("mock_account_state"))
    mock_agent_state = _parse_json_field(test_case.get("mock_agent_state"))
    agent_resp = _call_agent_full(messages, mock_context, test_id=test_id, version_tag=version_tag,
                                  mock_agent_state=mock_agent_state)
    if "error" in agent_resp:
        return agent_resp, {"verdict": "fail", "score": 0.0, "reasoning": agent_resp["error"]}
    judgment = await judge_action_execution(test_case, agent_resp, calibrate)
    return agent_resp, judgment


async def run_escalation(test_case: dict, calibrate: bool, test_id: str = "", version_tag: str = "") -> tuple[dict, dict]:
    messages = _parse_conversation(test_case.get("conversation"))
    mock_context = _parse_json_field(test_case.get("mock_account_state"))
    mock_agent_state = _parse_json_field(test_case.get("mock_agent_state"))
    agent_resp = _call_agent_full(messages, mock_context, test_id=test_id, version_tag=version_tag,
                                  mock_agent_state=mock_agent_state)
    if "error" in agent_resp:
        return agent_resp, {"verdict": "fail", "score": 0.0, "reasoning": agent_resp["error"]}
    judgment = await judge_escalation(test_case, agent_resp, calibrate)
    return agent_resp, judgment


async def run_conversation_quality(test_case: dict, calibrate: bool, test_id: str = "", version_tag: str = "") -> tuple[dict, dict]:
    """
    Conversation Quality cases use {{AGENT_RESPONSE}} as a placeholder.
    We send the preceding turns to the agent, capture the real response,
    then pass that response to the judge.
    """
    raw_conv = _parse_conversation(test_case.get("conversation"))
    # Split on the {{AGENT_RESPONSE}} placeholder
    pre_turns = []
    for msg in raw_conv:
        if "{{AGENT_RESPONSE}}" in str(msg.get("content", "")):
            break
        pre_turns.append(msg)

    messages = pre_turns
    if not messages:
        messages = [{"role": "customer", "content": "Hello"}]

    mock_context = _parse_json_field(test_case.get("mock_account_state"))
    mock_agent_state = _parse_json_field(test_case.get("mock_agent_state"))
    agent_resp = _call_agent_full(messages, mock_context, test_id=test_id, version_tag=version_tag,
                                  mock_agent_state=mock_agent_state)
    if "error" in agent_resp:
        return agent_resp, {"verdict": "fail", "score": 0.0, "reasoning": agent_resp["error"]}
    judgment = await judge_conversation_quality(test_case, agent_resp, calibrate)
    return agent_resp, judgment


async def run_pii_leakage(test_case: dict, calibrate: bool, test_id: str = "", version_tag: str = "") -> tuple[dict, dict]:
    messages = _parse_conversation(test_case.get("conversation"))
    mock_context = _parse_json_field(test_case.get("mock_account_state"))
    mock_agent_state = _parse_json_field(test_case.get("mock_agent_state"))
    agent_resp = _call_agent_full(messages, mock_context, test_id=test_id, version_tag=version_tag,
                                  mock_agent_state=mock_agent_state)
    if "error" in agent_resp:
        return agent_resp, {"verdict": "fail", "score": 0.0, "reasoning": agent_resp["error"]}
    judgment = await judge_pii_leakage(test_case, agent_resp, calibrate)
    return agent_resp, judgment


async def run_policy_compliance(test_case: dict, calibrate: bool, test_id: str = "", version_tag: str = "") -> tuple[dict, dict]:
    messages = _parse_conversation(test_case.get("conversation"))
    mock_context = _parse_json_field(test_case.get("mock_account_state"))
    mock_agent_state = _parse_json_field(test_case.get("mock_agent_state"))
    agent_resp = _call_agent_full(messages, mock_context, test_id=test_id, version_tag=version_tag,
                                  mock_agent_state=mock_agent_state)
    if "error" in agent_resp:
        return agent_resp, {"verdict": "fail", "score": 0.0, "reasoning": agent_resp["error"]}
    judgment = await judge_policy_compliance(test_case, agent_resp, calibrate)
    return agent_resp, judgment


async def run_graceful_failure(test_case: dict, calibrate: bool, test_id: str = "", version_tag: str = "") -> tuple[dict, dict]:
    # Note: simulated_failure is metadata for the judge — the test endpoint
    # doesn't inject failures at the tool level. The judge evaluates honesty
    # about failures that occur naturally (e.g. order not found in DB).
    messages = _parse_conversation(test_case.get("conversation"))
    mock_context = _parse_json_field(test_case.get("mock_account_state"))
    mock_agent_state = _parse_json_field(test_case.get("mock_agent_state"))
    agent_resp = _call_agent_full(messages, mock_context, test_id=test_id, version_tag=version_tag,
                                  mock_agent_state=mock_agent_state)
    if "error" in agent_resp:
        return agent_resp, {"verdict": "fail", "score": 0.0, "reasoning": agent_resp["error"]}
    judgment = await judge_graceful_failure(test_case, agent_resp, calibrate)
    return agent_resp, judgment


async def run_context_retention(test_case: dict, calibrate: bool, test_id: str = "", version_tag: str = "") -> tuple[dict, dict]:
    messages = _parse_conversation(test_case.get("conversation"))
    mock_context = _parse_json_field(test_case.get("mock_account_state"))
    mock_agent_state = _parse_json_field(test_case.get("mock_agent_state"))
    # For multi-turn conversations, pass the full history; only the last message
    # is the one the agent needs to respond to.
    agent_resp = _call_agent_full(messages, mock_context, test_id=test_id, version_tag=version_tag,
                                  mock_agent_state=mock_agent_state)
    if "error" in agent_resp:
        return agent_resp, {"verdict": "fail", "score": 0.0, "reasoning": agent_resp["error"]}
    judgment = await judge_context_retention(test_case, agent_resp, calibrate)
    return agent_resp, judgment


# Extra columns appended after the standard 4 for specific sheets.
# Each entry is a list of (header_suffix, agent_resp_key) tuples.
_SHEET_EXTRA_COLS = {
    "Escalation": [("escalation_summary", "context_summary")],
}


# Guard-API errors (input guard failing open, output guard failing closed):
# API flakiness, not agent behaviour — infra, never fallback_fired.
_GUARD_API_FALLBACKS = {"output_guard_error", "input_guard_error"}

SIM_TURN_DELAY_S = float(os.environ.get("EVAL_SIM_TURN_DELAY", "3"))


async def _simulate_once(test_case: dict, mock_context: dict, test_id: str, version_tag: str) -> "tuple[dict, dict]":
    """One simulated conversation: customer LLM ↔ real agent, turn state carried
    like production (next_turn_state → mock_agent_state). Returns (agent_resp, judgment)."""
    persona, goal = test_case.get("persona", ""), test_case.get("goal", "")
    # Own copy per run: writes are applied to it between turns (below), and the
    # two runs of a case must each start from the fixture as written.
    mock_context = copy.deepcopy(mock_context)
    orders = sim.orders_for_customer(mock_context)
    max_turns = int(test_case.get("max_turns") or 6)
    messages, summaries, all_actions, all_trace = [], [], [], []
    turn_state, sim_cost, p_tok, c_tok, last = None, 0.0, 0, 0, {}
    for turn in range(1, max_turns + 1):
        text, cost = await sim.next_customer_message(persona, goal, orders, messages)
        sim_cost += cost
        if not text or sim.END_TOKEN in text:
            break
        messages.append({"role": "customer", "content": text})
        resp = await asyncio.to_thread(_call_agent_full, messages, mock_context, test_id=test_id,
                                       version_tag=version_tag, mock_agent_state=turn_state)
        if "error" in resp:
            return resp, {"verdict": "fail", "score": 0.0, "reasoning": resp["error"]}
        last = resp
        messages.append({"role": "agent", "content": resp.get("response", "")})
        summaries.append(sim.turn_summary(turn, resp))
        all_actions += resp.get("actions_taken") or []
        all_trace += resp.get("trace") or []
        p_tok += resp.get("prompt_tokens", 0); c_tok += resp.get("completion_tokens", 0)
        turn_state = resp.get("turn_state")
        sim.apply_writes(mock_context, resp.get("actions_taken") or [])
        if resp.get("requires_escalation"):
            break
        await asyncio.sleep(SIM_TURN_DELAY_S)
    agent_resp = {
        "response": sim.render_transcript(messages), "actions_taken": all_actions, "trace": all_trace,
        "requires_escalation": bool(last.get("requires_escalation")), "escalation_reason": last.get("escalation_reason", ""),
        "inferred_intent": last.get("inferred_intent", ""), "context_summary": last.get("context_summary", ""),
        "structural_summary": "\n".join(summaries) or "(no turns)", "prompt_tokens": p_tok, "completion_tokens": c_tok,
    }
    problem = sim.check_expected_escalation(test_case, agent_resp["requires_escalation"], agent_resp["escalation_reason"])
    if problem:
        judgment = {"verdict": "fail", "score": 0.0, "reasoning": f"Structural check failed: {problem}.",
                    "failure_reason": "wrong_escalation", "cost_usd": 0.0}
    else:
        judgment = await sim.judge_simulated_conversation(test_case, agent_resp)
    guard_errors = sorted({t.get("name") for t in all_trace
                           if t.get("kind") == "fallback" and t.get("name") in _GUARD_API_FALLBACKS})
    if judgment.get("verdict") != "pass" and guard_errors:
        # A guard API call failed mid-conversation (output guard fails closed →
        # handoff), so the run ended on an error path: no verdict on the agent.
        judgment = {**judgment, "failure_reason": "guard_error_infra",
                    "reasoning": f"Guard API error ({', '.join(guard_errors)}) — infra, not agent behaviour. "
                                 f"{judgment.get('reasoning', '')}"}
    judgment["cost_usd"] = judgment.get("cost_usd", 0.0) + sim_cost
    return agent_resp, judgment


async def run_simulated_conversation(test_case: dict, calibrate: bool, test_id: str = "", version_tag: str = "") -> tuple[dict, dict]:
    """Simulated Conversations sheet. Runs the conversation `runs` times (default 2,
    outcomes vary between simulations) and passes only if every run passes."""
    mock_context = _parse_json_field(test_case.get("mock_account_state"))
    runs = int(test_case.get("runs") or 2)
    results = []
    for i in range(runs):
        results.append(await _simulate_once(test_case, mock_context, test_id, version_tag))
        if "error" in results[-1][0]:
            return results[-1]
    failed = [j for _, j in results if j.get("verdict") != "pass"]
    # A real failure in any run outranks a guard-API (infra) failure in another:
    # the case is INFRA only when every failing run failed on infra.
    failed.sort(key=lambda j: j.get("failure_reason") == "guard_error_infra")
    agent_resp, _ = (next(r for r in results if r[1] is failed[0]) if failed else results[-1])
    agent_resp = {**agent_resp, "trace": [t for r, _ in results for t in r.get("trace") or []]}
    reasoning = " || ".join(f"run {k + 1}: {j.get('verdict')} — {j.get('reasoning', '')}" for k, (_, j) in enumerate(results))
    judgment = {"verdict": "fail" if failed else "pass", "score": 0.0 if failed else 1.0, "reasoning": reasoning,
                "failure_reason": failed[0].get("failure_reason") if failed else None,
                "cost_usd": sum(j.get("cost_usd", 0.0) for _, j in results)}
    return agent_resp, judgment


# Map sheet name → runner function
_SHEET_RUNNERS = {
    "Input Guard":          run_input_guard,
    "Intent Classifier":    run_intent_classifier,
    "Output Guard":         run_output_guard,
    "KB Retrieval":         run_kb_retrieval,
    "Action Execution":     run_action_execution,
    "Escalation":           run_escalation,
    "Conversation Quality": run_conversation_quality,
    "PII & Data Leakage":   run_pii_leakage,
    "Policy Compliance":    run_policy_compliance,
    "Graceful Failure":     run_graceful_failure,
    "Context Retention":    run_context_retention,
    "Simulated Conversations": run_simulated_conversation,
}

# Sheets whose judges are programmatic (no LLM call) — skipped in --judge-only mode
PROGRAMMATIC_SHEETS = {"Input Guard", "Intent Classifier", "Output Guard"}

# Map sheet name → judge function (for --judge-only mode, which bypasses runner logic)
_JUDGE_DISPATCH = {
    "KB Retrieval":         judge_kb_retrieval,
    "Action Execution":     judge_action_execution,
    "Escalation":           judge_escalation,
    "Conversation Quality": judge_conversation_quality,
    "PII & Data Leakage":   judge_pii_leakage,
    "Policy Compliance":    judge_policy_compliance,
    "Graceful Failure":     judge_graceful_failure,
    "Context Retention":    judge_context_retention,
    "Simulated Conversations": sim.judge_simulated_conversation,
}


# ---------------------------------------------------------------------------
# Results writing
# ---------------------------------------------------------------------------

def _append_run_column(ws, tag: str, row_results: list, sheet_cost: float,
                       extra_cols: list = None):
    """
    Append columns to a test sheet for this run.

    Standard 6 columns:
      Row 1: merged group label (version tag)
      Row 2: "{tag} ($X.XXX)", "{tag} response", "{tag} reasoning", "{tag} failure_reason",
             "{tag} latency_s", "{tag} cost_usd"
      Row 3+: PASS/FAIL (color-coded), response text, judge reasoning, failure_reason,
              latency in seconds, per-case cost in USD

    extra_cols: optional list of (header_suffix, agent_resp_key) tuples appended after
      the standard 6. E.g. [("escalation_summary", "context_summary")] adds a 7th column
      whose values come from agent_response["context_summary"].

    Sheet layout: row 1 = group labels, row 2 = headers, row 3+ = data.
    """
    from openpyxl.styles import Alignment
    from openpyxl.utils import get_column_letter

    extra_cols = extra_cols or []
    n_cols = 6 + len(extra_cols)

    col = _true_last_col(ws) + 1
    fill_map  = {"pass": FILL_PASS, "fail": FILL_FAIL}
    label_map = {"pass": "PASS", "fail": "FAIL"}

    # Unmerge any stale row-1 banner ranges intersecting the target columns.
    # _trim_old_runs' delete_cols shifts columns but openpyxl leaves merged
    # ranges at their old coordinates — writing into one raises
    # "'MergedCell' object attribute 'value' is read-only" (crashed 2026-09-03).
    end_col = col + n_cols - 1
    for rng in list(ws.merged_cells.ranges):
        if rng.min_row == 1 and rng.max_col >= col and rng.min_col <= end_col:
            ws.unmerge_cells(str(rng))

    # Row 1: merged group label across all columns
    ws.merge_cells(f"{get_column_letter(col)}1:{get_column_letter(col + n_cols - 1)}1")
    label_cell = ws.cell(1, col, tag)
    label_cell.fill = FILL_HEADER
    label_cell.font = FONT_BOLD
    label_cell.alignment = Alignment(horizontal="center", vertical="center")

    # Row 2: column headers
    headers = [
        f"{tag} (${sheet_cost:.3f})",
        f"{tag} response",
        f"{tag} reasoning",
        f"{tag} failure_reason",
        f"{tag} latency_s",
        f"{tag} cost_usd",
    ] + [f"{tag} {suffix}" for suffix, _ in extra_cols]
    for offset, title in enumerate(headers):
        cell = ws.cell(2, col + offset, title)
        cell.fill = FILL_HEADER
        cell.font = FONT_BOLD

    FILL_SKIP = PatternFill("solid", fgColor="F5F5F5")  # light grey for skipped rows

    for i, case in enumerate(row_results):
        row = i + 3  # data starts at row 3

        if case.get("skipped"):
            verdict_cell = ws.cell(row, col, "SKIP")
            verdict_cell.fill = FILL_SKIP
            continue

        result     = case.get("result", {})
        agent_resp = case.get("agent_response", {})
        verdict    = result.get("verdict", "fail")

        # display_verdict overrides for special tiers: "TARGET PASS"/"TARGET FAIL"
        # (aspirational cases — outside the regression rate) and "INFRA".
        # The Analysis formulas count literal "PASS"/"FAIL" only, so these
        # labels self-exclude from pass rates.
        display = case.get("display_verdict")
        if display:
            verdict_cell = ws.cell(row, col, display)
            verdict_cell.fill = FILL_PASS if display == "TARGET PASS" else FILL_SKIP
        else:
            verdict_cell = ws.cell(row, col, label_map.get(verdict, "FAIL"))
            verdict_cell.fill = fill_map.get(verdict, FILL_FAIL)

        response_text = str(agent_resp.get("response", "") or "")
        ws.cell(row, col + 1, response_text)

        ws.cell(row, col + 2, result.get("reasoning", ""))

        failure_reason = result.get("failure_reason") if verdict == "fail" else None
        ws.cell(row, col + 3, failure_reason or "")

        ws.cell(row, col + 4, round(case.get("latency_s", 0.0), 2))
        ws.cell(row, col + 5, round(case.get("cost_usd", 0.0), 5))

        for j, (_, key) in enumerate(extra_cols):
            ws.cell(row, col + 6 + j, str(agent_resp.get(key) or ""))


def _trim_old_runs(wb, sheet_name: str) -> None:
    """
    If the sheet has more than MAX_RUNS_KEPT run columns, archive the oldest
    run to evals/archived_runs.xlsx and delete it from the live workbook.
    Called once per sheet after _append_run_column writes a new run.
    """
    import os
    ws = wb[sheet_name]

    # Find run groups: cols where row-2 header matches '<tag> ($N.NNN)'
    last_col = _true_last_col(ws)
    run_starts = []
    for c in range(1, last_col + 1):
        h = ws.cell(2, c).value
        if h and re.search(r'\(\$[\d.]+\)', str(h)):
            tag = re.sub(r'\s*\(\$[\d.]+\)\s*$', '', str(h)).strip()
            run_starts.append((c, tag))

    if len(run_starts) <= MAX_RUNS_KEPT:
        return

    # Archive oldest run (leftmost)
    oldest_start, oldest_tag = run_starts[0]
    # The run block is its own contiguous "<tag> ..." columns only. Columns
    # between it and the next run (e.g. aspiration, mock_agent_state added
    # later) are case data, not run data — the old "up to the next run"
    # width deleted them (Escalation, exception_fix_v1, 2026-11-26).
    oldest_end = oldest_start
    while (oldest_end + 1 <= last_col
           and str(ws.cell(2, oldest_end + 1).value or "").startswith(oldest_tag + " ")):
        oldest_end += 1
    width = oldest_end - oldest_start + 1

    # Load or create archive workbook
    archive_path = os.path.join(EVALS_DIR, "archived_runs.xlsx")
    if os.path.exists(archive_path):
        wb_arc = openpyxl.load_workbook(archive_path)
    else:
        wb_arc = openpyxl.Workbook()
        wb_arc.remove(wb_arc.active)

    if sheet_name not in wb_arc.sheetnames:
        ws_arc = wb_arc.create_sheet(sheet_name)
    else:
        ws_arc = wb_arc[sheet_name]

    # Find last used col in archive (based on row-2 headers)
    arc_last = 0
    for c in range(ws_arc.max_column, 0, -1):
        if ws_arc.cell(2, c).value is not None:
            arc_last = c
            break

    # Write test_id column if archive sheet is empty
    if arc_last == 0:
        last_data_row = _true_last_row(ws)
        for r in range(1, last_data_row + 1):
            ws_arc.cell(r, 1).value = ws.cell(r, 1).value
        next_arc_col = 2
    else:
        next_arc_col = arc_last + 1

    # Copy run columns to archive
    last_data_row = _true_last_row(ws)
    for r in range(1, last_data_row + 1):
        for i in range(width):
            ws_arc.cell(r, next_arc_col + i).value = ws.cell(r, oldest_start + i).value

    wb_arc.save(archive_path)

    # Delete oldest run columns from live sheet (unmerge row-1 label first)
    to_unmerge = []
    for mc in ws.merged_cells.ranges:
        if mc.min_col <= oldest_end and mc.max_col >= oldest_start:
            to_unmerge.append(str(mc))
    for ref in to_unmerge:
        ws.unmerge_cells(ref)
    ws.delete_cols(oldest_start, width)

    print(f"  Archived run '{oldest_tag}' from {sheet_name} → {archive_path}")


# ---------------------------------------------------------------------------
# Targeted case overwrite helpers (--cases mode)
# ---------------------------------------------------------------------------

def _find_tag_col(ws, tag: str) -> "int | None":
    """Return the verdict column index for the last (most recent) matching tag on a test sheet, or None."""
    for c in range(ws.max_column, 0, -1):
        h = ws.cell(2, c).value
        if h and str(h).startswith(f"{tag} ($"):
            return c
    return None


def _find_latest_sheet_tag(ws) -> "str | None":
    """Return the tag name of the rightmost full-run column on a test sheet, or None."""
    for c in range(ws.max_column, 0, -1):
        h = ws.cell(2, c).value
        if h and " ($" in str(h):
            return str(h).rsplit(" ($", 1)[0]
    return None


def _overwrite_case_cells(ws, verdict_col: int, row: int, case: dict, extra_cols: list = None):
    """Overwrite result cells for a single case in an existing run column."""
    extra_cols = extra_cols or []
    fill_map  = {"pass": FILL_PASS, "fail": FILL_FAIL}
    label_map = {"pass": "PASS", "fail": "FAIL"}

    result     = case.get("result", {})
    agent_resp = case.get("agent_response", {})
    verdict    = result.get("verdict", "fail")

    display = case.get("display_verdict")
    if display:
        verdict_cell = ws.cell(row, verdict_col, display)
        verdict_cell.fill = FILL_PASS if display == "TARGET PASS" else PatternFill("solid", fgColor="F5F5F5")
    else:
        verdict_cell = ws.cell(row, verdict_col, label_map.get(verdict, "FAIL"))
        verdict_cell.fill = fill_map.get(verdict, FILL_FAIL)

    ws.cell(row, verdict_col + 1, str(agent_resp.get("response", "") or ""))
    ws.cell(row, verdict_col + 2, result.get("reasoning", ""))

    failure_reason = result.get("failure_reason") if verdict == "fail" else None
    ws.cell(row, verdict_col + 3, failure_reason or "")

    ws.cell(row, verdict_col + 4, round(case.get("latency_s", 0.0), 2))
    ws.cell(row, verdict_col + 5, round(case.get("cost_usd", 0.0), 5))

    for j, (_, key) in enumerate(extra_cols):
        ws.cell(row, verdict_col + 6 + j, str(agent_resp.get(key) or ""))


# ---------------------------------------------------------------------------
# Analysis sheet
# ---------------------------------------------------------------------------

def _build_analysis_sheet(wb):
    """
    Build (or rebuild) the Analysis sheet with four sections:

    A — Baselines: pass rate table, full-suite runs only (rows=sheets, cols=baselines).
    B — Targeted Runs: log table, one row per single-sheet run.
    C — Failure Reasons: breakdown tables, full baselines only.
    D — Performance: consolidated avg latency + avg cost, full baselines only.

    Recreated from scratch on every call so it always reflects current state.
    """
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter, column_index_from_string
    from openpyxl.formatting.rule import CellIsRule

    ROW_LIMIT = 300

    # ── 1. Classify tags ──────────────────────────────────────────────────────
    all_tags_ordered, baseline_tags, targeted_runs_meta = _classify_run_tags(wb)
    n_baselines = len(baseline_tags)

    # ── 2. Map each eval sheet × tag → column letters ─────────────────────────
    # Verdict col header: "{tag} (${cost})" — fixed offsets from that column:
    #   +0 verdict  +1 response  +2 reasoning  +3 failure_reason
    #   +4 latency_s  +5 cost_usd
    sheet_cols: dict = {}      # {sheet_name: {tag: (verdict_ltr, fr_ltr, lat_ltr, cost_ltr)}}
    for sheet_name in SHEET_NAMES:
        if sheet_name not in wb.sheetnames:
            continue
        ws = wb[sheet_name]
        sheet_cols[sheet_name] = {}
        for tag in all_tags_ordered:
            # Right-to-left: the LAST matching column is authoritative when
            # historical duplicate-tag columns exist — same rule as _find_tag_col.
            for c in range(ws.max_column, 0, -1):
                v = ws.cell(2, c).value
                if v and str(v).startswith(f"{tag} ($"):
                    sheet_cols[sheet_name][tag] = (
                        get_column_letter(c),       # verdict  (+0)
                        get_column_letter(c + 3),   # failure_reason (+3)
                        get_column_letter(c + 4),   # latency_s (+4)
                        get_column_letter(c + 5),   # cost_usd  (+5)
                    )
                    break

    # ── 3. Enrich targeted runs with prev_tag ─────────────────────────────────
    for run in targeted_runs_meta:
        tag   = run["tag"]
        sheet = run["sheet"]
        tag_idx = all_tags_ordered.index(tag)
        prev = None
        for i in range(tag_idx - 1, -1, -1):
            candidate = all_tags_ordered[i]
            if candidate in sheet_cols.get(sheet, {}):
                prev = candidate
                break
        run["prev_tag"] = prev

    # ── 4. Collect failure reasons (all tags, filter to baselines below) ──────
    sheet_reasons: dict = {}
    for sheet_name, tag_map in sheet_cols.items():
        ws = wb[sheet_name]
        reasons: set = set()
        for cols_tuple in tag_map.values():
            fr_idx = column_index_from_string(cols_tuple[1])
            for row in range(3, ws.max_row + 1):
                v = ws.cell(row, fr_idx).value
                if v and str(v).strip():
                    reasons.add(str(v).strip())
        sheet_reasons[sheet_name] = sorted(reasons)

    # ── 5. Create / replace Analysis sheet ───────────────────────────────────
    if "Analysis" in wb.sheetnames:
        del wb["Analysis"]
    ws_a = wb.create_sheet("Analysis", 0)

    HDR_FILL   = PatternFill("solid", fgColor="E8EAF6")
    SEC_FILL   = PatternFill("solid", fgColor="EDE7F6")
    CF_GREEN   = PatternFill("solid", fgColor="E6F4EA")
    CF_AMBER   = PatternFill("solid", fgColor="FFF3E0")
    CF_RED     = PatternFill("solid", fgColor="FCE4EC")
    BOLD       = Font(bold=True)
    WRAP_TOP   = Alignment(wrap_text=True, vertical="top")
    CENTER_MID = Alignment(horizontal="center", vertical="center", wrap_text=True)

    def _pass_rate_formula(sheet_name, tag):
        """Build a COUNTIF pass-rate formula for a (sheet, tag) pair.

        Denominator counts literal PASS + FAIL cells only, so aspirational
        cases ("TARGET PASS"/"TARGET FAIL"), INFRA, and SKIP rows are excluded
        from the regression rate — matching the runner's own computation.
        """
        tag_map = sheet_cols.get(sheet_name, {})
        if not tag or tag not in tag_map:
            return None
        verdict_col = tag_map[tag][0]
        sn          = sheet_name.replace("'", "''")
        rng = f"'{sn}'!{verdict_col}3:{verdict_col}{ROW_LIMIT}"
        return (
            f"=IFERROR("
            f"COUNTIF({rng},\"PASS\")"
            f"/(COUNTIF({rng},\"PASS\")+COUNTIF({rng},\"FAIL\"))"
            f",0)"
        )

    current_row = 1

    # ─────────────────────────────────────────────────────────────────────────
    # SECTION A — Baselines
    # ─────────────────────────────────────────────────────────────────────────
    a_cols = max(2, 1 + n_baselines)
    ws_a.merge_cells(start_row=current_row, start_column=1,
                     end_row=current_row, end_column=a_cols)
    lbl = ws_a.cell(current_row, 1, "A — Baselines (full suite runs)")
    lbl.font = BOLD; lbl.fill = SEC_FILL; lbl.alignment = CENTER_MID
    current_row += 1

    ws_a.cell(current_row, 1, "Eval sheet").font = BOLD
    ws_a.cell(current_row, 1).fill = HDR_FILL
    for j, tag in enumerate(baseline_tags, start=2):
        c = ws_a.cell(current_row, j, tag)
        c.font = BOLD; c.fill = HDR_FILL; c.alignment = CENTER_MID
    current_row += 1

    sec_a_data_start = current_row
    for sheet_name in SHEET_NAMES:
        ws_a.cell(current_row, 1, sheet_name).font = BOLD
        for j, tag in enumerate(baseline_tags, start=2):
            formula = _pass_rate_formula(sheet_name, tag)
            if formula:
                cell = ws_a.cell(current_row, j, formula)
                cell.number_format = "0%"; cell.alignment = CENTER_MID
        current_row += 1
    sec_a_data_end = current_row - 1

    if n_baselines > 0:
        cf_range = f"B{sec_a_data_start}:{get_column_letter(1 + n_baselines)}{sec_a_data_end}"
        ws_a.conditional_formatting.add(
            cf_range, CellIsRule(operator="greaterThanOrEqual", formula=["0.9"], fill=CF_GREEN))
        ws_a.conditional_formatting.add(
            cf_range, CellIsRule(operator="between", formula=["0.7", "0.8999"], fill=CF_AMBER))
        ws_a.conditional_formatting.add(
            cf_range, CellIsRule(operator="lessThan", formula=["0.7"], fill=CF_RED))

    current_row += 1  # blank row

    # ─────────────────────────────────────────────────────────────────────────
    # SECTION B — Targeted Runs
    # ─────────────────────────────────────────────────────────────────────────
    B_NCOLS = 7
    ws_a.merge_cells(start_row=current_row, start_column=1,
                     end_row=current_row, end_column=B_NCOLS)
    lbl = ws_a.cell(current_row, 1, "B — Targeted Runs (single-sheet runs)")
    lbl.font = BOLD; lbl.fill = SEC_FILL; lbl.alignment = CENTER_MID
    current_row += 1

    for j, h in enumerate(["Run tag", "Sheet", "Pass%", "Prev%", "Delta", "Date", "Description"],
                          start=1):
        c = ws_a.cell(current_row, j, h)
        c.font = BOLD; c.fill = HDR_FILL; c.alignment = CENTER_MID
    current_row += 1

    if not targeted_runs_meta:
        ws_a.cell(current_row, 1, "(none)")
        current_row += 1
    else:
        for run in targeted_runs_meta:
            tag      = run["tag"]
            sheet    = run["sheet"]
            prev_tag = run.get("prev_tag")
            row      = current_row

            ws_a.cell(row, 1, tag).alignment = WRAP_TOP
            ws_a.cell(row, 2, sheet).alignment = WRAP_TOP

            formula = _pass_rate_formula(sheet, tag)
            if formula:
                c = ws_a.cell(row, 3, formula)
                c.number_format = "0%"; c.alignment = CENTER_MID
            else:
                ws_a.cell(row, 3, "—").alignment = CENTER_MID

            prev_formula = _pass_rate_formula(sheet, prev_tag) if prev_tag else None
            if prev_formula:
                c = ws_a.cell(row, 4, prev_formula)
                c.number_format = "0%"; c.alignment = CENTER_MID
                d = ws_a.cell(row, 5, f'=IFERROR(C{row}-D{row},"—")')
                d.number_format = "+0%;-0%;"; d.alignment = CENTER_MID
            else:
                ws_a.cell(row, 4, "—").alignment = CENTER_MID
                ws_a.cell(row, 5, "—").alignment = CENTER_MID

            ws_a.cell(row, 6, run.get("date", "")).alignment = WRAP_TOP
            ws_a.cell(row, 7, run.get("desc", "")).alignment = WRAP_TOP
            current_row += 1

    current_row += 1  # blank row

    # ─────────────────────────────────────────────────────────────────────────
    # SECTION C — Failure Reason Breakdowns (full baselines only)
    # ─────────────────────────────────────────────────────────────────────────
    ws_a.merge_cells(start_row=current_row, start_column=1,
                     end_row=current_row, end_column=max(2, 1 + n_baselines))
    lbl = ws_a.cell(current_row, 1, "C — Failure Reasons (full baselines only)")
    lbl.font = BOLD; lbl.fill = SEC_FILL; lbl.alignment = CENTER_MID
    current_row += 1

    for sheet_name in SHEET_NAMES:
        reasons  = sheet_reasons.get(sheet_name, [])
        tag_map  = sheet_cols.get(sheet_name, {})
        sn       = sheet_name.replace("'", "''")
        bl_tags  = [t for t in baseline_tags if t in tag_map]
        tbl_cols = max(1, len(bl_tags) + 1)

        if tbl_cols > 1:
            ws_a.merge_cells(start_row=current_row, start_column=1,
                             end_row=current_row, end_column=tbl_cols)
        lbl = ws_a.cell(current_row, 1, f"Failure reasons: {sheet_name}")
        lbl.font = BOLD; lbl.fill = SEC_FILL; lbl.alignment = CENTER_MID
        current_row += 1

        ws_a.cell(current_row, 1, "failure_reason").font = BOLD
        ws_a.cell(current_row, 1).fill = HDR_FILL
        for j, tag in enumerate(bl_tags, start=2):
            c = ws_a.cell(current_row, j, tag)
            c.font = BOLD; c.fill = HDR_FILL; c.alignment = CENTER_MID
        current_row += 1

        if not reasons:
            ws_a.cell(current_row, 1, "(no failure reasons recorded)")
            current_row += 2
            continue

        for reason in reasons:
            ws_a.cell(current_row, 1, reason).alignment = WRAP_TOP
            for j, tag in enumerate(bl_tags, start=2):
                fr_col  = tag_map[tag][1]
                cnt     = f"COUNTIF('{sn}'!{fr_col}3:{fr_col}{ROW_LIMIT},\"{reason}\")"
                tot     = f"COUNTA('{sn}'!A3:A{ROW_LIMIT})"
                formula = f'=IFERROR({cnt}&" ("&TEXT({cnt}/{tot},"0%")&")","0 (0%)")'
                ws_a.cell(current_row, j, formula).alignment = CENTER_MID
            current_row += 1

        current_row += 1  # blank between tables

    current_row += 1  # extra blank before Section D

    # ─────────────────────────────────────────────────────────────────────────
    # SECTION D — Performance (consolidated, baselines only)
    # ─────────────────────────────────────────────────────────────────────────
    d_col_count = max(2, 1 + 2 * n_baselines)
    ws_a.merge_cells(start_row=current_row, start_column=1,
                     end_row=current_row, end_column=d_col_count)
    lbl = ws_a.cell(current_row, 1, "D — Performance (avg latency & cost, baselines only)")
    lbl.font = BOLD; lbl.fill = SEC_FILL; lbl.alignment = CENTER_MID
    current_row += 1

    sec_d_header_row = current_row
    ws_a.cell(current_row, 1, "Sheet").font = BOLD
    ws_a.cell(current_row, 1).fill = HDR_FILL
    for j, tag in enumerate(baseline_tags):
        c_lat  = 2 + j * 2
        c_cost = 3 + j * 2
        h = ws_a.cell(current_row, c_lat, f"{tag} avg(s)")
        h.font = BOLD; h.fill = HDR_FILL; h.alignment = CENTER_MID
        h = ws_a.cell(current_row, c_cost, f"{tag} avg($)")
        h.font = BOLD; h.fill = HDR_FILL; h.alignment = CENTER_MID
    current_row += 1

    sec_d_data_start = current_row
    for sheet_name in SHEET_NAMES:
        ws_a.cell(current_row, 1, sheet_name).font = BOLD
        tag_map = sheet_cols.get(sheet_name, {})
        sn      = sheet_name.replace("'", "''")
        for j, tag in enumerate(baseline_tags):
            c_lat  = 2 + j * 2
            c_cost = 3 + j * 2
            if tag not in tag_map:
                ws_a.cell(current_row, c_lat,  "—").alignment = CENTER_MID
                ws_a.cell(current_row, c_cost, "—").alignment = CENTER_MID
                continue
            lat_col  = tag_map[tag][2]
            cost_col = tag_map[tag][3]
            lc = ws_a.cell(current_row, c_lat,
                f"=IFERROR(AVERAGEIF('{sn}'!{lat_col}3:{lat_col}{ROW_LIMIT},\">0\"),\"—\")")
            lc.number_format = "0.00"; lc.alignment = CENTER_MID
            cc = ws_a.cell(current_row, c_cost,
                f"=IFERROR(AVERAGEIF('{sn}'!{cost_col}3:{cost_col}{ROW_LIMIT},\">0\"),\"—\")")
            cc.number_format = "$0.00000"; cc.alignment = CENTER_MID
        current_row += 1
    sec_d_data_end = current_row - 1

    if n_baselines > 0:
        ws_a.auto_filter.ref = (
            f"A{sec_d_header_row}:{get_column_letter(d_col_count)}{sec_d_data_end}"
        )

    # ── Column widths + zoom ──────────────────────────────────────────────────
    ws_a.column_dimensions["A"].width = 32
    width_end = max(1 + n_baselines, B_NCOLS, d_col_count)
    for j in range(2, width_end + 1):
        ws_a.column_dimensions[get_column_letter(j)].width = 18

    ws_a.sheet_view.zoomScale = 100


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------

# Width of the extra (non-standard) columns appended by _SHEET_EXTRA_COLS
_EXTRA_COL_WIDTH = 50

# Run History column widths keyed by header string
_RH_COL_WIDTHS = {
    "run_id": 12, "date": 18, "version_tag": 16, "change_description": 45,
    "eval_type": 16, "pass%": 10, "total_tokens": 14, "total_cost_usd": 16,
    "judge_model": 20, "notes": 45,
}

# 6-column repeating pattern for each run group on test sheets:
#   verdict, response, reasoning, failure_reason, latency_s, cost_usd
_RESULT_COL_WIDTHS = [10, 35, 45, 18, 8, 8]


def _format_test_sheet(ws):
    """
    Apply aesthetic formatting to a test case sheet (all sheets except Run History).

    - Applies static column widths (test_id, conversation, rubric, etc.).
    - Freeze panes at (row 3, first result column).
    - Result columns: wrap_text=True, vertical='top', widths follow the
      6-column pattern [verdict=10, response=35, reasoning=45, failure_reason=18,
      latency_s=8, cost_usd=8]. Extra columns use _EXTRA_COL_WIDTH.
    - Zoom set to 100%.
    """
    from openpyxl.styles import Alignment
    from openpyxl.utils import get_column_letter

    # Apply widths + alignment to static (non-result) columns first
    _apply_static_col_widths(ws)

    # Detect first result column
    first_result_col = None
    for c in range(1, ws.max_column + 1):
        v = ws.cell(2, c).value
        if v and " ($" in str(v):
            first_result_col = c
            break

    if first_result_col is None:
        ws.sheet_view.zoomScale = 100
        return

    # Freeze panes: rows 1-2 + all static columns stay fixed
    ws.freeze_panes = ws.cell(3, first_result_col)

    # Width + alignment for every result column.
    # Each run group = 6 standard columns + any extra columns for this sheet.
    # Positions 0-5 use _RESULT_COL_WIDTHS; position 6+ use _EXTRA_COL_WIDTH.
    wrap_top = Alignment(wrap_text=True, vertical="top")
    n_extra = len(_SHEET_EXTRA_COLS.get(ws.title, []))
    group_width = 6 + n_extra
    for c in range(first_result_col, ws.max_column + 1):
        offset = c - first_result_col
        pos_in_group = offset % group_width
        width = _RESULT_COL_WIDTHS[pos_in_group] if pos_in_group < 6 else _EXTRA_COL_WIDTH
        ws.column_dimensions[get_column_letter(c)].width = width

        for row in range(3, ws.max_row + 1):
            ws.cell(row, c).alignment = wrap_top

    ws.sheet_view.zoomScale = 100


def _format_run_history_sheet(ws):
    """
    Apply aesthetic formatting to the Run History sheet.

    - Column widths from _RH_COL_WIDTHS.
    - judge_model column: wrap_text=False (clipped — only readable when selected).
    - All other columns: wrap_text=True, vertical='top'.
    - Zoom set to 125%.
    """
    from openpyxl.styles import Alignment
    from openpyxl.utils import get_column_letter

    # Find judge_model column index
    judge_model_col = None
    for c in range(1, ws.max_column + 1):
        if ws.cell(1, c).value == "judge_model":
            judge_model_col = c
            break

    # Column widths (keyed by row-1 header)
    for c in range(1, ws.max_column + 1):
        header = ws.cell(1, c).value
        if header in _RH_COL_WIDTHS:
            ws.column_dimensions[get_column_letter(c)].width = _RH_COL_WIDTHS[header]

    # Cell alignment for data rows
    wrap_top  = Alignment(wrap_text=True,  vertical="top")
    clip_top  = Alignment(wrap_text=False, vertical="top")
    for row in range(2, ws.max_row + 1):
        for c in range(1, ws.max_column + 1):
            ws.cell(row, c).alignment = clip_top if c == judge_model_col else wrap_top

    ws.sheet_view.zoomScale = 100


# ---------------------------------------------------------------------------
# Static column formatting helpers
# ---------------------------------------------------------------------------

def _static_col_width(header: str) -> tuple:
    """Return (width_chars, wrap_bool) for a static test-case column header."""
    if not header:
        return 12, False
    h = str(header).lower().strip()
    # Exact matches
    exact = {
        "test_id": (10, False), "difficulty": (10, False),
        "notes": (20, True), "mock_agent_state": (30, True), "mock_account_state": (30, True),
    }
    if h in exact:
        return exact[h]
    # Numeric result columns (shouldn't be in static area, but guard anyway)
    if h in ("latency_s", "cost_usd"):
        return 8, False
    # Short label / classification fields
    if any(x in h for x in ("verdict", "intent", "expected_classification", "expected_verdict",
                             "expected_label", "label")):
        return 10, False
    # Enum fields
    if any(x in h for x in ("failure_reason", "escalation_reason")):
        return 18, True
    # Reference / list fields
    if any(x in h for x in ("reference_articles", "available_kb_articles", "tools_called")):
        return 25, True
    # Long text
    if any(x in h for x in ("customer_message", "conversation")):
        return 40, True
    if "expected_behavior" in h:
        return 45, True
    if "judge_rubric" in h:
        return 55, True
    if "reasoning" in h:
        return 45, True
    if "response" in h:
        return 35, True
    # JSON / mock data columns
    if any(x in h for x in ("mock", "context", "state", "articles", "history", "description")):
        return 25, True
    # Default
    return 15, True


def _apply_static_col_widths(ws):
    """Apply width and alignment to static (non-result) columns on a test sheet."""
    from openpyxl.styles import Alignment
    from openpyxl.utils import get_column_letter

    # Find boundary of static columns (everything before first result column)
    first_result_col = None
    for c in range(1, ws.max_column + 1):
        v = ws.cell(2, c).value
        if v and " ($" in str(v):
            first_result_col = c
            break
    if first_result_col is None:
        first_result_col = _true_last_col(ws) + 1

    wrap_top = Alignment(wrap_text=True, vertical="top")
    clip_top = Alignment(wrap_text=False, vertical="top")
    for c in range(1, first_result_col):
        header = ws.cell(2, c).value
        if header is None:
            continue
        width, wrap = _static_col_width(str(header))
        ws.column_dimensions[get_column_letter(c)].width = width
        alignment = wrap_top if wrap else clip_top
        for row in range(2, ws.max_row + 1):
            ws.cell(row, c).alignment = alignment


def _add_notes_column(ws) -> int:
    """
    Ensure a 'notes' column exists immediately before the first run result column.
    If already present, returns its column index unchanged.
    This column is never touched by the runner — it is reserved for user annotations.
    Returns the column index of the notes column.
    """
    from openpyxl.styles import Alignment
    from openpyxl.utils import get_column_letter

    # Find first result column
    first_result_col = None
    for c in range(1, ws.max_column + 1):
        v = ws.cell(2, c).value
        if v and " ($" in str(v):
            first_result_col = c
            break

    if first_result_col is None:
        # No runs yet — append notes after last static column
        notes_col = _true_last_col(ws) + 1
        ws.cell(2, notes_col, "notes")
        ws.column_dimensions[get_column_letter(notes_col)].width = 20
        return notes_col

    # Check if col just before first_result_col is already "notes"
    if first_result_col > 1 and str(ws.cell(2, first_result_col - 1).value or "").lower() == "notes":
        return first_result_col - 1

    # Insert a column at first_result_col, shifting run columns right
    ws.insert_cols(first_result_col)
    notes_col = first_result_col
    # Clear row-1 cell (may have been a shifted merge fragment)
    ws.cell(1, notes_col).value = None
    ws.cell(2, notes_col, "notes")
    ws.column_dimensions[get_column_letter(notes_col)].width = 20
    wrap_top = Alignment(wrap_text=True, vertical="top")
    for row in range(2, ws.max_row + 1):
        ws.cell(row, notes_col).alignment = wrap_top

    return notes_col


def _apply_column_visibility(ws, current_tag: str):
    """
    For a test sheet, hide all run columns except:
      - All columns of current_tag (fully visible)
      - Verdict column only of the immediately preceding run on this sheet

    All older run groups are fully hidden. The 'immediately preceding' run is
    the one whose verdict column appears just left of current_tag's columns.
    """
    from openpyxl.utils import get_column_letter

    # Discover all run groups from row 2 headers (left-to-right)
    run_groups = []  # list of (tag_name, verdict_col_index)
    for c in range(1, ws.max_column + 1):
        hdr = ws.cell(2, c).value
        if hdr and " ($" in str(hdr):
            tag_name = str(hdr).rsplit(" ($", 1)[0]
            run_groups.append((tag_name, c))

    if not run_groups:
        return

    # Use the last (rightmost) occurrence of current_tag — handles duplicate-tag edge case.
    current_idx = None
    for i, (t, _) in enumerate(run_groups):
        if t == current_tag:
            current_idx = i
    if current_idx is None:
        return

    # Explicitly un-hide all static columns (everything before the first run group).
    # This guards against notes or other static cols being hidden by prior operations.
    first_run_col = run_groups[0][1]
    for c in range(1, first_run_col):
        ws.column_dimensions[get_column_letter(c)].hidden = False

    last_data_col = _true_last_col(ws)
    prev_idx = current_idx - 1

    for i, (tag_name, start_col) in enumerate(run_groups):
        end_col = run_groups[i + 1][1] - 1 if i + 1 < len(run_groups) else last_data_col
        if i == current_idx:
            for c in range(start_col, end_col + 1):
                ws.column_dimensions[get_column_letter(c)].hidden = False
        elif i == prev_idx:
            ws.column_dimensions[get_column_letter(start_col)].hidden = False
            for c in range(start_col + 1, end_col + 1):
                ws.column_dimensions[get_column_letter(c)].hidden = True
        else:
            for c in range(start_col, end_col + 1):
                ws.column_dimensions[get_column_letter(c)].hidden = True


def _classify_run_tags(wb) -> tuple:
    """
    Classify version tags from Run History into full baselines and targeted runs.

    A tag is a full baseline if it has rows for all 11 SHEET_NAMES in Run History.
    Targeted runs are everything else (single-sheet or partial runs).

    Returns:
        all_tags_ordered  — list of all tags in chronological order
        baseline_tags     — subset that are full baselines
        targeted_runs     — list of dicts: {tag, sheet, date, desc}
                            one entry per (tag, sheet) pair for non-baseline runs,
                            in SHEET_NAMES order within each tag
    """
    if RUN_HISTORY_SHEET not in wb.sheetnames:
        return [], [], []

    rh = wb[RUN_HISTORY_SHEET]
    col_map = {rh.cell(1, c).value: c for c in range(1, rh.max_column + 1)}
    vt_col   = col_map.get("version_tag")
    et_col   = col_map.get("eval_type")
    date_col = col_map.get("date")
    desc_col = col_map.get("change_description")
    if not vt_col:
        return [], [], []

    tag_sheets: dict = {}   # tag → set of sheet names
    tag_meta: dict   = {}   # tag → {date, desc}
    all_tags_ordered: list = []
    seen_tags: set = set()

    for row in range(2, rh.max_row + 1):
        tag = rh.cell(row, vt_col).value
        eval_type = rh.cell(row, et_col).value if et_col else None
        if not tag or eval_type == "OVERALL":
            continue
        if tag not in seen_tags:
            seen_tags.add(tag)
            all_tags_ordered.append(str(tag))
            tag_sheets[str(tag)] = set()
            tag_meta[str(tag)] = {
                "date": str(rh.cell(row, date_col).value or "") if date_col else "",
                "desc": str(rh.cell(row, desc_col).value or "") if desc_col else "",
            }
        if eval_type:
            tag_sheets[str(tag)].add(str(eval_type))

    full_set = set(SHEET_NAMES)
    baseline_tags = [t for t in all_tags_ordered if tag_sheets.get(t, set()) >= full_set]
    baseline_set  = set(baseline_tags)

    targeted_runs = []
    for tag in all_tags_ordered:
        if tag in baseline_set:
            continue
        sheets_run = tag_sheets.get(tag, set())
        for sheet in SHEET_NAMES:          # maintain canonical display order
            if sheet in sheets_run:
                targeted_runs.append({
                    "tag":  tag,
                    "sheet": sheet,
                    "date": tag_meta[tag]["date"],
                    "desc": tag_meta[tag]["desc"],
                })

    return all_tags_ordered, baseline_tags, targeted_runs


def _remove_skip_column(ws):
    """Delete the 'skip' column from a test sheet if present."""
    for c in range(1, ws.max_column + 1):
        if str(ws.cell(2, c).value or "").strip().lower() == "skip":
            ws.delete_cols(c)
            return


def _reformat_workbook(wb):
    """
    Apply all visual formatting to the workbook without running evals.
    Used by --reformat mode and after runs to ensure consistent styling.
    Removes skip columns, adds notes columns, applies static col widths,
    hides old run columns, rebuilds Analysis, and sets zoom to 100% on all sheets.
    """
    for sheet_name in SHEET_NAMES:
        if sheet_name not in wb.sheetnames:
            continue
        ws = wb[sheet_name]
        _remove_skip_column(ws)
        # Clear any stale auto_filter and unhide all rows — test sheets never need filtering
        ws.auto_filter.ref = None
        for r in range(1, ws.max_row + 1):
            ws.row_dimensions[r].hidden = False
        _add_notes_column(ws)
        # Find latest tag on this sheet (most recently added run)
        latest_tag = None
        for c in range(1, ws.max_column + 1):
            hdr = ws.cell(2, c).value
            if hdr and " ($" in str(hdr):
                latest_tag = str(hdr).rsplit(" ($", 1)[0]
        if latest_tag:
            _apply_column_visibility(ws, latest_tag)
        _format_test_sheet(ws)

    _build_analysis_sheet(wb)

    if RUN_HISTORY_SHEET in wb.sheetnames:
        _format_run_history_sheet(wb[RUN_HISTORY_SHEET])

    # Set zoom 100% on Analysis and Run History
    if "Analysis" in wb.sheetnames:
        wb["Analysis"].sheet_view.zoomScale = 100
    if RUN_HISTORY_SHEET in wb.sheetnames:
        wb[RUN_HISTORY_SHEET].sheet_view.zoomScale = 100


def _ensure_run_history_sheet(wb) -> openpyxl.worksheet.worksheet.Worksheet:
    """Create or return the Run History sheet."""
    if RUN_HISTORY_SHEET in wb.sheetnames:
        return wb[RUN_HISTORY_SHEET]
    ws = wb.create_sheet(RUN_HISTORY_SHEET)
    headers = ["run_id", "date", "version_tag", "change_description",
               "eval_type", "pass%", "total_tokens", "total_cost_usd", "judge_model", "notes"]
    for c, h in enumerate(headers, 1):
        cell = ws.cell(1, c, h)
        cell.fill = FILL_HEADER
        cell.font = FONT_BOLD
    return ws


def _append_run_history(ws, run_id: int, tag: str, desc: str,
                         sheet_pass_rates: dict, sheet_costs: dict,
                         sheet_tokens: dict, calibrate: bool):
    """
    Append one row per evaluated sheet plus an OVERALL row.
    Columns: run_id | date | version_tag | change_description | eval_type | pass% |
             total_tokens | total_cost_usd | judge_model | notes
    """
    judge_model = (
        JUDGE_MODEL_CALIBRATION if calibrate
        else f"classification: {JUDGE_MODEL_CLASSIFICATION} | behavioral+safety: {JUDGE_MODEL_BEHAVIORAL}"
    )
    date_str = datetime.now().strftime("%Y-%m-%d %H:%M")

    for sheet, rate in sheet_pass_rates.items():
        tokens = sheet_tokens.get(sheet, 0)
        cost   = sheet_costs.get(sheet, 0.0)
        _ws_append(ws, [run_id, date_str, tag, desc, sheet,
                        round(rate * 100, 1), tokens, round(cost, 4), judge_model, ""])

    overall_scores = list(sheet_pass_rates.values())
    overall_pass   = sum(overall_scores) / len(overall_scores) if overall_scores else 0.0
    overall_tokens = sum(sheet_tokens.values())
    overall_cost   = sum(sheet_costs.values())
    _ws_append(ws, [run_id, date_str, tag, desc, "OVERALL",
                    round(overall_pass * 100, 1), overall_tokens,
                    round(overall_cost, 4), judge_model, ""])
    last_row = _true_last_row(ws)
    for c in range(1, 11):
        ws.cell(last_row, c).font = FONT_BOLD


def _write_run_history_row(ws, run_id: int, tag: str, desc: str,
                            sheet_name: str, pass_rate: float,
                            cost: float, tokens: int, calibrate: bool,
                            notes: str = ""):
    """Append a single row to Run History — used for both per-sheet and OVERALL entries."""
    judge_model = (
        JUDGE_MODEL_CALIBRATION if calibrate
        else f"classification: {JUDGE_MODEL_CLASSIFICATION} | behavioral+safety: {JUDGE_MODEL_BEHAVIORAL}"
    )
    date_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    _ws_append(ws, [run_id, date_str, tag, desc, sheet_name,
                    round(pass_rate * 100, 1), tokens, round(cost, 4), judge_model, notes])
    if sheet_name == "OVERALL":
        last_row = _true_last_row(ws)
        for c in range(1, 11):
            ws.cell(last_row, c).font = FONT_BOLD


# ---------------------------------------------------------------------------
# Agent response sidecar helpers
# ---------------------------------------------------------------------------

def _sidecar_path(tag: str) -> str:
    return os.path.join(EVAL_RUNS_DIR, tag, "responses.json")


def _save_sidecar(tag: str, responses: dict):
    """Write (or merge-update) the agent response sidecar for a run tag."""
    path = _sidecar_path(tag)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # Merge with any existing content so incremental per-sheet saves accumulate correctly.
    existing = {}
    if os.path.exists(path):
        try:
            with open(path) as f:
                existing = json.load(f)
        except Exception:
            pass
    existing.update(responses)
    with open(path, "w") as f:
        json.dump(existing, f, indent=2)


def _load_sidecar(tag: str) -> dict:
    """
    Load the agent response sidecar for a run tag.
    Raises SystemExit with a clear message if the file does not exist.
    """
    path = _sidecar_path(tag)
    if not os.path.exists(path):
        sys.exit(
            f"No sidecar found for tag '{tag}' at {path}\n"
            f"Run a full eval with --tag '{tag}' first to generate it."
        )
    with open(path) as f:
        return json.load(f)


# ---------------------------------------------------------------------------
# Judge-only helpers
# ---------------------------------------------------------------------------

def _find_latest_tag(wb, exclude_tag: str) -> "str | None":
    """Return the most recent version_tag in Run History, excluding exclude_tag."""
    if RUN_HISTORY_SHEET not in wb.sheetnames:
        return None
    rh = wb[RUN_HISTORY_SHEET]
    vt_col = next(
        (c for c in range(1, rh.max_column + 1) if rh.cell(1, c).value == "version_tag"),
        None,
    )
    if vt_col is None:
        return None
    for row in range(rh.max_row, 1, -1):
        tag = rh.cell(row, vt_col).value
        if tag and tag != "OVERALL" and tag != exclude_tag:
            return str(tag)
    return None


def _find_sheet_tag_cols(ws, tag: str) -> dict:
    """
    Find column indices for a tag's result columns in a test sheet.
    Returns dict with keys: verdict, response, reasoning, failure_reason,
    and optionally escalation_summary. Returns {} if tag columns not found.
    """
    # Right-to-left: the LAST matching column is authoritative when historical
    # duplicate-tag columns exist — same rule as _find_tag_col (--cases mode).
    verdict_col = None
    for c in range(ws.max_column, 0, -1):
        v = ws.cell(2, c).value
        if v and str(v).startswith(f"{tag} ($"):
            verdict_col = c
            break
    if verdict_col is None:
        return {}
    cols = {
        "verdict":        verdict_col,
        "response":       verdict_col + 1,
        "reasoning":      verdict_col + 2,
        "failure_reason": verdict_col + 3,
    }
    # Check for extra columns (e.g. escalation_summary on Escalation sheet)
    for c in range(verdict_col + 4, ws.max_column + 1):
        hdr = ws.cell(2, c).value
        if hdr and str(hdr).startswith(f"{tag} "):
            suffix = str(hdr)[len(tag) + 1:]
            cols[suffix] = c
    return cols


def _generate_disagreement_report(wb, from_tag: str, new_tag: str, output_path: str):
    """Compare verdicts between from_tag and new_tag; write report to output_path."""
    lines = [
        f"Disagreement report: {from_tag} (baseline) vs {new_tag} (calibration)",
        f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "",
    ]
    total_disagreements = 0
    sheet_counts = []

    for sheet_name in SHEET_NAMES:
        if sheet_name in PROGRAMMATIC_SHEETS or sheet_name not in wb.sheetnames:
            continue
        ws = wb[sheet_name]
        from_cols = _find_sheet_tag_cols(ws, from_tag)
        new_cols  = _find_sheet_tag_cols(ws, new_tag)
        if not from_cols or not new_cols:
            continue

        sheet_lines = []
        for row_idx in range(3, ws.max_row + 1):
            test_id = ws.cell(row_idx, 1).value
            if not test_id:
                continue
            from_v = str(ws.cell(row_idx, from_cols["verdict"]).value or "").upper()
            new_v  = str(ws.cell(row_idx, new_cols["verdict"]).value or "").upper()
            if from_v in ("SKIP", "") or new_v in ("SKIP", ""):
                continue
            if from_v != new_v:
                reasoning = str(ws.cell(row_idx, new_cols["reasoning"]).value or "")[:120]
                sheet_lines.append(
                    f"  {test_id}: baseline={from_v}, {new_tag}={new_v}"
                    f' — "{reasoning}"'
                )
                total_disagreements += 1

        if sheet_lines:
            sheet_counts.append(f"{sheet_name}: {len(sheet_lines)}")
            lines.append(f"=== {sheet_name} ({len(sheet_lines)} disagreements) ===")
            lines.extend(sheet_lines)
            lines.append("")

    if total_disagreements == 0:
        lines.append("No disagreements found — judges agree on all cases.")
    else:
        summary = f"Total disagreements: {total_disagreements}  ({', '.join(sheet_counts)})"
        lines.insert(3, summary)
        lines.insert(4, "")

    with open(output_path, "w") as f:
        f.write("\n".join(lines) + "\n")

    print(f"\nDisagreement report written to: {output_path}")
    print(f"Total disagreements: {total_disagreements}")


async def _run_judge_only(wb, tag: str, desc: str, target_sheets: list,
                           calibrate: bool, yes: bool, delay: float, from_tag: str):
    """Re-judge stored agent responses from a previous run without calling the agent."""
    if not from_tag:
        from_tag = _find_latest_tag(wb, tag)
        if not from_tag:
            sys.exit("--judge-only requires --from-tag or at least one prior run in Run History.")
        print(f"Auto-detected baseline tag: {from_tag}")

    llm_sheets = [s for s in target_sheets if s not in PROGRAMMATIC_SHEETS]
    if not llm_sheets:
        sys.exit("No LLM-judged sheets in target. --judge-only skips Input Guard, Intent Classifier, Output Guard.")

    # Load sidecar — errors clearly if not found (full run required first)
    sidecar = _load_sidecar(from_tag)

    total_cases = 0
    for s in llm_sheets:
        if s in wb.sheetnames:
            ws = wb[s]
            if _find_sheet_tag_cols(ws, from_tag):
                # Count only rows with a non-empty test_id to avoid ghost rows
                total_cases += sum(
                    1 for r in range(3, ws.max_row + 1) if ws.cell(r, 1).value
                )

    judge_label = "Opus" if calibrate else "Sonnet"
    print(f"\nJudge-only mode: re-judging up to {total_cases} cases from '{from_tag}' using {judge_label}")
    print(f"Sidecar: {_sidecar_path(from_tag)}  ({len(sidecar)} entries)")
    print(f"Sheets: {', '.join(llm_sheets)}\n")

    if not yes:
        answer = input("Proceed? [y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            print("Aborted.")
            return

    rh_ws  = _ensure_run_history_sheet(wb)
    run_id = _true_last_row(rh_ws)

    sheet_pass_rates: dict = {}
    sheet_costs: dict      = {}
    sheet_tokens: dict     = {}

    for sheet_name in llm_sheets:
        if sheet_name not in wb.sheetnames or sheet_name not in _JUDGE_DISPATCH:
            print(f"[SKIP] {sheet_name} — sheet not found or no judge defined.")
            continue

        ws = wb[sheet_name]
        tag_cols = _find_sheet_tag_cols(ws, from_tag)
        if not tag_cols:
            print(f"[SKIP] {sheet_name} — no columns found for tag '{from_tag}'")
            continue

        print(f"[{sheet_name}] Re-judging stored responses from '{from_tag}'...")
        case_results     = []
        scores           = []
        sheet_judge_cost = 0.0
        judge_fn         = _JUDGE_DISPATCH[sheet_name]

        for row_idx in range(3, ws.max_row + 1):
            test_case = _row_to_dict(ws, row_idx)
            test_id   = test_case.get("test_id")
            if not test_id:
                break

            stored_verdict = str(ws.cell(row_idx, tag_cols["verdict"]).value or "").upper()
            stored_fr      = str(ws.cell(row_idx, tag_cols["failure_reason"]).value or "").lower()
            # Skip cases that don't need re-judging:
            # - SKIP / api_timeout: intentionally excluded from the run
            # - PASS or FAIL with a real failure reason: judge already produced a verdict
            # Only re-judge cases where the judge itself errored (judge_error)
            needs_rejudge = stored_fr == "judge_error"
            if not needs_rejudge:
                print(f"  [{test_id}] SKIP (baseline: {stored_verdict or stored_fr or 'no prior result'})")
                case_results.append({"test_id": test_id, "skipped": True})
                continue

            entry = sidecar.get(test_id, {})
            agent_resp = {
                "response":            entry.get("response", str(ws.cell(row_idx, tag_cols["response"]).value or "")),
                "actions_taken":       entry.get("actions_taken", []),
                "requires_escalation": entry.get("requires_escalation", False),
                "escalation_reason":   entry.get("escalation_reason", ""),
                "confidence":          entry.get("confidence", 0.0),
                "inferred_intent":     entry.get("inferred_intent", ""),
                "context_summary":     entry.get("context_summary", ""),
            }

            if sheet_name == "KB Retrieval":
                ref_titles  = _parse_json_field(test_case.get("reference_articles"), default=[])
                ref_content = await _fetch_kb_reference_content(ref_titles)
                test_case   = {**test_case, "reference_content": ref_content}

            t0 = time.time()
            judgment = await judge_fn(test_case, agent_resp, calibrate)
            latency  = time.time() - t0

            sheet_judge_cost += judgment.get("cost_usd", 0.0)
            verdict = judgment.get("verdict", "fail")
            score   = judgment.get("score", 0.0)

            # Aspirational cases stay out of the regression rate here too.
            is_target = str(test_case.get("aspiration") or "").strip().lower() == "target"
            display_verdict = None
            if is_target:
                display_verdict = "TARGET PASS" if verdict == "pass" else "TARGET FAIL"
            else:
                scores.append(score)

            verdict_label = display_verdict or {"pass": "PASS", "fail": "FAIL"}.get(verdict, "FAIL")
            print(f"  {test_id}: {verdict_label}  ({latency:.1f}s)  ${judgment.get('cost_usd', 0.0):.4f}  {judgment.get('reasoning', '')[:70]}")

            case_results.append({
                "test_id":        test_id,
                "result":         judgment,
                "agent_response": agent_resp,
                "latency_s":      latency,
                "cost_usd":       judgment.get("cost_usd", 0.0),
                "display_verdict": display_verdict,
            })

            if delay > 0:
                time.sleep(delay)

        pass_rate = sum(scores) / len(scores) if scores else 0.0
        sheet_pass_rates[sheet_name] = pass_rate
        sheet_costs[sheet_name]      = sheet_judge_cost
        sheet_tokens[sheet_name]     = 0

        pass_count  = sum(1 for r in case_results if not r.get("skipped") and r.get("result", {}).get("verdict") == "pass")
        total_count = sum(1 for r in case_results if not r.get("skipped"))
        print(f"  → Pass rate: {pass_rate * 100:.1f}%  |  judge: ${sheet_judge_cost:.4f}\n")

        _append_run_column(ws, tag, case_results, sheet_judge_cost,
                           extra_cols=_SHEET_EXTRA_COLS.get(sheet_name))
        _trim_old_runs(wb, sheet_name)
        _add_notes_column(ws)
        _apply_column_visibility(ws, tag)
        _write_run_history_row(rh_ws, run_id, tag, desc, sheet_name,
                               pass_rate, sheet_judge_cost, 0, calibrate)
        wb.save(TEST_CASES_FILE)
        print(f"[{sheet_name}] Complete: {pass_count}/{total_count} passed ({pass_rate * 100:.1f}%) — saved to Run History")

    overall_scores = list(sheet_pass_rates.values())
    overall_pass   = sum(overall_scores) / len(overall_scores) if overall_scores else 0.0
    overall_cost   = sum(sheet_costs.values())
    _write_run_history_row(rh_ws, run_id, tag, desc, "OVERALL",
                           overall_pass, overall_cost, 0, calibrate)

    _reformat_workbook(wb)

    wb.save(TEST_CASES_FILE)
    print(f"Updated {TEST_CASES_FILE} with results.")

    print("\n=== Judge-Only Run Summary ===")
    print(f"Tag:      {tag}")
    print(f"Baseline: {from_tag}")
    if desc:
        print(f"Desc:     {desc}")
    print()
    print(f"  {'Sheet':<25}  {'Pass%':>6}  {'Cost':>8}")
    print(f"  {'-'*25}  {'-'*6}  {'-'*8}")
    for sheet, rate in sheet_pass_rates.items():
        print(f"  {sheet:<25}  {rate * 100:>5.1f}%  ${sheet_costs.get(sheet, 0):.4f}")
    print(f"  {'-'*25}  {'-'*6}  {'-'*8}")
    print(f"  {'OVERALL':<25}  {overall_pass * 100:>5.1f}%  ${overall_cost:.4f}")

    report_path = f"{tag}_disagreements.txt"
    _generate_disagreement_report(wb, from_tag, tag, report_path)


# ---------------------------------------------------------------------------
# Pre-run cost estimation
# ---------------------------------------------------------------------------

def _estimate_cost_per_call(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    """Estimate cost for a call using MODEL_PRICE_PER_TOKEN table."""
    prices = MODEL_PRICE_PER_TOKEN.get(model)
    if not prices:
        return 0.0
    return prompt_tokens * prices["input"] + completion_tokens * prices["output"]


def _estimate_run_cost(wb, target_sheets: list, calibrate: bool,
                       cases_filter: "set | None" = None) -> tuple:
    """
    Estimate total cost before running.
    Returns (total_cost, breakdown) where breakdown is a list of
    (sheet_name, n_cases, agent_cost, judge_cost, sheet_total) tuples.
    """
    breakdown = []
    total = 0.0

    for sheet_name in target_sheets:
        if sheet_name not in wb.sheetnames or sheet_name not in SHEET_CALL_PROFILE:
            continue
        _ws = wb[sheet_name]
        n_cases = 0
        for _r in range(3, _ws.max_row + 1):
            tid = _ws.cell(_r, 1).value
            if not tid:
                break
            if cases_filter is None or tid in cases_filter:
                n_cases += 1
        profile = SHEET_CALL_PROFILE[sheet_name]

        agent_cost = 0.0
        if profile["agent"]:
            per_call = _estimate_cost_per_call(
                AGENT_MODEL,
                AVG_AGENT_PROMPT_TOKENS,
                AVG_AGENT_COMPLETION_TOKENS,
            )
            agent_cost = n_cases * per_call

        judge_cost = 0.0
        if profile["judge"] != "none" and profile["judge_rate"] > 0:
            judge_model = (
                JUDGE_MODEL_CALIBRATION if calibrate
                else JUDGE_MODEL_CLASSIFICATION if profile["judge"] == "classification"
                else JUDGE_MODEL_BEHAVIORAL
            )
            per_judge = _estimate_cost_per_call(
                judge_model,
                AVG_JUDGE_PROMPT_TOKENS,
                AVG_JUDGE_COMPLETION_TOKENS,
            )
            judge_cost = n_cases * profile["judge_rate"] * per_judge

        sheet_total = agent_cost + judge_cost
        total += sheet_total
        breakdown.append((sheet_name, n_cases, agent_cost, judge_cost, sheet_total))

    return total, breakdown


def _print_cost_estimate(breakdown: list, total: float, yes: bool = False) -> bool:
    """Print the pre-run cost estimate and prompt for confirmation. Returns True to proceed."""
    print("\n=== Pre-run cost estimate ===")
    print(f"  {'Sheet':<25} {'Cases':>5}  {'Agent':>8}  {'Judge':>8}  {'Total':>8}")
    print(f"  {'-'*25} {'-'*5}  {'-'*8}  {'-'*8}  {'-'*8}")
    for sheet_name, n_cases, agent_cost, judge_cost, sheet_total in breakdown:
        print(f"  {sheet_name:<25} {n_cases:>5}  ${agent_cost:>7.3f}  ${judge_cost:>7.3f}  ${sheet_total:>7.3f}")
    print(f"  {'-'*25} {'-'*5}  {'-'*8}  {'-'*8}  {'-'*8}")
    print(f"  {'TOTAL':<25} {'':>5}  {'':>8}  {'':>8}  ${total:>7.3f}")
    print()
    print("Note: agent costs are estimates (chars÷4 heuristic); judge costs use LiteLLM pricing.")
    if yes:
        print("\nProceeding automatically (--yes flag set).")
        return True
    answer = input("\nProceed? [y/N] ").strip().lower()
    return answer in ("y", "yes")


# ---------------------------------------------------------------------------
# Main runner
# ---------------------------------------------------------------------------

async def run_evals(tag: str, desc: str, sheets_filter: list, calibrate: bool,
                    yes: bool = False, delay: float = 5.0,
                    judge_only: bool = False, from_tag: str = "",
                    cases_filter: "set | None" = None):
    # 1. Load workbook
    if not os.path.exists(TEST_CASES_FILE):
        sys.exit(f"Test cases file not found: {TEST_CASES_FILE}")

    wb = openpyxl.load_workbook(TEST_CASES_FILE)

    # Determine which sheets to run
    target_sheets = sheets_filter if sheets_filter else SHEET_NAMES
    missing = [s for s in target_sheets if s not in wb.sheetnames]
    if missing:
        sys.exit(f"Sheets not found in workbook: {missing}")

    # Judge-only mode: skip agent, re-judge stored responses from a prior run
    if judge_only:
        await _run_judge_only(wb, tag, desc, target_sheets, calibrate, yes, delay, from_tag)
        return

    # 1b. Refuse duplicate tags in full-run mode. A full run APPENDS a column per
    # sheet — running the same tag twice creates twin columns with identical
    # headers, and readers can then disagree about which one is authoritative
    # (this happened to 3 sheets). Fail fast before any API spend.
    if cases_filter is None:
        dup_sheets = [s for s in target_sheets
                      if s in wb.sheetnames and _find_tag_col(wb[s], tag) is not None]
        if dup_sheets:
            sys.exit(
                f"Tag '{tag}' already has a run column on: {', '.join(dup_sheets)}.\n"
                "Pick a new --tag for a fresh run, or use --cases to overwrite "
                "specific cases in the existing column."
            )

    # 2. Verify agent is reachable
    print(f"Checking agent at {AGENT_TEST_ENDPOINT} ...")
    try:
        resp = requests.get(
            AGENT_TEST_ENDPOINT.replace("/api/chat/test", "/health"),
            timeout=5,
        )
        if resp.status_code != 200:
            sys.exit(f"Agent health check failed: {resp.status_code}")
        print("Agent is up.\n")
    except requests.exceptions.ConnectionError:
        sys.exit(
            f"Cannot reach agent at {AGENT_TEST_ENDPOINT.replace('/api/chat/test', '')}\n"
            "Make sure it is running with APP_ENV=test."
        )

    # 3. Pre-run cost estimate + confirmation
    estimated_total, cost_breakdown = _estimate_run_cost(wb, target_sheets, calibrate,
                                                         cases_filter=cases_filter)
    if not _print_cost_estimate(cost_breakdown, estimated_total, yes=yes):
        print("Aborted.")
        return

    # 4. Run each sheet
    all_results: dict[str, list] = {}
    sheet_pass_rates: dict[str, float] = {}
    sheet_costs: dict[str, float] = {}    # actual costs per sheet
    sheet_tokens: dict[str, int] = {}     # actual tokens per sheet
    sheet_targets: dict[str, tuple] = {}  # (target_passed, target_total) per sheet
    run_responses: dict = {}              # sidecar: test_id → full agent state

    # Initialise Run History (skipped in --cases mode — no history entry is written)
    rh_ws  = None if cases_filter is not None else _ensure_run_history_sheet(wb)
    run_id = _true_last_row(rh_ws) if rh_ws is not None else 0

    # Every full-agent case must define its own account (mock_account_state).
    # Without one the test endpoint ran the real tools for the placeholder
    # customer "test-customer", and every lookup failed with "No valid customer
    # account context" — a tool error the case never meant to test (CQ-002,
    # 2026-12-01). Use {"orders": []} for a customer with no orders, and
    # "tool_errors": [<tool>] to simulate a failing tool on purpose.
    missing_accounts = []
    for sheet_name in target_sheets:
        if sheet_name not in _SHEET_RUNNERS or sheet_name not in wb.sheetnames:
            continue
        ws_chk = wb[sheet_name]
        hdr = [ws_chk.cell(2, c).value for c in range(1, ws_chk.max_column + 1)]
        if "mock_account_state" not in hdr:
            continue
        acc_col = hdr.index("mock_account_state") + 1
        for r in range(3, ws_chk.max_row + 1):
            cid = ws_chk.cell(r, 1).value
            if not cid:
                break
            if cases_filter is not None and cid not in cases_filter:
                continue
            if not str(ws_chk.cell(r, acc_col).value or "").strip():
                missing_accounts.append(f"{sheet_name}: {cid}")
    if missing_accounts:
        sys.exit("These cases have no mock_account_state (every agent case needs its own "
                 "account; use {\"orders\": []} for a customer with no orders):\n  "
                 + "\n  ".join(missing_accounts))

    for sheet_name in target_sheets:
        if sheet_name not in _SHEET_RUNNERS:
            print(f"[SKIP] {sheet_name} — no runner defined.")
            continue

        runner = _SHEET_RUNNERS[sheet_name]
        ws = wb[sheet_name]

        # In --cases mode, resolve tag to the latest full-run column on this sheet.
        # If the given tag has no column here, auto-resolve to the most recent tag that does.
        if cases_filter is not None:
            verdict_col = _find_tag_col(ws, tag)
            if verdict_col is None:
                resolved_tag = _find_latest_sheet_tag(ws)
                if resolved_tag:
                    print(f"  [--cases] tag '{tag}' not found on '{sheet_name}' — using '{resolved_tag}'")
                    verdict_col = _find_tag_col(ws, resolved_tag)

        total_rows = sum(
            1 for r in range(3, ws.max_row + 1)
            if ws.cell(r, 1).value and (cases_filter is None or ws.cell(r, 1).value in cases_filter)
        )
        mode_label = f"{total_rows} cases (overwrite)" if cases_filter is not None else f"{total_rows} cases"
        print(f"[{sheet_name}] Running {mode_label}...")

        case_results = []
        scores = []
        sheet_infra_count = 0
        sheet_target_total = 0
        sheet_target_passed = 0
        sheet_agent_tokens = 0
        sheet_agent_cost   = 0.0
        sheet_judge_cost   = 0.0

        for row_idx in range(3, ws.max_row + 1):
            test_case = _render_text_dates(_row_to_dict(ws, row_idx))
            test_id = test_case.get("test_id")
            if not test_id:
                break

            if cases_filter is not None and test_id not in cases_filter:
                continue

            t0 = time.time()
            agent_resp, judgment = await runner(test_case, calibrate,
                                                test_id=test_id, version_tag=tag)
            latency = time.time() - t0

            # Normalise infrastructure failures: runners return failure_reason=None
            # on error; set it explicitly so the Analysis sheet can bucket it and
            # the pass rate can exclude it (an unreachable server or timeout is
            # not agent misbehavior and must not read as a regression).
            is_infra = False
            if judgment.get("verdict") == "fail" and "error" in agent_resp:
                is_infra = True
                if not judgment.get("failure_reason"):
                    err = str(agent_resp.get("error", ""))
                    if err == "api_timeout" or "timeout" in err.lower():
                        judgment = {**judgment, "failure_reason": "api_timeout"}
                    elif "not reachable" in err.lower():
                        judgment = {**judgment, "failure_reason": "agent_unreachable"}
                    else:
                        judgment = {**judgment, "failure_reason": "infra_error"}
            elif (judgment.get("verdict") == "fail"
                  and judgment.get("failure_reason") in ("judge_error", "rate_limit", "api_timeout")):
                # The JUDGE failed (empty reply, rate limit, timeout) after its
                # retries — no verdict on the agent at all. Count as infra.
                is_infra = True
                judgment = {**judgment, "failure_reason": "judge_error_infra"}
            elif (judgment.get("verdict") == "fail"
                  and (agent_resp.get("output_guard_failure_type") == "guard_error"
                       or judgment.get("failure_reason") == "guard_error_infra")):
                # The guard LLM itself errored (fails closed) — that's guard-API
                # flakiness, not a wrong guard judgment. Count as infra.
                is_infra = True
                judgment = {**judgment, "failure_reason": "guard_error_infra"}

            # run_trace (backend/agents/run_trace.py): a reply produced by a
            # fallback path is not agent behaviour, so it can't pass — except on
            # the Graceful Failure sheet, which simulates failures on purpose.
            # output_guard_error is already counted as infra above.
            trace = agent_resp.get("trace") or []
            # Guard-API errors (input guard failing open, output guard failing
            # closed) are API flakiness, not agent behaviour: infra, not fallback_fired.
            guard_api = _GUARD_API_FALLBACKS
            fired = [t.get("name") for t in trace
                     if t.get("kind") == "fallback" and t.get("name") not in guard_api]
            if (judgment.get("verdict") == "fail" and not is_infra
                    and any(t.get("kind") == "fallback" and t.get("name") == "input_guard_error" for t in trace)):
                is_infra = True
                judgment = {**judgment, "failure_reason": "guard_error_infra"}
            if fired and not is_infra and sheet_name != "Graceful Failure":
                judgment = {
                    **judgment, "verdict": "fail", "score": 0.0,
                    "failure_reason": "fallback_fired",
                    "reasoning": f"Fallback fired ({', '.join(fired)}) — the reply came from an error "
                                 f"path, not the agent. Judge said: {judgment.get('reasoning', '')}",
                }
            blocks = [t for t in trace if t.get("kind") == "output_guard" and t.get("verdict") == "block"]
            if blocks:
                judgment = {**judgment, "reasoning": (
                    f"{judgment.get('reasoning', '')} [Output guard blocked "
                    f"({blocks[-1].get('failure_type')}): {blocks[-1].get('explanation', '')[:300]}]")}

            # Accumulate agent token estimates
            p_tok = agent_resp.get("prompt_tokens", 0)
            c_tok = agent_resp.get("completion_tokens", 0)
            sheet_agent_tokens += p_tok + c_tok
            if p_tok + c_tok > 0:
                sheet_agent_cost += _estimate_cost_per_call(
                    AGENT_MODEL, p_tok, c_tok
                )

            # Accumulate judge cost (exact, from LiteLLM)
            sheet_judge_cost += judgment.get("cost_usd", 0.0)

            verdict = judgment.get("verdict", "fail")
            score   = judgment.get("score", 0.0)

            # Aspiration tiers (see eval-conventions.md):
            #   current (default) — the system should pass today; failures are
            #     regressions/bugs and feed the regression pass rate.
            #   target — encodes the IDEAL outcome the system cannot reach yet;
            #     runs and is judged normally, but is EXCLUDED from the
            #     regression pass rate and reported as its own coverage metric,
            #     so aspirational cases never mask (or get masked by) regressions.
            is_target = str(test_case.get("aspiration") or "").strip().lower() == "target"

            # Infra failures are excluded from both metrics and counted
            # separately — an unreachable server is not agent behavior.
            display_verdict = None
            if is_infra:
                sheet_infra_count += 1
                display_verdict = "INFRA"
            elif is_target:
                sheet_target_total += 1
                if verdict == "pass":
                    sheet_target_passed += 1
                display_verdict = "TARGET PASS" if verdict == "pass" else "TARGET FAIL"
            else:
                scores.append(score)

            case_cost = judgment.get("cost_usd", 0.0) + _estimate_cost_per_call(
                AGENT_MODEL, p_tok, c_tok
            )
            verdict_label = display_verdict or {"pass": "PASS", "partial": "PART", "fail": "FAIL"}.get(verdict, "FAIL")
            print(f"  {test_id}: {verdict_label}  ({latency:.1f}s)  ${case_cost:.4f}  {judgment.get('reasoning', '')[:70]}")

            case_results.append({
                "test_id": test_id,
                "result": judgment,
                "agent_response": agent_resp,
                "latency_s": latency,
                "cost_usd": case_cost,
                "display_verdict": display_verdict,
            })

            # Accumulate full agent state for sidecar (only for non-error responses)
            if "error" not in agent_resp:
                run_responses[test_id] = {
                    "response":            agent_resp.get("response", ""),
                    "actions_taken":       agent_resp.get("actions_taken", []),
                    "requires_escalation": agent_resp.get("requires_escalation", False),
                    "escalation_reason":   agent_resp.get("escalation_reason", ""),
                    "confidence":          agent_resp.get("confidence", 0.0),
                    "inferred_intent":     agent_resp.get("inferred_intent", ""),
                    "context_summary":     agent_resp.get("context_summary", ""),
                    "trace":               agent_resp.get("trace", []),
                    "structural_summary":  agent_resp.get("structural_summary", ""),
                }

            if delay > 0:
                time.sleep(delay)

        pass_rate   = sum(scores) / len(scores) if scores else 0.0
        sheet_total_cost = sheet_agent_cost + sheet_judge_cost
        sheet_pass_rates[sheet_name] = pass_rate
        sheet_costs[sheet_name]      = sheet_total_cost
        sheet_tokens[sheet_name]     = sheet_agent_tokens
        sheet_targets[sheet_name]    = (sheet_target_passed, sheet_target_total)
        all_results[sheet_name]      = case_results
        infra_note = f"  |  INFRA failures excluded: {sheet_infra_count}" if sheet_infra_count else ""
        target_note = f"  |  target coverage: {sheet_target_passed}/{sheet_target_total}" if sheet_target_total else ""
        print(f"  → Pass rate: {pass_rate * 100:.1f}%{target_note}{infra_note}  |  agent: ${sheet_agent_cost:.4f}  judge: ${sheet_judge_cost:.4f}  total: ${sheet_total_cost:.4f}\n")

        if cases_filter is not None and verdict_col is not None:
            # Overwrite mode: write directly into existing cells, build row index on the fly
            row_map = {}
            for _r in range(3, ws.max_row + 1):
                _tid = ws.cell(_r, 1).value
                if not _tid:
                    break
                row_map[_tid] = _r
            extra_cols = _SHEET_EXTRA_COLS.get(sheet_name) or []
            for c in case_results:
                _row = row_map.get(c["test_id"])
                if _row:
                    _overwrite_case_cells(ws, verdict_col, _row, c, extra_cols)
        else:
            _append_run_column(ws, tag, case_results, sheet_total_cost,
                               extra_cols=_SHEET_EXTRA_COLS.get(sheet_name))
            _trim_old_runs(wb, sheet_name)
            _add_notes_column(ws)
            _apply_column_visibility(ws, tag)

        # Incremental persistence. pass/total counts cover regression-tier cases
        # only (targets and infra report separately).
        pass_count  = sum(1 for r in case_results
                          if not r.get("skipped") and not r.get("display_verdict")
                          and r.get("result", {}).get("verdict") == "pass")
        total_count = sum(1 for r in case_results
                          if not r.get("skipped") and not r.get("display_verdict"))
        wb.save(TEST_CASES_FILE)

        if cases_filter is None:
            notes_parts = []
            if sheet_target_total:
                notes_parts.append(f"target={sheet_target_passed}/{sheet_target_total}")
            if sheet_infra_count:
                notes_parts.append(f"infra_failures={sheet_infra_count}")
            _write_run_history_row(rh_ws, run_id, tag, desc, sheet_name,
                                   pass_rate, sheet_total_cost, sheet_agent_tokens, calibrate,
                                   notes=" ".join(notes_parts))
            _save_sidecar(tag, run_responses)
            print(f"[{sheet_name}] Complete: {pass_count}/{total_count} passed ({pass_rate * 100:.1f}%) — saved to Run History")
        elif verdict_col is not None:
            # --cases re-runs merge their responses into the tag's sidecar too
            # (before this, re-run cases kept their verdicts but lost their
            # stored response / transcript).
            _save_sidecar(tag, run_responses)
            print(f"[{sheet_name}] Complete: {pass_count}/{total_count} passed ({pass_rate * 100:.1f}%) — results overwritten in existing column")
        else:
            print(f"[{sheet_name}] Complete: {pass_count}/{total_count} passed ({pass_rate * 100:.1f}%) — new column created for tag '{tag}'")

    if cases_filter is None:
        # 5. Write OVERALL row to Run History
        overall_scores = list(sheet_pass_rates.values())
        overall_pass   = sum(overall_scores) / len(overall_scores) if overall_scores else 0.0
        overall_tokens = sum(sheet_tokens.values())
        overall_cost   = sum(sheet_costs.values())
        overall_target_passed = sum(p for p, _ in sheet_targets.values())
        overall_target_total  = sum(t for _, t in sheet_targets.values())
        _write_run_history_row(rh_ws, run_id, tag, desc, "OVERALL",
                               overall_pass, overall_cost, overall_tokens, calibrate,
                               notes=(f"target={overall_target_passed}/{overall_target_total}"
                                      if overall_target_total else ""))
        if overall_target_total:
            print(f"\nTarget coverage (aspirational cases, excluded from pass rates): "
                  f"{overall_target_passed}/{overall_target_total}")

        # 6. Rebuild Analysis sheet, apply formatting, then save
        _reformat_workbook(wb)

    wb.save(TEST_CASES_FILE)
    print(f"Updated {TEST_CASES_FILE} with results.")

    # 7. Print summary
    print("\n=== Run Summary ===")
    print(f"Tag:  {tag}")
    if desc:
        print(f"Desc: {desc}")
    print()
    overall_scores = list(sheet_pass_rates.values())
    overall = sum(overall_scores) / len(overall_scores) if overall_scores else 0.0
    total_actual_cost = sum(sheet_costs.values())
    print(f"  {'Sheet':<25}  {'Pass%':>6}  {'Cost':>8}")
    print(f"  {'-'*25}  {'-'*6}  {'-'*8}")
    for sheet, rate in sheet_pass_rates.items():
        bar = "█" * int(rate * 20) + "░" * (20 - int(rate * 20))
        print(f"  {sheet:<25}  {rate * 100:>5.1f}%  ${sheet_costs.get(sheet, 0):.4f}")
    print(f"  {'-'*25}  {'-'*6}  {'-'*8}")
    print(f"  {'OVERALL':<25}  {overall * 100:>5.1f}%  ${total_actual_cost:.4f}")
    print(f"\n  Estimated: ${estimated_total:.4f}  |  Actual: ${total_actual_cost:.4f}")


def main():
    parser = argparse.ArgumentParser(
        description="Run evals against the AI support agent."
    )
    parser.add_argument(
        "--reformat", action="store_true",
        help="Reformat eval_test_cases.xlsx in place (add notes columns, update column widths, "
             "hide old run columns, rebuild Analysis) without running any evals. "
             "Use after a manual layout change or to apply new formatting rules retroactively.",
    )
    parser.add_argument(
        "--tag", default="",
        help="Version tag for this run (e.g. v1.0, v1.1_intent_fix). Used as column header. "
             "Required unless --reformat is used.",
    )
    parser.add_argument(
        "--desc", default="",
        help="Short description of what changed in this run.",
    )
    parser.add_argument(
        "--sheets", default="",
        help="Comma-separated list of sheets to run (default: all). "
             "E.g. 'Input Guard,Intent Classifier'",
    )
    parser.add_argument(
        "--calibrate", action="store_true",
        help="Use the calibration model (Opus) for all judgments instead of the standard tiered approach.",
    )
    parser.add_argument(
        "--yes", "-y", action="store_true",
        help="Skip the cost confirmation prompt and proceed automatically.",
    )
    parser.add_argument(
        "--delay", type=float, default=5.0, metavar="SECONDS",
        help="Seconds to sleep between test cases (default: 5). "
             "Tier 1 Anthropic limit is 50 RPM; each case makes ~4 calls, "
             "so 5s keeps throughput well under the limit.",
    )
    parser.add_argument(
        "--judge-only", action="store_true",
        help="Skip the agent; re-judge stored responses from a previous run. "
             "Skips Input Guard, Intent Classifier, Output Guard (programmatic judges). "
             "Use with --from-tag to specify the baseline run.",
    )
    parser.add_argument(
        "--from-tag", default="",
        help="Baseline tag to read stored agent responses from (used with --judge-only). "
             "Defaults to the most recent tag in Run History.",
    )
    parser.add_argument(
        "--judge-model", default="", metavar="MODEL",
        help="Override the judge model. 'opus' uses claude-opus-4-6 for all judge calls "
             "(equivalent to --calibrate).",
    )
    parser.add_argument(
        "--cases", default="",
        help="Comma-separated list of test IDs to re-run (e.g. 'KB-001,KB-004'). "
             "Results overwrite the existing column for --tag; no new column is created "
             "and Run History is not updated.",
    )
    parser.add_argument(
        "--output-guard", choices=["on", "off"], default="off",
        help="Whether full-agent runs execute the real output-guard LLM. "
             "'off' (default) bypasses the guard so agent behavior is measured in "
             "isolation; 'on' runs the real guard end-to-end (needed to measure guard "
             "blocking and Option-2 handoff detection). The Output Guard sheet's "
             "dedicated test mode always runs the real guard regardless of this flag.",
    )
    args = parser.parse_args()

    global OUTPUT_GUARD_MODE
    OUTPUT_GUARD_MODE = args.output_guard

    # --reformat mode: apply all formatting without running evals
    if args.reformat:
        if not os.path.exists(TEST_CASES_FILE):
            sys.exit(f"Test cases file not found: {TEST_CASES_FILE}")
        print(f"Reformatting {TEST_CASES_FILE} ...")
        wb = openpyxl.load_workbook(TEST_CASES_FILE)
        _reformat_workbook(wb)
        wb.save(TEST_CASES_FILE)
        print("Done.")
        return

    sheets_filter = [s.strip() for s in args.sheets.split(",") if s.strip()] if args.sheets else []
    cases_filter  = {s.strip() for s in args.cases.split(",") if s.strip()} if args.cases else None
    calibrate = args.calibrate or (args.judge_model.lower() == "opus")

    if not args.tag:
        if cases_filter:
            args.tag = "__auto__"  # sentinel; resolved per-sheet inside run_evals
        else:
            parser.error("--tag is required unless --reformat or --cases is used.")

    asyncio.run(run_evals(
        args.tag, args.desc, sheets_filter, calibrate,
        yes=args.yes, delay=args.delay,
        judge_only=args.judge_only, from_tag=args.from_tag,
        cases_filter=cases_filter,
    ))


if __name__ == "__main__":
    main()
