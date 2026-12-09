from __future__ import annotations

import re
from datetime import date

from ..domain import finance as F
from ..platform.actions import ActionSpec, Outcome, Preview
from ..platform.packs import Intent, WorkflowPack
from ..platform.tools import Tool, ToolContext, ToolError, ToolResult
from .common import d, gather, get_clause, inr, obj, policy_source, today


async def _cards(ctx):
    return await ctx.connectors.cards.get("/cards", customer_id=ctx.customer_id, params={"customer_id": ctx.customer_id})


async def _card(ctx) -> tuple[dict, object]:
    r = await _cards(ctx)
    cards = [c for c in r.data["cards"]]
    if not cards:
        raise ToolError("You don't have a credit card with us.")
    ctx.session.remember(card_id=cards[0]["card_id"])
    return cards[0], r


async def _txns(ctx, card_id: str, days: int = 45):
    return await ctx.connectors.cards.get(f"/cards/{card_id}/transactions", customer_id=ctx.customer_id, params={"days": days})


async def t_card_summary(ctx: ToolContext) -> ToolResult:
    c, r = await _card(ctx)
    fees, src = await get_clause(ctx, "credit_card", "charges")
    rows = [["Card", f"{c['product']} · {c['masked']}"], ["Status", c["status"]],
            ["Statement balance", inr(c["statement_balance"], 2)], ["Minimum due", inr(c["min_due"], 2)],
            ["Payment due date", d(c["due_date"])], ["Unbilled", inr(c["unbilled"], 2)],
            ["Available limit", f"{inr(c['available_limit'])} of {inr(c['credit_limit'])}"], ["Reward points", f"{c['rewards_points']:,}"]]
    interest_if_min = F.r2((c["statement_balance"] - c["min_due"]) * fees["params"]["finance_charge_pct_pm"] / 100)
    return ToolResult(data={**c, "finance_charge_if_only_min_paid_approx": interest_if_min,
                            "fees_policy": f"{fees['id']}: {fees['text']}"},
                      card={"type": "kv", "title": f"{c['product']} card", "rows": rows}, sources=[r.source(c["card_id"]), src])


async def t_card_txns(ctx: ToolContext, days: int = 30, merchant: str | None = None, min_amount: float | None = None) -> ToolResult:
    c, _ = await _card(ctx)
    r = await _txns(ctx, c["card_id"], days)
    tx = r.data["transactions"]
    if merchant:
        tx = [t for t in tx if merchant.lower() in t["merchant"].lower()]
    if min_amount:
        tx = [t for t in tx if t["amount"] >= min_amount]
    seen: dict = {}
    for t in tx:
        k = (t["merchant"], t["amount"], t["date"])
        if k in seen:
            t["possible_duplicate_of"] = seen[k]
        seen.setdefault(k, t["txn_id"])
    rows = [[d(t["date"]), t["merchant"], t["category"], inr(t["amount"], 2),
             "Possible duplicate" if t.get("possible_duplicate_of") else ("Disputed" if t["disputed"] else ("EMI" if t["emi_converted"] else ""))] for t in tx[:15]]
    return ToolResult(data={"card_id": c["card_id"], "days": days, "count": len(tx), "total": F.r2(sum(t["amount"] for t in tx)),
                            "transactions": tx[:25]},
                      card={"type": "table", "title": f"Card transactions · last {days} days", "columns": ["Date", "Merchant", "Category", "Amount", "Flag"], "rows": rows},
                      sources=[r.source(f"{c['card_id']} transactions")])


