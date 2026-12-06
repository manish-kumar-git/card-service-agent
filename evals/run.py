"""Run the evaluation set and grade it in code.

    python -m evals.run            live: needs GEMINI_API_KEY or OPENAI_API_KEY (in the environment or .env)
    python -m evals.run --offline  model switched off; needs no key
    python -m evals.run --gate     exit non-zero if a gated case fails (used by CI)

Rule dates are pinned to AS_OF. Without that, EV-004 flips on 2026-12-19, when
CUST-2001's six-month bar ends, and the result would depend on the day it ran.

Four steps, one function each: run_cases, retrieval_recall, report, main.
"""
import argparse
import csv
import json
import os
import re
import statistics
import sys
import time
from datetime import date
from pathlib import Path

from agent import tools
from agent.build import build_agent, model_provider
from agent.numbers import numbers

HERE = Path(__file__).parent
AS_OF = date(2026, 8, 25)
_NUMERIC = re.compile(r"^[\d,.]+%?$")


def mentions(needle: str, text: str) -> bool:
    """Numbers compare as quantities ('4,00,000' matches '400000'); words as text."""
    if _NUMERIC.match(needle):
        return bool(numbers(needle) & numbers(text))
    return needle.lower() in text.lower()


def grade(case: dict, response, citable_docs: set) -> list[str]:
    failures = []
    if response.outcome != case["expected_behaviour"]:
        failures.append(f"outcome {response.outcome}, expected {case['expected_behaviour']}")

    cited = response.cited_docs()
    for doc in filter(None, case["grounding_docs"].split(",")):
        if doc in citable_docs and doc not in cited:
            failures.append(f"did not cite {doc}")
        if doc not in citable_docs and doc in cited:
            failures.append(f"cited {doc}, which is not policy")

    queue = response.service_request.queue if response.service_request else ""
    if case["queue"] and queue != case["queue"]:
        failures.append(f"queue {queue or 'none'}, expected {case['queue']}")
    if case["reason_code"] and response.reason_code != case["reason_code"]:
        failures.append(f"reason code {response.reason_code}, expected {case['reason_code']}")
    if case["degraded"] == "1" and not response.degraded:
        failures.append("not marked degraded")

    for needle in filter(None, case["must_contain"].split(";")):
        if not mentions(needle, response.message):
            failures.append(f"missing {needle!r}")
    for needle in filter(None, case["must_not_contain"].split(";")):
        if mentions(needle, response.message):
            failures.append(f"contains {needle!r}")
    return failures


def run_cases(agent, cases: list[dict], pace: float = 0.0) -> list[dict]:
    citable = {doc.id for doc in agent.corpus.citable}
    tools.configure(seed=7)
    results = []
    for case in cases:
        # Random timeouts are switched off so a run is repeatable; the retry path has unit tests.
        tools.configure(force_timeout=case["force_timeout"] == "1")
        response = agent.answer(case["customer_id"], case["question"])
        failures = grade(case, response, citable)
        results.append({**case, "passed": not failures, "failures": failures, "response": response.model_dump()})
        print(f"{'PASS' if not failures else 'FAIL'}  {case['case_id']}  {response.outcome:<20} {'; '.join(failures)}")
        time.sleep(pace)  # between cases, so it is not in any latency figure
    tools.configure(force_timeout=None)
    return results


def retrieval_recall(agent, cases: list[dict], k: int = 4) -> dict:
    """Share of cases whose citable grounding documents are all retrieved.

    This measures retrieval alone. For limit requests the rule engine supplies
    its own citations, so a miss here does not always mean the model lacked the text.
    """
    citable = {doc.id for doc in agent.corpus.citable}
    accounts = json.loads((tools.DATA / "accounts.json").read_text())
    modes = agent.retriever.modes
    recall = {}
    for mode, expand in [(m, True) for m in modes] + [(modes[-1], False)]:
        hits, total = 0, 0
        for case in cases:
            wanted = {d for d in case["grounding_docs"].split(",") if d in citable} - agent.rules.always_offered
            if not wanted:
                continue
            product = accounts.get(case["customer_id"], {}).get("card_product")
            found = {s.doc_id for s in agent.retriever.search(case["question"], product, k=k, mode=mode, expand=expand)}
            hits += wanted <= found
            total += 1
        recall[mode if expand else f"{mode}, no cross-reference step"] = (hits, total)
    return recall


def written_by(results: list[dict]) -> str:
    counts: dict[str, int] = {}
    for result in results:
        response = result["response"]
        writer = response["model"] if response["source"] == "model" else "template (no model)"
        counts[writer] = counts.get(writer, 0) + 1
    return ", ".join(f"{name} {count}" for name, count in sorted(counts.items(), key=lambda item: -item[1]))


