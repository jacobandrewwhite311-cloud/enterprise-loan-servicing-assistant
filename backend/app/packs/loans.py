from __future__ import annotations

import re
from datetime import date, timedelta

from ..domain import finance as F
from ..platform.actions import ActionSpec, Outcome, Preview
from ..platform.packs import Intent, WorkflowPack
from ..platform.tools import Tool, ToolContext, ToolError, ToolResult
from .common import d, gather, get_clause, inr, obj, policy_source, today

LOAN_ID = {"type": "string", "description": "Loan account id, e.g. LN50021. Optional: defaults to the loan under discussion or the customer's only loan."}


async def _loans(ctx: ToolContext):
    return await ctx.connectors.lms.get("/loans", customer_id=ctx.customer_id, params={"customer_id": ctx.customer_id})


async def resolve_loan_id(ctx: ToolContext, loan_id: str | None) -> str:
    if loan_id:
        loan_id = loan_id.upper().replace("-", "").replace(" ", "")
        ctx.session.remember(loan_id=loan_id)
        return loan_id
    if ctx.session.slots.get("loan_id"):
        return ctx.session.slots["loan_id"]
    loans = (await _loans(ctx)).data["loans"]
    if not loans:
        raise ToolError("You don't have an active loan with us.")
    ctx.session.remember(loan_id=loans[0]["loan_id"])
    return loans[0]["loan_id"]


async def _loan(ctx, loan_id):
    return await ctx.connectors.lms.get(f"/loans/{loan_id}", customer_id=ctx.customer_id)


async def _schedule(ctx, loan_id):
    return await ctx.connectors.lms.get(f"/loans/{loan_id}/schedule", customer_id=ctx.customer_id)


async def _payments(ctx, loan_id, months: int = 6):
    since = F.add_months(today(), -months).isoformat()
    return await ctx.connectors.payments.get(f"/loans/{loan_id}", customer_id=ctx.customer_id, params={"since": since})


def _end_date(next_due: str, months: int) -> str:
    return F.add_months(date.fromisoformat(next_due), months - 1, 5).strftime("%b %Y")


async def compute_prepayment(ctx, loan_id: str | None, amount: float, effect: str | None = None) -> dict:
    loan_id = await resolve_loan_id(ctx, loan_id)
    loan_r, sched_r = await gather(_loan(ctx, loan_id), _schedule(ctx, loan_id))
    loan = loan_r.data
    clause, psrc = await get_clause(ctx, loan["policy_family"], "prepayment")
    p = clause["params"]
    effect = effect or p.get("default_effect", "reduce_tenure")
    t = today()
    out_p = loan["principal_outstanding"]
    issues: list[str] = []
    if amount < p["min_amount"]:
        issues.append(f"The minimum part-prepayment is {inr(p['min_amount'])}.")
    if loan["emis_paid"] < p["min_emis_paid"]:
        issues.append(f"Part-prepayment is allowed after {p['min_emis_paid']} EMIs; you've paid {loan['emis_paid']}.")
    if amount >= out_p:
        issues.append(f"{inr(amount)} would cover your full outstanding of {inr(out_p)} - that's a foreclosure, not a part-prepayment.")
    free = None
    chargeable = 0.0
    if p.get("free_pct_of_fy_opening"):
        fy_start = date(t.year if t.month >= 4 else t.year - 1, 4, 1)
        before = [i for i in sched_r.data["installments"] if date.fromisoformat(i["due_date"]) < fy_start]
        fy_open = before[-1]["closing_balance"] if before else loan["sanctioned_amount"]
        limit = F.r2(fy_open * p["free_pct_of_fy_opening"] / 100)
        chargeable = max(0.0, F.r2(amount - limit))
        free = {"financial_year_start": fy_start.isoformat(), "principal_at_fy_start": fy_open,
                "free_limit_this_fy": limit, "already_prepaid_this_fy": 0.0, "chargeable_excess": chargeable}
    sim = None
    if not any("foreclosure" in i for i in issues):
        sim = F.simulate_prepayment(out_p, loan["current_rate_pct"], loan["next_due_amount"], loan["emis_remaining"],
                                    amount, charge_on_amount=chargeable, charge_pct=p.get("charge_pct", 0),
                                    gst_pct=p.get("gst_pct", 18))
    ctx.session.remember(loan_id=loan_id, last_amount=amount, last_effect=effect, last_topic="prepayment")
    return {"loan": loan, "clause": clause, "sources": [loan_r.source(loan_id), sched_r.source(f"{loan_id} schedule"), psrc],
            "eligible": not issues, "issues": issues, "effect": effect, "sim": sim, "free_limit": free}


async def compute_emi_change(ctx, loan_id: str | None) -> dict:
    loan_id = await resolve_loan_id(ctx, loan_id)
    loan_r, sched_r, pay_r, crm_r = await gather(
        _loan(ctx, loan_id), _schedule(ctx, loan_id), _payments(ctx, loan_id, 4),
        ctx.connectors.crm.get(f"/customers/{ctx.customer_id}", customer_id=ctx.customer_id))
    loan = loan_r.data
    t = today()
    inst = sched_r.data["installments"]
    paid = [i for i in inst if date.fromisoformat(i["due_date"]) <= t]
    upcoming = [i for i in inst if date.fromisoformat(i["due_date"]) > t]
    if len(paid) < 2:
        raise ToolError("There's only one EMI on this loan so far, so there's nothing to compare yet.")
    cur, prev = paid[-1], paid[-2]
    sources = [loan_r.source(loan_id), sched_r.source(f"{loan_id} schedule"), pay_r.source(f"{loan_id} payments")]
    pays = pay_r.data["payments"]

    def debit(n):
        ok = [p for p in pays if p["installment_no"] == n and p["status"] == "success"]
        return ok[0] if ok else None

    dc, dp = debit(cur["installment_no"]), debit(prev["installment_no"])
    out: dict = {"loan_id": loan_id, "rate_type": loan["rate_type"], "previous": prev, "current": cur,
                 "next": upcoming[0] if upcoming else None, "emi_changed": abs(cur["emi"] - prev["emi"]) >= 1,
                 "emi_difference": F.r2(cur["emi"] - prev["emi"]),
                 "debit_previous": dp, "debit_current": dc, "rate_change": None, "charges_in_debits": [], "notice": None}
    hist = loan["rate_history"]
    ev = next((h for h in hist if h["first_installment_affected"] == cur["installment_no"]), None)
    if out["emi_changed"] and ev:
        before = hist[hist.index(ev) - 1]
        out["rate_change"] = {
            "effective_from": ev["effective_from"], "old_rate_pct": before["rate"], "new_rate_pct": ev["rate"],
            "benchmark": ev.get("benchmark"), "old_benchmark_pct": before.get("benchmark_rate"),
            "new_benchmark_pct": ev.get("benchmark_rate"), "spread_pct": ev.get("spread"), "reason": ev.get("reason"),
            "balance_at_reset": ev["balance_at_reset"], "remaining_months_at_reset": ev["remaining_months_at_reset"],
            "emi_if_rate_unchanged": F.emi(ev["balance_at_reset"], before["rate"], ev["remaining_months_at_reset"]),
        }
        clause, src = await get_clause(ctx, loan["policy_family"], "interest_rate")
        out["policy"] = {"clause": f"{clause['id']} v{clause['version']}", "default_on_reset": clause["params"]["default_on_reset"],
                         "max_tenure_months": clause["params"]["max_tenure_months"]}
        sources.append(src)
        notes = [i for i in crm_r.data["interactions"] if "rate revision" in i["summary"].lower()
                 and i["date"] <= ev["effective_from"]]
        if notes:
            out["notice"] = notes[0]
            sources.append(crm_r.source("interaction history"))
    for label, p in (("previous", dp), ("current", dc)):
        if p and p["charges_component"] > 0:
            chg = [c for c in loan["charges"] if c.get("collected_with") == p["payment_id"]]
            out["charges_in_debits"].append({"debit": label, "payment_id": p["payment_id"], "date": p["date"],
                                             "charges_total": p["charges_component"],
                                             "charges": [{k: c[k] for k in ("charge_id", "description", "total", "installment_no", "status")} for c in chg]})
    ctx.session.remember(loan_id=loan_id, last_topic="emi_change")
    out["sources"] = sources
    return out


