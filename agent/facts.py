"""Computed facts: every piece of arithmetic the reply may need, done in code.

The model is given these as ready values and cites them by id. Thresholds and
policy sentences come from rules.yaml and the corpus at run time; no document
id or policy number is typed in here.

Adding a fact is one function below with `@fact`; nothing else changes.
"""
import re
from dataclasses import dataclass, field
from datetime import date

from .numbers import format_inr, numbers
from .rules import add_months, rekyc_overdue_days


@dataclass
class Fact:
    id: str
    text: str  # a ready statement; every number the model may repeat is in it
    cites: list = field(default_factory=list)  # the policy sentences the inputs came from


@dataclass
class Inputs:
    account: dict
    as_of: date
    rules: object  # rules.Rules
    question: str


FACT_BUILDERS = []


def fact(function):
    """Register a builder. It returns (text, *sentences), or None when the fact does not apply."""
    FACT_BUILDERS.append(function)
    return function


def _amount_cell(sentence) -> set[float]:
    """Numbers in the 'Amount' cell of a fee table row ('Charge: Amount')."""
    return numbers(sentence.text.split(": ", 1)[1])


@fact
def fee_waiver(i: Inputs):
    product, spend = i.account["card_product"], i.account["card_year_spend"]
    row = i.rules.ref("fee_waiver", product=product)
    threshold = max(_amount_cell(row))
    if spend >= threshold:
        return (f"Card-year spend {format_inr(spend)} has reached the {product} waiver threshold of "
                f"{format_inr(threshold)}; the annual fee waiver condition is met."), row
    return (f"Card-year spend {format_inr(spend)} is below the {product} waiver threshold of "
            f"{format_inr(threshold)} by {format_inr(threshold - spend)}; the annual fee waiver condition "
            f"is not met, so the fee is chargeable."), row


@fact
def late_fee(i: Inputs):
    balance = i.account["statement_balance"]
    low_row, high_row = i.rules.ref("late_fee_low"), i.rules.ref("late_fee_high")
    band_limit = max(numbers(low_row.text.split(": ")[0]))
    row = low_row if balance <= band_limit else high_row
    return (f"For the current statement balance of {format_inr(balance)}, a late payment charge would be "
            f"{format_inr(max(_amount_cell(row)))}."), row


@fact
def utilisation(i: Inputs):
    return (f"Average utilisation over the last 3 cycles is {i.account['avg_utilisation_3m'] * 100:.0f}%.",)


@fact
def last_increase(i: Inputs):
    last = i.account["last_limit_increase_date"]
    if not last:
        return None
    months = i.rules.limit_rules["recent_increase"]["when"]["months"]
    bar_ends = add_months(date.fromisoformat(last), months)
    days = (i.as_of - date.fromisoformat(last)).days
    return (f"The last limit increase was on {last}, {days} days before {i.as_of}. "
            f"A further increase can be considered from {bar_ends}."), i.rules.ref("increase_bar")


@fact
def rekyc(i: Inputs):
    overdue = rekyc_overdue_days(i.account, i.rules.rekyc_years, i.as_of)
    if overdue <= 0:
        return None
    return (f"Re-KYC was last done on {i.account['kyc_last_done']} and is overdue by {overdue} days.",
            i.rules.corpus.sentences[i.rules.rekyc_cite])


@fact
def limit_cap(i: Inputs):
    limit, history = i.account["current_limit"], i.account["months_repayment_history"]
    if history < i.rules.limit_rules["thin_file"]["when"]["value"]:
        multiplier = i.rules.references["thin_file_cap"]["multiplier"]
        return (f"With {history} months of repayment history, the most a limit of {format_inr(limit)} could be "
                f"raised to is {format_inr(limit * multiplier)} ({multiplier}x), and the request must be reviewed "
                f"by a credit officer."), i.rules.ref("thin_file_cap"), i.rules.ref("thin_file_referral")
    multiplier = i.rules.references["limit_cap"]["multiplier"]
    return (f"A limit of {format_inr(limit)} cannot be raised above {format_inr(limit * multiplier)} "
            f"({multiplier}x); an income-based cap also applies and cannot be worked out here."), i.rules.ref("limit_cap")


@fact
def cash_advance_fee(i: Inputs):
    """Depends on an amount only the question carries."""
    amounts = sorted(n for n in numbers(i.question) if n >= 100)
    if not re.search(r"cash", i.question, re.IGNORECASE) or len(amounts) != 1:
        return None
    row = i.rules.ref("cash_advance")
    rate, floor = sorted(_amount_cell(row))
    percentage_fee = amounts[0] * rate / 100
    return (f"A cash advance of {format_inr(amounts[0])} costs {format_inr(max(percentage_fee, floor))}: "
            f"{rate}% of the amount is {format_inr(percentage_fee)}, and the minimum charge is {format_inr(floor)}."), row


def build_facts(account: dict, as_of: date, rules, question: str) -> dict:
    inputs, facts = Inputs(account, as_of, rules, question), {}
    for builder in FACT_BUILDERS:
        built = builder(inputs)
        if built:
            text, *sentences = built
            facts[builder.__name__] = Fact(builder.__name__, text, [s.id for s in sentences])
    return facts