async def _emi_quote(ctx, txn_id: str | None, tenure_months: int):
    c, _ = await _card(ctx)
    r = await _txns(ctx, c["card_id"], 60)
    clause, src = await get_clause(ctx, "credit_card", "emi_conversion")
    p = clause["params"]
    tx = r.data["transactions"]
    if txn_id:
        t = next((x for x in tx if x["txn_id"] == txn_id.upper()), None)
        if not t:
            raise ToolError("I couldn't find that transaction.")
    else:
        elig = [x for x in tx if x["amount"] >= p["min_amount"] and not x["emi_converted"]]
        if not elig:
            raise ToolError(f"None of your recent purchases are {inr(p['min_amount'])} or more, so there's nothing to convert.")
        t = max(elig, key=lambda x: x["amount"])
    issues = []
    age = (today() - date.fromisoformat(t["date"])).days
    if t["amount"] < p["min_amount"]:
        issues.append(f"Only purchases of {inr(p['min_amount'])} or more can be converted.")
    if age > p["max_age_days"]:
        issues.append(f"Only purchases from the last {p['max_age_days']} days can be converted.")
    if t["emi_converted"]:
        issues.append("This purchase is already on EMI.")
    if str(tenure_months) not in p["rates"]:
        raise ToolError("EMI tenure must be 3, 6, 9 or 12 months.")
    q = F.card_emi_quote(t["amount"], p["rates"][str(tenure_months)], tenure_months, p["fee_pct"], p["min_fee"], p["gst_pct"])
    alts = {m: F.card_emi_quote(t["amount"], p["rates"][m], int(m), p["fee_pct"], p["min_fee"], p["gst_pct"]) for m in p["rates"]}
    ctx.session.remember(txn_id=t["txn_id"], emi_tenure=tenure_months, last_topic="card_emi")
    return c, t, q, alts, issues, [r.source(t["txn_id"]), src], clause


async def t_emi_quote(ctx: ToolContext, tenure_months: int = 6, txn_id: str | None = None) -> ToolResult:
    c, t, q, alts, issues, sources, clause = await _emi_quote(ctx, txn_id, tenure_months)
    rows = [[f"{m} months", f"{a['annual_rate_pct']}%", inr(a["monthly_emi"], 2), inr(a["total_interest"], 2),
             inr(a["processing_fee"] + a["gst_on_fee"], 2), inr(a["total_cost"], 2)] for m, a in alts.items()]
    return ToolResult(data={"transaction": {k: t[k] for k in ("txn_id", "merchant", "amount", "date")}, "eligible": not issues,
                            "issues": issues, "quote": q, "all_tenures": alts, "policy": f"{clause['id']}: {clause['text']}"},
                      card={"type": "table", "title": f"EMI options · {t['merchant']} {inr(t['amount'])} ({d(t['date'])})",
                            "columns": ["Tenure", "Rate", "Monthly EMI", "Interest", "Fee + GST", "Total cost"], "rows": rows,
                            "notes": issues or [f"Policy {clause['id']}: {clause['text']}"]},
                      sources=sources)


async def emi_preview(ctx, tenure_months: int = 6, txn_id: str | None = None) -> Preview:
    c, t, q, alts, issues, sources, _ = await _emi_quote(ctx, txn_id, tenure_months)
    if issues:
        raise ToolError(" ".join(issues))
    return Preview(summary=f"Convert {t['merchant']} purchase of {inr(t['amount'])} into {tenure_months} EMIs of {inr(q['monthly_emi'], 2)}.",
                   details=[["Purchase", f"{t['merchant']} · {d(t['date'])} · {inr(t['amount'], 2)}"],
                            ["Tenure", f"{tenure_months} months at {q['annual_rate_pct']}% p.a."], ["Monthly EMI", inr(q["monthly_emi"], 2)],
                            ["Processing fee + GST", inr(q["processing_fee"] + q["gst_on_fee"], 2)], ["Total cost of EMI", inr(q["total_cost"], 2)]],
                   sources=sources, data={"txn_id": t["txn_id"]})


async def emi_execute(ctx, idempotency_key: str, tenure_months: int = 6, txn_id: str | None = None) -> Outcome:
    c, t, q, *_ = await _emi_quote(ctx, txn_id, tenure_months)
    r = await ctx.connectors.serviceops.post("/requests", {
        "customer_id": ctx.customer_id, "type": "EMI_CONVERSION", "initial_status": "Completed",
        "summary": f"{t['merchant']} {inr(t['amount'])} converted to {tenure_months} EMIs",
        "details": {"card_id": c["card_id"], "txn_id": t["txn_id"], "tenure": tenure_months, "emi": q["monthly_emi"]}},
        customer_id=ctx.customer_id, idempotency_key=idempotency_key)
    return Outcome(message=f"Done - your {t['merchant']} purchase is now {tenure_months} EMIs of {inr(q['monthly_emi'], 2)}, starting "
                           f"with your next statement. Reference **{r.data['request_id']}**.", reference=r.data["request_id"])


