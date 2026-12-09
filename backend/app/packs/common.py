from __future__ import annotations

import asyncio
from datetime import date

from ..domain.finance import fmt_inr
from ..platform.actions import ActionSpec, Outcome, Preview
from ..platform.packs import Intent, WorkflowPack
from ..platform.tools import Tool, ToolContext, ToolError, ToolResult


def d(iso: str | None) -> str:
    return date.fromisoformat(iso[:10]).strftime("%d %b %Y") if iso else "-"


def inr(x: float, dec: int = 0) -> str:
    return fmt_inr(x, dec)


def today(ctx: ToolContext | None = None) -> date:
    from ..systems import data as D
    return date.fromisoformat(D.DB["today"])


def policy_source(c: dict) -> dict:
    return {"system": "policy", "record": f"{c['id']} v{c['version']}", "title": c["title"], "text": c["text"]}


async def get_clause(ctx: ToolContext, product: str, topic: str, as_of: date | None = None) -> tuple[dict, dict]:
    params = {"product": product, "topic": topic}
    if as_of:
        params["as_of"] = as_of.isoformat()
    res = await ctx.connectors.policy.get("/clauses", params=params)
    clauses = res.data["clauses"]
    if not clauses:
        raise ToolError(f"No policy found for {topic}")
    return clauses[0], policy_source(clauses[0])


async def gather(*aws):
    return await asyncio.gather(*aws)


def obj(props: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props, "required": required or [], "additionalProperties": False}


async def get_customer_profile(ctx: ToolContext) -> ToolResult:
    r = await ctx.connectors.crm.get(f"/customers/{ctx.customer_id}", customer_id=ctx.customer_id)
    c = r.data
    data = {k: c[k] for k in ("customer_id", "name", "city", "segment", "preferred_language", "kyc_status",
                              "customer_since", "products", "phone", "email")}
    data["recent_interactions"] = c["interactions"][:5]
    return ToolResult(data=data, sources=[r.source(ctx.customer_id)])


async def search_policies(ctx: ToolContext, query: str, product: str | None = None) -> ToolResult:
    params = {"q": query, "k": 3}
    if product:
        params["product"] = product
    r = await ctx.connectors.policy.get("/search", params=params)
    hits = r.data["results"]
    return ToolResult(
        data={"query": query, "results": [{"clause": f"{h['id']} v{h['version']}", "title": h["title"],
                                           "text": h["text"], "product": h["product"]} for h in hits]},
        card={"type": "policy", "title": "Relevant policy", "clauses": [policy_source(h) for h in hits]} if hits else None,
        sources=[policy_source(h) for h in hits])


async def get_service_requests(ctx: ToolContext) -> ToolResult:
    r = await ctx.connectors.serviceops.get("/requests", customer_id=ctx.customer_id,
                                            params={"customer_id": ctx.customer_id})
    reqs = r.data["requests"]
    rows = [[x["request_id"], x["type"].replace("_", " ").title(), x["status"], d(x["created_at"]), x["summary"]] for x in reqs[:8]]
    return ToolResult(
        data={"requests": [{k: x[k] for k in ("request_id", "type", "status", "created_at", "summary", "sla")} for x in reqs]},
        card={"type": "table", "title": "Your service requests", "columns": ["Request", "Type", "Status", "Created", "Summary"],
              "rows": rows} if rows else None,
        sources=[r.source("service requests")])


async def _ticket_preview(ctx: ToolContext, category: str, summary: str, urgency: str = "normal") -> Preview:
    return Preview(summary=f"Raise a {category.replace('_', ' ')} request: {summary}",
                   details=[["Category", category.replace("_", " ").title()], ["Description", summary],
                            ["Priority", urgency.title()], ["Response time", "Within 2 working days" if urgency == "normal" else "Call-back within 4 hours"]])


async def _ticket_execute(ctx: ToolContext, idempotency_key: str, category: str, summary: str, urgency: str = "normal") -> Outcome:
    r = await ctx.connectors.serviceops.post("/requests", {
        "customer_id": ctx.customer_id, "type": "GENERAL" if category != "complaint" else "COMPLAINT",
        "summary": summary, "details": {"category": category, "urgency": urgency, "channel": "AI assistant",
                                        "transcript_ref": ctx.session.session_id[:8]},
        "sla": "Within 2 working days" if urgency == "normal" else "Call-back within 4 hours"},
        customer_id=ctx.customer_id, idempotency_key=idempotency_key)
    return Outcome(message=f"I've raised request {r.data['request_id']}. Our team will get back to you "
                           f"{'within 2 working days' if urgency == 'normal' else 'with a call-back within 4 hours'}, "
                           f"and they'll have this conversation's context so you won't need to repeat yourself.",
                   reference=r.data["request_id"])