async def compute_failed_payments(ctx, loan_id: str | None, months: int = 6) -> dict:
    loan_id = await resolve_loan_id(ctx, loan_id)
    pay_r, loan_r = await gather(_payments(ctx, loan_id, months), _loan(ctx, loan_id))
    (codes_c, codes_src), (waiver_c, waiver_src) = await gather(
        get_clause(ctx, loan_r.data["policy_family"], "payment_failures"),
        get_clause(ctx, loan_r.data["policy_family"], "charge_waiver"))
    pays, loan = pay_r.data["payments"], loan_r.data
    codes = codes_c["params"]["codes"]
    waived_recently = any(c["status"] == "waiver_approved" for c in loan["charges"])
    failed = []
    for f in [p for p in pays if p["status"] == "failed"]:
        fix = next((p for p in sorted(pays, key=lambda x: x["date"]) if p["installment_no"] == f["installment_no"]
                    and p["status"] == "success"), None)
        chg = [c for c in loan["charges"] if c["linked_payment_id"] == f["payment_id"]]
        info = codes.get(f["failure_code"], {"label": f["failure_reason"], "attribution": "unknown"})
        pending_waiver = any(c["status"] == "waiver_approved" for c in chg)
        if pending_waiver:
            waiver = "already_waived"
        elif info["attribution"] == "bank":
            waiver = "auto_waiver_eligible"
        elif not waived_recently:
            waiver = "goodwill_review_eligible"
        else:
            waiver = "not_eligible"
        failed.append({
            "payment_id": f["payment_id"], "installment_no": f["installment_no"], "due_date": f["due_date"],
            "amount": f["amount"], "failure_code": f["failure_code"], "reason": info["label"],
            "attribution": info["attribution"],
            "resolved_on": fix["date"] if fix else None, "resolved_via": fix["method"] if fix else None,
            "days_late": (date.fromisoformat(fix["date"]) - date.fromisoformat(f["due_date"])).days if fix else None,
            "charges": [{k: c[k] for k in ("charge_id", "description", "amount", "gst", "total", "status", "collected_with")} for c in chg],
            "charges_total": F.r2(sum(c["total"] for c in chg)), "waiver_eligibility": waiver,
        })
    ctx.session.remember(loan_id=loan_id, last_topic="failed_payments",
                         failed_payment_ids=[f["payment_id"] for f in failed])
    return {"loan_id": loan_id, "months": months, "payments": pays, "failed": failed,
            "sources": [pay_r.source(f"{loan_id} payments"), loan_r.source(f"{loan_id} charges"), codes_src, waiver_src],
            "waiver_policy": waiver_c}


async def compute_foreclosure(ctx, loan_id: str | None) -> dict:
    loan_id = await resolve_loan_id(ctx, loan_id)
    loan_r, sched_r = await gather(_loan(ctx, loan_id), _schedule(ctx, loan_id))
    loan = loan_r.data
    clause, src = await get_clause(ctx, loan["policy_family"], "foreclosure")
    p = clause["params"]
    t = today()
    months_since = F.months_between(date.fromisoformat(loan["disbursal_date"]), t)
    pct = p["charge_pct_within_24m"] if months_since < 24 else p["charge_pct_after_24m"]
    unpaid = F.r2(sum(c["total"] for c in loan["charges"] if c["status"] == "pending_collection"))
    quote = F.foreclosure_quote(loan["principal_outstanding"], loan["current_rate_pct"],
                                date.fromisoformat(loan["last_due_date"]), t, pct, p["gst_pct"], unpaid)
    eligible = loan["emis_paid"] >= p["lock_in_emis"]
    earliest = None
    if not eligible:
        earliest = sched_r.data["installments"][p["lock_in_emis"] - 1]["due_date"]
    ctx.session.remember(loan_id=loan_id, last_topic="foreclosure")
    return {"loan": loan, "clause": clause, "eligible_now": eligible, "penalty_free": eligible and pct == 0,
            "charge_pct": pct, "months_since_disbursal": months_since, "lock_in_emis": p["lock_in_emis"],
            "earliest_foreclosure_date": earliest, "quote": quote,
            "sources": [loan_r.source(loan_id), sched_r.source(f"{loan_id} schedule"), policy_source(clause)]}


def prepay_card(r: dict, amount: float) -> dict:
    loan, sim = r["loan"], r["sim"]
    if not sim:
        return {"type": "notice", "title": "Part-prepayment not possible", "body": " ".join(r["issues"])}
    b, rt, re_ = sim["baseline"], sim["reduce_tenure"], sim["reduce_emi"]
    nd = loan["next_due_date"]
    rows = [
        ["Monthly EMI", inr(b["emi"]), inr(rt["emi"]), inr(re_["emi"])],
        ["Remaining tenure", f"{b['remaining_months']} mo (to {_end_date(nd, b['remaining_months'])})",
         f"{rt['remaining_months']} mo (to {_end_date(nd, rt['remaining_months'])})",
         f"{re_['remaining_months']} mo"],
        ["Future interest", inr(b["total_interest"]), inr(rt["total_interest"]), inr(re_["total_interest"])],
        ["Interest saved", "-", inr(rt["interest_saved"]), inr(re_["interest_saved"])],
        ["Charges (incl. GST)", "-", inr(sim["charges"]["total"]), inr(sim["charges"]["total"])],
        ["Net saving", "-", inr(rt["net_saving_after_charges"]), inr(re_["net_saving_after_charges"])],
    ]
    chosen = rt if r["effect"] == "reduce_tenure" else re_
    notes = [f"Outstanding principal {inr(loan['principal_outstanding'])} at {loan['current_rate_pct']:g}% p.a.; "
             f"prepayment assumed credited before the next EMI on {d(nd)}.",
             f"Policy {r['clause']['id']}: {r['clause']['text']}"]
    if r["free_limit"]:
        fl = r["free_limit"]
        notes.insert(1, f"Free prepayment limit this financial year: {inr(fl['free_limit_this_fy'])} (25% of {inr(fl['principal_at_fy_start'])}); chargeable excess: {inr(fl['chargeable_excess'])}.")
    return {"type": "table", "title": f"Prepay {inr(amount)} on {loan['loan_id']}",
            "columns": ["", "Today", "Reduce tenure", "Reduce EMI"], "rows": rows,
            "highlight": {"label": "Interest saved (" + ("reduce tenure" if r["effect"] == "reduce_tenure" else "reduce EMI") + ")",
                          "value": inr(chosen["interest_saved"])},
            "notes": notes + r["issues"]}


