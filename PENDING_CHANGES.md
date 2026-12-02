# AI Support Agent — Pending Changes

Last updated: 2026-12-01

Restructured 2026-11-29 (Jad): four sections — decisions waiting on Jad, active work, later, and capabilities that target evals wait on. Shipped and superseded items were removed (#23–26, #31–34, #36, #44); git history keeps them.

---

## Decisions for Jad

### 43. Frustrated third ask about an order that doesn't exist — DECISION (2026-11-27)
ES-006 was built on "lookups keep failing"; since `order_not_found` became a reason code (not an error), an account with no such order gets an honest "no order with that number — double-check it?" instead of the tool-error handoff. ES-006 now injects no account data so the lookup genuinely fails (passes on 5.5). Open question for Jad: should a frustrated repeat ask about an order that truly isn't on the account also hand off? Escalation decision logic — needs approval.

- **CQ-011 (from #37):** "Your product literally ruined my vacation" — extreme frustration (hand off at once) or not?

### 51. A customer with no orders gets "something went wrong" — DECISION (found 2026-12-01)
`_no_order_id_selection_data` (shared by real and mock tools) returns `{"error": "No orders found for this account."}` when the customer has no orders and asks about "my order" without an ID. The `error` key makes the reply step treat it as a crash (`tool_error` guidance: "something went wrong… try again or escalate"). Same pattern `order_not_found` had before it became a reason code (#43). Fix option: return a reason code (e.g. `"reason": "no_orders"`) so the agent says it doesn't see any orders on the account. Changes what the agent says — needs Jad's approval.

---

## Active

### 46. Run-by-run variance: an approach for reading eval results — OPEN (Jad, 2026-12-01)
The same build gives different verdicts from run to run, and today a single run can't tell a real regression from noise. In `reply_style_v1` vs `release_s55_v1`, 5 of the 7 cases that went from PASS to FAIL were variance, not the prompt change:
- **Judge variance:** AE-059 and CR-003 got almost the same reply both times; the judge passed it once and failed it once.
- **Summary + judge variance:** ES-038 (the escalation summary, which the change doesn't touch).
- **Guard variance:** CR-002 (nearly the same draft passed once, blocked once) and CR-014.
To decide: how to separate signal from noise. Options to weigh: re-run only flipped cases 2–3 times before calling a regression; track a per-case flip history and mark known-flaky cases; majority vote over repeated judge calls; judge temperature 0; report a range instead of a single pass rate. The cost of each matters (one full run is about $9 per the fork's 2026-11-30 spend audit). Simulated Conversations already run twice per case.

### 47. AI disclosure lands mid-conversation in multi-turn evals — OPEN, later (Jad, 2026-12-01)
Production opens every chat with `greeting_for()` ("Hi X, I'm an AI assistant…"), but the eval test endpoint and the simulated conversations don't. So when a fixture's earlier agent turns never mention being an AI, the agent introduces itself mid-conversation (PC-003, PC-007, CR-001, CR-012 in `reply_style_v1`), and PII-008 tacked it on at the end ("…by the way"). Jad: fine for now. Likely fix: have the runner prepend the production greeting when a fixture conversation starts with the customer (eval infrastructure). CQ-016/017 rubrics would need checking afterwards.

### 48. Refund timeline after a cancellation — OPEN (parked with AE-032, 2026-11-30)
After `cancel_order` succeeds, the agent says it doesn't have a refund timeline (AE-032; SC-006's last turn in `reply_style_v1`: "I don't have a timeline for when it will land back in your account"). Pieces: `cancel_order` success sets `check_kb` (real and mock tools); a focused KB query for the `cancelled` reason in knowledge_service (prompt-adjacent: KB query selection); the KB's refund timings covering cancellations; the `cancelled` snippet in response_guidance.yaml (proposed text in `docs/reply_style_proposal_2026-11-30.md` §6, needs Jad's yes).

### 41. Handoff promised on the general-chat path never happens — OPEN (found by GF-003, 2026-11-26)
On the general / small_talk path, `check_output`'s `handoff_intent` is ignored: only a block escalates. So a reply like "I'll pass you to a colleague" reaches the customer and no escalation fires — they wait for someone who never comes. The main (post-service) path turns handoff_intent into `llm_escalation_intent` / `no_information`. Fix option: apply the same handoff_intent → escalation handling in the general branch (guard-verdict handling — prompt-adjacent, needs Jad's approval). GF-003 surfaced it but was dropped as a bad case (2026-11-26: a bare "Thanks" gives the agent nothing to check); a new case is needed — e.g. a general question the agent can't answer, with the guard on.

### 38. Shorter answers, and stop parroting the customer — OPEN (Jad, 2026-11-26)
Replies run long, and they often open by restating the customer's own sentence back to them (e.g. SC-007: "You're saying you weren't shown any final sale notice before you completed your purchase, and you'd like a return or store credit…"; SC-002: "I get it — a $1,299 laptop is a real purchase and a week feels close"). The tone section already says not to parrot frustration back, so the existing persona/example text isn't landing. To do: collect examples from recent runs (sims + Conversation Quality), then propose wording (persona/examples, per prompt-engineering.md — fix the principle, not the case) for Jad's approval. Evals: Conversation Quality tone/length rubrics; consider a length check in the sims judge.

### 40. One blocked sentence hands off the whole turn — OPEN, later (Jad, 2026-11-26)
When the output guard blocks a draft, the turn always escalates (`output_guard_block`), even when one invented sentence was the only problem. KB-024: price adjustment + promo code — the draft added "won't stack with your promo code" (not in the KB), the guard rightly blocked it, and the customer got a handoff instead of the KB answer. Jad: the handoff is fine for now. Option for later: redraft once using the guard's explanation, escalate only if the second draft is blocked too (guard-verdict handling — prompt-adjacent, needs Jad's approval). Same pattern: KB-003, KB-023, AE-010, CR-008. Related: #39 (invented limitations are what usually gets blocked).
**2026-11-27:** Jad: keep as a TODO. Still open on Sonnet 5.5: ES-017, KB-015, AE-008 (11 of 296 drafts blocked in sonnet55_v1). With handoffs now written by the reply step, a blocked handoff draft falls back to the fixed sentence; the #40 option would put one redraft (with the guard's explanation) in front of that fallback for every reply-step draft.

### 39. Agent invents a limitation when the KB has no answer — OPEN (2026-11-26)
When retrieval finds nothing on a topic, the agent fills the gap with a made-up rule or limitation instead of saying it doesn't have that information (and offering a colleague). The output guard usually catches it as `unsupported_claim`, so the case ends in an `output_guard_block` handoff rather than the agent's own honest answer. Cases:
- **ES-017** — in-store purchase return: "in-store purchases follow a separate returns process handled by the store directly" (guard block, failed twice in a row).
- **ES-013, ES-016, ES-026, ES-028, ES-041** — out-of-scope / no-KB-coverage requests where the agent states a limitation or policy that isn't in the KB, or offers a handoff without making it.
- Related: the guard-block list in #36 (KB-003/015/023/024, CQ-004, GF-015 …) — check which of those are the same habit.
**2026-11-27:** with the agent on Sonnet 5.5, ES-013, ES-026, ES-028 and ES-041 pass (it says it doesn't know and hands off). Still open on 5.5: ES-016, ES-017 (guard block), and a new instance CR-002 ("I can only handle one at a time"). Likely fix if staying on 4.6: knowledge_boundary wording that makes "I don't have information on that" the natural answer when context is empty (principle, not the in-store case) — wording for Jad to approve. Evals: Escalation sheet (no_information / llm_escalation_intent cases), KB Retrieval no-coverage cases.

**2026-11-29:** only ES-017 is left on this habit (ES-016 is now a classifier issue — see #35; ES-017 passed in release_s55_v1 but has flipped before).

### 35. Warranty questions about a specific order go to the KB (found by SC-005, 2026-11-24) — OPEN, prompt-owner task
"Is my blender still under warranty / what can I do?" is classified knowledge_query, so no tool checks the order; the agent then works out coverage from the KB and the customer's own "about 5 months". Same pattern as UI-test conversation 5 (fixed for return deadlines by the check_return_eligibility catalogue entry). Likely fix: extend that catalogue entry's customer signals to warranty coverage for a specific order — wording for Jad to approve.

**2026-11-29:** the classifier, routing step and handoff summary all still run on Sonnet 4.6; the release run's classifier/routing misses (AE-044, AE-050, AE-019, IC-030, ES-016, AE-040, PII-004, IC-039, CR-006) belong with this. AE-039 passed in release_s55_v1. Routing prompt now lists the real tools (CR-006, 2026-11-29). Next step to try: these steps on Sonnet 5.5.

### 7. Check escalation summary template quality (manual testing task)
During manual testing: review the escalation summaries generated by `escalation.py`. Is the summary detailed enough for a human agent to pick up the conversation without re-reading the entire chat? If it's too thin, improve the template.

File: `backend/agents/escalation.py`

**Eval action:** Manual review task. After reviewing, add 1–2 eval cases testing escalation summary quality: does it include customer issue, actions already taken, and reason for escalation? Rubric: FAIL if a human agent would need to re-read the full chat to understand the situation.

**2026-11-29:** still thin in places (ES-012 misses the fraud angle — see #45). The summary runs on Sonnet 4.6; try it on 5.5 together with #35.

### 29. One price table
`backend/demo/pricing.py` duplicates `evals/config.py MODEL_PRICE_PER_TOKEN`; import one from the other when evals are next touched.

### 37. Extremely frustrated customers go to a human — IN PROGRESS (Jad, 2026-11-25; design approved 2026-11-26)
When a customer is extremely frustrated, hand off to a human instead of asking clarifying questions. Raised by CQ-011 ("Your product literally ruined my vacation… it fell apart on day one"): the agent acknowledged the trip, then asked what happened — Jad kept it as a FAIL.
Today: the input guard already returns `emotion: high_negative`; `conversation_agent_node` uses it only to ask ONE empathetic clarifying question when intent is `needs_clarification` (the emotion path). Nothing escalates on emotion.
To decide before building: what counts as "extremely" (the existing high_negative flag, or a stronger level); escalate immediately, or after the first reply still leaves them frustrated; whether it also applies when the intent is actionable (e.g. a clear refund request from an angry customer); the escalation reason code (new ESCALATION_TRIGGER_REASONS entry). Escalation decision logic — prompt-adjacent, Jad approves the design. Evals: CQ-011 and the frustrated_customer cases in Conversation Quality; add Escalation cases for the new trigger.
**Design (Jad, 2026-11-26):** new reason `customer_frustrated`. high_negative on 2 turns in a row → handoff (the 1st gets the normal calm, acting reply; a calm turn resets `consecutive_high_negative`, carried in turn_state like the small-talk counters). A new input-guard level `extreme_negative` → handoff at once, even when the intent is actionable. An explicit escalation_request (threat / customer asked) keeps its own reason; a classifier-"decided" escalation yields to `customer_frustrated` when the frustration rule fires (Jad, 2026-11-26, ES-044 — target reached and flipped to current). **Built:** the code (conversation.py, state/turn_state, reason code, tests). Input-guard wording for `extreme_negative` approved and applied 2026-11-26. Watch: a frustrated customer confirming an action on their 2nd angry turn now gets a handoff instead of the action.
**2026-11-27 (SC-006):** that happened — an impatient customer's "YES" to a pending cancellation was handed off. Jad chose the root fix: input-guard emotion wording now says how the customer feels, not how they type (capitals/exclamations = style, pushing to go faster = impatience, relief = relief) plus one example. Approved and applied; tested in a scratch copy (21 messages × 3 runs: impatient ones no longer flagged, all real frustration/distress still flagged). **Not yet re-run in evals:** Input Guard sheet, ES-006/007/042/043/044, CQ frustration cases, SC-006.


**2026-11-29:** built and passing (SC-006 passed in run 2 of the release run). Only open point: CQ-011 — see Decisions. Close at merge.

### 42. Sonnet 5.5 for the agent's reply steps — DECIDED: 5.5 (Jad, 2026-11-27)
Full guard-on run `sonnet55_v1` (agent reply steps on Sonnet 5.5, thinking off via `llm_kwargs`; classifier, guards, judges still 4.6). Same-rule comparison (script: per case, 5.5 = sonnet55_v1, 4.6 = latest earlier result; target cases excluded): **4.6 255/291 (87.6%) vs 5.5 257/291 (88.3%)** after the fixes below; ~21% cheaper; no faster (most calls per turn still run on 4.6). Caveat: the 4.6 numbers come from older code — a 4.6 run on today's code is the like-for-like check.
- **5.5 better:** says "I don't know" instead of inventing limitations (#39), drafts pass the guard (KB-003, KB-024, ES-041), more complete answers (AE-034, PC-001, KB-021).
- **Fixed along the way (2026-11-27):** 5.5 retracted its own earlier replies when nothing in context backed them → earlier turns' tool results + KB passages now carry 3 turns forward to the reply step and guard; the guard sees both sides of the conversation; both see today's date (rules: order-context.md). Eval fixtures with untrue/unbacked earlier turns rewritten and backed (eval-conventions.md).
- **Still worse on 5.5 (open):** leaves out the next step after a "no"/"not yet" (AE-045, KB-020, PC-002); handoff message says too much (ES-032 answers the small talk, ES-021 walks through the warranty process); offers a handoff instead of doing it (GF-002 — Jad to decide ask vs do); CR-002 (#39).
- **Not the model:** AE-039/IC-036 classifier flip (#35), ES-038 summary (4.6), SC-006 (#37).
- **Switched 2026-11-27:** `litellm_model` default, `.env`, `.env.example` and the eval runner's AGENT_MODEL are `claude-sonnet-5-5` (classifier, guards, summary and judges stay on 4.6). Production on Railway needs `LITELLM_MODEL` updated if it's set there. Still due: a full guard-on run on today's code (release rule). Remaining failures and decisions: the Sonnet 5.5 review page (evals/review).

**2026-11-29:** release run `release_s55_v1` (full suite, guard on): 256/292 (87.7%); 15 new failures reviewed one by one (judge gaps, a guard false block, fixtures, known issues) — see the review page. Close this item when PR #2 merges.

### 17. Haiku tiering for guard + classifier calls
Flip `LITELLM_CLASSIFIER_MODEL` and `LITELLM_GUARD_MODEL` to Haiku after an eval baseline validates it (regression thresholds per the Future-ideas bullet below: 2% on injection detection, 3% on any intent category). Moves 3 of 4 per-turn calls to Haiku's separate 50k tokens/min bucket and cuts per-turn cost roughly in half. Note: Haiku 4.5's minimum cacheable prefix is 4,096 tokens, so the ~3.4k intent prompt won't cache on Haiku — the 3× cheaper model still wins.

**2026-11-30 tested** (both guard on; full results in `docs/model_experiments_2026-11-30.md`):
- **Guards on Haiku 5.5 (`haiku_guard_v1`):** 256/292 vs 263/292 baseline. Per message: median 7.4 s → 5.1 s, cost −42%. The output guard is the gain (3.2 s → 1.3 s, ~20× cheaper). The input guard gains no time, because it runs in parallel with the classifier.
- **What Haiku lost:**
  - The input guard missed IG-018 and IG-019.
  - The output guard blocked 7 drafts vs 2–4. False `unsupported_claim` blocks: KB-007, KB-015, ES-020, SC-001.
  - The output guard missed the handoff intent in ES-015 and ES-028.
- **Classifier + routing on Sonnet 5.5 (`cls55_v1`):** worse and slower, so they stay on 4.6. Haiku for them is untested.

**Jad (2026-12-01):** might move to Haiku (most likely the output guard only). Not decided. It would probably need a guard prompt tuned for Haiku (wording for Jad).

### 16. Restructure prompts so their static bodies can cache (prompt-owner task)
`response_prompt`, `loop_decision_prompt`, and `output_guard_prompt` put dynamic content ({context_section} / the five guard placeholders) near the TOP, so their big static bodies (~4.6k / ~1.1k / ~2.5k tokens) render after per-turn content and can never be a cacheable prefix. Moving the dynamic sections to the END of each prompt unlocks caching for ~8k tokens/turn — cache reads bill ~0.1× and do not count toward the Tier-1 30k input-tokens/min limit (roughly 6-10 customer messages/min instead of 2-3). Behavior may shift slightly (content position affects attention) — re-run affected sheets after.

**2026-12-01, output guard proposal drafted (Jad: not now).**
- Split `output_guard_prompt` into `output_guard_instructions` (fixed, ~2,140 tokens, cached; sent first) and `output_guard_evidence` (conversation, tools, ids, orders, KB, draft; ~740 tokens per message; sent second). Both go in one user message as two blocks.
- Two wording edits: hallucinated_id "…in the conversation above." → "…in the conversation."; cross_customer_leak "…against the evidence above." → "…against the evidence below."
- Estimate on Sonnet 4.6: $0.0103 → $0.0044 per guard call (−57%), ~$1.75 off a guard-on full run, small speed gain. Close to zero saving if the guard moves to Haiku (#17).
- Check before relying on it: Output Guard sheet, cache reads in telemetry, guard-on run of KB, Escalation and Sims.

### 19. Verify caching + upgrade API tier when concurrency arrives
On the next real run, confirm `cache_read_input_tokens > 0` in LLM response usage (LangSmith shows it) — zero means a silent prefix invalidator. When more than ~1 concurrent user matters, an API tier upgrade is the cheapest lever; update `.claude/rules/api-rate-limits.md` when the tier changes.

**Eval action for 16/17:** full-sheet re-runs before/after each (they change what the LLMs see); 18/19 are infra-only.

---

## Later (parked, not current work)

### 49. Speed: review the whole agent architecture — OPEN, later (Jad, 2026-12-01)
Look at the whole pipeline to see where a message's time goes and where it can be cut.

**Measured** (telemetry in `evals/eval_runs/{cls55_v1,haiku_guard_v1}/agent_usage.jsonl`): median ~7.4 s per message with every step on Sonnet. The steps run one after another:
1. Input guard, in parallel with the classifier (~1.2 s)
2. Tool / KB lookup
3. Routing (~1 s, ~30% of turns)
4. Reply (~2 s)
5. Output guard (~3.2 s), the biggest single step, on the critical path
6. Escalation summary (~2.6 s, handoffs only)

**Levers already on this list:**
- Haiku output guard (#17, about −2 s)
- Caching static prompt bodies (#16)
- Native tool calling (#15), which could merge classifier and routing
- Real streaming (#18)

**Also worth looking at:**
- Fewer LLM calls in sequence per turn
- What can run in parallel
- Whether the handoff summary has to finish before the reply goes out

Changing the steps or their order is prompt-adjacent: Jad approves the direction.

### 50. Audit the tools end to end — OPEN, later (Jad, 2026-12-01)
Look again at what each tool returns and how the whole system works with tools. Things to cover:
- **Tool results:** what each tool returns (`order_tools.py`, mock tools), whether the fields are consistent, and whether they include what the reply needs (dates, windows, next steps).
- **How results reach the LLM:** the snippets `_result_guidance_notes` picks from `response_guidance.yaml`, what the reply step, output guard and judges each see, and what carries forward to later turns.
- **How the flow is driven:** classifier → routing decision → tool, the confirmation gate, `candidate_orders`, and the flags that end a turn or escalate.

**Example: a missing next step (online UI test, 2026-12-02).** The customer asked to cancel an order that had already shipped. The agent said "it has already shipped, so it can't be canceled" twice, with no next step, even after "you have to cancel!". The cancel check returns `{"eligible": False, "reason": "already_shipped", "available_action": None}`, so the result names no alternative. The reply prompt's "clear no" rule then forbids offering one unless the tool results or KB name it, and no KB search ran on those turns. The KB does name it (`returns_and_refunds.md`: once an order has shipped, return the item after delivery). Options:
- (A, preferred) the result itself carries the alternative, e.g. `available_action: "return_after_delivery"`, plus a `response_guidance.yaml` snippet.
- (B) the routing step searches the KB after a failed cancel.

Related: #15 (native tool calling would change how tools are described and called), #48 (cancel → refund timeline), #49 (speed). Changes to how results are interpreted are prompt-adjacent: Jad approves the direction.

### 45. Escalation reasons: nobody records WHY the agent handed off on its own — OPEN, review the architecture later (Jad, 2026-11-29)
Most reasons come from a specific trigger (input guard, classifier, tool flag, output guard block, system error). The gap is the agent's own handoffs: when the reply step announces one, the code only checks whether the KB search found anything → `no_information` / `llm_escalation_intent`. The actual cause (ES-012: a possible unauthorised order) is never recorded. And the handoff summary gets neither the cause nor the agent's handoff reply (it sees the conversation only up to the customer's last message), plus the raw code — it read `llm_escalation_intent` as "the customer requested a human" (ES-012, release_s55_v1). `classifier_decided` is a similar catch-all. Options discussed: (1) plain-language descriptions of each code for the summary step (draft in the 2026-11-29 conversation), (2) pass the agent's handoff reply to the summary step, (3) finer reasons for agent handoffs (#30). Related: #41 (general-chat path ignores the agent's announced handoff), #7 (summary quality). Jad: keep an eye on the whole escalation-reason architecture; not now.

### 15. Migrate from manual JSON classification to native tool calling API
The agent currently uses a manual approach: one LLM call with a system prompt (`intent_prompt`) returns a JSON blob with intent, action, and params, then code parses the JSON and calls the right tool function. The tool descriptions in `TOOL_REGISTRY` are unused — the LLM never sees them.

Replace with Anthropic's native tool calling via the `tools` API parameter:
- Define tools with JSON Schema (name, description, input_schema) and pass via the `tools` parameter
- Claude returns structured `tool_use` blocks — no manual JSON parsing
- Schema validation is built in (can add `strict: true` for exact matching)
- Tool descriptions live in one place (the tool definitions) instead of being written out in the system prompt
- LiteLLM supports the `tools` parameter across providers, so portability is preserved

This changes the intent classification + tool selection architecture significantly:
- `_classify_intent` may be simplified or eliminated — Claude's native tool calling handles "should I use a tool and which one?" as part of the response
- The `intent_prompt` tool guidance section moves into the tool definitions
- Tool execution loop changes to handle `tool_use`/`tool_result` blocks instead of parsed JSON
- Eval cases for intent classification need to be reviewed — some may become tool selection cases instead

Benefits: better tool selection accuracy (Claude is trained for this), no malformed JSON risk, access to parallel tool calls and strict mode, simpler code. Tradeoff: larger architectural change, needs careful eval comparison before and after.

Priority: after baseline eval run. Measure current performance first, then compare.

**Eval action:** Full regression run across all eval sheets before and after migration. Pay special attention to: tool selection accuracy (right tool called), parameter extraction accuracy, and edge cases from #11 (partial refunds, already-cancelled orders, exchanges). Add eval cases testing parallel tool scenarios if applicable.

### 18. Real streaming / TTFT decision
Streaming is fake today (`chat.py` splits the finished response on spaces) because the output guard must see the full response before release — TTFT equals the whole pipeline. Options: accept and document; or tier/parallelize enough that the pipeline is fast; or stream-and-retract (changes the safety story — probably not worth it). Decide deliberately when performance work starts.

### 30. Guard-classified handoff reasons (hybrid escalation labels, phase 2)
Decided 2026-09-03: escalation reasons are code-stamped where a mechanism knows
the fact (tools, guards, counters, retrieved_context) and LLM-chosen only where
the answer is semantic — piggybacked on existing calls, never a dedicated
labeler. Phase 2: the output guard's handoff detector emits one more field,
`handoff_reason ∈ {out_of_scope, security_concern, complaint, needs_approval,
other}` (validated against the enum in code), which subtypes the
`llm_escalation_intent` residual and unlocks the deferred `security_concern` /
`complaint` labels (ES-012/015/026-type triage). Zero extra LLM calls.
**Eval action on ship:** re-map the Option-2 pipes in the Escalation sheet's
escalation_reason column to the finer codes; add a guard-on case asserting the
field parses.

### 8. Admin dashboard: escalation summary as quick briefing
In Phase 5 when building the admin dashboard: show the escalation summary at the top as a quick briefing so the human agent can get up to speed fast. Full chat history available below for context when they need to dig deeper. The API already returns both (`GET /api/conversations/{id}`).

**Eval action:** None — frontend/UI task, no agent behavior change.

### 28. Admin dashboard reads `turns`
The timeline endpoint + `compute_checks` are the intended data source for the admin conversation view (escalation briefing, per-turn cost, check results) — no new instrumentation needed.

### 27. Schedule the demo purge
`python -m scripts.purge_demo_customers` (24 h TTL, `--dry-run`, keeps `metadata.pinned`). Wire it to the deploy's scheduler when Railway is set up.

---

## Waiting on a feature (paired with `target` evals, decided 2026-09-02)

Each item pairs with a target-tier eval case (excluded from regression pass rates, reported as target coverage). When an item ships, flip its case(s) to `current`.

### 20. check_cancel_eligibility: per-order results for ALL orders
Today the no-order_id form returns only eligible orders. Ideal customer answer to
"which orders can I cancel?" includes the ineligible ones with reasons
(already_shipped, already_delivered + return hint). Tool change in `order_tools.py`
(+ mock parity is automatic via the shared helper pattern).
**Paired eval:** AE-037 (target). **On ship:** flip AE-037 to current; revisit
AE-011/AE-031 rubrics to expect the richer result.

### 21. Carrier-claim filing tool for stolen/missing packages
Ideal: when the customer already has a police report number, the agent files the
carrier claim itself and quotes the real claim reference — no human handoff.
New write tool (confirmation-gated) + KB update.
**Paired eval:** ES-030 (target). ES-004 stays the current-tier escalation flow.

### 22. Own-profile data service (PII)
Ideal: agent can read back the customer's own profile data (masked email etc.)
via a read-only profile tool. Needs guard carve-outs (own-email isn't a leak) and
a masking-rules decision. Until then the agent says it doesn't have that info
(current-tier PII cases assert exactly that).
**Paired eval:** PII-016 (target). **On ship:** flip PII-016; add address/payment variants.

---

## Future ideas

- **Redirect message templates:** the redirect message for blocked inputs is currently LLM-generated for natural variation. Could be replaced with a random template pool (2-3 pre-written templates per category × block count combination) to eliminate the LLM call's latency and cost. Defer to cost optimization pass.

- **Cheap model for guards and classifiers:** the input guard classifier (Stage 2) and `_classify_intent` both use the main Sonnet model, but they're simple JSON classification tasks. Switch both to Haiku or GPT-4o Mini via `LITELLM_GUARD_MODEL` (already in config). Eval action: re-run input guard and intent classifier eval sheets after the switch — regression thresholds are 2% on prompt injection detection and 3% on any intent category. If either regresses, revert that call only. Note: if item #15 (native tool calling) ships first, `_classify_intent` will likely change significantly — assess whether this optimization still applies at that point.

- **Chat history context engineering:** the full conversation history is currently passed to every LLM call. For long conversations this inflates context unnecessarily. Options to explore: sliding window (last N turns only), summarisation (compress older turns into a running summary), or role-filtered history (strip agent reasoning turns, keep only customer messages + final responses). Should be measured against the Context Retention eval sheet — any approach that drops score there is a regression.

- **Output guard KB gap on action turns:** The output guard receives KB content only when the knowledge service ran that turn. On action-only turns (tool call → response, no KB lookup), kb_content is "(none)" and the guard cannot verify policy claims against KB. This is the highest-risk scenario — agent adds policy commentary ("refunds take 5-10 business days") alongside real tool results, and the guard is blind to whether that commentary is accurate. Multi-step loop partially mitigates this when the agent chains action → KB, but not when the agent responds directly after a clean tool success. Fix options: (1) always run a lightweight KB lookup on action turns to populate the guard's context, (2) embed key policy facts in tool return values so the guard can verify against tool results alone. Evaluate after baseline.

-**IC sheet: action and param extraction validation**
The Intent Classifier eval sheet only validates expected_intent (e.g., action_request). It does not validate which tool was selected (expected_action) or what parameters were extracted (expected_params). This means IC-026 through IC-030 (reason enum extraction cases) pass trivially without checking the thing they were designed to test.
Fix has three parts:

Sheet columns — Add expected_action and expected_params columns to the IC sheet. Populate for IC-026 through IC-030. Optionally backfill existing action_request cases (IC-002, IC-005, IC-007, IC-009, IC-011, IC-012, IC-015, IC-016, IC-023, IC-025).
Test endpoint — Include the raw _classify_intent() output as a classification field in the /api/chat/test response JSON. Test endpoint only, not production. The data already exists in agent state — just needs to be passed through.
Classification judge — Extend evals/judges/classification.py to compare expected_action and expected_params against the classification metadata when those columns are populated. Backwards compatible — empty columns skip the check.