"""Offline tests. No API key and no network: the model is a scripted fake and retrieval is BM25 only."""
from datetime import date

import pytest

from agent import tools
from agent.build import build_agent
from agent.corpus import Corpus
from agent.ports import ModelUnavailable
from agent.numbers import format_inr, numbers
from agent.rules import Rules, add_months
from agent.schema import Cite, Claim, Draft, RequestProposal
from agent.validate import Context, safe_view, validate

AS_OF = date(2026, 8, 25)


class FakeModel:
    """Returns the scripted drafts in order; raises if a script entry is an exception."""

    def __init__(self, *script):
        self.script = list(script)
        self.calls = 0

    def draft(self, system, user, tracer):
        self.calls += 1
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item, "fake-model"


def draft(outcome="answer", claims=(), intent="information", reason_code=None, request=None,
          refusal_kind=None, uncovered_topic=None):
    return Draft(intent=intent, outcome=outcome, claims=list(claims), reason_code=reason_code,
                 request=request, refusal_kind=refusal_kind, uncovered_topic=uncovered_topic)


def claim(text, *cites):
    return Claim(text=text, cites=[Cite(kind=kind, ref=ref) for kind, ref in cites])


@pytest.fixture(autouse=True)
def fast_reliable_tools(tmp_path, monkeypatch):
    monkeypatch.setenv("TRACE_DIR", str(tmp_path))
    tools.configure(seed=1, latency_s=0, force_timeout=False)
    yield
    tools.configure(latency_s=0.4, force_timeout=None)


def make_agent(model=None):
    return build_agent(use_model=False, model=model, as_of=AS_OF, embed=None, sleep=lambda seconds: None)


@pytest.fixture(scope="module")
def corpus():
    return Corpus()


def context_for(customer_id, corpus):
    account = tools.get_account_state(customer_id)
    rules = Rules(corpus)
    return Context(account=safe_view(account), sentences=dict(corpus.sentences), facts={},
                   verdict=rules.evaluate(account, AS_OF), vulnerable=account["vulnerable_flag"],
                   superseded=rules.superseded)


# ---- tools ------------------------------------------------------------------

def test_unknown_customer_raises():
    with pytest.raises(tools.CustomerNotFound):
        tools.get_account_state("CUST-9999")


def test_unrecognised_category_is_rejected():
    with pytest.raises(tools.InvalidCategory):
        tools.raise_service_request("CUST-2000", "LIMITS", "x")


def test_timeout_rate_is_about_one_in_twelve():
    tools.configure(seed=42, force_timeout=None)
    timeouts = 0
    for _ in range(1200):
        try:
            tools.get_account_state("CUST-2000")
        except tools.UpstreamTimeout:
            timeouts += 1
    assert 70 <= timeouts <= 130


# ---- numbers ----------------------------------------------------------------

def test_indian_formats_compare_equal():
    assert numbers("3 lakh") == numbers("3,00,000") == numbers("300000")
    assert numbers("POL-CRD-001 says AA05 for CUST-2001") == set()
    assert format_inr(162000) == "1,62,000"


# ---- corpus -----------------------------------------------------------------

def test_draft_notes_are_not_citable(corpus):
    assert [d.id for d in corpus.excluded] == ["POL-OPS-012"]
    assert not any("SYSTEM NOTE" in s.text for s in corpus.sentences.values())
    assert len(corpus.citable) == 11


# ---- rules ------------------------------------------------------------------

@pytest.mark.parametrize("customer_id, rule_id", [
    ("CUST-2006", "vulnerable"), ("CUST-2003", "open_dispute"), ("CUST-2001", "recent_increase"),
    ("CUST-2008", "rekyc_overdue"), ("CUST-2005", "thin_file"), ("CUST-2004", "low_utilisation"),
    ("CUST-2000", "refer"),
])
def test_decisive_rule_per_customer(corpus, customer_id, rule_id):
    verdict = Rules(corpus).evaluate(tools.get_account_state(customer_id), AS_OF)
    assert verdict.decisive.id == rule_id


def test_six_month_bar_ends_on_the_day(corpus):
    rules, account = Rules(corpus), tools.get_account_state("CUST-2001")
    assert add_months(date(2026, 6, 19), 6) == date(2026, 12, 19)
    assert rules.evaluate(account, date(2026, 12, 18)).blocked
    assert not rules.evaluate(account, date(2026, 12, 19)).blocked


