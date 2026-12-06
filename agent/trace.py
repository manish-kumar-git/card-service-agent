"""Traces: one record per span, grouped by trace id.

`Tracer` only collects spans for one request. Where they go is the sink's job:
`JsonlSink` appends JSON lines to a file. A hosted tracer is another class with
the same `write(spans)` method (see ports.TraceSink).

Traces hold the customer's question and account-derived values. That is fine
for synthetic data and a blocker for production until fields are redacted.
"""
import json
import os
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


class JsonlSink:
    def __init__(self, directory: str | None = None):
        self.directory = Path(directory or os.environ.get("TRACE_DIR", "traces"))

    def write(self, spans: list[dict]) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with open(self.directory / "traces.jsonl", "a") as sink:
            for span in spans:
                sink.write(json.dumps({"at": stamp, **span}) + "\n")


class Tracer:
    def __init__(self, sink=None):
        self.trace_id = uuid.uuid4().hex[:12]
        self.spans = []
        self.sink = sink

    @contextmanager
    def span(self, name: str, **attributes):
        record = {"trace_id": self.trace_id, "span": name, "error": None, **attributes}
        started = time.perf_counter()
        try:
            yield record  # the caller adds fields such as token counts
        except Exception as error:
            record["error"] = type(error).__name__
            raise
        finally:
            record["ms"] = round((time.perf_counter() - started) * 1000, 1)
            self.spans.append(record)

    def total(self, key: str) -> float:
        return sum(span.get(key) or 0 for span in self.spans)

    def flush(self):
        if self.sink:
            self.sink.write(self.spans)
