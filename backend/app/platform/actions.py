from __future__ import annotations

import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from .connectors import SystemError_
from .telemetry import metrics, redact
from .tools import Tool, ToolContext, ToolError, ToolResult

ACTION_TTL_S = 300


@dataclass
class Preview:
    summary: str
    details: list[list[str]]
    warnings: list[str] = field(default_factory=list)
    sources: list[dict] = field(default_factory=list)
    data: dict = field(default_factory=dict)


@dataclass
class Outcome:
    message: str
    reference: str | None = None
    data: dict = field(default_factory=dict)
    link: str | None = None


@dataclass
class ActionSpec:
    name: str
    title: str
    description: str
    input_schema: dict
    preview: Callable[..., Awaitable[Preview]]
    execute: Callable[..., Awaitable[Outcome]]
    scopes: tuple[str, ...] = ("account:read", "service:write")
    label: str = "Preparing your request"
    systems: tuple[str, ...] = ("serviceops",)
    pack: str = ""


@dataclass
class PendingAction:
    action_id: str
    spec: ActionSpec
    args: dict
    preview: Preview
    session_id: str
    customer_id: str
    created: float = field(default_factory=time.time)
    status: str = "pending"


class ActionManager:
    def __init__(self) -> None:
        self.pending: dict[str, PendingAction] = {}
        self.audit: deque[dict] = deque(maxlen=500)

    def as_tool(self, spec: ActionSpec) -> Tool:
        async def handler(ctx: ToolContext, **args) -> ToolResult:
            preview = await spec.preview(ctx, **args)
            prev_id = ctx.session.pending_action_id
            if prev_id and prev_id in self.pending and self.pending[prev_id].status == "pending":
                self.pending[prev_id].status = "superseded"
            aid = "ACT-" + uuid.uuid4().hex[:10].upper()
            self.pending[aid] = PendingAction(aid, spec, args, preview, ctx.session.session_id, ctx.customer_id)
            ctx.session.pending_action_id = aid
            self._audit("proposed", self.pending[aid])
            card = {"type": "action", "action_id": aid, "title": spec.title, "summary": preview.summary,
                    "rows": preview.details, "warnings": preview.warnings, "status": "pending",
                    "expires_in_s": ACTION_TTL_S}
            return ToolResult(
                data={"status": "awaiting_customer_confirmation", "action_id": aid, "summary": preview.summary,
                      "details": dict((r[0], r[1]) for r in preview.details), "warnings": preview.warnings,
                      "instruction": "Do NOT claim this is done. Ask the customer to confirm using the "
                                     "Confirm button or by saying 'yes, confirm'.", **preview.data},
                card=card, sources=preview.sources)

        return Tool(name=spec.name, description=spec.description + " This only PREPARES the request; the "
                    "customer must explicitly confirm before anything is executed.",
                    input_schema=spec.input_schema, handler=handler, kind="action",
                    scopes=spec.scopes, label=spec.label, systems=spec.systems, pack=spec.pack)

    def get_pending(self, session) -> PendingAction | None:
        aid = session.pending_action_id
        pa = self.pending.get(aid) if aid else None
        if pa and pa.status == "pending" and time.time() - pa.created > ACTION_TTL_S:
            pa.status = "expired"
        return pa if pa and pa.status == "pending" else None

    async def decide(self, ctx: ToolContext, action_id: str, decision: str) -> dict:
        pa = self.pending.get(action_id)
        if not pa or pa.session_id != ctx.session.session_id or pa.customer_id != ctx.customer_id:
            metrics.inc("actions.rejected_unauthorised")
            return {"ok": False, "status": "invalid", "message": "That request is not available any more."}
        if pa.status == "pending" and time.time() - pa.created > ACTION_TTL_S:
            pa.status = "expired"
        if pa.status != "pending":
            return {"ok": False, "status": pa.status, "message": f"That request is already {pa.status}."}
        if ctx.session.pending_action_id == action_id:
            ctx.session.pending_action_id = None
        if decision != "confirm":
            pa.status = "cancelled"
            self._audit("cancelled", pa)
            return {"ok": True, "status": "cancelled", "message": "No problem - I haven't submitted anything."}
        missing = [s for s in pa.spec.scopes if s not in ctx.session.scopes]
        if missing:
            pa.status = "rejected"
            self._audit("rejected_scope", pa)
            return {"ok": False, "status": "rejected", "message": "You're not authorised for this action."}
        pa.status = "executing"
        try:
            out = await pa.spec.execute(ctx, idempotency_key=pa.action_id, **pa.args)
        except (SystemError_, ToolError) as e:
            pa.status = "pending"            # same id => safe to retry without duplication
            ctx.session.pending_action_id = pa.action_id
            self._audit("failed", pa, error=str(e))
            msg = e.customer_message() if isinstance(e, SystemError_) else str(e)
            return {"ok": False, "status": "failed", "retryable": True,
                    "message": f"{msg} Nothing was submitted - you can tap Confirm again to retry."}
        pa.status = "completed"
        ctx.connectors.invalidate_customer(ctx.customer_id)
        self._audit("executed", pa, reference=out.reference)
        metrics.inc(f"actions.{pa.spec.name}.executed")
        return {"ok": True, "status": "completed", "message": out.message, "reference": out.reference,
                "link": out.link, "data": out.data, "title": pa.spec.title}

    def _audit(self, event: str, pa: PendingAction, **extra) -> None:
        self.audit.appendleft(redact({"ts": time.time(), "event": event, "action_id": pa.action_id,
                                      "action": pa.spec.name, "customer_id": pa.customer_id,
                                      "session": pa.session_id[:8], "args": pa.args,
                                      "summary": pa.preview.summary, **extra}))
