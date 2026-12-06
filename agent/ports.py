"""The interfaces the agent core depends on.

The core (agent.py, reply.py, prompting.py, validate.py, rules.py, facts.py)
imports this file and never an adapter. The adapters satisfy these shapes:
llm.py (DraftingModel), tools.py (AccountTools), retrieve.py (SectionSearch),
trace.py (TraceSink). build.py is the one place that wires them together.
"""
from typing import Protocol


class ModelUnavailable(Exception):
    """Every configured model failed. The agent answers from a template instead."""


class DraftingModel(Protocol):
    def draft(self, system: str, user: str, tracer) -> tuple:
        """Return (Draft, model name). Raise ModelUnavailable when no model answers."""


class AccountTools(Protocol):
    CustomerNotFound: type[Exception]
    UpstreamTimeout: type[Exception]

    def get_account_state(self, customer_id: str) -> dict: ...

    def raise_service_request(self, customer_id: str, category: str, summary: str) -> dict: ...


class SectionSearch(Protocol):
    def search(self, query: str, product: str | None = None) -> list:
        """Policy sections relevant to the query, for a customer holding this product."""


class TraceSink(Protocol):
    def write(self, spans: list[dict]) -> None: ...
