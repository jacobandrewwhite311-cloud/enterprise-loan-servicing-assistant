from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from ..context import Session
from ..telemetry import TurnTrace
from ..tools import Emit, ToolContext, ToolExecutor


@dataclass
class TurnContext:
    session: Session
    emit: Emit
    executor: ToolExecutor
    tool_ctx: ToolContext
    trace: TurnTrace
    channel: str
    services: Any


class LLMUnavailable(Exception):
    """Raised before any text reached the customer, so the turn can be served by the rules engine."""

_SENT = re.compile(r"(?<=[.!?])\s+(?=[A-Z₹\"(*-])|\n+")


async def stream_text(emit: Emit, text: str) -> None:
    """Emit a pre-composed answer sentence-by-sentence so the client (and TTS) start immediately."""
    parts = [p for p in _SENT.split(text)]
    pos = 0
    for p in parts:
        idx = text.find(p, pos)
        chunk = text[pos: idx + len(p)] if idx >= 0 else p
        pos = idx + len(p) if idx >= 0 else pos
        if chunk:
            await emit({"type": "text_delta", "text": chunk})
    if pos < len(text):
        await emit({"type": "text_delta", "text": text[pos:]})