async def t_get_loans(ctx: ToolContext) -> ToolResult:
    r = await _loans(ctx)
    loans = r.data["loans"]
    if len(loans) == 1:
        ctx.session.remember(loan_id=loans[0]["loan_id"])
    rows = [[l["loan_id"], l["product_name"], f"{l['current_rate_pct']}% {l['rate_type']}", inr(l["principal_outstanding"]),
             inr(l["next_due_amount"]), d(l["next_due_date"]), f"{l['emis_paid']}/{l['emis_paid'] + l['emis_remaining']}"] for l in loans]
    return ToolResult(data={"loans": loans},
                      card={"type": "table", "title": "Your loans", "columns": ["Loan", "Product", "Rate", "Outstanding", "Next EMI", "Due", "EMIs paid"], "rows": rows},
                      sources=[r.source("loan accounts")])


async def t_get_loan_details(ctx: ToolContext, loan_id: str | None = None) -> ToolResult:
    loan_id = await resolve_loan_id(ctx, loan_id)
    r = await _loan(ctx, loan_id)
    l = r.data
    data = {k: v for k, v in l.items() if k not in ("charges",)}
    data["charges"] = [{k: c[k] for k in ("charge_id", "description", "total", "levied_on", "status")} for c in l["charges"]]
    rows = [["Product", l["product_name"]], ["Interest rate", f"{l['current_rate_pct']:g}% ({l['rate_type']})" +
            (f" = {l['benchmark']} {l['benchmark_rate_pct']:g}% + {l['spread_pct']:g}%" if l["benchmark"] else "")],
            ["Outstanding principal", inr(l["principal_outstanding"], 2)], ["Current EMI", inr(l["current_emi"], 2)],
            ["Next due", f"{inr(l['next_due_amount'], 2)} on {d(l['next_due_date'])}"],
            ["EMIs paid / remaining", f"{l['emis_paid']} / {l['emis_remaining']}"],
            ["Auto-debit", f"{l['mandate']['type']} · {l['mandate']['bank']} {l['mandate']['account']}"]]
    return ToolResult(data=data, card={"type": "kv", "title": f"{l['product_name']} · {loan_id}", "rows": rows},
                      sources=[r.source(loan_id)])


async def t_get_schedule(ctx: ToolContext, loan_id: str | None = None, upcoming: int = 6) -> ToolResult:
    loan_id = await resolve_loan_id(ctx, loan_id)
    r = await _schedule(ctx, loan_id)
    t = today()
    inst = r.data["installments"]
    past = [i for i in inst if date.fromisoformat(i["due_date"]) <= t][-2:]
    nxt = [i for i in inst if date.fromisoformat(i["due_date"]) > t][:max(1, min(upcoming, 24))]
    sel = past + nxt
    rows = [[str(i["installment_no"]), d(i["due_date"]), inr(i["emi"], 2), inr(i["interest"], 2), inr(i["principal"], 2),
             inr(i["closing_balance"], 2), i["status"]] for i in sel]
    return ToolResult(data={"loan_id": loan_id, "installments": sel, "total_installments": len(inst)},
                      card={"type": "table", "title": f"Repayment schedule · {loan_id}",
                            "columns": ["#", "Due", "EMI", "Interest", "Principal", "Balance", "Status"], "rows": rows},
                      sources=[r.source(f"{loan_id} schedule")])


async def t_payment_history(ctx: ToolContext, loan_id: str | None = None, months: int = 6, only_failed: bool = False) -> ToolResult:
    r = await compute_failed_payments(ctx, loan_id, months)
    pays = [p for p in r["payments"] if p["status"] == "failed"] if only_failed else r["payments"]
    rows = [[d(p["date"]), f"#{p['installment_no']}", inr(p["amount"], 2), p["method"], p["status"],
             p["failure_reason"] or ("incl. " + inr(p["charges_component"], 2) + " charges" if p["charges_component"] else "")] for p in pays]
    data = {"loan_id": r["loan_id"], "period_months": months, "failed_payments": r["failed"],
            "all_payments": [{k: p[k] for k in ("payment_id", "installment_no", "date", "amount", "emi_component",
                                                 "charges_component", "method", "status", "failure_code")} for p in pays],
            "waiver_policy": f"{r['waiver_policy']['id']}: {r['waiver_policy']['text']}"}
    return ToolResult(data=data, card={"type": "table", "title": f"{'Failed payments' if only_failed else 'Payments'} · last {months} months",
                                       "columns": ["Date", "EMI", "Amount", "Method", "Status", "Detail"], "rows": rows},
                      sources=r["sources"])


async def t_explain_emi_change(ctx: ToolContext, loan_id: str | None = None) -> ToolResult:
    r = await compute_emi_change(ctx, loan_id)
    p, c = r["previous"], r["current"]
    dp, dc = r["debit_previous"], r["debit_current"]
    rows = [["Due date", d(p["due_date"]), d(c["due_date"])],
            ["Interest rate", f"{p['rate_pct']:g}%", f"{c['rate_pct']:g}%"],
            ["EMI", inr(p["emi"], 2), inr(c["emi"], 2)],
            ["  of which interest", inr(p["interest"], 2), inr(c["interest"], 2)],
            ["  of which principal", inr(p["principal"], 2), inr(c["principal"], 2)],
            ["Amount debited", inr(dp["amount"], 2) if dp else "-", inr(dc["amount"], 2) if dc else "-"]]
    notes = []
    if r["rate_change"]:
        rc = r["rate_change"]
        notes.append(f"{rc['benchmark']} moved {rc['old_benchmark_pct']:g}% → {rc['new_benchmark_pct']:g}% ({rc['reason']}); "
                     f"spread unchanged at {rc['spread_pct']:g}%. New rate effective {d(rc['effective_from'])}.")
        notes.append(f"Check: EMI at the old rate on the same balance ({inr(rc['balance_at_reset'], 2)}, {rc['remaining_months_at_reset']} months) "
                     f"= {inr(rc['emi_if_rate_unchanged'], 2)}, so the whole change is due to the rate reset.")
    for ch in r["charges_in_debits"]:
        notes.append(f"The {ch['debit']} debit on {d(ch['date'])} included {inr(ch['charges_total'], 2)} of charges: " +
                     "; ".join(f"{x['description']} {inr(x['total'], 2)}" for x in ch["charges"]))
    data = {k: v for k, v in r.items() if k != "sources"}
    return ToolResult(data=data, card={"type": "table", "title": f"EMI comparison · {r['loan_id']}",
                                       "columns": ["", "Previous", "Current"], "rows": rows, "notes": notes},
                      sources=r["sources"])


async def t_simulate_prepayment(ctx: ToolContext, amount: float, loan_id: str | None = None, effect: str | None = None) -> ToolResult:
    r = await compute_prepayment(ctx, loan_id, amount, effect)
    data = {"loan_id": r["loan"]["loan_id"], "eligible": r["eligible"], "issues": r["issues"],
            "requested_effect": r["effect"], "simulation": r["sim"], "free_limit": r["free_limit"],
            "policy": f"{r['clause']['id']} v{r['clause']['version']}: {r['clause']['text']}",
            "next_due_date": r["loan"]["next_due_date"], "rate_type": r["loan"]["rate_type"]}
    return ToolResult(data=data, card=prepay_card(r, amount), sources=r["sources"])


