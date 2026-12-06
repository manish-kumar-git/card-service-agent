"""The model call: structured output, a fallback model, token accounting.

Model names come from the environment so they can be changed without a code
edit. The defaults below must be checked against the provider's current model
list before the first live run (`python -m agent.llm` prints what the key can use).
"""
import os

from openai import APIConnectionError, APITimeoutError, InternalServerError, OpenAI, RateLimitError

from .ports import ModelUnavailable
from .schema import Draft

DEFAULT_PRIMARY, DEFAULT_FALLBACK = "gpt-5.4", "gpt-5.4-mini"
TIMEOUT_SECONDS = 30

# Errors where trying another model can help. A bad request or a bad key cannot
# be fixed by a different model, so those are allowed to surface.
RETRYABLE = (APITimeoutError, APIConnectionError, RateLimitError, InternalServerError)


def configured_models() -> list[str]:
    """Primary then fallback, read from the environment when the client is built, not at import."""
    return [os.environ.get("PRIMARY_MODEL", DEFAULT_PRIMARY), os.environ.get("FALLBACK_MODEL", DEFAULT_FALLBACK)]


class ModelClient:
    def __init__(self, models=None, client=None):
        self.models = models or configured_models()
        self.client = client or OpenAI(timeout=TIMEOUT_SECONDS, max_retries=0)

    def draft(self, system: str, user: str, tracer) -> tuple[Draft, str]:
        for model in self.models:
            try:
                with tracer.span("model", model=model) as span:
                    response = self.client.responses.parse(
                        model=model, instructions=system, input=user, text_format=Draft,
                    )
                    usage = response.usage
                    span["tokens_in"] = usage.input_tokens
                    span["tokens_out"] = usage.output_tokens
                    span["tokens_cached"] = usage.input_tokens_details.cached_tokens
                    if response.output_parsed is None:
                        raise ValueError("the model returned no parsed output")
                    return response.output_parsed, model
            except RETRYABLE:
                continue  # the failed span is already recorded with its error class
        raise ModelUnavailable(f"all models failed: {self.models}")


if __name__ == "__main__":
    available = sorted(model.id for model in OpenAI().models.list())
    for name in configured_models():
        print(f"{name}: {'available' if name in available else 'NOT AVAILABLE to this key'}")
    print("\nModels this key can use:\n  " + "\n  ".join(available))
