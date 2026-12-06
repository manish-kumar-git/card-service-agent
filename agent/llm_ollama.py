"""The local-model adapter: a model served by Ollama on this machine.

Nothing leaves the machine, so there is no key, no quota and no per-token cost;
the price is a smaller model and local latency. It satisfies ports.DraftingModel,
the same interface as the hosted adapters; build.py picks one (MODEL_PROVIDER=ollama).

    ollama serve & ollama pull qwen3:14b
    MODEL_PROVIDER=ollama python -m evals.run --label local
"""
import os

import httpx
from pydantic import ValidationError

from .ports import ModelUnavailable
from .schema import Draft

DEFAULT_URL = "http://localhost:11434"
DEFAULT_MODEL = "qwen3:14b"
TIMEOUT_SECONDS = 120   # the first call loads the model into memory
CONTEXT_TOKENS = 8192   # Ollama's default window is smaller than our prompt and truncates it silently


class OllamaClient:
    def __init__(self, model=None, url=None, post=httpx.post):
        self.models = [model or os.environ.get("LOCAL_MODEL", DEFAULT_MODEL)]
        self.url = url or os.environ.get("OLLAMA_URL", DEFAULT_URL)
        self.post = post  # injectable so tests need no server

    def draft(self, system: str, user: str, tracer) -> tuple[Draft, str]:
        model = self.models[0]
        body = {
            "model": model, "stream": False,
            "think": False,  # the decision is already made in code; the model only writes it up
            "format": Draft.model_json_schema(),  # output is constrained to the schema while decoding
            "options": {"temperature": 0, "num_ctx": CONTEXT_TOKENS},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        }
        try:
            with tracer.span("model", model=model) as span:
                response = self.post(f"{self.url}/api/chat", json=body, timeout=TIMEOUT_SECONDS)
                span["status"] = response.status_code
                response.raise_for_status()
                payload = response.json()
                span["tokens_in"] = payload.get("prompt_eval_count", 0)
                span["tokens_out"] = payload.get("eval_count", 0)
                return Draft.model_validate_json(payload["message"]["content"]), model
        except (httpx.HTTPError, KeyError, ValidationError) as error:
            # One local model and no second one to try: the agent falls back to its template reply.
            raise ModelUnavailable(f"{model} at {self.url}: {type(error).__name__}") from error