async def block_preview(ctx, reason: str = "lost") -> Preview:
    c, r = await _card(ctx)
    if c["status"] == "Blocked":
        raise ToolError("This card is already blocked.")
    clause, src = await get_clause(ctx, "credit_card", "card_block")
    return Preview(summary=f"Permanently block card {c['masked']} ({reason}).",
                   details=[["Card", f"{c['product']} · {c['masked']}"], ["Reason", reason.title()],
                            ["Replacement", f"New card number, delivered in {clause['params']['replacement_working_days']} working days, free"]],
                   warnings=["Blocking is permanent and takes effect immediately. Recurring payments on this card will need to be updated."],
                   sources=[r.source(c["card_id"]), src])


async def block_execute(ctx, idempotency_key: str, reason: str = "lost") -> Outcome:
    c, _ = await _card(ctx)
    r = await ctx.connectors.serviceops.post("/requests", {
        "customer_id": ctx.customer_id, "type": "CARD_BLOCK", "initial_status": "Completed - replacement dispatched",
        "summary": f"Card {c['masked']} blocked ({reason}); replacement ordered", "details": {"card_id": c["card_id"], "reason": reason}},
        customer_id=ctx.customer_id, idempotency_key=idempotency_key)
    return Outcome(message=f"Your card ending {c['masked'][-4:]} is now blocked - no new transactions can go through. A replacement "
                           f"is on its way (reference **{r.data['request_id']}**).", reference=r.data["request_id"])


async def _dispute_target(ctx, txn_id: str | None):
    c, _ = await _card(ctx)
    r = await _txns(ctx, c["card_id"], 60)
    clause, src = await get_clause(ctx, "credit_card", "disputes")
    tx = r.data["transactions"]
    if txn_id:
        t = next((x for x in tx if x["txn_id"] == txn_id.upper()), None)
    else:
        seen, t = {}, None
        for x in sorted(tx, key=lambda x: x["txn_id"]):
            k = (x["merchant"], x["amount"], x["date"])
            if k in seen and not x["disputed"]:
                t = x
                break
            seen[k] = x
    if not t:
        raise ToolError("Which transaction would you like to dispute? I couldn't identify a duplicate automatically.")
    if (today() - date.fromisoformat(t["date"])).days > clause["params"]["window_days"]:
        raise ToolError(f"Disputes must be raised within {clause['params']['window_days']} days of the transaction.")
    return c, t, clause, [r.source(t["txn_id"]), src]


async def dispute_preview(ctx, txn_id: str | None = None, reason: str = "duplicate charge") -> Preview:
    c, t, clause, sources = await _dispute_target(ctx, txn_id)
    return Preview(summary=f"Dispute {t['merchant']} {inr(t['amount'], 2)} on {d(t['date'])} ({reason}).",
                   details=[["Transaction", f"{t['txn_id']} · {t['merchant']} · {d(t['date'])}"], ["Amount", inr(t["amount"], 2)],
                            ["Reason", reason], ["What happens next", f"Temporary credit within {clause['params']['temp_credit_working_days']} working days; "
                                                                    f"final resolution within {clause['params']['resolution_days']} days"]],
                   sources=sources, data={"txn_id": t["txn_id"]})