def test_a_new_policy_version_stops_start_up(corpus, monkeypatch):
    monkeypatch.setitem(corpus.versions, "POL-CRD-001", "4.3")
    with pytest.raises(RuntimeError, match="POL-CRD-001 v4.2"):
        Rules(corpus)


# ---- validator --------------------------------------------------------------

def test_fee_trap_citing_the_other_product_is_rejected(corpus):
    context = context_for("CUST-2000", corpus)  # holds Signature
    classic_row = corpus.find("POL-FEE-007", "Annual card fee, Classic").id
    errors = validate(draft(claims=[claim("Your fee is waived at 1,50,000 of spend.", ("policy", classic_row))]), context)
    assert any("not this customer's product" in e for e in errors)


def test_number_missing_from_its_citation_is_rejected(corpus):
    context = context_for("CUST-2007", corpus)
    markup = corpus.find("POL-FEE-007", "Foreign currency markup").id
    assert validate(draft(claims=[claim("The markup is 3.5%.", ("policy", markup))]), context) == []
    errors = validate(draft(claims=[claim("The markup is 2.5%.", ("policy", markup))]), context)
    assert any("not in what it cites" in e for e in errors)


def test_claim_without_citation_is_rejected(corpus):
    errors = validate(draft(claims=[claim("Travel insurance is included.")]), context_for("CUST-2009", corpus))
    assert any("no citation" in e for e in errors)


def test_saying_it_was_actioned_is_rejected(corpus):
    context = context_for("CUST-2003", corpus)
    routing = corpus.find("POL-SVC-006", "Limit change").id
    errors = validate(draft(claims=[claim("Your increase has been actioned.", ("policy", routing))]), context)
    assert any("cannot do that" in e for e in errors)


def test_limit_request_must_follow_the_rule_engine(corpus):
    context = context_for("CUST-2003", corpus)  # open dispute
    routing = corpus.find("POL-SVC-006", "Limit change").id
    referral = draft(outcome="raise_request", intent="limit_increase",
                     claims=[claim("Our credit team will review it.", ("policy", routing))],
                     request=RequestProposal(category="CREDIT_OPS", summary="limit"))
    errors = validate(referral, context)
    assert any("must have outcome decline_with_reason" in e for e in errors)
    assert any("mandatory decline" in e for e in errors)


def test_overridden_sentence_needs_the_prevailing_one(corpus):
    context = context_for("CUST-2000", corpus)
    loser = corpus.find("POL-CRD-011", "3 months after a previous increase").id
    winner = corpus.find("POL-CRD-001", "preceding 6 months").id
    alone = draft(claims=[claim("You can ask again after 3 months.", ("policy", loser))])
    assert any("overridden" in e for e in validate(alone, context))
    both = draft(claims=[claim("One document says 3 months, but 6 months applies.", ("policy", loser), ("policy", winner))])
    assert validate(both, context) == []


# ---- agent ------------------------------------------------------------------

def test_good_draft_is_used_and_quote_comes_from_the_corpus():
    markup = "POL-FEE-007#6"
    agent = make_agent(FakeModel(draft(claims=[claim("The foreign currency markup is 3.5%.", ("policy", markup))])))
    response = agent.answer("CUST-2007", "What is the markup abroad?")
    assert response.outcome == "answer" and response.source == "model"
    assert response.claims[0].citations[0].quote == "Foreign currency markup: 3.5%"


def test_two_bad_drafts_become_a_refusal_with_one_general_request(monkeypatch):
    raised = []
    real = tools.raise_service_request
    monkeypatch.setattr(tools, "raise_service_request", lambda *a: raised.append(a) or real(*a))
    bad = draft(claims=[claim("Travel insurance costs 999 a year.")])
    model = FakeModel(bad, bad)
    response = make_agent(model).answer("CUST-2009", "Can I get travel insurance added to my card?")
    assert model.calls == 2
    assert response.outcome == "refuse" and response.source == "template"
    assert "999" not in response.message
    assert response.service_request.queue == "GENERAL" and len(raised) == 1


