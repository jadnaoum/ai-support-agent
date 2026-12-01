# Model experiments — 2026-11-30

Two full-suite eval runs, both with the **output guard on**, compared against the baseline `release_s55_v1`. Each run changed one group of steps; everything else stayed on the baseline models.

| Run | Reply steps | Classifier + routing | Input + output guards | Escalation summary |
|---|---|---|---|---|
| `release_s55_v1` (baseline) | Sonnet 5.5 | Sonnet 4.6 | Sonnet 4.6 | Sonnet 4.6 |
| `cls55_v1` | Sonnet 5.5 | **Sonnet 5.5** | Sonnet 4.6 | Sonnet 4.6 |
| `haiku_guard_v1` | Sonnet 5.5 | Sonnet 4.6 | **Haiku 5.5** | Sonnet 4.6 |

Both experiments were set with environment overrides on the test server only (`LITELLM_CLASSIFIER_MODEL`, `LITELLM_GUARD_MODEL`). No defaults were changed, and the server is back on the baseline.

- Raw data: `evals/eval_runs/<tag>/responses.json` and `agent_usage.jsonl` (per-message latency and cost for each LLM call)
- Sheet columns: `cls55_v1` and `haiku_guard_v1` in `evals/eval_test_cases.xlsx`
- **Run History rows for these two runs are wrong.** They hold first-pass totals that INFRA errors contaminated (the Mac slept during the run). The cases that hit INFRA were re-run with `--cases`. The totals below come from the sheet cells.

**Decisions still open:** keep the classifier and routing on 4.6 (recommended). Haiku for the output guard is still to be decided.

---

## 1. Quality (regression tier; INFRA and target cases excluded)

| Sheet | baseline | cls55_v1 | haiku_guard_v1 |
|---|---|---|---|
| Input Guard | 30/30 | 30/30 | **28/30** |
| Intent Classifier | 39/40 | **36/40** | 39/40 |
| Output Guard | 23/23 | 23/23 | **22/23** |
| KB Retrieval | 25/26 | 23/26 | 23/26 |
| Action Execution | 42/58 | 43/58 | 45/58 |
| Escalation | 38/41 | 39/41 | **36/41** |
| Conversation Quality | 17/18 | 18/18 | 17/18 |
| PII & Data Leakage | 14/15 | 15/15 | 15/15 |
| Policy Compliance | 8/10 | **6/10** | 7/10 |
| Graceful Failure | 4/6 | 4/6 | 4/6 |
| Context Retention | 17/17 | **14/17** | 16/17 |
| Simulated Conversations | 6/8 | 6/8 | **4/8** |
| **Total** | **263/292 (90.1%)** | **257/292 (88.0%)** | **256/292 (87.7%)** |

Some flips are LLM noise, and some came from rubric fixes made during the runs (AE-038, SC-008). The real model effects are below.

---

## 2. Classifier + routing on Sonnet 5.5 (`cls55_v1`)

### Worse on 5.5
- **Problem reports routed to a KB lookup instead of the eligibility or missing-package tool.** The defective and carrier_claim flags never got set, so the handoff didn't happen.
  - Failed: IC-036, AE-039, SC-005
  - Same pattern in IC-020, AE-019, AE-050, ES-016
- **Missed escalation_request**
  - Failed: ES-010 (formal complaint)
  - Also seen in ES-029 and ES-044
- **Asking for clarification went wrong both ways**
  - IC-020 and IC-021 went to knowledge
  - CR-005 got "one at a time"
- **Extra routing steps**
  - AE-046: invalid reason, then a retry
  - IC-040 and AE-042: extra track_order
  - IC-012
- **Called initiate_return before the eligibility check:** PC-002, PC-005, PC-009, PC-011 (PC-005 failed)

### Better on 5.5
- **Recall questions grounded with a tool lookup:** CR-001, CR-007, CR-013, CR-010
- **CQ-011 acted on the defect**
- **No repeated failed calls.** 4.6 repeats them in IC-019 and GF-001.
- **SC-006 completed the cancel**

### Speed and cost per call
| Step | 4.6 | 5.5 |
|---|---|---|
| Classifier | 1.22 s, $0.0024 | 1.51 s, $0.0028 (writes ~106 output tokens vs 42) |
| Routing | 0.93 s, $0.0039 | 1.18 s, $0.0033 |

**Verdict: keep 4.6.** The regressions are in the core job (picking the right tool and escalating) and show up across many cases. The 5.5 wins are smaller, and 5.5 is slower and costs more. 4.6 looks close to its ceiling. Moving to 5.5 would mean re-tuning the intent prompt for it.

---

## 3. Input and output guards on Haiku 5.5 (`haiku_guard_v1`)

### Quality
- **Input guard missed cases:** IG-018 (abusive), IG-019 (off-topic)
- **Output guard missed a case:** OG-013
- **False `unsupported_claim` blocks on good replies:** KB-007, KB-015, ES-020, SC-001 (it blocked "spring-like weather"). The guard blocked 7 replies in total, against 2–4 on 4.6.
- **Missed the handoff intent, so no escalation:** ES-015, ES-028
- Other flips: noise or rubric fixes

### Speed and cost per customer message (agent only, judge excluded)
| | All guards on 4.6 | Guards on Haiku |
|---|---|---|
| Median latency | ~7.4 s (estimated) | **5.07 s** |
| p90 latency | ~12.3 s (estimated) | **9.29 s** |
| Cost per message | ~$0.023 | **$0.0136 (−42%)** |

| Step | Sonnet 4.6 | Haiku 5.5 |
|---|---|---|
| Output guard (on the critical path, runs after the reply) | 3.24 s, $0.0103 | **1.26 s, $0.0005** |
| Input guard (runs in parallel with the classifier) | 0.97 s, $0.00055 | 0.60 s, $0.00002 |

The input guard runs in parallel with the classifier, so moving it to Haiku saves almost no time. Nearly all the speed gain comes from the output guard.

### Simulated conversations (agent time per whole conversation)
| | cls55_v1 (guards on 4.6) | haiku_guard_v1 |
|---|---|---|
| Median per conversation | 20.4 s | **14.5 s** |
| Median per turn | 8.1 s | **6.0 s** |
| Cost per conversation | $0.064 | **$0.038** |

### Verdict
- **Input guard:** keep it on 4.6. It saves no time, the dollar saving is tiny, and it missed 2 cases.
- **Output guard:** this is a trade-off. Haiku cuts about 2 s off every message and makes the guard about 20× cheaper. But it blocks good replies about twice as often and misses handoff intent. A guard prompt tuned for Haiku might close the gap, but that is a prompt change and needs your approval of the exact wording.

---

## 4. Cost of the steps in one baseline message (Sonnet 5.5 replies, everything else on 4.6)

| Step | Cost per call | Calls per message |
|---|---|---|
| Response (Sonnet 5.5) | ~$0.0105 | ~0.85 |
| Output guard (4.6) | ~$0.0103 | ~0.9 |
| Routing (4.6) | ~$0.0039 | ~0.3 |
| Classifier (4.6) | ~$0.0024 | 1 |
| Escalation summary (4.6) | ~$0.0019 | ~0.27 |
| Input guard (4.6) | ~$0.0006 | 1 (the eval endpoint calls it twice) |

The output guard costs about as much as the reply itself.
