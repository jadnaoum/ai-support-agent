"""Earlier turns' tool results and KB passages carry into the next turn's reply
step and output guard (not the classifier or routing step)."""
from backend.agents.conversation import _build_context_section
from backend.guardrails.output_guard import _build_guard_context
from backend.routers.chat import carry_earlier_context, next_turn_state

TRACK = {"success": True, "order_id": "ord-1", "status": "shipped", "estimated_delivery": "2026-12-02"}
KB = {"title": "Warranties", "category": "policy", "chunk_text": "Standard warranty: 12 months."}


def _kb(i):
    return {"chunk_id": f"c{i}", "title": "Warranties", "category": "policy", "chunk_text": f"passage {i}"}


def test_carry_keeps_all_results_and_five_kb_references():
    """2026-11-29 (Jad): every turn's results for the whole conversation; KB passages
    as references (no text), the 5 most recent distinct ones."""
    earlier = []
    for i in range(8):
        earlier = carry_earlier_context({"earlier_context": earlier, "action_results": [{"n": i}],
                                         "retrieved_context": [_kb(i), _kb(100 + i), _kb(200 + i)]})
    assert [t["results"] for t in earlier] == [[{"n": i}] for i in range(8)]
    assert [t["turns_ago"] for t in earlier] == [8, 7, 6, 5, 4, 3, 2, 1]
    kept = [c["chunk_id"] for t in earlier for c in t["kb"]]
    assert kept == ["c5", "c6", "c106", "c7", "c107"]  # top 2 per turn, newest 5 overall
    assert all("chunk_text" not in c for t in earlier for c in t["kb"])


def test_carry_drops_repeat_passages():
    earlier = carry_earlier_context({"earlier_context": [], "retrieved_context": [_kb(1), _kb(2)]})
    earlier = carry_earlier_context({"earlier_context": earlier, "retrieved_context": [_kb(1)]})
    assert [[c["chunk_id"] for c in t["kb"]] for t in earlier] == [["c2"], ["c1"]]


def test_fixture_passages_without_id_keep_their_text():
    earlier = carry_earlier_context({"earlier_context": [{"results": [], "kb": [KB]}]})
    assert earlier[0]["kb"] == [KB] and earlier[0]["turns_ago"] is None


async def test_load_reads_text_by_reference_and_drops_missing():
    from unittest.mock import AsyncMock, patch
    from backend.routers.chat import load_earlier_context
    found = {"c1": {"chunk_text": "passage 1", "title": "Warranties", "category": "policy"}}
    stored = [{"turns_ago": 2, "results": [], "kb": [{"chunk_id": "c1"}, {"chunk_id": "gone"}]},
              {"turns_ago": 1, "results": [TRACK], "kb": [KB]}]
    with patch("backend.agents.knowledge_service.fetch_chunks", new_callable=AsyncMock, return_value=found):
        loaded = await load_earlier_context(None, stored)
    assert loaded[0]["kb"] == [{"chunk_id": "c1", **found["c1"]}]
    assert loaded[1]["kb"] == [KB]


def test_reply_step_labels_results_by_turn():
    text = _build_context_section({"customer_context": {}, "earlier_context": [
        {"turns_ago": 3, "results": [{"eligible": True}], "kb": []},
        {"turns_ago": 1, "results": [{"cancelled": True}], "kb": []}]}, with_earlier=True)
    assert text.index("[3 turns ago]") < text.index("[1 turn ago]")


def test_turn_without_results_adds_nothing():
    assert carry_earlier_context({"earlier_context": [], "action_results": []}) == []
    assert next_turn_state({"action_results": [TRACK]})["earlier_context"][0]["results"] == [TRACK]


def test_reply_step_sees_earlier_results_routing_step_does_not():
    state = {"earlier_context": [{"results": [TRACK], "kb": [KB]}], "customer_context": {}}
    reply = _build_context_section(state, with_earlier=True)
    assert "2026-12-02" in reply and "12 months" in reply
    assert "2026-12-02" not in _build_context_section(state, with_orders=False)


def test_guard_sees_agent_replies_and_earlier_results():
    state = {
        "messages": [{"role": "customer", "content": "where is it?"},
                     {"role": "agent", "content": "Arriving Dec 2."},
                     {"role": "customer", "content": "remind me when?"}],
        "earlier_context": [{"results": [TRACK], "kb": [KB]}],
        "customer_context": {},
    }
    ctx = _build_guard_context("It's arriving Dec 2.", state)
    assert "Agent: Arriving Dec 2." in ctx
    assert "results_from_earlier_turns" in ctx and "2026-12-02" in ctx
    assert "12 months" in ctx


def test_reply_step_and_guard_see_todays_date():
    from datetime import datetime, timezone
    from backend.agents.order_context import today_line
    line = today_line()
    now = datetime.now(timezone.utc)
    assert line == f"Today's date: {now:%Y-%m-%d} ({now:%A})"
    state = {"earlier_context": [], "customer_context": {}, "messages": []}
    assert line in _build_context_section(state, with_earlier=True)
    assert line not in _build_context_section(state, with_orders=False)
    assert line in _build_guard_context("ok", state)
