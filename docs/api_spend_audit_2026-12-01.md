# API spend audit: 2026-11-24 to 2026-12-01

**Not checked against the Anthropic bill.** The Console (platform.claude.com/usage) needs a sign-in, so every figure here is reconstructed from local data:
- LangSmith traces: one root trace per agent turn, ai-support-agent project
- Run History: judge cost per run
- Measured per-call cost from `evals/eval_runs/{cls55_v1,haiku_guard_v1}/agent_usage.jsonl`

## Why the "$2–3 per run" figure was wrong

The `total_cost_usd` column in **Run History counts only the judges.** It leaves out the agent, the system under test, which runs 6–8 LLM calls for every message.

Measured on real runs:

| Per full suite run (~300 agent turns) | Guard on | Guard off |
|---|---|---|
| Agent (input guard, classifier, routing, reply, output guard, summary) | ~$7.00 | ~$4.00 |
| Judges + simulated customer (what Run History shows) | ~$2.00 | ~$2.00 |
| **Real total** | **~$9** | **~$6** |

So the real cost of one run is 3–4× what Run History shows.

## Where the agent's money goes, per message (all helper steps on Sonnet 4.6, replies on 5.5)

| Step | Avg input tokens | Cost per call | Share |
|---|---|---|---|
| Response (Sonnet 5.5) | 4,300 | $0.0105 | ~40% |
| Output guard | 2,900 | $0.0103 | ~40% |
| Routing (~30% of turns) | 1,300 | $0.0039 | ~5% |
| Classifier | 5,150 | $0.0024 (prompt cached) | ~10% |
| Escalation summary, input guard, redirect | — | <$0.002 | ~5% |

**Total: about $0.023 per message.** The output guard costs as much as writing the reply.

## By day

Times are UTC. Agent cost is estimated as turns × measured cost per turn ($0.0136 on the Haiku-guard run, ~$0.023 otherwise). Judge cost is from Run History, plus an estimate for `--cases` reruns, which Run History doesn't record.

| Day | Agent turns (LangSmith) | What ran | Est. cost |
|---|---|---|---|
| Mon 11-24 | 452 | eval_gaps_v1 (full), harness_fix_v1 | ~$13 |
| Tue 11-25 | 78 | UI testing | ~$2 |
| Wed 11-26 | 491 | exception_fix_v1, sonnet55_v1 (started) | ~$13 |
| Thu 11-27 | 699 | sonnet55_v1 (rest), ~10 targeted reruns (fixes, handoff ×3, earlier context, SC-006), release_s55_v1 (full) | ~$21 |
| Sat 11-29 | 271 | cls55_v1, first attempt (Mac slept → API/DNS errors → relaunched) | ~$7 |
| Sun 11-30 | 613 | cls55_v1 relaunch + reruns, haiku_guard_v1, reply_style_v1 (started) | ~$14 |
| Mon 12-01 | 162 | reply_style_v1 (finished) | ~$5 |
| **Week** | **2,766** | **6 full suite runs + partial runs and reruns** | **~$75–80** |

## What this means

- **Most of the spend is full-suite runs.** There were six this week, at roughly $9 each with the guard on, plus about 1,000 more agent turns from partial runs and reruns.
- **About $7 was wasted.** The cls55_v1 attempt on 11-29 was mostly redone after the Mac slept mid-run. Keep-awake is now requested for long runs.
- **Only this project uses this key on this machine.** No other local `.env` has it, and the notetaking app has no Anthropic key.
- **If your top-ups were well above ~$80 for the week, something outside these traces is using the key.** That could be another machine, a deployed copy, or a leaked key. The Console's usage page, grouped by API key, would show it.

## Cheaper ways to iterate (not applied)

- **Run only the affected sheets while iterating.** A full suite is ~$9, while one sheet is ~$0.50–2.
- **Use `--output-guard off` for iteration runs**, as eval-logging.md already allows. That saves ~$3 per run. Keep the guard on for release runs.
- **Move the output guard to Haiku** (see `docs/model_experiments_2026-11-30.md`). That cuts ~40% of agent cost, but has quality trade-offs.
- **Record the agent's cost in Run History.** The telemetry now exists, so the recorded number could include it. This is an eval-runner change.
