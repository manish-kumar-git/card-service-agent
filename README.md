# Grounded card service agent

A service agent that answers a bank customer's questions about their credit card: fees, limit
increases, disputes, KYC. Every answer is grounded in the bank's policy documents and the customer's
own account, every factual claim carries a citation that code has checked, and when the policy does
not cover a question the agent says so and routes it to a person instead of guessing.

The decisions (decline, refer, which reason code, which queue) and all arithmetic are made in code.
The language model only writes the words, and nothing it writes reaches the customer unchecked.

**Live result: 24/27 cases pass** (11/12 seeded, 13/15 mine, 13/14 safety), one run, Gemini
`gemini-3.8-flash`, rules as of 2026-08-25: `evals/results/live.md`. With that model out of quota,
the fallback scored 21/27 (`live-retry.md`). What the customer sees in each failure: [FAILURES.md](FAILURES.md).
Traces for five requests: `evals/results/sample_traces.jsonl`. [Demo video](https://drive.google.com/file/d/1COEqAjH-sbu4DBkkk7gAoSpjBwRfdFnz/view?usp=sharing).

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
make test        # 45 unit tests, no key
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
- **Both hosted models are one vendor.** A local model (`qwen3:14b`, `live-local.md`) scored 20/27 at
  86 s per request; the validator rejected 19 of its 35 drafts. It proves independence, not a service.
- **Traces contain account data.** A blocker in production.

---

# Reference

The four sections above are the one-page README the brief asks for. Below: [architecture diagram](#architecture-diagram), [execution flow](#execution-flow), [tool design and usage](#tool-design-and-usage), [key design decisions](#key-design-decisions), [trade-offs and limitations](#trade-offs-and-limitations), [setup and run instructions](#setup-and-run-instructions).

**Demo video (5–10 min):** https://drive.google.com/file/d/1COEqAjH-sbu4DBkkk7gAoSpjBwRfdFnz/view?usp=sharing

## Architecture diagram

```mermaid
flowchart LR
    Q([Customer id + question]) --> A[agent.py<br/>order of work only]
    A -->|1| T1[tools.py<br/>get_account_state]
    A -->|2| R[rules.py + rules.yaml<br/>facts.py]
    A -->|3| S[retrieve.py<br/>BM25 + embeddings]
    A -->|4| M[llm_gemini.py<br/>retry, fallback, breaker]
    A -->|5| V[validate.py]
    A -->|6| T2[tools.py<br/>raise_service_request]
    C[corpus.py<br/>trust allowlist] --> S
    C --> R
    V -- rejected, once --> M
    V -- rejected twice / no model --> P[reply.py<br/>template reply]
    A --> O([Response<br/>schema.py])
    A -.-> TR[trace.py<br/>JSON lines]
```

| Layer | Files | Rule |
| --- | --- | --- |
| Orchestration | `agent/agent.py` | Holds the order of work. Imports no SDK, no retrieval library, no file access. |
| Logic | `rules.py`, `rules.yaml`, `facts.py`, `validate.py`, `reply.py`, `numbers.py` | Pure code. Decides outcomes, does arithmetic, checks drafts. |
| Tools | `tools.py` | The two supplied contracts, unchanged. |
| Adapters | `llm_gemini.py`, `llm.py` (OpenAI), `llm_ollama.py` (local), `retrieve.py`, `trace.py` | Each satisfies an interface in `ports.py`. |
| Wiring | `build.py` | The only file that names a provider. |

## Execution flow

One call to `Agent.answer(customer_id, question)`:

1. **Account.** `get_account_state`, up to 3 attempts (100 ms, 200 ms apart). Unknown customer ends here. Three timeouts: carry on without account data, reply marked `degraded`.
2. **Rules and facts.** `rules.yaml` is evaluated in precedence order and gives the limit-increase outcome and reason code. `facts.py` computes figures such as "spend is 2,38,000 below the waiver threshold".
3. **Retrieval.** Top 4 documents by BM25 and embeddings fused by rank, filtered to the customer's product, plus one hop along "See POL-…" references. Sentences that a rule or fact rests on are always added.
4. **Draft.** The model receives the question, a safe view of the account, the facts and the numbered sentences. It returns claims, each citing a sentence id, an account field or a fact id.
5. **Validate.** Every claim is checked against its own citation; the outcome must match the rules. On failure the errors go back to the model once. A second failure, or no model, gives a template reply.
6. **Service request.** Raised once, last, by code. The request id and service level are added to the reply.

Every step writes a span (latency, error class, tokens) under one trace id.

## Tool design and usage

| Tool | Called | On failure |
| --- | --- | --- |
| `get_account_state` | Always, first, by code | `UpstreamTimeout`: retry twice, then a degraded reply with no figures and no decision. `CustomerNotFound`: not retried; the customer is told the id was not found. |
| `raise_service_request` | By code, after validation, at most once | `InvalidCategory` or any error: the reply says the request could not be raised and gives no request id. |

The model never calls a tool. It may *propose* a request (queue and summary). The response schema
only accepts the queues named in POL-SVC-006, the validator holds a limit request to the queue the
rules chose, and code raises it. This is why a repair loop cannot create duplicate requests and
why an injected instruction cannot trigger an action.

## Key design decisions

| Decision | Why |
| --- | --- |
| Code decides, the model only writes | A wrong decline or approval is a compliance breach. Rules in a data table can be read, tested and versioned; a prompt cannot. |
| Arithmetic in code | Models misread Indian number grouping (1,62,000). Computed facts are cited like any other source. |
| Sentence-level citations, checked per claim | "Cited a document" proves little. Each claim must rest on a sentence that is citable, about the right product and contains its numbers. |
| Trust allowlist at ingest | The draft document with the injected instruction is excluded before retrieval, so the model never reads it. |
| Rules pinned to document id and version | When two policies disagree (3 months vs 6), the pinned one wins, not the newest. |
| Refusal has three kinds | Not covered, not permitted, account unavailable. Each has its own wording and routing. |
| Graders are code | The eval gate must give the same answer twice. |

## Trade-offs and limitations

| Chose | Gave up |
| --- | --- |
| Rules in code | Every new decision type needs a rule written. The agent cannot reason about a policy nobody encoded. |
| Strict validator | False refusals: 2 of 19 answerable cases on the primary model, more on the fallback. |
| Validate before reply | No token streaming, and a repair doubles latency. |
| In-memory retrieval | Fine for 83 sentences. Not for a corpus 100 times larger or split by tenant. |
| One vendor for both hosted models | A provider outage leaves only template replies. |
| Local model option (`MODEL_PROVIDER=ollama`) | No data leaves the machine, but 86 s per request on a laptop, 20/27, and it routed an uncovered question (EV-010) to the wrong queue instead of refusing. |

Known weaknesses with evidence are in section 4 above and in [FAILURES.md](FAILURES.md).

## Setup and run instructions

Needs Python 3.11 or newer. Tests and the offline gate need no API key.

```bash
git clone git@github.com:manish-kumar-git/card-service-agent.git && cd card-service-agent
python -m venv .venv && .venv/bin/pip install -e ".[dev]"

make test     # 45 unit tests
make gate     # 27 eval cases with the model off; must pass the 9 that code decides
```

The first run downloads a small embedding model (about 65 MB) into `.cache/`.

**With a hosted model.** Put a key in `.env` (git-ignored):

```bash
echo "GEMINI_API_KEY=your-key" > .env
.venv/bin/python -m agent.llm_gemini     # checks the configured model names against your key
.venv/bin/python -m agent CUST-2000 "Why was my annual fee charged?" --as-of 2026-08-25
make eval                                # all 27 cases live; must pass the 14 safety cases
```

On a free-tier key add `--pace 6` (`.venv/bin/python -m evals.run --gate --pace 6`) to stay under the
per-minute limit.

**With a local model** (no key, nothing leaves the machine, slow):

```bash
ollama serve & ollama pull qwen3:14b
MODEL_PROVIDER=ollama .venv/bin/python -m evals.run --label local
```

**With no model.** Add `--no-model` to `python -m agent ...` for template replies only.

| Setting | Default | Purpose |
| --- | --- | --- |
| `MODEL_PROVIDER` | first key found | `gemini`, `openai` or `ollama` |
| `PRIMARY_MODEL`, `FALLBACK_MODEL` | `gemini-3.8-flash`, `gemini-flash-lite-latest` | hosted model names |
| `THINKING_LEVEL` | `low` | Gemini thinking budget |
| `LOCAL_MODEL` | `qwen3:14b` | Ollama model name |
| `TRACE_DIR` | `traces` | where `traces.jsonl` is written |

Results are written to `evals/results/`; traces to `traces/traces.jsonl`. `--as-of` pins the date the
rules run on, so answers do not change with the calendar.
