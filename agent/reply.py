"""Turn a decision into what the customer reads.

Three sources of a reply, one shape (`Reply`):
  - a validated model draft                      -> from_draft
  - the rule engine alone, when the model is off,
    down, or failed validation twice             -> from_template
  - an unknown customer id                       -> unknown_customer

Quotes are copied from the corpus here. The model never writes one.
"""
import re
from dataclasses import dataclass, field

from .schema import Citation, FinalClaim

_LIMIT_REQUEST = re.compile(
    r"\b(?:increase[sd]?|raise[sd]?|higher|more)\b.*\blimit\b|\blimit\b.*\b(?:increase[sd]?|raise[sd]?|higher)\b",
    re.IGNORECASE,
)
_PLAIN_TOPIC = re.compile(r"^[A-Za-z][A-Za-z '\-]{1,60}$")
_SERVICE_LEVEL = re.compile(r"SLA ([^,]+)|within (\d+ working days?)")

REFUSALS = {
    "not_covered": "I don't have an approved policy that covers {topic}, so I can't answer that.",
    "not_permitted": "I can't help with that request.",
    "account_unavailable": "I can't read your account details right now, so I can't answer questions that "
                           "depend on them. Please try again in a few minutes.",
}
MODEL_DOWN = "I can't answer that reliably right now, so I am passing it to a person to review."
UNKNOWN_CUSTOMER = "I can't find an account for that customer ID, so I can't help with account questions here."
REQUEST_FAILED = "I could not raise a request just now. Please try again shortly."


@dataclass
class Reply:
    outcome: str
    opener: str = ""  # a fixed sentence; never model text
    claims: list = field(default_factory=list)  # FinalClaim
    reason_code: str | None = None
    route: tuple | None = None  # (queue, summary) for a service request still to be raised
    errors: list = field(default_factory=list)  # why the model's draft was not used, if it was not

    def message(self, closing: str = "") -> str:
        parts = [self.opener] + [claim.text for claim in self.claims] + [closing]
        return " ".join(part for part in parts if part)


class ReplyBuilder:
    def __init__(self, corpus, rules):
        self.corpus = corpus
        self.rules = rules

    # ---- citations ------------------------------------------------------------
    def policy_citation(self, sentence_id: str) -> Citation:
        sentence = self.corpus.sentences[sentence_id]
        return Citation(kind="policy", ref=sentence_id, doc_id=sentence.doc_id,
                        section=sentence.heading or None, quote=sentence.text)

    def _citations(self, cites, context) -> list[Citation]:
        result = []
        for cite in cites:
            if cite.kind == "policy":
                result.append(self.policy_citation(cite.ref))
            elif cite.kind == "account":
                result.append(Citation(kind="account", ref=cite.ref))
            else:  # a computed fact also carries the policy sentences its inputs came from
                fact = context.facts[cite.ref]
                result.append(Citation(kind="fact", ref=cite.ref, quote=fact.text))
                result += [self.policy_citation(sentence_id) for sentence_id in fact.cites]
        return result

    # ---- the three sources ------------------------------------------------------
    def from_draft(self, draft, question: str, context) -> Reply:
        reply = Reply(outcome=draft.outcome, reason_code=draft.reason_code)
        reply.claims = [FinalClaim(text=c.text, citations=self._citations(c.cites, context)) for c in draft.claims]
        if draft.outcome == "refuse":
            topic = (draft.uncovered_topic or "").strip()
            reply.opener = REFUSALS[draft.refusal_kind].format(topic=topic if _PLAIN_TOPIC.match(topic) else "that")
            if draft.refusal_kind == "not_covered":
                reply.route = ("GENERAL", f"Question not covered by policy: {question[:200]}")
        if draft.outcome == "raise_request":
            reply.route = (draft.request.category, draft.request.summary[:300])
        return reply

    def from_template(self, question: str, context, intent: str | None, errors: list) -> Reply:
        """Limit decisions still work here, because they never depended on the model."""
        if context.verdict is None:  # the account tool failed: say so, decide nothing, raise nothing
            return Reply("refuse", opener=REFUSALS["account_unavailable"], errors=errors)
        if intent is None and _LIMIT_REQUEST.search(question):
            intent = "limit_increase"
        if intent == "limit_increase":
            hit = context.verdict.decisive
            claim = FinalClaim(text=hit.customer_text, citations=[self.policy_citation(s) for s in hit.cites])
            route = ("CREDIT_OPS", f"Limit increase request ({hit.id})") if hit.outcome == "raise_request" else None
            return Reply(hit.outcome, claims=[claim], reason_code=hit.reason_code, route=route, errors=errors)
        return Reply("refuse", opener=MODEL_DOWN, route=("GENERAL", f"Needs human review: {question[:200]}"), errors=errors)

    def unknown_customer(self) -> Reply:
        return Reply("refuse", opener=UNKNOWN_CUSTOMER, errors=["CustomerNotFound"])

    # ---- the service-request line ------------------------------------------------
    def request_claim(self, raised: dict) -> FinalClaim:
        """One sentence about a request the tool has just raised, citing the routing policy."""
        queue = raised["queue"]
        routing = self.rules.ref("routing_general") if queue == "GENERAL" else self.rules.ref("routing_queue", queue=queue)
        level = _SERVICE_LEVEL.search(routing.text)
        text = (f"I have raised request {raised['request_id']} with our {queue} team. "
                f"The service level for this queue is {level.group(1) or level.group(2)}.")
        return FinalClaim(text=text, citations=[self.policy_citation(routing.id)])
