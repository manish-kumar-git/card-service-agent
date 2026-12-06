"""The composition root: the one place that picks concrete parts and wires them.

Every other module receives what it needs. To swap the model provider, the
retrieval store or the trace destination, change this file only.
"""
import os
import time
from datetime import date
from pathlib import Path

from . import tools as supplied_tools
from .agent import Agent
from .corpus import Corpus
from .prompting import load_prompt
from .reply import ReplyBuilder
from .retrieve import Retriever
from .rules import Rules
from .trace import JsonlSink


ENV_FILE = Path(__file__).resolve().parent.parent / ".env"
KEY_FOR = {"gemini": "GEMINI_API_KEY", "openai": "OPENAI_API_KEY"}


def load_env(path: Path = ENV_FILE):
    """Read KEY=value lines from a git-ignored .env file. A value already in the environment wins."""
    if path.exists():
        for line in path.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                name, value = line.split("=", 1)
                os.environ.setdefault(name.strip(), value.strip())


def model_provider() -> str | None:
    """MODEL_PROVIDER if set (gemini, openai, or ollama for a local model); otherwise whichever
    provider has a key, Gemini first. None if no key."""
    load_env()
    chosen = os.environ.get("MODEL_PROVIDER")
    if chosen:
        return chosen
    return next((name for name, key in KEY_FOR.items() if os.environ.get(key)), None)


def default_model():
    """The provider adapter, imported only when used so a model-free run loads no provider SDK."""
    provider = model_provider()
    if provider == "gemini":
        from .llm_gemini import GeminiClient

        return GeminiClient()
    if provider == "openai":
        from .llm import ModelClient

        return ModelClient()
    if provider == "ollama":
        from .llm_ollama import OllamaClient

        return OllamaClient()
    raise RuntimeError("No model key found. Set GEMINI_API_KEY or OPENAI_API_KEY (a .env file works), or run without a model.")


def build_agent(*, use_model: bool = True, model=None, tools=supplied_tools, as_of: date | None = None,
                embed="local", sleep=time.sleep, trace_dir: str | None = None) -> Agent:
    """Build an agent.

    use_model=False gives template replies only and needs no API key.
    Pass `model` to supply your own (tests pass a scripted fake).
    """
    if model is None and use_model:
        model = default_model()
    corpus = Corpus()
    rules = Rules(corpus)
    return Agent(
        model=model, tools=tools, corpus=corpus, rules=rules,
        retriever=Retriever(corpus.sections, embed=embed), replies=ReplyBuilder(corpus, rules),
        prompt=load_prompt(), sink=JsonlSink(trace_dir), as_of=as_of, sleep=sleep,
    )
