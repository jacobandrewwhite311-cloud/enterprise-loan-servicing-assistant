from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any


@dataclass
class Session:
    customer_id: str
    customer_name: str
    scopes: list[str]
    packs: list[str]
    session_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    created_at: float = field(default_factory=time.time)
    llm_messages: list[dict] = field(default_factory=list)
    transcript: list[dict] = field(default_factory=list)
    slots: dict[str, Any] = field(default_factory=dict)
    pending_action_id: str | None = None
    snapshot: dict = field(default_factory=dict)
    turns: int = 0
    msg_times: list[float] = field(default_factory=list)

    def remember(self, **kv: Any) -> None:
        for k, v in kv.items():
            if v is not None:
                self.slots[k] = v

    def rate_limited(self, per_minute: int) -> bool:
        now = time.time()
        self.msg_times = [t for t in self.msg_times if now - t < 60]
        if len(self.msg_times) >= per_minute:
            return True
        self.msg_times.append(now)
        return False


class SessionStore:
    def __init__(self) -> None:
        self._s: dict[str, Session] = {}

    def put(self, s: Session) -> Session:
        self._s[s.session_id] = s
        return s

    def get(self, sid: str) -> Session | None:
        return self._s.get(sid)

    def delete(self, sid: str) -> None:
        self._s.pop(sid, None)

    def count(self) -> int:
        return len(self._s)
