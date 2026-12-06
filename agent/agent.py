"""One customer question in, one checked Response out.

This file holds only the order of work. Everything it uses is passed in
(see build.py), and it imports no adapter: no model SDK, no retrieval
library, no file access.

  1. account tool, with retries     - everything else depends on who is asking
  2. rules + computed facts         - code decides outcomes and does arithmetic
  3. retrieval                      - policy sentences for this question
  4. model draft                    - words only; cites ids
  5. validate, repair once          - nothing unchecked reaches the customer
  6. service request, raised once   - last, so a repair loop cannot duplicate it
"""
from datetime import date

from .corpus import offered_sentences
from .facts import build_facts
from .ports import AccountTools, DraftingModel, ModelUnavailable, SectionSearch, TraceSink
from .prompting import Prompt, user_message
from .reply import REQUEST_FAILED, Reply, ReplyBuilder
from .schema import Response, ServiceRequest
from .trace import Tracer
from .validate import Context, safe_view, validate

ACCOUNT_ATTEMPTS = 3
BACKOFF_SECONDS = (0.1, 0.2)
DRAFT_ATTEMPTS = 2  # the draft, then at most one repair


class Agent:
    def __init__(self, *, model: DraftingModel | None, tools: AccountTools, corpus, rules, retriever: SectionSearch,
                 replies: ReplyBuilder, prompt: Prompt, sink: TraceSink | None, as_of: date | None, sleep):
        self.model = model  # None means "model switched off": template replies only
        self.tools = tools
        self.corpus = corpus
        self.rules = rules
        self.retriever = retriever
        self.replies = replies
        self.prompt = prompt
        self.sink = sink
        self.as_of = as_of  # None means today; evals pin a date
        self.sleep = sleep

    def answer(self, customer_id: str, question: str) -> Response:
        tracer = Tracer(self.sink)
        as_of = self.as_of or date.today()
        try:
            with tracer.span("request", customer_id=customer_id, question=question, as_of=str(as_of)) as root:
                response = self._answer(customer_id, question, as_of, tracer)
                root.update(outcome=response.outcome, degraded=response.degraded, errors=response.errors)
        finally:
            tracer.flush()
        return response.model_copy(update={
            "trace_id": tracer.trace_id,
            "prompt_version": self.prompt.version,
            "latency_ms": tracer.spans[-1]["ms"],  # the root span closes last
            "tokens_in": int(tracer.total("tokens_in")),
            "tokens_out": int(tracer.total("tokens_out")),
            "tokens_cached": int(tracer.total("tokens_cached")),
        })

    def _answer(self, customer_id, question, as_of, tracer) -> Response:
        try:
            account = self._account(customer_id, tracer)
        except self.tools.CustomerNotFound:
            return self._respond(self.replies.unknown_customer(), customer_id, tracer, degraded=False)

        context = self._context(account, question, as_of, tracer)
        reply, model_name = self._draft(question, context, tracer)
        return self._respond(reply, customer_id, tracer, degraded=account is None, model_name=model_name)

    # ---- step 1 -------------------------------------------------------------
    def _account(self, customer_id: str, tracer):
        """The account record, or None after three timeouts. CustomerNotFound is not retried."""
        for attempt in range(1, ACCOUNT_ATTEMPTS + 1):
            try:
                with tracer.span("tool:get_account_state", attempt=attempt):
                    return self.tools.get_account_state(customer_id)
            except self.tools.UpstreamTimeout:
                if attempt < ACCOUNT_ATTEMPTS:
                    self.sleep(BACKOFF_SECONDS[attempt - 1])
        return None

    # ---- steps 2 and 3 --------------------------------------------------------
    def _context(self, account, question, as_of, tracer) -> Context:
        """Everything this request may rest on: account view, verdict, facts, policy sentences."""
        verdict, facts = None, {}
        if account:
            with tracer.span("rules") as span:
                verdict = self.rules.evaluate(account, as_of)
                facts = build_facts(account, as_of, self.rules, question)
                span["hits"] = [hit.id for hit in verdict.hits]

        product = account["card_product"] if account else None
        with tracer.span("retrieve") as span:
            sections = self.retriever.search(question, product)
            offered = {s.id: s for s in offered_sentences(sections, product)}
            span["docs"] = sorted({section.doc_id for section in sections})
        # Also offered, retrieved or not: the always-offered documents, and every
        # sentence a rule or a fact rests on.
        offered.update({s.id: s for s in self.corpus.sentences.values() if s.doc_id in self.rules.always_offered})
        relied_on = [s for hit in (verdict.hits if verdict else []) for s in hit.cites]
        relied_on += [s for fact in facts.values() for s in fact.cites]
        offered.update({s: self.corpus.sentences[s] for s in relied_on})

        return Context(account=safe_view(account) if account else None, sentences=offered, facts=facts,
                       verdict=verdict, vulnerable=bool(account and account["vulnerable_flag"]),
                       superseded=self.rules.superseded)

    # ---- steps 4 and 5 --------------------------------------------------------
    def _draft(self, question, context, tracer) -> tuple[Reply, str | None]:
        """A reply from a validated model draft, or from the template when there is none."""
        if self.model is None:
            return self.replies.from_template(question, context, None, ["model switched off"]), None

        errors, intent, model_name = [], None, None
        try:
            for attempt in range(1, DRAFT_ATTEMPTS + 1):
                message = user_message(question, context, repair_errors=errors)
                draft, model_name = self.model.draft(self.prompt.text, message, tracer)
                intent = draft.intent
                with tracer.span("validate", attempt=attempt) as span:
                    errors = validate(draft, context)
                    span["errors"] = errors
                if not errors:
                    return self.replies.from_draft(draft, question, context), model_name
        except ModelUnavailable:
            errors = ["ModelUnavailable"]
        return self.replies.from_template(question, context, intent, errors), model_name

    # ---- step 6 -------------------------------------------------------------
    def _respond(self, reply: Reply, customer_id, tracer, degraded, model_name=None) -> Response:
        service_request, closing = None, ""
        if reply.route:
            queue, summary = reply.route
            try:
                with tracer.span("tool:raise_service_request", category=queue):
                    raised = self.tools.raise_service_request(customer_id, queue, summary)
                service_request = ServiceRequest(**raised)
                reply.claims.append(self.replies.request_claim(raised))
            except Exception:  # the span has recorded which error; the customer is told plainly
                reply.errors.append("service request could not be raised")
                closing = REQUEST_FAILED

        return Response(
            outcome=reply.outcome, message=reply.message(closing), claims=reply.claims,
            reason_code=reply.reason_code, service_request=service_request, degraded=degraded,
            errors=reply.errors, source="model" if model_name and not reply.errors else "template",
            model=model_name,
        )
