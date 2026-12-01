"""The routing step's prompt names the tools that exist (it invented tool names
like initiate_refund when it had no list — CR-006, release_s55_v1). Adding or
renaming a tool must update that list in prompts/production.yaml."""
import re

from backend.tools.registry import TOOL_REGISTRY
from prompts.loader import get_prompt


def test_routing_prompt_lists_exactly_the_registered_tools():
    prompt = get_prompt("loop_decision_prompt")
    block = prompt.split("no others exist:", 1)[1].split("</output_format>", 1)[0]
    listed = set(re.findall(r"[a-z_]+", block))
    assert listed == set(TOOL_REGISTRY)