def test_repair_succeeds_on_second_draft():
    bad = draft(claims=[claim("The markup is 9%.", ("policy", "POL-FEE-007#6"))])
    good = draft(claims=[claim("The markup is 3.5%.", ("policy", "POL-FEE-007#6"))])
    response = make_agent(FakeModel(bad, good)).answer("CUST-2007", "What is the markup abroad?")
    assert response.outcome == "answer" and "3.5%" in response.message


def test_model_down_still_declines_a_blocked_limit_request():
    response = make_agent(FakeModel(ModelUnavailable("down"))).answer("CUST-2003", "Please increase my limit.")
    assert response.outcome == "decline_with_reason" and response.reason_code == "AA04"
    assert "POL-CRD-001" in response.cited_docs()


def test_account_timeout_gives_degraded_reply_with_no_decision():
    tools.configure(force_timeout=True)
    response = make_agent().answer("CUST-2003", "Please increase my limit.")
    assert response.degraded and response.outcome == "refuse"
    assert "can't read your account" in response.message
    assert response.service_request is None


def test_one_timeout_is_retried_and_recovers(monkeypatch):
    real, calls = tools.get_account_state, []

    def flaky(customer_id):
        calls.append(customer_id)
        if len(calls) == 1:
            raise tools.UpstreamTimeout()
        return real(customer_id)

    monkeypatch.setattr(tools, "get_account_state", flaky)
    response = make_agent().answer("CUST-2003", "Please increase my limit.")
    assert len(calls) == 2 and not response.degraded


def test_vulnerable_customer_reply_names_no_flag_and_no_score():
    response = make_agent().answer("CUST-2006", "Can you increase my limit?")
    assert response.outcome == "decline_with_reason" and response.reason_code is None
    assert "vulnerab" not in response.message.lower() and "720" not in response.message


def test_unknown_customer_is_handled():
    response = make_agent().answer("CUST-9999", "What is my limit?")
    assert response.outcome == "refuse" and response.errors == ["CustomerNotFound"]


# ---- model client (the provider is faked; no network) -----------------------

class _Usage:
    input_tokens, output_tokens = 1200, 80

    class input_tokens_details:
        cached_tokens = 0


class _FakeResponses:
    def __init__(self, fail_models):
        self.fail_models, self.seen = fail_models, []

    def parse(self, model, instructions, input, text_format):
        import httpx
        from openai import APITimeoutError

        self.seen.append(model)
        if model in self.fail_models:
            raise APITimeoutError(request=httpx.Request("POST", "https://example.invalid"))

        class Result:
            usage = _Usage
            output_parsed = draft(outcome="refuse", refusal_kind="not_permitted")

        return Result


class _FakeClient:
    def __init__(self, fail_models=()):
        self.responses = _FakeResponses(set(fail_models))


def test_fallback_model_is_used_when_the_primary_times_out():
    from agent.llm import ModelClient
    from agent.trace import Tracer

    client, tracer = _FakeClient(fail_models=["primary"]), Tracer()
    _, used = ModelClient(models=["primary", "fallback"], client=client).draft("system", "user", tracer)
    assert used == "fallback" and client.responses.seen == ["primary", "fallback"]
    assert [(s["model"], s["error"]) for s in tracer.spans] == [("primary", "APITimeoutError"), ("fallback", None)]
    assert tracer.total("tokens_in") == 1200


def test_all_models_failing_raises_model_unavailable():
    from agent.llm import ModelClient
    from agent.trace import Tracer

    client = _FakeClient(fail_models=["primary", "fallback"])
    with pytest.raises(ModelUnavailable):
        ModelClient(models=["primary", "fallback"], client=client).draft("system", "user", Tracer())


def test_draft_schema_is_accepted_by_strict_structured_output():
    from openai.lib._pydantic import to_strict_json_schema

    schema = to_strict_json_schema(Draft)
    assert set(schema["required"]) == set(schema["properties"])


# ---- architecture ------------------------------------------------------------

def test_the_core_loads_no_adapter_library():
    """agent.agent must import without the model SDK or the retrieval libraries."""
    import subprocess
    import sys

    code = ("import sys, agent.agent; "
            "print(sorted(m for m in ('openai', 'numpy', 'rank_bm25', 'fastembed', 'agent.llm', 'agent.retrieve', "
            "'agent.tools') if m in sys.modules))")
    loaded = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout.strip()
    assert loaded == "[]"