async def i_requests(rc) -> str:
    res = await rc.call("get_service_requests")
    reqs = res.data["requests"]
    if not reqs:
        return "You don't have any service requests on record."
    open_ = [r for r in reqs if r["status"] not in ("Closed",)]
    lines = [f"- **{r['request_id']}** · {r['type'].replace('_', ' ').title()} · {r['status']}" + (f" ({r['sla']})" if r.get("sla") else "") for r in reqs[:5]]
    return f"You have {len(open_)} open request{'s' if len(open_) != 1 else ''}:\n" + "\n".join(lines)


async def i_human(rc) -> str:
    await rc.call("create_service_ticket", category="complaint" if "complain" in rc.text.lower() else "callback",
                  summary="Customer asked to speak to a specialist: " + rc.text[:140], urgency="high")
    return ("I can arrange a call-back from a specialist within 4 hours, with the full context of this conversation. "
            "Please confirm the request above, or tell me what you'd like help with and I'll try to resolve it right now.")


async def i_greet(rc) -> str:
    return (f"Hi {rc.session.customer_name.split()[0]}! I can explain your EMIs and payments, run prepayment and "
            "foreclosure calculations, raise requests, and help with your credit card. What would you like to do?")


async def i_help(rc) -> str:
    return ("Here's what I can do right now:\n- Explain EMI changes and failed payments\n- Calculate prepayment savings "
            "and foreclosure amounts\n- Raise prepayment requests and charge waivers\n- Generate statements\n"
            "- Card dues, transactions, EMI conversion, disputes and card blocking")


async def i_thanks(rc) -> str:
    return "You're welcome! Is there anything else I can help you with?"


async def core_fallback(rc) -> str:
    res = await rc.call("search_policies", query=rc.text)
    hits = res.data["results"]
    if not hits:
        return ("I'm not sure I understood that. You can ask me things like \"Why did my EMI change?\", "
                "\"What if I prepay ₹50,000?\" or \"Show my failed payments\".")
    h = hits[0]
    return f"Here's what our policy says ({h['title']}, {h['clause']}):\n\n{h['text']}"


def core_pack() -> WorkflowPack:
    return WorkflowPack(
        id="core", name="Customer core", tagline="Identity, policies, service requests and escalation",
        system_prompt=("Core capabilities: customer profile (CRM), policy knowledge search, service request "
                       "tracking, and raising a general ticket or specialist call-back."),
        tools=[
            Tool("get_customer_profile", "Get the authenticated customer's profile from CRM, including products held and recent interactions/notifications sent.",
                 obj({}), get_customer_profile, label="Opening your profile", systems=("crm",)),
            Tool("search_policies", "Search the product policy knowledge base (prepayment, foreclosure, charges, waivers, rate resets, card fees, disputes). Returns versioned clauses to cite.",
                 obj({"query": {"type": "string"}, "product": {"type": "string", "enum": ["personal_loan_floating", "personal_loan_fixed", "credit_card"]}}, ["query"]),
                 search_policies, label="Checking the policy", systems=("policy",)),
            Tool("get_service_requests", "List the customer's service requests and their current status.",
                 obj({}), get_service_requests, label="Checking your requests", systems=("serviceops",)),
        ],
        actions=[ActionSpec(
            "create_service_ticket", "Raise a service request",
            "Raise a general service request, complaint, or a specialist call-back when the customer asks for a human or the issue can't be resolved with other tools.",
            obj({"category": {"type": "string", "enum": ["general", "complaint", "callback"]},
                 "summary": {"type": "string"}, "urgency": {"type": "string", "enum": ["normal", "high"]}},
                ["category", "summary"]),
            _ticket_preview, _ticket_execute, label="Preparing your request")],
        intents=[
            Intent("service_requests", [r"\b(my|open|status of( my)?)\s+(service )?(requests?|tickets?|complaints?)\b", r"\btrack\b.*\brequest"], i_requests, 40),
            Intent("human", [r"\b(human|real person|agent|specialist|supervisor|escalate|complain)"], i_human, 30),
            Intent("help", [r"\bwhat can you do\b", r"^\s*help\b"], i_help, 10),
            Intent("greet", [r"^\s*(hi|hello|hey|good (morning|afternoon|evening))\b[\s!.]*$"], i_greet, 5),
            Intent("thanks", [r"^\s*(thanks|thank you|thx|great,? thanks)\b"], i_thanks, 5),
        ],
        fallback=core_fallback,
    )