async def dispute_execute(ctx, idempotency_key: str, txn_id: str | None = None, reason: str = "duplicate charge") -> Outcome:
    c, t, clause, _ = await _dispute_target(ctx, txn_id)
    r = await ctx.connectors.serviceops.post("/requests", {
        "customer_id": ctx.customer_id, "type": "CARD_DISPUTE", "initial_status": "Open - temporary credit pending",
        "summary": f"Dispute {t['merchant']} {inr(t['amount'], 2)} ({reason})",
        "details": {"card_id": c["card_id"], "txn_id": t["txn_id"], "amount": t["amount"], "reason": reason}},
        customer_id=ctx.customer_id, idempotency_key=idempotency_key)
    return Outcome(message=f"Dispute **{r.data['request_id']}** is raised for {t['merchant']} {inr(t['amount'], 2)}. You'll see a temporary "
                           f"credit within {clause['params']['temp_credit_working_days']} working days while we investigate.",
                   reference=r.data["request_id"])


async def i_card_summary(rc) -> str:
    c = (await rc.call("get_card_summary")).data
    return (f"Your {c['product']} card ending {c['masked'][-4:]} has a statement balance of **{inr(c['statement_balance'], 2)}**, "
            f"due on **{d(c['due_date'])}** (minimum due {inr(c['min_due'], 2)}). You have {inr(c['available_limit'])} of available limit. "
            f"If you pay only the minimum, finance charges of roughly {inr(c['finance_charge_if_only_min_paid_approx'])} a month apply on the rest.")


async def i_card_txns(rc) -> str:
    days = (rc.ents["months"] or 1) * 30 if rc.ents["months"] else 30
    r = (await rc.call("get_card_transactions", days=days)).data
    dups = [t for t in r["transactions"] if t.get("possible_duplicate_of")]
    s = f"You have {r['count']} transactions totalling {inr(r['total'], 2)} in the last {days} days."
    if dups:
        t = dups[0]
        s += f" I noticed what looks like a duplicate charge: {t['merchant']} {inr(t['amount'], 2)} twice on {d(t['date'])}. Want me to dispute it?"
        rc.session.remember(last_topic="card_dispute_offer", txn_id=t["txn_id"])
    return s


async def i_card_emi(rc) -> str:
    months = rc.ents["months"] or rc.slots.get("emi_tenure") or 6
    if re.search(r"\b(convert|do it|go ahead|book)\b", rc.text, re.I) and rc.slots.get("last_topic") == "card_emi":
        await rc.call("convert_to_emi", tenure_months=months, txn_id=rc.slots.get("txn_id"))
        return "I've prepared the EMI conversion - please confirm it above."
    r = (await rc.call("quote_card_emi", tenure_months=months)).data
    t, q = r["transaction"], r["quote"]
    if not r["eligible"]:
        return " ".join(r["issues"])
    a3, a12 = r["all_tenures"]["3"], r["all_tenures"]["12"]
    return (f"Your {t['merchant']} purchase of {inr(t['amount'])} can be split into {months} EMIs of **{inr(q['monthly_emi'], 2)}** "
            f"at {q['annual_rate_pct']:g}% p.a.; the total cost including the processing fee and GST is {inr(q['total_cost'])}. "
            f"Options range from {inr(a3['monthly_emi'])}/month over 3 months to {inr(a12['monthly_emi'])}/month over 12. "
            f"Shall I convert it?")


async def i_block(rc) -> str:
    reason = "stolen" if re.search(r"stol|theft", rc.text, re.I) else "fraud" if re.search(r"fraud|unauthori", rc.text, re.I) else "lost"
    await rc.call("block_card", reason=reason)
    return "I've prepared the block request. It's permanent and immediate - please confirm above, or say \"yes, confirm\"."


async def i_dispute(rc) -> str:
    await rc.call("raise_card_dispute", txn_id=rc.ents["txn_id"] or (rc.slots.get("txn_id") if rc.slots.get("last_topic") == "card_dispute_offer" else None))
    return "I've prepared the dispute - please review and confirm."


async def overview(ctx: ToolContext) -> dict:
    r = await _cards(ctx)
    cards = r.data["cards"]
    tx = []
    if cards:
        try:
            tx = (await _txns(ctx, cards[0]["card_id"], 30)).data["transactions"][:5]
        except Exception:
            tx = []
    return {"cards": cards, "recent_transactions": tx}


