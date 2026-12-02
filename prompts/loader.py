"""
Prompt loader — reads production.yaml and eval_rubrics.yaml once at import time
and exposes all prompts by snake_case key.

Usage:
    from prompts.loader import get_prompt
    text = get_prompt("intent_prompt")
    filled = get_prompt("response_prompt").format(context_section=ctx)
"""
from pathlib import Path

import yaml

from backend.tools.constants import REASON_VALUES

_PROMPTS_DIR = Path(__file__).parent
_cache: dict = {}


def _load() -> dict:
    if not _cache:
        for fname in ("production.yaml", "eval_rubrics.yaml"):
            with open(_PROMPTS_DIR / fname, encoding="utf-8") as fh:
                _cache.update(yaml.safe_load(fh))
        # Resolve {reason_enum} in intent_prompt at load time so the YAML stays DRY.
        # Use str.replace (not .format) to avoid touching the JSON examples in the prompt.
        reason_enum_str = ", ".join(REASON_VALUES)
        if "intent_prompt" in _cache:
            _cache["intent_prompt"] = _cache["intent_prompt"].replace(
                "{reason_enum}", reason_enum_str
            )
    return _cache


def get_prompt(key: str) -> str:
    """Return the prompt string for *key*, raising KeyError if not found."""
    prompts = _load()
    if key not in prompts:
        raise KeyError(f"Prompt key '{key}' not found in prompts YAML files")
    return prompts[key]


_guidance_cache: dict = {}


def get_response_guidance() -> dict:
    """Return the per-result presentation guidance map from response_guidance.yaml.

    Keys are reason codes (plus the flag keys requires_escalation / tool_error);
    values are owner-authored snippets that _build_context_section injects next
    to matching tool results. See response_guidance.yaml's header for the rules.
    """
    if not _guidance_cache:
        with open(_PROMPTS_DIR / "response_guidance.yaml", encoding="utf-8") as fh:
            _guidance_cache.update(yaml.safe_load(fh) or {})
    return _guidance_cache


_handoff_cache: dict = {}


def get_handoff_message(reason: str) -> str:
    """The fixed handoff line for an escalation reason (handoff_messages.yaml).

    Each entry lists its reasons; "default" covers the rest. Owner-authored
    text: code only selects it.
    """
    if not _handoff_cache:
        with open(_PROMPTS_DIR / "handoff_messages.yaml", encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
        _handoff_cache["default"] = data["default"]["message"].strip()
        for entry in data.values():
            for r in entry.get("reasons") or []:
                _handoff_cache[r] = entry["message"].strip()
    return _handoff_cache.get(reason, _handoff_cache["default"])
