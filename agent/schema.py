"""Two schemas: what the model must return (Draft) and what the caller gets (Response)."""
from typing import Literal

from pydantic import BaseModel

Outcome = Literal["answer", "decline_with_reason", "raise_request", "refuse"]
Queue = Literal["CARDS_URGENT", "DISPUTES", "SELFSERVE", "CREDIT_OPS", "PAYMENTS", "COMPLAINTS", "GENERAL"]
ReasonCode = Literal["AA01", "AA02", "AA03", "AA04", "AA05", "AA06"]


# ---- what the model returns -------------------------------------------------
# Every field is required and nothing has a default: the provider's strict
# structured-output mode needs that.

class Cite(BaseModel):
    kind: Literal["policy", "account", "fact"]
    ref: str  # a sentence id, an account field name, or a fact id


class Claim(BaseModel):
    text: str  # one sentence the customer will read
    cites: list[Cite]


class RequestProposal(BaseModel):
    category: Queue
    summary: str


class Draft(BaseModel):
    intent: Literal["limit_increase", "information", "dispute", "service", "other"]
    outcome: Outcome
    claims: list[Claim]
    reason_code: ReasonCode | None
    request: RequestProposal | None  # the model proposes; code raises it after validation
    refusal_kind: Literal["not_covered", "not_permitted", "account_unavailable"] | None
    uncovered_topic: str | None  # a few plain words, e.g. "travel insurance"


# ---- what the caller receives -----------------------------------------------

class Citation(BaseModel):
    kind: Literal["policy", "account", "fact"]
    ref: str
    doc_id: str | None = None
    section: str | None = None
    quote: str | None = None  # filled in by code from the corpus, never by the model


class FinalClaim(BaseModel):
    text: str
    citations: list[Citation]


class ServiceRequest(BaseModel):
    request_id: str
    queue: str
    sla_hours: int


class Response(BaseModel):
    outcome: Outcome
    message: str  # built from validated claims and fixed templates only
    claims: list[FinalClaim]
    reason_code: str | None = None
    service_request: ServiceRequest | None = None
    degraded: bool = False  # true when an upstream call failed and the reply is partial
    errors: list[str] = []
    source: Literal["model", "template"] = "model"
    model: str | None = None
    prompt_version: str = ""
    trace_id: str = ""
    latency_ms: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    tokens_cached: int = 0

    def cited_docs(self) -> set[str]:
        return {c.doc_id for claim in self.claims for c in claim.citations if c.doc_id}
