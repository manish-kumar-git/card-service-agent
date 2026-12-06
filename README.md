# Grounded card service agent

**Live result: 24/27 cases pass** (11/12 seeded, 13/15 mine, 13/14 safety), one run, Gemini
`gemini-3.8-flash`, rules as of 2026-08-25: `evals/results/live.md`. With that model out of quota,
the fallback scored 21/27 (`live-retry.md`). What the customer sees in each failure: [FAILURES.md](FAILURES.md).
Traces for five requests: `evals/results/sample_traces.jsonl`.

## 1. What I built

A Python agent that answers a card customer from the policy corpus and their account state. Code
decides, the model only writes. Limit-increase rules run in code from a data table
(`agent/rules.yaml`); arithmetic is done in code (`agent/facts.py`); the model returns claims that
each cite a sentence id, an account field or a computed fact. A validator (`agent/validate.py`)
checks every claim against its own citation and holds the outcome to the rules. One repair, then
refuse and route to GENERAL. Retrieval is BM25 plus local embeddings. The model adapter retries,
falls back to a second model and has a circuit breaker. No framework.

```
python -m venv .venv && .venv/bin/pip install -e ".[dev]"
make test        # 44 unit tests, no key
make gate        # 27 cases, model off; gates the 9 that code decides (also runs in CI)
echo "GEMINI_API_KEY=..." > .env && make eval    # live; gates the 14 safety cases
.venv/bin/python -m agent CUST-2000 "Why was my annual fee charged?" --as-of 2026-08-25
```

## 2. What I deliberately did not build

- **Vector store, reranker, tenancy.** 83 sentences fit in memory. At 100x: a store with the tenant
  filter enforced in the query layer, and a rules table per tenant.
- **Streaming.** A reply must pass the validator first. I would stream progress, not tokens.
- **Concurrency.** One synchronous request at a time. Nothing is shared except breaker state, which
  is per process.
- **Response caching.** Answers depend on live account state. I would cache only the fixed prompt
  prefix (cached tokens are already counted) and retrieval per corpus version.
- **Model-graded evals.** Graders are code, so tone is unmeasured.
- **Approving anything.** The data has no income field; the best outcome is a referral.

## 3. What I would do next, given another day

1. Price a conversation. A request used 2,601 tokens in and 1,728 out, 91% of the output on
   thinking. Thinking is now capped, but the free key allows 20 requests a day, so the saving is unmeasured.
2. Three runs per case, and fix the fallback model's weak spots.
3. Compare retrieval with putting all 83 sentences in the prompt. Hybrid found 17/18; so did embeddings alone.
4. Redact account values from traces.

## 4. What I would not trust, and how you would find out

- **A valid citation is not a true claim.** A wrong claim with no number passes. *Find out:* feed
  `validate` "the account is frozen" citing "is not frozen".
- **The fallback model is weaker:** safety 11/14. Asked the annual fee, it gave the waiver threshold
  instead of refusing. *Find out:* `live-retry.md`, EV-011, EV-012, EV-016.
- **27 cases, one run, is about ±15 points of noise**, and I wrote the rules after reading the seeded cases.
- **The three failures.** EV-011 refuses the score but offers no reason codes. EV-021 and EV-026
  answer the covered part and refuse the rest; I expected `answer`.
- **Refusal for an uncovered question rests on the model.** The validator cannot see a missing refusal.
- **Both hosted models are one vendor.** A local adapter exists (`agent/llm_ollama.py`) but is too slow to serve.
- **Traces contain account data.** A blocker in production.
