"""The Gemini adapter: structured output, retry, a fallback model, a circuit breaker, token accounting.

It calls the REST API directly with httpx, so the request is fully visible
here and no provider SDK is needed. It satisfies ports.DraftingModel, the same
interface as the OpenAI adapter in llm.py; build.py picks one.

Model names were checked against this key's model list on 2026-12-05
(`python -m agent.llm_gemini` prints the list). Override with PRIMARY_MODEL
and FALLBACK_MODEL.
"""
import os
import time

import httpx
from pydantic import ValidationError

from .ports import ModelUnavailable
from .schema import Draft

API = "https://generativelanguage.googleapis.com/v1beta/models"
DEFAULT_PRIMARY, DEFAULT_FALLBACK = "gemini-3.8-flash", "gemini-flash-lite-latest"
TIMEOUT_SECONDS = 20  # a customer is waiting; past this, try the fallback model
# The first live run spent 91% of its output tokens on thinking and took 11.6 s at the median.
# The work here is copying a decision and citing ids, so thinking is capped. THINKING_LEVEL overrides.
DEFAULT_THINKING_LEVEL = "low"
RETRYABLE_STATUS = {429, 500, 502, 503, 504}  # rate limit or server trouble: another model may answer

# Retry policy. A customer is waiting, so the same model is tried again only when that is cheap.
# Fast failures (a 503 comes back in about 1 s) are retried in the request: in the live runs the
# fallback returned 503 on about half its calls, and three tries turn that into about 1 in 8.
# Slow or long failures (a 20 s timeout, a quota gone for hours) open the breaker instead.
ATTEMPTS_PER_MODEL = 3
BACKOFF_SECONDS = 0.5      # before the second try after a 5xx or a 429 that names no delay; doubles each try
MAX_WAIT_SECONDS = 2.0     # the longest the API may ask us to wait and still get another try
BREAKER_FAILURES = 3       # timed-out requests in a row before a model is skipped
COOL_OFF_SECONDS = 60.0    # how long it is skipped; then one trial request decides


class UnusableOutput(Exception):
    """The model answered, but with nothing that parses as a Draft (blocked, cut off, or malformed)."""