async def t_foreclosure(ctx: ToolContext, loan_id: str | None = None) -> ToolResult:
    r = await compute_foreclosure(ctx, loan_id)
    q = r["quote"]
    rows = [["Principal outstanding", inr(q["principal_outstanding"], 2)],
            [f"Interest accrued ({q['accrued_days']} days)", inr(q["accrued_interest"], 2)],
            [f"Foreclosure charge ({r['charge_pct']}%)", inr(q["foreclosure_charge"], 2)],
            ["GST on charge", inr(q["gst_on_charge"], 2)], ["Unpaid charges", inr(q["unpaid_charges"], 2)],
            ["Total payable today", inr(q["total_payable"], 2)]]
    status = ("Eligible now - no foreclosure charges" if r["penalty_free"] else
              "Eligible now - charges apply" if r["eligible_now"] else
              f"Not yet eligible - lock-in of {r['lock_in_emis']} EMIs (from {d(r['earliest_foreclosure_date'])})")
    data = {k: v for k, v in r.items() if k not in ("sources", "loan", "clause")}
    data["policy"] = f"{r['clause']['id']} v{r['clause']['version']}: {r['clause']['text']}"
    data["loan_id"] = r["loan"]["loan_id"]
    data["emis_paid"] = r["loan"]["emis_paid"]
    return ToolResult(data=data, card={"type": "kv", "title": f"Foreclosure quote · {r['loan']['loan_id']}",
                                       "badge": status, "rows": rows,
                                       "notes": ["Indicative quote valid for today; illustrative if not yet eligible."]},
                      sources=r["sources"])


async def compute_options(ctx, loan_id: str | None) -> dict:
    fc = await compute_foreclosure(ctx, loan_id)
    loan = fc["loan"]
    pp_clause, psrc = await get_clause(ctx, loan["policy_family"], "prepayment")
    fp = await compute_failed_payments(ctx, loan["loan_id"], 12)
    p = pp_clause["params"]
    opts = []
    can_pp = loan["emis_paid"] >= p["min_emis_paid"]
    free_note = (f"free up to 25% of the principal at the start of the financial year, 3% + GST above that"
                 if p.get("free_pct_of_fy_opening") else "no charges")
    opts.append({"option": "Part-prepay to cut interest", "available": can_pp,
                 "detail": f"Minimum {inr(p['min_amount'])}; {free_note}. Reduces tenure by default, or your EMI if you prefer."})
    opts.append({"option": "Foreclose the loan", "available": fc["eligible_now"],
                 "detail": (f"No foreclosure charges. Payable today: {inr(fc['quote']['total_payable'])}." if fc["penalty_free"] else
                            f"{fc['charge_pct']}% charge + GST applies. Payable today: {inr(fc['quote']['total_payable'])}." if fc["eligible_now"] else
                            f"Lock-in until {d(fc['earliest_foreclosure_date'])} ({fc['lock_in_emis']} EMIs); then {fc['charge_pct']}% + GST.")})
    if loan["rate_type"] == "floating":
        opts.append({"option": "Keep your EMI, extend the tenure on rate resets", "available": True,
                     "detail": "On a rate increase you can keep the previous EMI and extend the tenure (max 60 months total) - policy LN-RATE-01."})
    waivable = [f for f in fp["failed"] if f["waiver_eligibility"] in ("auto_waiver_eligible", "goodwill_review_eligible") and f["charges_total"] > 0]
    if waivable:
        opts.append({"option": "Get bounce/penal charges waived", "available": True,
                     "detail": f"{len(waivable)} failed debit(s) with {inr(sum(f['charges_total'] for f in waivable), 2)} of charges qualify for a waiver request."})
    opts.append({"option": "Download a repayment statement", "available": True, "detail": "Free, any date range."})
    return {"loan": loan, "options": opts, "sources": fc["sources"] + [psrc] + fp["sources"][:2]}


async def t_options(ctx: ToolContext, loan_id: str | None = None) -> ToolResult:
    r = await compute_options(ctx, loan_id)
    rows = [[o["option"], "Available" if o["available"] else "Not yet", o["detail"]] for o in r["options"]]
    return ToolResult(data={"loan_id": r["loan"]["loan_id"], "options": r["options"]},
                      card={"type": "table", "title": f"Your options · {r['loan']['loan_id']}", "columns": ["Option", "Status", "Detail"], "rows": rows},
                      sources=r["sources"])


def _statement_html(customer: dict, loan: dict, inst: list[dict], pays: list[dict], frm: date, to: date) -> str:
    pr = "".join(f"<tr><td>{d(p['date'])}</td><td>#{p['installment_no']}</td><td>{p['method']}</td><td>{p['status']}</td>"
                 f"<td style='text-align:right'>{inr(p['amount'], 2)}</td></tr>"
                 for p in sorted(pays, key=lambda x: x["date"]) if frm.isoformat() <= p["date"] <= to.isoformat())
    ir = "".join(f"<tr><td>{i['installment_no']}</td><td>{d(i['due_date'])}</td><td>{i['rate_pct']}%</td>"
                 f"<td style='text-align:right'>{inr(i['emi'], 2)}</td><td style='text-align:right'>{inr(i['interest'], 2)}</td>"
                 f"<td style='text-align:right'>{inr(i['principal'], 2)}</td><td style='text-align:right'>{inr(i['closing_balance'], 2)}</td></tr>"
                 for i in inst if frm.isoformat() <= i["due_date"] <= to.isoformat())
    return f"""<!doctype html><html><head><meta charset='utf-8'><title>Repayment statement {loan['loan_id']}</title>
<style>body{{font-family:system-ui,Segoe UI,Arial;margin:40px;color:#0f172a}}table{{border-collapse:collapse;width:100%;margin:12px 0 28px}}
td,th{{border-bottom:1px solid #e2e8f0;padding:6px 8px;font-size:13px;text-align:left}}th{{background:#f1f5f9}}h1{{margin:0}}.m{{color:#64748b}}</style></head>
<body><h1>Meridian Finance</h1><p class='m'>Repayment statement · generated {d(today().isoformat())}</p>
<p><b>{customer['name']}</b> · Customer {customer['customer_id']}<br>{loan['product_name']} · {loan['loan_id']} · {loan['current_rate_pct']}% {loan['rate_type']}<br>
Period: {d(frm.isoformat())} to {d(to.isoformat())} · Principal outstanding: {inr(loan['principal_outstanding'], 2)}</p>
<h3>Instalments</h3><table><tr><th>#</th><th>Due</th><th>Rate</th><th>EMI</th><th>Interest</th><th>Principal</th><th>Balance</th></tr>{ir}</table>
<h3>Payments received / attempted</h3><table><tr><th>Date</th><th>EMI</th><th>Method</th><th>Status</th><th>Amount</th></tr>{pr}</table>
<p class='m'>System-generated statement; no signature required.</p></body></html>"""


