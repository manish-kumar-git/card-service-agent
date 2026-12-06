"""One number normaliser, shared by the validator and the eval graders.

"3 lakh", "3,00,000" and "300000" must compare equal, or the validator
rejects correct replies and the graders fail them.
"""
import re

# Identifiers contain digits that are not quantities.
_IDENTIFIER = re.compile(r"\b(?:POL-[A-Z]+-\d+(?:#\d+)?|AA\d{2}|SR-\w+|CUST-\d+|EV-\d+)\b")
_NUMBER = re.compile(r"(?<![\w.])(\d[\d,]*(?:\.\d+)?)(?:\s*(lakhs?|lacs?|crores?)\b)?", re.IGNORECASE)
_MULTIPLIER = {"lakh": 100_000, "lac": 100_000, "crore": 10_000_000}


def numbers(text) -> set[float]:
    """Every quantity in the text, as floats."""
    found = set()
    for match in _NUMBER.finditer(_IDENTIFIER.sub(" ", str(text))):
        value = float(match.group(1).replace(",", ""))
        unit = (match.group(2) or "").lower().rstrip("s")
        found.add(round(value * _MULTIPLIER.get(unit, 1), 4))
    return found


def format_inr(amount) -> str:
    """Indian digit grouping: 162000 -> '1,62,000'."""
    whole = str(int(round(amount)))
    if len(whole) <= 3:
        return whole
    head, tail = whole[:-3], whole[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    return ",".join(groups + [tail])