def cards_pack() -> WorkflowPack:
    return WorkflowPack(
        id="cards", name="Credit cards", tagline="Dues, transactions, EMI conversion, disputes, card block",
        requires=["core"],
        system_prompt=("Credit card capabilities: get_card_summary (dues, limit), get_card_transactions (flags possible duplicates), "
                       "quote_card_emi (EMI conversion maths), and actions convert_to_emi, block_card, raise_card_dispute."),
        eligible=lambda snap: bool(snap.get("has_card")),
        tools=[
            Tool("get_card_summary", "Credit card statement balance, minimum due, due date, available limit and finance-charge exposure.",
                 {"type": "object", "properties": {}, "required": []}, t_card_summary, label="Checking your card account", systems=("cards", "policy")),
            Tool("get_card_transactions", "Recent card transactions (optionally filtered by merchant or minimum amount); flags possible duplicate charges.",
                 {"type": "object", "properties": {"days": {"type": "integer", "minimum": 1}, "merchant": {"type": "string"},
                                                   "min_amount": {"type": "number"}}, "required": []},
                 t_card_txns, label="Fetching your card transactions", systems=("cards",)),
            Tool("quote_card_emi", "Quote converting a card purchase to EMI (defaults to the largest eligible recent purchase); returns all tenures.",
                 {"type": "object", "properties": {"tenure_months": {"type": "integer", "enum": [3, 6, 9, 12]}, "txn_id": {"type": "string"}}, "required": []},
                 t_emi_quote, kind="compute", label="Working out EMI options", systems=("cards", "policy")),
        ],
        actions=[
            ActionSpec("convert_to_emi", "Convert purchase to EMI", "Prepare conversion of a card purchase into EMIs.",
                       {"type": "object", "properties": {"tenure_months": {"type": "integer", "enum": [3, 6, 9, 12]}, "txn_id": {"type": "string"}}, "required": ["tenure_months"]},
                       emi_preview, emi_execute, label="Preparing EMI conversion", systems=("cards", "policy", "serviceops")),
            ActionSpec("block_card", "Block card", "Prepare a permanent block of the customer's credit card (lost, stolen, fraud, damaged).",
                       {"type": "object", "properties": {"reason": {"type": "string", "enum": ["lost", "stolen", "fraud", "damaged"]}}, "required": ["reason"]},
                       block_preview, block_execute, label="Preparing card block", systems=("cards", "policy", "serviceops")),
            ActionSpec("raise_card_dispute", "Dispute a card transaction", "Prepare a chargeback dispute for a card transaction (omit txn_id to target a detected duplicate).",
                       {"type": "object", "properties": {"txn_id": {"type": "string"}, "reason": {"type": "string"}}, "required": []},
                       dispute_preview, dispute_execute, label="Preparing your dispute", systems=("cards", "policy", "serviceops")),
        ],
        intents=[
            Intent("card_summary", [r"\bcard\b.{0,30}\b(due|bill|balance|outstanding|limit|statement|payment)", r"\b(credit card|minimum due|available limit)\b"], i_card_summary, 58),
            Intent("card_txns", [r"\b(card )?transactions\b", r"\bspen(t|d|ding)\b", r"\bpurchases\b"], i_card_txns, 48),
            Intent("card_emi", [r"\b(convert|split|change)\b.{0,40}\b(emi|instal)", r"\bemi\b.{0,20}\b(on|for) (my )?(card|purchase|croma|phone|laptop)"], i_card_emi, 78),
            Intent("block_card", [r"\b(block|freeze|hotlist|cancel)\b.{0,15}\bcard\b", r"\b(lost|stolen)\b.{0,15}\bcard\b", r"\bcard\b.{0,20}\b(lost|stolen)\b"], i_block, 90),
            Intent("card_dispute", [r"\b(dispute|charged twice|double charged|duplicate|unauthori[sz]ed|didn'?t make)\b(?!.{0,30}\b(emi|bounce|penal)\b)"], i_dispute, 73),
        ],
        suggestions=["What's my credit card due and when should I pay?", "Show my card transactions from the last month",
                     "Convert my Croma purchase into EMIs", "I lost my card, block it"],
        overview=overview,
    )