async def t_generate_statement(ctx: ToolContext, loan_id: str | None = None, from_date: str | None = None, to_date: str | None = None) -> ToolResult:
    loan_id = await resolve_loan_id(ctx, loan_id)
    t = today()
    try:
        frm = date.fromisoformat(from_date) if from_date else F.add_months(t, -12)
        to = date.fromisoformat(to_date) if to_date else t
    except ValueError:
        raise ToolError("Dates must be in YYYY-MM-DD format.")
    loan_r, sched_r, pay_r, crm_r = await gather(_loan(ctx, loan_id), _schedule(ctx, loan_id), _payments(ctx, loan_id, 24),
                                                 ctx.connectors.crm.get(f"/customers/{ctx.customer_id}", customer_id=ctx.customer_id))
    html = _statement_html(crm_r.data, loan_r.data, sched_r.data["installments"], pay_r.data["payments"], frm, to)
    import uuid
    doc = await ctx.connectors.serviceops.post("/documents", {"customer_id": ctx.customer_id, "html": html,
                                                              "title": f"Repayment statement {loan_id} ({d(frm.isoformat())} - {d(to.isoformat())})"},
                                               customer_id=ctx.customer_id, idempotency_key=uuid.uuid4().hex)
    url = f"/api/documents/{doc.data['doc_id']}"
    return ToolResult(data={"doc_id": doc.data["doc_id"], "title": doc.data["title"], "url": url,
                            "note": "The customer can open it from the link shown in the chat."},
                      card={"type": "document", "title": doc.data["title"], "url": url},
                      sources=[loan_r.source(loan_id), pay_r.source(f"{loan_id} payments")])


async def prepay_preview(ctx, amount: float, loan_id: str | None = None, effect: str | None = None) -> Preview:
    r = await compute_prepayment(ctx, loan_id, amount, effect)
    if not r["eligible"]:
        raise ToolError(" ".join(r["issues"]))
    sim = r["sim"]
    ch = sim[r["effect"]]
    eff_txt = (f"Tenure reduces by {ch['tenure_reduced_by_months']} months; EMI stays {inr(ch['emi'], 2)}" if r["effect"] == "reduce_tenure"
               else f"EMI reduces by {inr(sim['reduce_emi']['emi_reduced_by'], 2)} to {inr(ch['emi'], 2)}")
    return Preview(
        summary=f"Part-prepay {inr(amount)} on {r['loan']['loan_id']} - {eff_txt.lower()}, saving {inr(ch['interest_saved'])} interest.",
        details=[["Loan", f"{r['loan']['product_name']} · {r['loan']['loan_id']}"], ["Amount", inr(amount, 2)],
                 ["Effect", eff_txt], ["Interest saved", inr(ch["interest_saved"], 2)],
                 ["Charges", inr(sim["charges"]["total"], 2)], ["How you'll pay", "Secure payment link (UPI / net banking), valid 48 hours"]],
        warnings=[] if sim["charges"]["total"] == 0 else [f"A prepayment charge of {inr(sim['charges']['total'], 2)} applies (policy {r['clause']['id']})."],
        sources=r["sources"], data={"effect": r["effect"], "interest_saved": ch["interest_saved"]})


async def prepay_execute(ctx, idempotency_key: str, amount: float, loan_id: str | None = None, effect: str | None = None) -> Outcome:
    r = await compute_prepayment(ctx, loan_id, amount, effect)
    if not r["eligible"]:
        raise ToolError(" ".join(r["issues"]))
    ch = r["sim"][r["effect"]]
    res = await ctx.connectors.serviceops.post("/requests", {
        "customer_id": ctx.customer_id, "type": "PART_PREPAYMENT", "initial_status": "Awaiting payment",
        "summary": f"Part-prepayment {inr(amount)} on {r['loan']['loan_id']} ({r['effect'].replace('_', ' ')})",
        "details": {"loan_id": r["loan"]["loan_id"], "amount": amount, "effect": r["effect"],
                    "quoted_interest_saving": ch["interest_saved"], "quoted_charges": r["sim"]["charges"]["total"]}},
        customer_id=ctx.customer_id, idempotency_key=idempotency_key)
    sr = res.data
    return Outcome(
        message=(f"Done - prepayment request **{sr['request_id']}** is created. I've sent a secure payment link for "
                 f"{inr(amount)} to your registered mobile and email (valid 48 hours). Once the funds arrive, your "
                 + (f"tenure drops by {ch['tenure_reduced_by_months']} months" if r["effect"] == "reduce_tenure"
                    else f"EMI drops to {inr(ch['emi'], 2)}") + f" and you save about {inr(ch['interest_saved'])} in interest."),
        reference=sr["request_id"], link=sr["details"].get("payment_link"), data={"request": sr})


async def _waiver_target(ctx, payment_id: str | None, loan_id: str | None):
    fp = await compute_failed_payments(ctx, loan_id, 12)
    cands = [f for f in fp["failed"] if f["charges_total"] > 0 and f["waiver_eligibility"] != "already_waived"]
    if payment_id:
        cands = [f for f in cands if f["payment_id"] == payment_id.upper()]
    if not cands:
        raise ToolError("I couldn't find charges on that payment that can still be waived.")
    cands.sort(key=lambda f: (f["waiver_eligibility"] != "auto_waiver_eligible", f["due_date"]))
    return fp, cands[0]


async def waiver_preview(ctx, payment_id: str | None = None, loan_id: str | None = None, note: str | None = None) -> Preview:
    fp, f = await _waiver_target(ctx, payment_id, loan_id)
    wp = fp["waiver_policy"]["params"]
    if f["waiver_eligibility"] == "not_eligible":
        raise ToolError("This failure was customer-attributable and a goodwill waiver has already been used in the last 12 months, so it isn't eligible.")
    auto = f["waiver_eligibility"] == "auto_waiver_eligible"
    return Preview(
        summary=f"Request a waiver of {inr(f['charges_total'], 2)} charges for the failed EMI on {d(f['due_date'])}.",
        details=[["Failed debit", f"{d(f['due_date'])} · EMI #{f['installment_no']} · {f['failure_code']}"],
                 ["Reason", f"{f['reason']} ({'bank-side' if f['attribution'] == 'bank' else 'customer-attributable'})"],
                 ["Charges", "; ".join(f"{c['description']} {inr(c['total'], 2)}" for c in f["charges"])],
                 ["Expected outcome", f"Auto-approved; credited within {wp['auto_credit_days']} working days" if auto
                  else f"Goodwill review; decision within {wp['review_tat_working_days']} working days"]],
        sources=fp["sources"], data={"payment_id": f["payment_id"], "auto_approve": auto})


async def waiver_execute(ctx, idempotency_key: str, payment_id: str | None = None, loan_id: str | None = None, note: str | None = None) -> Outcome:
    fp, f = await _waiver_target(ctx, payment_id, loan_id)
    wp = fp["waiver_policy"]["params"]
    auto = f["waiver_eligibility"] == "auto_waiver_eligible"
    res = await ctx.connectors.serviceops.post("/requests", {
        "customer_id": ctx.customer_id, "type": "CHARGE_WAIVER",
        "initial_status": f"Approved - credit within {wp['auto_credit_days']} working days" if auto else "Under review",
        "summary": f"Waiver of {inr(f['charges_total'], 2)} for failed EMI {d(f['due_date'])} ({f['failure_code']})",
        "details": {"loan_id": fp["loan_id"], "payment_id": f["payment_id"], "charge_ids": [c["charge_id"] for c in f["charges"]],
                    "amount": f["charges_total"], "policy": fp["waiver_policy"]["id"], "customer_note": note},
        "sla": None if auto else f"Decision within {wp['review_tat_working_days']} working days"},
        customer_id=ctx.customer_id, idempotency_key=idempotency_key)
    sr = res.data
    msg = (f"Done - waiver request **{sr['request_id']}** is approved automatically because the failure was on the bank's side. "
           f"{inr(f['charges_total'], 2)} will be credited to your loan account within {wp['auto_credit_days']} working days."
           if auto else
           f"Done - I've raised goodwill waiver request **{sr['request_id']}** for {inr(f['charges_total'], 2)}. "
           f"You'll get a decision within {wp['review_tat_working_days']} working days.")
    return Outcome(message=msg, reference=sr["request_id"], data={"request": sr})


