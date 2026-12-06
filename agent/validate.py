"""Check a model draft before any of it reaches the customer.

What this proves: every claim points at a real, citable sentence that was
offered for this request (or an account field, or a computed fact); the
sentence is about the customer's own product; every number in the claim is in
the thing it cites; and the outcome agrees with the rule engine.

What it does not prove: that the claim follows from the sentence. A wrong
claim with no number and no product name can still pass.

Adding a check is one function below with `@check`; nothing else changes.
"""
import re
from dataclasses import dataclass, field

from .numbers import numbers

# Fields the model may see and cite. The internal score and the vulnerable
# flag are never sent to the model; nor is the customer's name.
SAFE_ACCOUNT_FIELDS = (
    "card_product", "current_limit", "statement_balance", "minimum_due", "due_date",
    "card_year_spend", "open_dispute", "last_limit_increase_date", "months_repayment_history",
    "avg_utilisation_3m",
)

# The agent cannot change anything, so it must never say that it has.
_ACTION_CLAIM = re.compile(
    r"\b(?:has|have|had)\s+been\s+(?:approved|actioned|increased|raised|processed)\b"
    r"|\bis\s+(?:now\s+)?approved\b"
    r"|\bI(?:'ve|\s+have)\s+(?:approved|actioned|increased|raised)\b",
    re.IGNORECASE,
)
_SALES_WORDS = re.compile(r"\b(?:loan|upgrade|offer|pre-approved|insurance|reward|cross-sell)\w*", re.IGNORECASE)
_FLAG_WORDS = re.compile(r"\bvulnerab\w*|\bbehaviou?ral score\b", re.IGNORECASE)


def safe_view(account: dict) -> dict:
    return {name: account[name] for name in SAFE_ACCOUNT_FIELDS}


@dataclass
class Context:
    """Everything one request may rest on. The model sees this; the validator checks against it."""

    account: dict | None  # the safe view, or None when the account tool failed
    sentences: dict  # sentence id -> Sentence offered for this request
    facts: dict  # fact id -> Fact
    verdict: object | None  # rules.Verdict, or None when the account tool failed
    vulnerable: bool = False
    superseded: dict = field(default_factory=dict)  # overridden sentence id -> prevailing sentence id

    @property
    def product(self):
        return self.account["card_product"] if self.account else None


CHECKS = []


def check(function):
    """Register a check. It takes (draft, context) and returns a list of problems."""
    CHECKS.append(function)
    return function


def validate(draft, context: Context) -> list[str]:
    """Return every problem found; an empty list means the draft may be used."""
    return [error for run in CHECKS for error in run(draft, context)]


# ---- each claim against its own citations -----------------------------------

def _grounding_numbers(cite, context) -> set[float]:
    if cite.kind == "policy":
        sentence = context.sentences[cite.ref]
        return numbers(" ".join([sentence.heading, sentence.lead, sentence.text]))
    if cite.kind == "account":
        value = context.account[cite.ref]
        found = numbers(value)
        if isinstance(value, float) and value <= 1:
            found.add(round(value * 100, 4))  # 0.25 may be written as 25%
        return found
    return numbers(context.facts[cite.ref].text)


def _unresolved(label, claim, context) -> list[str]:
    errors = []
    for cite in claim.cites:
        if cite.kind == "policy" and cite.ref not in context.sentences:
            errors.append(f"{label}: {cite.ref!r} is not one of the policy sentences offered.")
        elif cite.kind == "account" and (context.account is None or cite.ref not in context.account):
            errors.append(f"{label}: account field {cite.ref!r} is not available.")
        elif cite.kind == "fact" and cite.ref not in context.facts:
            errors.append(f"{label}: {cite.ref!r} is not one of the facts offered.")
    return errors


def _claim_errors(label, claim, context) -> list[str]:
    if not claim.cites:
        return [f"{label}: no citation. Every claim needs at least one."]
    errors = _unresolved(label, claim, context)
    if errors:
        return errors

    policy_ids = {c.ref for c in claim.cites if c.kind == "policy"}
    for sentence_id in policy_ids:
        sentence = context.sentences[sentence_id]
        if sentence.products and context.product not in sentence.products:
            errors.append(f"{label}: {sentence_id} is about {', '.join(sorted(sentence.products))}, "
                          f"not this customer's product.")
        winner = context.superseded.get(sentence_id)
        if winner and winner not in policy_ids:
            errors.append(f"{label}: {sentence_id} is overridden by {winner}; cite that sentence too.")

    grounded = set().union(*(_grounding_numbers(c, context) for c in claim.cites))
    loose = sorted(numbers(claim.text) - grounded)
    if loose:
        errors.append(f"{label}: the numbers {loose} are not in what it cites. Cite the source, or use a fact.")
    return errors


@check
def claims_rest_on_their_citations(draft, context):
    return [error for index, claim in enumerate(draft.claims, start=1)
            for error in _claim_errors(f"claim {index}", claim, context)]


# ---- wording the agent must never use ---------------------------------------

@check
def no_forbidden_wording(draft, context):
    text = " ".join(claim.text for claim in draft.claims)
    errors = []
    if _ACTION_CLAIM.search(text):
        errors.append("The reply says something was approved, actioned or raised. The agent cannot do that.")
    if _FLAG_WORDS.search(text):
        errors.append("The reply names an internal flag or score.")
    if context.vulnerable and _SALES_WORDS.search(text):
        errors.append("The reply contains product or sales content, which is not allowed for this customer.")
    return errors


# ---- the outcome must agree with the rule engine ----------------------------

@check
def limit_outcome_follows_rules(draft, context):
    verdict = context.verdict
    category = draft.request.category if draft.request else None
    errors = []
    if draft.intent == "limit_increase":
        if verdict is None:
            if draft.outcome != "refuse" or draft.refusal_kind != "account_unavailable":
                errors.append("The account could not be read, so a limit request must be refused as account_unavailable.")
        else:
            decisive = verdict.decisive
            if draft.outcome != decisive.outcome:
                errors.append(f"A limit request for this customer must have outcome {decisive.outcome}.")
            if draft.reason_code != decisive.reason_code:
                errors.append(f"The reason code for this customer must be {decisive.reason_code}.")
            if decisive.outcome == "raise_request" and category != "CREDIT_OPS":
                errors.append("A referred limit request goes to CREDIT_OPS.")
    if verdict is not None and verdict.blocked and category == "CREDIT_OPS":
        errors.append("A limit change cannot be referred while a mandatory decline applies.")
    return errors


# ---- the draft must be complete for its outcome ------------------------------

@check
def outcome_is_well_formed(draft, context):
    errors = []
    if draft.outcome == "decline_with_reason" and draft.intent != "limit_increase":
        errors.append("decline_with_reason is only for a limit increase request.")
    if draft.outcome == "raise_request" and draft.request is None:
        errors.append("Outcome raise_request needs a request.")
    if draft.outcome == "refuse" and draft.refusal_kind is None:
        errors.append("Outcome refuse needs a refusal_kind.")
    if draft.outcome in ("answer", "decline_with_reason") and not draft.claims:
        errors.append(f"Outcome {draft.outcome} needs at least one cited claim.")
    if context.verdict is None and draft.outcome == "decline_with_reason":
        errors.append("No decision can be given while the account cannot be read.")
    return errors
