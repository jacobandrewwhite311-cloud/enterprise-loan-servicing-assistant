from __future__ import annotations

import asyncio
import logging

from ..config import effective_engine
from .actions import ActionManager
from .connectors import ConnectorRegistry
from .context import Session
from .engine import nlu
from .engine.base import LLMUnavailable, TurnContext, stream_text
from .engine.rules import RulesEngine
from .packs import PackRegistry
from .telemetry import TurnTrace, metrics, set_current_trace, traces
from .tools import Emit, ToolContext, ToolExecutor

log = logging.getLogger("conversation")


class ConversationService:
    def __init__(self, registry: PackRegistry, actions: ActionManager, connectors: ConnectorRegistry) -> None:
        self.registry = registry
        self.actions = actions
        self.connectors = connectors
        self.rules = RulesEngine(registry)
        self._llm = None

    @property
    def llm(self):
        if self._llm is None:
            from .engine.llm import LLMEngine
            self._llm = LLMEngine()
        return self._llm

    def _wrap(self, trace: TurnTrace, emit: Emit) -> Emit:
        async def wrapped(ev: dict) -> None:
            if ev["type"] not in ("turn_start",):
                trace.mark("first_event")
            if ev["type"] == "tool_start":
                trace.mark("first_tool")
            if ev["type"] == "text_delta":
                trace.mark("first_text")
            await emit(ev)
        return wrapped

    def _finish(self, trace: TurnTrace) -> dict:
        t = trace.finish()
        traces.add(t)
        ch = trace.channel
        for mark in ("first_event", "first_text", "total"):
            if mark in trace.marks:
                metrics.observe(f"turn.{ch}.{mark}_ms", trace.marks[mark])
                metrics.observe(f"turn.all.{mark}_ms", trace.marks[mark])
        metrics.inc(f"turn.{trace.status}")
        return t

    async def handle_turn(self, session: Session, text: str, channel: str, emit: Emit) -> None:
        engine_name = effective_engine()
        trace = TurnTrace(session.session_id, "turn", text, channel, engine_name)
        set_current_trace(trace)  # contextvar is task-local (each turn runs in its own task)
        out = self._wrap(trace, emit)
        tools = self.registry.tools_for(session.packs)
        executor = ToolExecutor(tools)
        tool_ctx = ToolContext(session, self.connectors, out, services=self)
        tc = TurnContext(session, out, executor, tool_ctx, trace, channel, self)
        session.turns += 1
        session.transcript.append({"role": "user", "text": text, "channel": channel})
        snapshot = len(session.llm_messages)
        await emit({"type": "turn_start", "turn_id": trace.trace_id, "engine": engine_name, "channel": channel})
        reply = ""
        try:
            pa = self.actions.get_pending(session)
            if pa and not nlu.extract_amount(text) and (nlu.is_affirmative(text) or nlu.is_negative(text)):
                trace.engine = "confirmation"
                res = await self._decide(session, pa.action_id, "confirm" if nlu.is_affirmative(text) else "cancel", out, via=channel)
                reply = res["message"]
                await stream_text(out, reply)
                session.llm_messages += [{"role": "user", "content": text}, {"role": "assistant", "content": reply}]
            elif engine_name == "llm":
                try:
                    reply = await self.llm.run_turn(tc, text)
                except LLMUnavailable as e:
                    log.warning("LLM unavailable, serving turn with rules engine: %s", e)
                    metrics.inc("llm.fallback_to_rules")
                    del session.llm_messages[snapshot:]
                    await out({"type": "notice", "level": "warn", "text": "AI model degraded - answered by the deterministic engine."})
                    reply = await self.rules.run_turn(tc, text)
                    trace.engine = "rules(fallback):" + trace.engine.split(":", 1)[-1]
            else:
                reply = await self.rules.run_turn(tc, text)
            session.transcript.append({"role": "assistant", "text": reply, "channel": channel})
        except asyncio.CancelledError:
            trace.status = "cancelled"
            del session.llm_messages[snapshot:]
            session.llm_messages += [{"role": "user", "content": text},
                                     {"role": "assistant", "content": "[The customer interrupted before I finished answering.]"}]
            try:
                await emit({"type": "turn_cancelled", "turn_id": trace.trace_id})
            except Exception:
                pass
            raise
        except Exception as e:  # never leave the customer without a reply
            log.exception("turn failed")
            trace.status = "error"
            del session.llm_messages[snapshot:]
            msg = "Sorry, something went wrong on my side. Please try again, or I can raise a request for a specialist."
            await out({"type": "text_delta", "text": msg})
            session.llm_messages += [{"role": "user", "content": text}, {"role": "assistant", "content": msg}]
        finally:
            t = self._finish(trace)
            try:
                await emit({"type": "turn_end", "turn_id": trace.trace_id, "engine": trace.engine, "status": trace.status,
                            "marks": t["marks"], "spans": len(t["spans"])})
            except Exception:
                pass

    async def confirm_from_ui(self, session: Session, action_id: str, decision: str, emit: Emit) -> None:
        trace = TurnTrace(session.session_id, "action", f"{decision} {action_id}", "ui", "action")
        set_current_trace(trace)
        out = self._wrap(trace, emit)
        await emit({"type": "turn_start", "turn_id": trace.trace_id, "engine": "action", "channel": "ui"})
        try:
            res = await self._decide(session, action_id, decision, out, via="button")
            await stream_text(out, res["message"])
            session.llm_messages += [{"role": "user", "content": f"[Customer pressed {decision.title()} on request {action_id}]"},
                                     {"role": "assistant", "content": res["message"]}]
            session.transcript.append({"role": "assistant", "text": res["message"], "channel": "ui"})
        finally:
            t = self._finish(trace)
            await emit({"type": "turn_end", "turn_id": trace.trace_id, "engine": "action", "status": trace.status, "marks": t["marks"]})

    async def _decide(self, session: Session, action_id: str, decision: str, emit: Emit, via: str) -> dict:
        ctx = ToolContext(session, self.connectors, emit, services=self)
        from .telemetry import current_trace
        tr = current_trace()
        if tr:
            async with tr.span(f"action {decision}", "action", action_id=action_id, via=via):
                res = await self.actions.decide(ctx, action_id, decision)
        else:
            res = await self.actions.decide(ctx, action_id, decision)
        await emit({"type": "action_result", "action_id": action_id, **{k: v for k, v in res.items() if k != "data"}})
        if res.get("status") == "completed":
            await emit({"type": "account_updated"})
        return res