def _say_prepay(r: dict, amount: float, asked_tenure: bool) -> str:
    if not r["sim"]:
        return " ".join(r["issues"])
    if not r["eligible"]:
        return " ".join(r["issues"])
    sim, loan = r["sim"], r["loan"]
    rt, re_ = sim["reduce_tenure"], sim["reduce_emi"]
    ch = sim["charges"]["total"]
    charge_txt = ("There are no prepayment charges on your floating-rate loan." if ch == 0 and loan["rate_type"] == "floating"
                  else "It's within your free prepayment limit, so there are no charges." if ch == 0
                  else f"A prepayment charge of {inr(ch, 2)} (incl. GST) applies to the amount above your free limit, so your net saving is {inr(rt['net_saving_after_charges'])}.")
    lead = "Yes. " if asked_tenure and rt["tenure_reduced_by_months"] > 0 else ""
    if r["effect"] == "reduce_emi":
        return (f"If you prepay {inr(amount)} and choose to reduce your EMI, it drops by {inr(re_['emi_reduced_by'])} to "
                f"{inr(re_['emi'])} for the remaining {re_['remaining_months']} months, saving {inr(re_['interest_saved'])} in interest. "
                f"Keeping the EMI and cutting the tenure instead would save more: {inr(rt['interest_saved'])}. {charge_txt} "
                f"Shall I raise the prepayment request?")
    return (f"{lead}Prepaying {inr(amount)} with your EMI unchanged at {inr(rt['emi'])} shortens your loan by "
            f"**{rt['tenure_reduced_by_months']} months** (from {sim['baseline']['remaining_months']} to {rt['remaining_months']}) "
            f"and saves **{inr(rt['interest_saved'])}** in interest. "
            f"Alternatively, you could keep the tenure and lower your EMI by {inr(re_['emi_reduced_by'])}, saving {inr(re_['interest_saved'])}. "
            f"{charge_txt} Would you like me to raise the prepayment request?")


async def i_prepay(rc) -> str:
    amount = rc.ents["amount"] or rc.slots.get("last_amount")
    if not amount:
        rc.session.remember(last_topic="prepayment")
        return "How much would you like to prepay? For example, \"₹50,000\"."
    effect = rc.ents["effect"] or ("reduce_emi" if rc.slots.get("last_effect") == "reduce_emi" and not rc.ents["amount"] else None)
    res = await rc.call("simulate_prepayment", amount=amount, effect=effect)
    r = {"sim": res.data["simulation"], "eligible": res.data["eligible"], "issues": res.data["issues"],
         "loan": {"rate_type": res.data["rate_type"]}, "effect": res.data["requested_effect"]}
    return _say_prepay(r, amount, asked_tenure=bool(re.search(r"tenure", rc.text, re.I)))


async def i_prepay_request(rc) -> str:
    amount = rc.ents["amount"] or rc.slots.get("last_amount")
    if not amount:
        return "Sure - how much would you like to prepay?"
    effect = rc.ents["effect"] or rc.slots.get("last_effect")
    await rc.call("request_prepayment", amount=amount, effect=effect)
    return (f"I've prepared a part-prepayment request for {inr(amount)}. Please review the details and tap **Confirm**, "
            f"or just say \"yes, confirm\".")


async def i_emi_change(rc) -> str:
    res = await rc.call("explain_emi_change")
    r = res.data
    p, c = r["previous"], r["current"]
    parts = []
    if r["emi_changed"] and r["rate_change"]:
        x = r["rate_change"]
        direction = "went up" if r["emi_difference"] > 0 else "went down"
        parts.append(
            f"Your EMI {direction} from {inr(p['emi'])} to **{inr(c['emi'])}** ({'+' if r['emi_difference'] > 0 else ''}{inr(r['emi_difference'])}) "
            f"from the {d(c['due_date'])} instalment because your floating interest rate was reset from {x['old_rate_pct']:g}% to "
            f"**{x['new_rate_pct']:g}%**. {x['benchmark']} moved from {x['old_benchmark_pct']:g}% to {x['new_benchmark_pct']:g}% "
            f"({x['reason'].split(' following ')[-1] if ' following ' in x['reason'] else x['reason']}); your spread of {x['spread_pct']:g}% hasn't changed.")
        parts.append(f"As per policy {r['policy']['clause'].split()[0]}, the EMI is revised and your remaining tenure stays the same "
                     f"({x['remaining_months_at_reset']} months). At the old rate your EMI would still be {inr(x['emi_if_rate_unchanged'])}, "
                     f"so the entire difference comes from the rate reset.")
        if r["notice"]:
            parts.append(f"We notified you by {r['notice']['channel']} on {d(r['notice']['date'])}.")
        parts.append("If you'd prefer, you can keep your EMI and extend the tenure instead, or make a part-prepayment to offset it.")
    elif r["emi_changed"]:
        parts.append(f"Your EMI changed from {inr(p['emi'])} to {inr(c['emi'])}.")
    else:
        parts.append(f"Your EMI hasn't changed - it's {inr(c['emi'])} at a {c['rate_pct']:g}% {r['rate_type']} rate.")
        dp, dc = r["debit_previous"], r["debit_current"]
        if dp and dc and abs(dp["amount"] - dc["amount"]) >= 1:
            for ch in r["charges_in_debits"]:
                which = "previous" if ch["debit"] == "previous" else "current"
                items = ", ".join(f"{x['description'].lower()} {inr(x['total'], 2)}" for x in ch["charges"])
                parts.append(f"However, the amount debited on {d(ch['date'])} ({which}) was {inr((dp if which == 'previous' else dc)['amount'], 2)} "
                             f"because it also collected {inr(ch['charges_total'], 2)} of charges from an earlier failed payment ({items}). "
                             f"The {'current' if which == 'previous' else 'previous'} debit of "
                             f"{inr((dc if which == 'previous' else dp)['amount'], 2)} is just the EMI.")
            parts.append("Want me to explain that failed payment or check whether the charges can be waived?")
    return " ".join(parts[:1]) + ("\n\n" + " ".join(parts[1:]) if len(parts) > 1 else "")


