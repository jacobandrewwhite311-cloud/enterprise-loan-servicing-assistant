from __future__ import annotations

import contextlib
import re
import time
import uuid
from collections import Counter, defaultdict, deque
from contextvars import ContextVar

_PII = [
    (re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b"), "[PAN]"),
    (re.compile(r"(?<!\d)(?:\+?91[\s-]?)?[6-9]\d{9}(?!\d)"), "[PHONE]"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"), "[EMAIL]"),
    (re.compile(r"\b\d{12,19}\b"), "[ACCOUNT]"),
]


def redact(value):
    if isinstance(value, str):
        for rx, rep in _PII:
            value = rx.sub(rep, value)
        return value
    if isinstance(value, dict):
        return {k: redact(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    return value


class Histogram:
    def __init__(self, maxlen: int = 5000) -> None:
        self.values: deque[float] = deque(maxlen=maxlen)
        self.count = 0

    def observe(self, v: float) -> None:
        self.values.append(v)
        self.count += 1

    def pct(self, p: float) -> float | None:
        if not self.values:
            return None
        s = sorted(self.values)
        k = min(len(s) - 1, max(0, int(round(p / 100 * (len(s) - 1)))))
        return round(s[k], 1)

    def summary(self) -> dict:
        return {"count": self.count, "p50": self.pct(50), "p90": self.pct(90), "p95": self.pct(95),
                "p99": self.pct(99), "max": round(max(self.values), 1) if self.values else None}


class Metrics:
    def __init__(self) -> None:
        self.hist: dict[str, Histogram] = defaultdict(Histogram)
        self.counters: Counter = Counter()

    def observe(self, name: str, ms: float) -> None:
        self.hist[name].observe(ms)

    def inc(self, name: str, n: int = 1) -> None:
        self.counters[name] += n

    def snapshot(self, prefix: str | None = None) -> dict:
        return {
            "histograms": {k: v.summary() for k, v in sorted(self.hist.items()) if not prefix or k.startswith(prefix)},
            "counters": {k: v for k, v in sorted(self.counters.items()) if not prefix or k.startswith(prefix)},
        }

    def reset(self) -> None:
        self.hist.clear()
        self.counters.clear()


metrics = Metrics()
_current_trace: ContextVar["TurnTrace | None"] = ContextVar("current_trace", default=None)


class TurnTrace:
    def __init__(self, session_id: str, kind: str, text: str = "", channel: str = "text", engine: str = "") -> None:
        self.trace_id = uuid.uuid4().hex[:16]
        self.session_id = session_id
        self.kind = kind
        self.channel = channel
        self.engine = engine
        self.text = redact(text)[:200]
        self.t0 = time.perf_counter()
        self.started_at = time.time()
        self.spans: list[dict] = []
        self.marks: dict[str, float] = {}
        self.status = "ok"

    def now_ms(self) -> float:
        return round((time.perf_counter() - self.t0) * 1000, 1)

    def mark(self, name: str) -> None:
        if name not in self.marks:
            self.marks[name] = self.now_ms()

    @contextlib.asynccontextmanager
    async def span(self, name: str, kind: str, **attrs):
        start = self.now_ms()
        rec = {"name": name, "kind": kind, "start_ms": start, "dur_ms": None, "status": "ok", "attrs": redact(attrs)}
        self.spans.append(rec)
        try:
            yield rec
        except BaseException as e:
            rec["status"] = "cancelled" if type(e).__name__ == "CancelledError" else "error"
            rec["attrs"]["error"] = redact(str(e))[:200]
            raise
        finally:
            rec["dur_ms"] = round(self.now_ms() - start, 1)

    def finish(self) -> dict:
        total = self.now_ms()
        self.marks["total"] = total
        return self.to_dict()

    def to_dict(self) -> dict:
        return {"trace_id": self.trace_id, "session_id": self.session_id[:8], "kind": self.kind,
                "channel": self.channel, "engine": self.engine, "text": self.text, "status": self.status,
                "started_at": self.started_at, "marks": self.marks, "spans": self.spans}


class TraceStore:
    def __init__(self, maxlen: int = 300) -> None:
        self.items: deque[dict] = deque(maxlen=maxlen)

    def add(self, t: dict) -> None:
        self.items.appendleft(t)

    def recent(self, n: int = 30, session_prefix: str | None = None) -> list[dict]:
        out = [t for t in self.items if not session_prefix or t["session_id"] == session_prefix[:8]]
        return out[:n]


traces = TraceStore()


def current_trace() -> TurnTrace | None:
    return _current_trace.get()


def set_current_trace(t: TurnTrace | None):
    return _current_trace.set(t)


@contextlib.asynccontextmanager
async def maybe_span(name: str, kind: str, **attrs):
    t = current_trace()
    if t is None:
        yield {"attrs": {}}
        return
    async with t.span(name, kind, **attrs) as rec:
        yield rec
