from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from .actions import ActionManager, ActionSpec
from .tools import Tool


@dataclass
class Intent:
    name: str
    patterns: list[str]
    handler: Callable[..., Awaitable[str]]
    priority: int = 50
    compiled: list[re.Pattern] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.compiled = [re.compile(p, re.I) for p in self.patterns]

    def match(self, text: str) -> re.Match | None:
        best = None
        for rx in self.compiled:
            m = rx.search(text)
            if m and (best is None or m.start() < best.start()):
                best = m
        return best


@dataclass
class WorkflowPack:
    id: str
    name: str
    tagline: str
    system_prompt: str
    tools: list[Tool] = field(default_factory=list)
    actions: list[ActionSpec] = field(default_factory=list)
    intents: list[Intent] = field(default_factory=list)
    suggestions: list[str] = field(default_factory=list)
    overview: Callable[..., Awaitable[dict]] | None = None
    requires: list[str] = field(default_factory=list)
    eligible: Callable[[dict], bool] = lambda snapshot: True
    fallback: Callable[..., Awaitable[str]] | None = None


class PackRegistry:
    def __init__(self, actions: ActionManager) -> None:
        self.actions = actions
        self.packs: dict[str, WorkflowPack] = {}

    def register(self, pack: WorkflowPack) -> None:
        for t in pack.tools:
            t.pack = pack.id
        for a in pack.actions:
            a.pack = pack.id
        self.packs[pack.id] = pack

    def resolve(self, ids: list[str]) -> list[WorkflowPack]:
        seen: list[str] = []

        def add(pid: str) -> None:
            if pid in seen or pid not in self.packs:
                return
            for dep in self.packs[pid].requires:
                add(dep)
            seen.append(pid)

        for i in ids:
            add(i)
        return [self.packs[p] for p in seen]

    def tools_for(self, ids: list[str]) -> dict[str, Tool]:
        out: dict[str, Tool] = {}
        for p in self.resolve(ids):
            for t in p.tools:
                out[t.name] = t
            for a in p.actions:
                out[a.name] = self.actions.as_tool(a)
        return out

    def intents_for(self, ids: list[str]) -> list[Intent]:
        return [i for p in self.resolve(ids) for i in p.intents]

    def public(self) -> list[dict]:
        return [{"id": p.id, "name": p.name, "tagline": p.tagline, "requires": p.requires,
                 "tools": [t.name for t in p.tools], "actions": [a.name for a in p.actions],
                 "intents": [i.name for i in p.intents], "suggestions": p.suggestions}
                for p in self.packs.values()]