async def i_failed(rc) -> str:
    months = rc.ents["months"] or 6
    res = await rc.call("get_payment_history", months=months, only_failed=True)
    failed = res.data["failed_payments"]
    if not failed:
        return f"Good news - none of your EMI payments failed in the last {months} months. Every debit went through on the due date."
    lines = []
    for f in sorted(failed, key=lambda x: x["due_date"]):
        who = "a technical failure on the bank's side - not your fault" if f["attribution"] == "bank" else "insufficient funds in the account"
        fix = f"It was paid on {d(f['resolved_on'])} via {f['resolved_via']} ({f['days_late']} days late)" if f["resolved_on"] else "It is still unpaid"
        chg = (f"; {inr(f['charges_total'], 2)} in charges were levied" + (" and later collected" if all(c["status"] == "collected" for c in f["charges"]) else "")) if f["charges_total"] else ""
        elig = {"auto_waiver_eligible": " These charges qualify for an **automatic waiver**.",
                "goodwill_review_eligible": " These charges are eligible for a one-time goodwill waiver review.",
                "already_waived": " A waiver has already been approved.", "not_eligible": ""}[f["waiver_eligibility"]]
        lines.append(f"- **{d(f['due_date'])}** (EMI #{f['installment_no']}): failed due to {who} ({f['failure_code']}). {fix}{chg}.{elig}")
    tail = ""
    if any(f["waiver_eligibility"] in ("auto_waiver_eligible", "goodwill_review_eligible") for f in failed):
        tail = "\n\nWould you like me to raise a waiver request for these charges?"
        rc.session.remember(last_topic="waiver_offer")
    return f"In the last {months} months, {len(failed)} EMI debit{'s' if len(failed) > 1 else ''} failed:\n" + "\n".join(lines) + tail


async def i_waiver(rc) -> str:
    pid = None
    m = re.search(r"\b(aug|sep|oct|nov|dec|jan|feb|mar|apr|may|jun|jul)\w*", rc.text, re.I)
    if m:
        fp = await rc.call("get_payment_history", months=12, only_failed=True, _silent=True)
        for f in fp.data["failed_payments"]:
            if date.fromisoformat(f["due_date"]).strftime("%b").lower() == m.group(1).lower()[:3]:
                pid = f["payment_id"]
    await rc.call("request_charge_waiver", payment_id=pid)
    return "I've prepared the waiver request - please check the details and tap **Confirm** (or say \"yes, confirm\")."


async def i_foreclose(rc) -> str:
    res = await rc.call("get_foreclosure_quote")
    r = res.data
    q = r["quote"]
    if r["penalty_free"]:
        return (f"Yes - your floating-rate loan can be foreclosed at any time with **no foreclosure charges** (policy LN-FORECLOSE-01). "
                f"If you closed it today, you'd pay **{inr(q['total_payable'])}**: {inr(q['principal_outstanding'])} principal plus "
                f"{inr(q['accrued_interest'])} interest for the {q['accrued_days']} days since your last EMI.")
    if r["eligible_now"]:
        return (f"You can foreclose now, but a {r['charge_pct']}% charge plus GST applies ({inr(q['foreclosure_charge'] + q['gst_on_charge'])}). "
                f"Total payable today: **{inr(q['total_payable'])}**.")
    return (f"Not yet, I'm afraid. Your fixed-rate loan has a lock-in of {r['lock_in_emis']} EMIs before foreclosure; you've paid "
            f"{r['emis_paid']}, so the earliest you can foreclose is **{d(r['earliest_foreclosure_date'])}**. "
            f"Even then it wouldn't be penalty-free: a {r['charge_pct']}% charge plus GST applies within 24 months of disbursal "
            f"(about {inr(q['foreclosure_charge'] + q['gst_on_charge'])} at today's balance).\n\n"
            f"What you can do today is part-prepay - up to 25% of your principal each financial year with no charges. Want me to work out the savings?")


async def i_options(rc) -> str:
    res = await rc.call("get_servicing_options")
    opts = res.data["options"]
    lines = [f"- **{o['option']}** - {'available' if o['available'] else 'not yet'}: {o['detail']}" for o in opts]
    return "Based on your loan and the applicable terms, here are your options:\n" + "\n".join(lines) + \
           "\n\nTell me an amount and I can show exactly what a prepayment would save."


async def i_next_emi(rc) -> str:
    res = await rc.call("get_loan_details")
    l = res.data
    extra = ""
    if l["rate_type"] == "floating" and len(l["rate_history"]) > 1 and l["rate_history"][-1]["first_installment_affected"] >= l["emis_paid"]:
        extra = f" That reflects your new rate of {l['current_rate_pct']:g}% from the recent reset."
    return (f"Your next EMI is **{inr(l['next_due_amount'], 2)}**, due on **{d(l['next_due_date'])}**. It will be auto-debited "
            f"via {l['mandate']['type']} from your {l['mandate']['bank']} account {l['mandate']['account']}.{extra}")


async def i_last_payment(rc) -> str:
    res = await rc.call("get_payment_history", months=3)
    pays = res.data["all_payments"]
    if not pays:
        return "I don't see any payments in the last 3 months."
    p = pays[0]
    st = "was successful" if p["status"] == "success" else f"failed ({p['failure_code']})"
    extra = f" It included {inr(p['charges_component'], 2)} of charges." if p["charges_component"] else ""
    return (f"Your last payment of **{inr(p['amount'], 2)}** on {d(p['date'])} for EMI #{p['installment_no']} via {p['method']} {st}.{extra}")


async def i_summary(rc) -> str:
    res = await rc.call("get_loan_details")
    l = res.data
    return (f"Your {l['product_name']} ({l['loan_id']}) has **{inr(l['principal_outstanding'], 2)}** principal outstanding at "
            f"{l['current_rate_pct']}% ({l['rate_type']}). You've paid {l['emis_paid']} of {l['emis_paid'] + l['emis_remaining']} EMIs; "
            f"the next EMI of {inr(l['next_due_amount'], 2)} is due on {d(l['next_due_date'])}.")


async def i_statement(rc) -> str:
    res = await rc.call("generate_statement")
    return f"Here's your repayment statement for the last 12 months - you can open or download it from the link above."


async def i_schedule(rc) -> str:
    res = await rc.call("get_repayment_schedule", upcoming=6)
    nxt = [i for i in res.data["installments"] if i["status"] == "upcoming"]
    return (f"Here's your schedule. Your next {len(nxt)} EMIs are {inr(nxt[0]['emi'], 2)} each, and each month more of it goes to principal "
            f"(from {inr(nxt[0]['principal'], 2)} on {d(nxt[0]['due_date'])}).")


async def overview(ctx: ToolContext) -> dict:
    lr = await _loans(ctx)
    loans = lr.data["loans"]
    recent = []
    if loans:
        try:
            pr = await _payments(ctx, loans[0]["loan_id"], 6)
            recent = pr.data["payments"][:4]
        except Exception:
            recent = []
    return {"loans": loans, "recent_payments": recent}


LOANS_PROMPT = """Loan servicing capabilities (Meridian Finance personal loans):
- explain_emi_change answers "why did my EMI change / why was my previous EMI different" (rate resets AND charges collected with a debit).
- simulate_prepayment quantifies any prepayment question, always returning both effects (reduce tenure vs reduce EMI) and charges. Use it whenever an amount is mentioned, even hypothetically.
- get_foreclosure_quote answers foreclosure eligibility, penalties and the payoff amount.
- get_payment_history (only_failed=true for failures) explains failed debits, charges and waiver eligibility.
- get_servicing_options for "what are my options".
- request_prepayment / request_charge_waiver prepare actions for confirmation; generate_statement creates a statement link.
loan_id is optional on all loan tools - omit it unless the customer has several loans."""