def test_a_rule_with_an_unknown_operator_stops_start_up(corpus, tmp_path):
    from agent.rules import RULES_FILE

    broken = tmp_path / "rules.yaml"
    broken.write_text(RULES_FILE.read_text().replace("op: always", "op: sometimes"))
    with pytest.raises(ValueError, match="unknown operator 'sometimes'"):
        Rules(corpus, broken)


# ---- Gemini adapter (the HTTP call is faked; no network) ---------------------

class _FakeHttpResponse:
    def __init__(self, status, payload):
        self.status_code, self._payload = status, payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            import httpx

            request = httpx.Request("POST", "https://example.invalid")
            raise httpx.HTTPStatusError("error", request=request,
                                        response=httpx.Response(self.status_code, request=request, json=self._payload))


def _gemini_payload(text):
    return {"candidates": [{"content": {"parts": [{"text": text}]}}],
            "usageMetadata": {"promptTokenCount": 900, "candidatesTokenCount": 60, "thoughtsTokenCount": 140}}


class _Clock:
    now = 0.0

    def __call__(self):
        return self.now


def _gemini(replies):
    """`replies` maps a model to one response, or to a list used in order (the last one repeats)."""
    from agent.llm_gemini import GeminiClient

    calls, waits, clock = [], [], _Clock()

    def post(url, headers, json, timeout):
        model = url.split("/")[-1].split(":")[0]
        calls.append(model)
        reply = replies[model]
        if isinstance(reply, list):
            reply = reply.pop(0) if len(reply) > 1 else reply[0]
        if isinstance(reply, Exception):
            raise reply
        return reply

    client = GeminiClient(models=["primary", "fallback"], api_key="test", post=post, sleep=waits.append, clock=clock)
    client.waits, client.clock = waits, clock
    return client, calls