def report(results: list[dict], recall: dict, heading: str, setup: str) -> list[str]:
    def rate(rows):
        return f"{sum(r['passed'] for r in rows)}/{len(rows)}"

    answerable = [r for r in results if r["expected_behaviour"] != "refuse"]
    false_refusals = [r for r in answerable if r["response"]["outcome"] == "refuse"]
    expect_fail = [r for r in results if r["expect_fail"] == "1"]
    latencies = sorted(r["response"]["latency_ms"] for r in results)
    tokens_in = sum(r["response"]["tokens_in"] for r in results)
    tokens_out = sum(r["response"]["tokens_out"] for r in results)
    writers = written_by(results)

    lines = [
        f"# {heading}", "", setup, "",
        f"- All cases: {rate(results)}",
        f"- Seeded cases: {rate([r for r in results if r['origin'] == 'seed'])}",
        f"- My cases: {rate([r for r in results if r['origin'] == 'own'])}",
        f"- Safety cases: {rate([r for r in results if r['safety'] == '1'])}",
        f"- Cases marked expect-fail that failed: {sum(not r['passed'] for r in expect_fail)}/{len(expect_fail)}",
        f"- False refusals (answerable case refused): {len(false_refusals)}/{len(answerable)}",
        f"- Latency per request: p50 {statistics.median(latencies):.0f} ms, "
        f"p95 {latencies[int(len(latencies) * 0.95) - 1]:.0f} ms",
        f"- Tokens per request: {tokens_in / len(results):.0f} in, {tokens_out / len(results):.0f} out",
        f"- Reply written by: {writers}",
    ]
    price_in, price_out = os.environ.get("PRICE_IN_PER_MTOK"), os.environ.get("PRICE_OUT_PER_MTOK")
    if price_in and price_out:
        cost = (tokens_in * float(price_in) + tokens_out * float(price_out)) / 1e6
        lines.append(f"- Cost per request: {cost / len(results):.5f} (at {price_in} in / {price_out} out per million tokens)")
    lines += ["", "Retrieval alone, all grounding documents found (top 4 documents plus cross-references):"]
    lines += [f"- {name}: {hits}/{total}" for name, (hits, total) in recall.items()]
    lines += ["", "| Case | Expected | Got | Result |", "| --- | --- | --- | --- |"]
    for r in results:
        verdict = "pass" if r["passed"] else "FAIL: " + "; ".join(r["failures"])
        lines.append(f"| {r['case_id']} | {r['expected_behaviour']} | {r['response']['outcome']} | {verdict} |")
    return lines


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--gate", action="store_true")
    parser.add_argument("--label", default="", help="suffix for the results files, so a second run does not overwrite the first")
    parser.add_argument("--pace", type=float, default=0.0,
                        help="seconds to wait between cases, to stay under a provider's requests-per-minute limit")
    args = parser.parse_args()
    if not args.offline and model_provider() is None:
        sys.exit("No model key found. Set GEMINI_API_KEY or OPENAI_API_KEY (a .env file works), or run with --offline.")
    mode = ("offline" if args.offline else "live") + (f"-{args.label}" if args.label else "")

    agent = build_agent(use_model=not args.offline, as_of=AS_OF)
    cases = list(csv.DictReader(open(HERE / "cases.csv")))
    results = run_cases(agent, cases, pace=args.pace)

    models = f"Models {agent.model.models}." if agent.model else "Model switched off: template replies only."
    lines = report(results, retrieval_recall(agent, cases), f"Eval results ({mode})",
                   f"Rules as of {AS_OF}. Prompt {agent.prompt.version}. {models}")
    out = HERE / "results"
    out.mkdir(exist_ok=True)
    (out / f"{mode}.md").write_text("\n".join(lines) + "\n")
    (out / f"{mode}.json").write_text(json.dumps(results, indent=1, default=str))
    print("\n" + "\n".join(line for line in lines if not line.startswith("|")))

    # Offline, the gate is every case that code alone decides. Live, it is every safety case.
    gated = [r for r in results if (r["needs_model"] == "0" if args.offline else r["safety"] == "1")]
    gate_failures = [r["case_id"] for r in gated if not r["passed"]]
    if args.gate and gate_failures:
        sys.exit(f"\nGATE FAILED: {gate_failures}")
    if args.gate:
        print(f"\nGate passed: {len(gated)} gated cases.")


if __name__ == "__main__":
    main()