def loans_pack() -> WorkflowPack:
    L = {"loan_id": LOAN_ID}
    return WorkflowPack(
        id="loans", name="Loan servicing", tagline="EMIs, prepayment, foreclosure, payments, statements",
        requires=["core"], system_prompt=LOANS_PROMPT,
        tools=[
            Tool("get_loans", "List the customer's loans with outstanding principal, rate, current EMI and next due date.",
                 obj({}), t_get_loans, label="Fetching your loans", systems=("lms",)),
            Tool("get_loan_details", "Full details of one loan: rate (benchmark + spread), rate history, outstanding, EMIs paid/remaining, next due, mandate, charges.",
                 obj(L), t_get_loan_details, label="Opening your loan account", systems=("lms",)),
            Tool("get_repayment_schedule", "Repayment schedule: last 2 paid instalments plus the next N upcoming with interest/principal split.",
                 obj({**L, "upcoming": {"type": "integer", "minimum": 1}}), t_get_schedule, label="Pulling your repayment schedule", systems=("lms",)),
            Tool("get_payment_history", "Payment history from the Payments system, enriched with failure reasons, who was at fault, how/when it was resolved, charges levied and waiver eligibility.",
                 obj({**L, "months": {"type": "integer", "minimum": 1}, "only_failed": {"type": "boolean"}}),
                 t_payment_history, label="Checking your payment history", systems=("payments", "lms", "policy")),
            Tool("explain_emi_change", "Explain why the current EMI or debited amount differs from the previous one: compares instalments, rate resets (benchmark, spread, notice sent) and charges collected with debits.",
                 obj(L), t_explain_emi_change, kind="compute", label="Comparing your last two EMIs", systems=("lms", "payments", "crm", "policy")),
            Tool("simulate_prepayment", "Calculate the exact impact of a part-prepayment: interest saved, new tenure or new EMI, charges per policy and eligibility. Returns both 'reduce_tenure' and 'reduce_emi' outcomes.",
                 obj({**L, "amount": {"type": "number", "minimum": 1, "description": "Prepayment amount in INR"},
                      "effect": {"type": "string", "enum": ["reduce_tenure", "reduce_emi"]}}, ["amount"]),
                 t_simulate_prepayment, kind="compute", label="Calculating your prepayment savings", systems=("lms", "policy")),
            Tool("get_foreclosure_quote", "Foreclosure eligibility (lock-in), applicable charges and today's payoff amount.",
                 obj(L), t_foreclosure, kind="compute", label="Preparing a foreclosure quote", systems=("lms", "policy")),
            Tool("get_servicing_options", "All servicing options available on the loan under current terms (prepay, foreclose, tenure/EMI choices, charge waivers, statements) with eligibility.",
                 obj(L), t_options, kind="compute", label="Reviewing your options", systems=("lms", "payments", "policy")),
            Tool("generate_statement", "Generate a repayment statement document for a date range (defaults to last 12 months) and return a link.",
                 obj({**L, "from_date": {"type": "string", "description": "YYYY-MM-DD"}, "to_date": {"type": "string", "description": "YYYY-MM-DD"}}),
                 t_generate_statement, kind="document", label="Generating your statement", systems=("lms", "payments", "serviceops")),
        ],
        actions=[
            ActionSpec("request_prepayment", "Part-prepayment request",
                       "Prepare a part-prepayment request (creates a service request and sends a secure payment link).",
                       obj({**L, "amount": {"type": "number", "minimum": 1}, "effect": {"type": "string", "enum": ["reduce_tenure", "reduce_emi"]}}, ["amount"]),
                       prepay_preview, prepay_execute, label="Preparing your prepayment request", systems=("lms", "policy", "serviceops")),
            ActionSpec("request_charge_waiver", "Charge waiver request",
                       "Prepare a waiver request for bounce/penal charges linked to a failed payment (payment_id from get_payment_history; omit to pick the most eligible).",
                       obj({**L, "payment_id": {"type": "string"}, "note": {"type": "string"}}),
                       waiver_preview, waiver_execute, label="Preparing your waiver request", systems=("payments", "lms", "policy", "serviceops")),
        ],
        intents=[
            Intent("explain_emi_change", [r"emi\b.{0,40}\b(increas|went up|go up|higher|chang|differ|more|jump|rais)",
                                          r"\b(why|reason)\b.{0,30}\b(emi|instal)", r"(previous|last|earlier)\s+emi.{0,30}differ"], i_emi_change, 70),
            Intent("prepay_request", [r"\b(initiate|start|raise|submit|place|book|set up|go ahead with|proceed with)\b.{0,30}\b(pre-?pay|part[- ]?pay|request|it|that)\b",
                                      r"\b(i want to|i'd like to|let's|lets)\s+(pre-?pay|make (the|a|that) (pre-?)?payment|do (it|that))"], i_prepay_request, 75),
            Intent("prepay", [r"pre-?pay", r"part[- ]?pay", r"\bpay(ing)?\b[^.?!]{0,25}\b(extra|more|additional|lump ?sum)",
                              r"\b(extra|additional|lump ?sum)\b[^.?!]{0,15}\b(payment|amount)", r"reduce my tenure"], i_prepay, 60),
            Intent("foreclose", [r"forecl", r"close (my|the) loan", r"pay off (the |my )?(whole|entire|full|loan)", r"full (and final )?(payment|settlement)"], i_foreclose, 72),
            Intent("failed_payments", [r"\b(fail|bounc|dishono|return|declin|reject)\w*\b.{0,40}\b(payment|emi|debit)", r"\b(payment|emi|debit)s?\b.{0,25}\b(fail|bounc)", r"missed (a )?(payment|emi)"], i_failed, 65),
            Intent("waiver", [r"\b(waive|waiver|reverse|refund|dispute)\w*\b.{0,40}\b(charge|fee|penal)", r"\b(charge|fee|penal)\w*\b.{0,40}\b(waive|unfair|wrong|dispute|reverse|refund)"], i_waiver, 74),
            Intent("options", [r"\boptions\b", r"what can i do\b", r"\balternatives\b"], i_options, 55),
            Intent("next_emi", [r"next (emi|instal|payment|due)", r"when is my (emi|payment|instal)", r"upcoming (emi|payment)", r"how much is my emi", r"what('s| is) my (current )?emi"], i_next_emi, 50),
            Intent("last_payment", [r"\b(last|latest|recent|previous) (payment|debit|transaction)\b(?!s)", r"did my (last )?(emi|payment) (go through|get paid|succeed)"], i_last_payment, 52),
            Intent("loan_summary", [r"\b(loan (details|summary|balance|status))\b", r"\boutstanding\b", r"how much (do i )?(still )?owe", r"interest rate", r"\bmy loan\b\s*\??$"], i_summary, 40),
            Intent("statement", [r"\b(loan|repayment|account)?\s*statement\b", r"interest certificate"], i_statement, 45),
            Intent("schedule", [r"\b(repayment |emi |amorti[sz]ation )schedule\b"], i_schedule, 46),
        ],
        suggestions=["My EMI increased this month. Why? And if I make a ₹50,000 prepayment today, how much interest would I save?",
                     "Show me the payments that failed in the last six months and explain what happened.",
                     "Am I eligible for foreclosure without a penalty?",
                     "Based on my current loan and applicable terms, what are my options?",
                     "Why was my previous EMI different from my current one?"],
        overview=overview,
    )
