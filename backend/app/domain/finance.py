from __future__ import annotations

import math
from datetime import date


def r2(x: float) -> float:
    return float(round(x + 1e-9, 2))


def monthly_rate(annual_pct: float) -> float:
    return annual_pct / 1200.0


def emi(principal: float, annual_pct: float, months: int) -> float:
    if months <= 0 or principal <= 0:
        return 0.0
    r = monthly_rate(annual_pct)
    if r == 0:
        return r2(principal / months)
    f = (1 + r) ** months
    return r2(principal * r * f / (f - 1))


def amortize(principal: float, annual_pct: float, emi_amt: float, max_months: int = 600) -> list[dict]:
    r = monthly_rate(annual_pct)
    rows: list[dict] = []
    bal = principal
    n = 0
    while bal > 0.005 and n < max_months:
        n += 1
        interest = r2(bal * r)
        pay = emi_amt
        if interest >= pay:
            raise ValueError("EMI does not cover interest; loan would never amortise")
        principal_part = r2(min(pay - interest, bal))
        if principal_part >= bal - 1.0:   # fold sub-rupee rounding residue into the final EMI
            principal_part = r2(bal)
            pay = r2(principal_part + interest)
        closing = r2(bal - principal_part)
        rows.append({"n": n, "opening": r2(bal), "emi": r2(pay), "interest": interest,
                     "principal": principal_part, "closing": closing})
        bal = closing
    return rows


def schedule_totals(rows: list[dict]) -> dict:
    return {
        "months": len(rows),
        "total_interest": r2(sum(r["interest"] for r in rows)),
        "total_paid": r2(sum(r["emi"] for r in rows)),
    }


def simulate_prepayment(
    outstanding: float,
    annual_pct: float,
    current_emi: float,
    remaining_months: int,
    amount: float,
    *,
    charge_on_amount: float = 0.0,
    charge_pct: float = 0.0,
    gst_pct: float = 18.0,
) -> dict:
    if amount <= 0:
        raise ValueError("Prepayment amount must be positive")
    if amount >= outstanding:
        raise ValueError("Amount covers the full outstanding; use a foreclosure quote instead")

    base_rows = amortize(outstanding, annual_pct, current_emi)
    base = schedule_totals(base_rows)
    new_principal = r2(outstanding - amount)

    tenure_rows = amortize(new_principal, annual_pct, current_emi)
    tenure = schedule_totals(tenure_rows)

    months_for_emi = max(1, min(remaining_months, base["months"]))
    new_emi = emi(new_principal, annual_pct, months_for_emi)
    emi_rows = amortize(new_principal, annual_pct, new_emi)
    emi_mode = schedule_totals(emi_rows)

    charge = r2(charge_on_amount * charge_pct / 100.0)
    gst = r2(charge * gst_pct / 100.0)
    total_charges = r2(charge + gst)

    def pack(t: dict, emi_val: float) -> dict:
        saved = r2(base["total_interest"] - t["total_interest"])
        return {
            "emi": r2(emi_val),
            "remaining_months": t["months"],
            "tenure_reduced_by_months": base["months"] - t["months"],
            "total_interest": t["total_interest"],
            "interest_saved": saved,
            "net_saving_after_charges": r2(saved - total_charges),
        }

    return {
        "inputs": {
            "outstanding_principal": r2(outstanding),
            "annual_rate_pct": annual_pct,
            "current_emi": r2(current_emi),
            "prepayment_amount": r2(amount),
        },
        "baseline": {"emi": r2(current_emi), "remaining_months": base["months"],
                     "total_interest": base["total_interest"]},
        "reduce_tenure": pack(tenure, current_emi),
        "reduce_emi": {**pack(emi_mode, new_emi), "emi_reduced_by": r2(current_emi - new_emi)},
        "charges": {"chargeable_amount": r2(charge_on_amount), "charge_pct": charge_pct,
                    "charge": charge, "gst": gst, "total": total_charges},
        "new_outstanding_principal": new_principal,
    }


def accrued_interest(outstanding: float, annual_pct: float, since: date, until: date) -> float:
    days = max(0, (until - since).days)
    return r2(outstanding * annual_pct / 100.0 * days / 365.0)


def foreclosure_quote(outstanding: float, annual_pct: float, last_due: date, on: date,
                      charge_pct: float, gst_pct: float = 18.0, unpaid_charges: float = 0.0) -> dict:
    interest = accrued_interest(outstanding, annual_pct, last_due, on)
    charge = r2(outstanding * charge_pct / 100.0)
    gst = r2(charge * gst_pct / 100.0)
    total = r2(outstanding + interest + charge + gst + unpaid_charges)
    return {
        "principal_outstanding": r2(outstanding),
        "accrued_interest": interest,
        "accrued_days": max(0, (on - last_due).days),
        "foreclosure_charge": charge,
        "gst_on_charge": gst,
        "unpaid_charges": r2(unpaid_charges),
        "total_payable": total,
        "quote_date": on.isoformat(),
    }


def penal_charge(overdue: float, pct_per_month: float, days: int) -> float:
    return r2(overdue * pct_per_month / 100.0 * days / 30.0)


def card_emi_quote(amount: float, annual_pct: float, months: int, fee_pct: float, min_fee: float,
                   gst_pct: float = 18.0) -> dict:
    inst = emi(amount, annual_pct, months)
    rows = amortize(amount, annual_pct, inst)
    t = schedule_totals(rows)
    fee = r2(max(min_fee, amount * fee_pct / 100.0))
    gst = r2(fee * gst_pct / 100.0)
    return {
        "amount": r2(amount), "tenure_months": months, "annual_rate_pct": annual_pct,
        "monthly_emi": inst, "total_interest": t["total_interest"],
        "processing_fee": fee, "gst_on_fee": gst,
        "total_cost": r2(t["total_interest"] + fee + gst),
    }


def months_between(a: date, b: date) -> int:
    return (b.year - a.year) * 12 + (b.month - a.month) - (1 if b.day < a.day else 0)


def add_months(d: date, k: int, day: int | None = None) -> date:
    m = d.month - 1 + k
    y = d.year + m // 12
    m = m % 12 + 1
    dd = day if day is not None else d.day
    last = [31, 29 if (y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)) else 28, 31, 30, 31, 30,
            31, 31, 30, 31, 30, 31][m - 1]
    return date(y, m, min(dd, last))


def remaining_months_for(outstanding: float, annual_pct: float, emi_amt: float) -> int:
    r = monthly_rate(annual_pct)
    if r == 0:
        return math.ceil(outstanding / emi_amt)
    return math.ceil(-math.log(1 - r * outstanding / emi_amt) / math.log(1 + r))


def fmt_inr(x: float, decimals: int = 0) -> str:
    neg = x < 0
    x = abs(x)
    s = f"{x:.{decimals}f}"
    whole, _, frac = s.partition(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        whole = ",".join(groups + [tail])
    out = "₹" + whole + (("." + frac) if frac else "")
    return ("-" if neg else "") + out
