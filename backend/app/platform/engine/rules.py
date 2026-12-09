from __future__ import annotations

import asyncio
import itertools

from ..packs import Intent, PackRegistry
from ..tools import ToolError, ToolResult
from . import nlu
from .base import TurnContext, stream_text

_ids = itertools.count(1)


class RuleContext:
    def __init__(self, tc: TurnContext, text: str) -> None:
        self.tc = tc
        self.text = text
        self.session = tc.session
        self.slots = tc.session.slots
        self.ents = nlu.entities(text)

    async def call(self, tool: str, _silent: bool = False, **args) -> ToolResult:
        args = {k: v for k, v in args.items() if v is not None}
        ctx = self.tc.tool_ctx
        if _silent:
            async def quiet(ev):
                if ev["type"] not in ("card",):
                    await self.tc.emit(ev)
            from ..tools import ToolContext
            ctx = ToolContext(ctx.session, ctx.connectors, quiet, ctx.services)
        ok, res = await self.tc.executor.run(ctx, tool, args, f"r{next(_ids)}")
        if not ok:
            raise ToolError(res)
        return res


class RulesEngine:
    name = "rules"

    def __init__(self, registry: PackRegistry) -> None:
        self.registry = registry

    def select(self, text: str, intents: list[Intent]) -> list[tuple[Intent, object]]:
        cands = [(i, m) for i in intents if (m := i.match(text))]
        cands.sort(key=lambda x: -x[0].priority)
        chosen: list[tuple[Intent, object]] = []
        for it, m in cands:
            if any(not (m.end() <= m2.start() or m.start() >= m2.end()) for _, m2 in chosen):
                continue
            if any(c[0].name == it.name for c in chosen):
                continue
            chosen.append((it, m))
        chosen.sort(key=lambda x: x[1].start())
        return chosen[:3]

    async def run_turn(self, tc: TurnContext, text: str) -> str:
        rc = RuleContext(tc, text)
        packs = self.registry.resolve(tc.session.packs)
        intents = [i for p in packs for i in p.intents]
        by_name = {i.name: i for i in intents}
        chosen = self.select(text, intents)
        handlers = [i.handler for i, _ in chosen]
        names = [i.name for i, _ in chosen]

        if not handlers:
            topic = rc.slots.get("last_topic")
            affirm = nlu.is_affirmative(text)
            follow = {
                "prepayment": "prepay_request" if affirm else ("prepay" if rc.ents["amount"] or rc.ents["effect"] else None),
                "waiver_offer": "waiver" if affirm else None,
                "card_dispute_offer": "card_dispute" if affirm else None,
                "card_emi": "card_emi" if (affirm or rc.ents["months"]) else None,
                "foreclosure": "prepay" if rc.ents["amount"] else None,
            }.get(topic)
            if follow is None and rc.ents["amount"] and "prepay" in by_name:
                follow = "prepay"
            if follow and follow in by_name:
                if follow == "card_emi" and affirm:
                    rc.text = "convert it"
                handlers, names = [by_name[follow].handler], [follow]
            else:
                fb = next((p.fallback for p in reversed(packs) if p.fallback), None)
                handlers, names = ([fb], ["fallback"]) if fb else ([], [])
        tc.trace.engine = f"rules:{'+'.join(names)}"

        async def safe(h):
            try:
                return await h(rc)
            except ToolError as e:
                return f"Sorry - {e}"

        results = await asyncio.gather(*(safe(h) for h in handlers)) if handlers else ["Sorry, I didn't catch that."]
        reply = "\n\n".join(r for r in results if r)
        await stream_text(tc.emit, reply)
        tc.session.llm_messages.append({"role": "user", "content": text})
        tc.session.llm_messages.append({"role": "assistant", "content": reply})
        return reply