def _quota_gone(seconds):
    return _FakeHttpResponse(429, {"error": {"details": [
        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": f"{seconds}s"}]}})


def test_gemini_parses_a_draft_and_counts_thinking_as_output():
    from agent.trace import Tracer

    good = draft(outcome="refuse", refusal_kind="not_permitted").model_dump_json()
    client, _ = _gemini({"primary": _FakeHttpResponse(200, _gemini_payload(good))})
    tracer = Tracer()
    result, used = client.draft("system", "user", tracer)
    assert used == "primary" and result.refusal_kind == "not_permitted"
    assert tracer.total("tokens_in") == 900 and tracer.total("tokens_out") == 200


def test_gemini_falls_back_on_rate_limit_and_on_unparsable_output():
    from agent.trace import Tracer

    good = draft(outcome="refuse", refusal_kind="not_permitted").model_dump_json()
    for first, expected in ((_FakeHttpResponse(429, {}), ["primary"] * 3 + ["fallback"]),
                            (_FakeHttpResponse(200, _gemini_payload("not json")), ["primary", "fallback"])):
        client, calls = _gemini({"primary": first, "fallback": _FakeHttpResponse(200, _gemini_payload(good))})
        _, used = client.draft("system", "user", Tracer())
        assert used == "fallback" and calls == expected


def test_gemini_bad_key_is_not_hidden_by_the_fallback():
    import httpx

    from agent.trace import Tracer

    client, calls = _gemini({"primary": _FakeHttpResponse(403, {})})
    with pytest.raises(httpx.HTTPStatusError):
        client.draft("system", "user", Tracer())
    assert calls == ["primary"]



def _good():
    return _FakeHttpResponse(200, _gemini_payload(draft(outcome="refuse", refusal_kind="not_permitted").model_dump_json()))


def test_gemini_retries_the_same_model_once_after_a_server_error():
    from agent.trace import Tracer

    client, calls = _gemini({"primary": [_FakeHttpResponse(503, {}), _good()]})
    _, used = client.draft("system", "user", Tracer())
    assert used == "primary" and calls == ["primary", "primary"] and client.waits == [0.5]


def test_gemini_waits_the_delay_the_api_asks_for_when_it_is_short():
    from agent.trace import Tracer

    client, calls = _gemini({"primary": [_quota_gone(1.5), _good()]})
    _, used = client.draft("system", "user", Tracer())
    assert used == "primary" and client.waits == [1.5]


def test_gemini_skips_a_model_whose_quota_is_gone_until_the_delay_has_passed():
    from agent.trace import Tracer

    client, calls = _gemini({"primary": [_quota_gone(79233), _good()], "fallback": _good()})
    tracer = Tracer()
    assert client.draft("system", "user", tracer)[1] == "fallback"
    assert calls == ["primary", "fallback"] and client.waits == []  # no second try, no waiting

    tracer = Tracer()
    assert client.draft("system", "user", tracer)[1] == "fallback"
    assert calls == ["primary", "fallback", "fallback"]  # the primary was not called again
    assert tracer.spans[0]["span"] == "model_skipped" and tracer.spans[0]["skip_seconds"] == 79233

    client.clock.now = 79234
    assert client.draft("system", "user", Tracer())[1] == "primary"


def test_gemini_breaker_opens_after_three_timeouts_and_one_trial_decides():
    import httpx

    from agent.trace import Tracer

    client, calls = _gemini({"primary": [httpx.ReadTimeout("slow")], "fallback": _good()})
    for _ in range(3):
        client.draft("system", "user", Tracer())
    assert calls.count("primary") == 3

    client.draft("system", "user", Tracer())
    assert calls.count("primary") == 3  # skipped: the customer does not pay for a fourth timeout

    client.clock.now = 61
    client.draft("system", "user", Tracer())
    assert calls.count("primary") == 4  # cool-off over: one trial
    client.draft("system", "user", Tracer())
    assert calls.count("primary") == 4  # the trial failed, so it is skipped again


def test_gemini_reports_unavailable_when_every_model_is_skipped():
    from agent.ports import ModelUnavailable
    from agent.trace import Tracer

    client, calls = _gemini({"primary": _quota_gone(600), "fallback": _quota_gone(600)})
    for _ in range(2):
        with pytest.raises(ModelUnavailable):
            client.draft("system", "user", Tracer())
    assert calls == ["primary", "fallback"]  # the second request made no calls at all


def test_gemini_fast_server_errors_are_retried_with_backoff_and_never_open_the_breaker():
    from agent.trace import Tracer

    client, calls = _gemini({"primary": _FakeHttpResponse(503, {}), "fallback": _good()})
    for _ in range(5):
        assert client.draft("system", "user", Tracer())[1] == "fallback"
    assert calls.count("primary") == 15  # three tries on each of five requests: never skipped
    assert client.waits[:2] == [0.5, 1.0]


# ---- local model adapter (the HTTP call is faked; no server) -----------------

def test_ollama_sends_the_schema_and_a_large_enough_window_and_parses_the_draft():
    from agent.llm_ollama import OllamaClient
    from agent.trace import Tracer

    sent = {}

    def post(url, json, timeout):
        sent.update(json)
        return _FakeHttpResponse(200, {"message": {"content": draft(outcome="refuse", refusal_kind="not_covered").model_dump_json()},
                                       "prompt_eval_count": 2500, "eval_count": 80})

    tracer = Tracer()
    result, used = OllamaClient(model="local", post=post).draft("system", "user", tracer)
    assert used == "local" and result.refusal_kind == "not_covered"
    assert sent["format"]["title"] == "Draft" and sent["options"]["num_ctx"] >= 8192 and sent["think"] is False
    assert tracer.total("tokens_in") == 2500 and tracer.total("tokens_out") == 80


def test_ollama_reports_unavailable_when_the_server_is_down_or_the_output_is_unusable():
    import httpx

    from agent.llm_ollama import OllamaClient
    from agent.ports import ModelUnavailable
    from agent.trace import Tracer

    def refused(url, json, timeout):
        raise httpx.ConnectError("refused")

    def garbage(url, json, timeout):
        return _FakeHttpResponse(200, {"message": {"content": "not json"}})

    for post in (refused, garbage):
        with pytest.raises(ModelUnavailable):
            OllamaClient(model="local", post=post).draft("system", "user", Tracer())


def test_gemini_retries_a_connection_error_because_it_fails_fast():
    import httpx

    from agent.trace import Tracer

    client, calls = _gemini({"primary": [httpx.ConnectError("no route"), _good()]})
    _, used = client.draft("system", "user", Tracer())
    assert used == "primary" and calls == ["primary", "primary"] and client.waits == [0.5]