def retry_delay(response) -> float | None:
    """Seconds the API asks us to wait, from the RetryInfo detail of a 429. None if it does not say."""
    try:
        for detail in response.json()["error"]["details"]:
            if detail.get("@type", "").endswith("RetryInfo"):
                return float(detail["retryDelay"].rstrip("s"))
    except (ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


class Breaker:
    """Remembers which models are down so requests stop paying to find out.

    A model is skipped after BREAKER_FAILURES timeouts in a row, or at once when the API says
    how long its quota is gone for. Fast errors (5xx) do not count: skipping saves about a
    second and costs the customer an answer. When the skip ends, the next request tries the
    model: a success closes the breaker, one timeout opens it again. State is per process.
    """

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.failures: dict[str, int] = {}
        self.skip_until: dict[str, float] = {}

    def skip_seconds(self, model: str) -> float:
        return max(0.0, self.skip_until.get(model, 0.0) - self.clock())

    def succeeded(self, model: str) -> None:
        self.failures.pop(model, None)
        self.skip_until.pop(model, None)

    def failed(self, model: str, skip_for: float | None = None) -> None:
        self.failures[model] = self.failures.get(model, 0) + 1
        if skip_for is not None:
            self.skip_until[model] = self.clock() + skip_for
        elif self.failures[model] >= BREAKER_FAILURES:
            self.skip_until[model] = self.clock() + COOL_OFF_SECONDS


def configured_models() -> list[str]:
    return [os.environ.get("PRIMARY_MODEL", DEFAULT_PRIMARY), os.environ.get("FALLBACK_MODEL", DEFAULT_FALLBACK)]


class GeminiClient:
    def __init__(self, models=None, api_key=None, post=httpx.post, sleep=time.sleep, clock=time.monotonic):
        self.models = models or configured_models()
        self.api_key = api_key or os.environ["GEMINI_API_KEY"]
        self.post = post  # post, sleep and clock are injectable so tests need no network and no waiting
        self.sleep = sleep
        self.breaker = Breaker(clock)

    def _call(self, model: str, system: str, user: str, span: dict) -> Draft:
        body = {
            "system_instruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseJsonSchema": Draft.model_json_schema(),
                "thinkingConfig": {"thinkingLevel": os.environ.get("THINKING_LEVEL", DEFAULT_THINKING_LEVEL)},
            },
        }
        response = self.post(f"{API}/{model}:generateContent", headers={"x-goog-api-key": self.api_key},
                             json=body, timeout=TIMEOUT_SECONDS)
        span["status"] = response.status_code
        response.raise_for_status()
        payload = response.json()

        usage = payload.get("usageMetadata", {})
        thinking = usage.get("thoughtsTokenCount", 0)
        span["tokens_in"] = usage.get("promptTokenCount", 0)
        span["tokens_out"] = usage.get("candidatesTokenCount", 0) + thinking  # thinking is billed as output
        span["tokens_thinking"] = thinking
        span["tokens_cached"] = usage.get("cachedContentTokenCount", 0)

        try:
            text = payload["candidates"][0]["content"]["parts"][0]["text"]
            return Draft.model_validate_json(text)
        except (KeyError, IndexError, ValidationError) as error:
            raise UnusableOutput(str(error)[:200]) from error

    def _try(self, model: str, system: str, user: str, tracer) -> Draft | None:
        """One model, at most ATTEMPTS_PER_MODEL calls. None means: move on to the next model."""
        for attempt in range(1, ATTEMPTS_PER_MODEL + 1):
            wait = None  # set when the same model is worth one more call
            try:
                with tracer.span("model", model=model, attempt=attempt) as span:
                    result = self._call(model, system, user, span)
                self.breaker.succeeded(model)
                return result
            except UnusableOutput:
                return None  # the model is up but wrote nothing usable; asking again costs the customer time
            except httpx.TimeoutException:
                self.breaker.failed(model)
                return None  # a timeout already cost TIMEOUT_SECONDS; do not spend it twice
            except httpx.TransportError:  # could not connect: fails in milliseconds, often a network blip
                wait = BACKOFF_SECONDS * 2 ** (attempt - 1)
            except httpx.HTTPStatusError as error:
                status = error.response.status_code
                if status not in RETRYABLE_STATUS:
                    raise  # a bad key or a bad request: no retry and no other model will fix it
                asked = retry_delay(error.response) if status == 429 else None
                if asked is not None and asked > MAX_WAIT_SECONDS:
                    self.breaker.failed(model, skip_for=asked)  # quota is gone for longer than a customer waits
                    return None
                wait = asked if asked is not None else BACKOFF_SECONDS * 2 ** (attempt - 1)
            if attempt < ATTEMPTS_PER_MODEL:
                self.sleep(wait)
        return None  # still failing fast; the next request may try again

    def draft(self, system: str, user: str, tracer) -> tuple[Draft, str]:
        for model in self.models:
            skip = self.breaker.skip_seconds(model)
            if skip:
                with tracer.span("model_skipped", model=model, skip_seconds=round(skip)):
                    continue
            result = self._try(model, system, user, tracer)
            if result is not None:
                return result, model
        raise ModelUnavailable(f"all models failed or are skipped: {self.models}")


if __name__ == "__main__":
    from .build import load_env

    load_env()
    listing = httpx.get(f"{API}?pageSize=200", headers={"x-goog-api-key": os.environ["GEMINI_API_KEY"]}, timeout=30)
    available = sorted(m["name"].removeprefix("models/") for m in listing.json()["models"]
                       if "generateContent" in m.get("supportedGenerationMethods", []))
    for name in configured_models():
        print(f"{name}: {'available' if name in available else 'NOT AVAILABLE to this key'}")
    print("\nModels this key can use:\n  " + "\n  ".join(available))
