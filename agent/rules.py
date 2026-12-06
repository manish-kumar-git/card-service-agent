"""Evaluate rules.yaml against one account.

The rules run on every request, whatever the question looks like. The model
is told the result; the validator holds the model to it.

Adding a rule is a row in rules.yaml. Adding a kind of condition is one
function below with `@operator`; nothing else changes.
"""
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import yaml

from .numbers import numbers

RULES_FILE = Path(__file__).with_name("rules.yaml")


def add_months(day: date, months: int) -> date:
    month_index = day.month - 1 + months
    year, month = day.year + month_index // 12, month_index % 12 + 1
    for last_day in (day.day, 30, 29, 28):  # clamp 31 Aug + 6 months to 28 Feb
        try:
            return date(year, month, last_day)
        except ValueError:
            continue


def rekyc_overdue_days(account: dict, years_by_band: dict, as_of: date) -> int:
    """Days past the re-KYC due date; zero or negative means not overdue."""
    last_done = date.fromisoformat(account["kyc_last_done"])
    due = add_months(last_done, 12 * years_by_band[account["kyc_risk_band"]])
    return (as_of - due).days


# ---- rule operators: the `op` values rules.yaml may use ----------------------
# Each takes the rule's `when` block, the account, the as-of date and the Rules object.

OPERATORS = {}


def operator(name):
    def register(function):
        OPERATORS[name] = function
        return function
    return register


@operator("always")
def _always(when, account, as_of, rules):
    return True


@operator("is_true")
def _is_true(when, account, as_of, rules):
    return account[when["field"]] is True


@operator("less_than")
def _less_than(when, account, as_of, rules):
    return account[when["field"]] < when["value"]


@operator("within_months")
def _within_months(when, account, as_of, rules):
    last = account[when["field"]]
    return last is not None and as_of < add_months(date.fromisoformat(last), when["months"])


@operator("rekyc_overdue_days_over")
def _rekyc_overdue(when, account, as_of, rules):
    return rekyc_overdue_days(account, rules.rekyc_years, as_of) > when["days"]


# ---- results ----------------------------------------------------------------

@dataclass
class RuleHit:
    id: str
    kind: str  # "block" or "referral"
    outcome: str
    reason_code: str | None
    neutral: bool
    customer_text: str
    cites: list = field(default_factory=list)  # sentence ids


@dataclass
class Verdict:
    """What a limit-increase request must result in for this customer."""

    hits: list  # every rule that matched, in precedence order
    decisive: RuleHit  # the first one

    @property
    def blocked(self) -> bool:
        return self.decisive.kind == "block"


class Rules:
    def __init__(self, corpus, path: Path = RULES_FILE):
        config = yaml.safe_load(path.read_text())
        self.corpus = corpus
        self.limit_rules = {rule["id"]: rule for rule in config["limit_rules"]}  # insertion order is precedence
        self.rekyc_years = config["rekyc"]["years"]
        self.rekyc_cite = self._pin(config["rekyc"]["cite"], "rekyc")
        self.references = config["references"]
        self.always_offered = set(config["always_offered"])
        # loser sentence id -> the sentence that prevails over it
        self.superseded = {
            self._pin(pair["loser"], "superseded"): self._pin(pair["winner"], "superseded")
            for pair in config["superseded"]
        }

        for rule in self.limit_rules.values():
            if rule["when"]["op"] not in OPERATORS:
                raise ValueError(f"rule {rule['id']!r} uses unknown operator {rule['when']['op']!r}")
            rule["sentence_ids"] = [self._pin(cite, rule["id"]) for cite in rule["cites"]]
        for name, cite in self.references.items():
            self._check_version(cite, name)
            if "{" not in cite["contains"]:
                sentence = self.corpus.sentences[self._pin(cite, name)]
                if "multiplier" in cite and cite["multiplier"] not in numbers(sentence.text):
                    raise RuntimeError(f"reference {name!r}: {cite['multiplier']} is not in {sentence.id}")

    def _check_version(self, cite: dict, name: str):
        current = self.corpus.versions.get(cite["doc"])
        if current != cite["version"]:
            raise RuntimeError(
                f"rule {name!r} was written against {cite['doc']} v{cite['version']}; "
                f"the corpus now holds v{current}. Re-check the rule, then update rules.yaml."
            )

    def _pin(self, cite: dict, name: str, **params) -> str:
        self._check_version(cite, name)
        return self.corpus.find(cite["doc"], cite["contains"].format(**params)).id

    def ref(self, name: str, **params):
        """The policy sentence a named reference points at, e.g. ref("fee_waiver", product="Classic")."""
        return self.corpus.sentences[self._pin(self.references[name], name, **params)]

    def evaluate(self, account: dict, as_of: date) -> Verdict:
        hits = [
            RuleHit(
                rule["id"], rule["kind"], rule["outcome"], rule["reason_code"],
                rule.get("neutral", False), rule["customer_text"], rule["sentence_ids"],
            )
            for rule in self.limit_rules.values()
            if OPERATORS[rule["when"]["op"]](rule["when"], account, as_of, self)
        ]
        return Verdict(hits, hits[0])  # the last rule always matches, so hits is never empty
