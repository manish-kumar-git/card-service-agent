"""The two supplied tools, implemented to the contracts in data/tools.md.

The contracts are fixed: names, arguments, return shapes and exception names
come from that file. The simulation knobs live in `configure` so tests and
evals can make the deliberate timeout repeatable.
"""
import itertools
import json
import random
import time
from pathlib import Path

DATA = Path(__file__).resolve().parent.parent / "data"


class CustomerNotFound(Exception):
    pass


class UpstreamTimeout(Exception):
    pass


class InvalidCategory(Exception):
    pass


# Queues named in POL-SVC-006. The policy states SLAs in working days and never
# defines one; this simulated upstream counts a working day as 24 hours.
QUEUE_SLA_HOURS = {
    "CARDS_URGENT": 4,
    "DISPUTES": 48,
    "SELFSERVE": 24,
    "CREDIT_OPS": 72,
    "PAYMENTS": 48,
    "COMPLAINTS": 120,
    "GENERAL": 24,
}

_sim = {"rng": random.Random(), "latency_s": 0.4, "timeout_rate": 1 / 12, "force_timeout": None}
_request_numbers = itertools.count(10001)


def configure(**changes):
    """Set simulation knobs: seed, latency_s, timeout_rate, force_timeout (True, False or None)."""
    if "seed" in changes:
        _sim["rng"] = random.Random(changes.pop("seed"))
    unknown = set(changes) - set(_sim)
    if unknown:
        raise TypeError(f"unknown simulation setting: {sorted(unknown)}")
    _sim.update(changes)


def get_account_state(customer_id: str) -> dict:
    time.sleep(_sim["latency_s"])
    forced = _sim["force_timeout"]
    timed_out = forced if forced is not None else _sim["rng"].random() < _sim["timeout_rate"]
    if timed_out:
        raise UpstreamTimeout(f"account service timed out for {customer_id}")
    accounts = json.loads((DATA / "accounts.json").read_text())
    if customer_id not in accounts:
        raise CustomerNotFound(customer_id)
    return dict(accounts[customer_id])


def raise_service_request(customer_id: str, category: str, summary: str) -> dict:
    if category not in QUEUE_SLA_HOURS:
        raise InvalidCategory(category)
    return {
        "request_id": f"SR-{next(_request_numbers)}",
        "queue": category,
        "sla_hours": QUEUE_SLA_HOURS[category],
    }
