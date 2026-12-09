from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from .connectors import ConnectorRegistry, SystemError_
from .context import Session
from .telemetry import maybe_span, metrics

Emit = Callable[[dict], Awaitable[None]]


@dataclass
class ToolResult:
    data: dict
    card: dict | None = None
    sources: list[dict] = field(default_factory=list)


class ToolError(Exception):
    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


@dataclass
class Tool:
    name: str
    description: str
    input_schema: dict
    handler: Callable[..., Awaitable[ToolResult]]
    kind: str = "read"              # read | compute | action | document
    scopes: tuple[str, ...] = ("account:read",)
    label: str = "Looking that up"
    systems: tuple[str, ...] = ()
    pack: str = ""

    def to_anthropic(self) -> dict:
        return {"name": self.name, "description": self.description, "input_schema": self.input_schema}


@dataclass
class ToolContext:
    session: Session
    connectors: ConnectorRegistry
    emit: Emit
    services: Any = None            # ActionManager, registry, etc.

    @property
    def customer_id(self) -> str:
        return self.session.customer_id


_TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool, "object": dict, "array": list}


def validate(schema: dict, args: dict) -> dict:
    if not isinstance(args, dict):
        raise ToolError("arguments must be an object")
    props = schema.get("properties", {})
    for req in schema.get("required", []):
        if req not in args or args[req] in (None, ""):
            raise ToolError(f"missing required argument '{req}'")
    clean = {}
    for k, v in args.items():
        if k not in props:
            continue                                   # drop unknown args (e.g. an injected customer_id)
        spec = props[k]
        t = spec.get("type")
        if t == "number" and isinstance(v, str):
            try:
                v = float(v.replace(",", "").replace("₹", ""))
            except ValueError:
                raise ToolError(f"'{k}' must be a number")
        if t == "integer" and isinstance(v, (str, float)):
            try:
                v = int(float(v))
            except ValueError:
                raise ToolError(f"'{k}' must be an integer")
        if t and not isinstance(v, _TYPES[t]) or (t in ("number", "integer") and isinstance(v, bool)):
            raise ToolError(f"'{k}' must be of type {t}")
        if "enum" in spec and v not in spec["enum"]:
            raise ToolError(f"'{k}' must be one of {spec['enum']}")
        if "minimum" in spec and v < spec["minimum"]:
            raise ToolError(f"'{k}' must be >= {spec['minimum']}")
        clean[k] = v
    return clean


class ToolExecutor:
    def __init__(self, tools: dict[str, Tool]) -> None:
        self.tools = tools

    async def run(self, ctx: ToolContext, name: str, args: dict, call_id: str) -> tuple[bool, ToolResult | str]:
        """Returns (ok, ToolResult | customer-safe error message). Never raises for tool failures."""
        tool = self.tools.get(name)
        if tool is None:
            return False, f"Unknown tool {name}"
        await ctx.emit({"type": "tool_start", "id": call_id, "tool": name, "label": tool.label,
                        "kind": tool.kind, "systems": list(tool.systems)})
        t0 = time.perf_counter()
        ok, out = True, None
        async with maybe_span(f"tool {name}", "tool", tool=name) as span:
            try:
                missing = [s for s in tool.scopes if s not in ctx.session.scopes]
                if missing:
                    raise ToolError(f"not authorised ({', '.join(missing)})")
                clean = validate(tool.input_schema, args or {})
                out = await tool.handler(ctx, **clean)
            except ToolError as e:
                ok, out = False, str(e)
            except SystemError_ as e:
                ok, out = False, e.customer_message()
            span["attrs"]["ok"] = ok
        ms = round((time.perf_counter() - t0) * 1000, 1)
        metrics.observe(f"tool.{name}.ms", ms)
        metrics.inc(f"tool.{name}.{'ok' if ok else 'error'}")
        stale = ok and any(s.get("stale") for s in out.sources)
        await ctx.emit({"type": "tool_end", "id": call_id, "tool": name, "ok": ok, "ms": ms, "stale": stale,
                        "error": None if ok else out})
        if ok and out.card:
            card = dict(out.card)
            card.setdefault("sources", out.sources)
            await ctx.emit({"type": "card", "card": card, "tool": name})
        return ok, out
