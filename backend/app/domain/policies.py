from __future__ import annotations

import math
import re
from collections import Counter
from datetime import date

FLOAT = "personal_loan_floating"
FIXED = "personal_loan_fixed"
LOANS = "all_loans"
CARD = "credit_card"
ALL = "all"

CLAUSES: list[dict] = [
    {
        "id": "LN-RATE-01", "version": "2025.2", "product": FLOAT, "topic": "interest_rate",
        "title": "Floating rate linkage and rate reset",
        "effective_from": "2024-04-01", "effective_to": None,
        "text": ("Interest on Flexi Personal Loans equals Meridian's External Benchmark Lending Rate "
                 "(EBLR) plus a spread fixed at sanction. When the EBLR changes, the revised rate "
                 "applies from the first day of the following month. By default the EMI is revised "
                 "and the remaining tenure is unchanged; the customer may instead ask to keep the EMI "
                 "and extend the tenure, up to a maximum total tenure of 60 months. Customers are "
                 "notified by email and SMS at least 30 days before a revision takes effect."),
        "params": {"default_on_reset": "revise_emi", "max_tenure_months": 60, "notice_days": 30},
    },
    {
        "id": "LN-PREPAY-01", "version": "2025.1", "product": FLOAT, "topic": "prepayment",
        "title": "Part-prepayment of floating rate loans",
        "effective_from": "2024-04-01", "effective_to": None,
        "text": ("Individual borrowers with floating rate loans may part-prepay any amount of at least "
                 "₹10,000 at any time with no prepayment charges, in line with RBI directions. By "
                 "default a part-prepayment reduces the remaining tenure and keeps the EMI unchanged; "
                 "the customer may choose to reduce the EMI instead."),
        "params": {"min_amount": 10000, "min_emis_paid": 1, "charge_pct": 0,
                   "free_pct_of_fy_opening": None, "default_effect": "reduce_tenure"},
    },
    {
        "id": "LN-FORECLOSE-01", "version": "2025.1", "product": FLOAT, "topic": "foreclosure",
        "title": "Foreclosure of floating rate loans",
        "effective_from": "2024-04-01", "effective_to": None,
        "text": ("Floating rate loans to individuals may be foreclosed at any time without foreclosure "
                 "charges. The foreclosure amount is the principal outstanding plus interest accrued "
                 "since the last EMI date, plus any unpaid charges."),
        "params": {"lock_in_emis": 0, "charge_pct_within_24m": 0, "charge_pct_after_24m": 0, "gst_pct": 18},
    },
    {
        "id": "LN-PREPAY-02", "version": "2025.1", "product": FIXED, "topic": "prepayment",
        "title": "Part-prepayment of fixed rate personal loans",
        "effective_from": "2024-04-01", "effective_to": None,
        "text": ("Fixed rate personal loans may be part-prepaid once 6 EMIs have been paid. In each "
                 "financial year (April–March), part-prepayments up to 25% of the principal "
                 "outstanding at the start of the year are free; any amount above that limit attracts "
                 "a charge of 3% of the excess plus GST. The minimum part-prepayment is ₹10,000. By "
                 "default the prepayment reduces tenure; the customer may choose to reduce the EMI."),
        "params": {"min_amount": 10000, "min_emis_paid": 6, "charge_pct": 3, "gst_pct": 18,
                   "free_pct_of_fy_opening": 25, "default_effect": "reduce_tenure"},
    },
    {
        "id": "LN-FORECLOSE-02", "version": "2025.1", "product": FIXED, "topic": "foreclosure",
        "title": "Foreclosure of fixed rate personal loans",
        "effective_from": "2024-04-01", "effective_to": None,
        "text": ("Fixed rate personal loans can be foreclosed after 12 EMIs have been paid. Foreclosure "
                 "charges are 4% of the principal outstanding if foreclosed within 24 months of "
                 "disbursal and 2% thereafter, plus GST at 18%."),
        "params": {"lock_in_emis": 12, "charge_pct_within_24m": 4, "charge_pct_after_24m": 2, "gst_pct": 18},
    },
    {
        "id": "PAY-BOUNCE-01", "version": "2023.1", "product": LOANS, "topic": "charges",
        "title": "EMI dishonour and penal charges",
        "effective_from": "2023-04-01", "effective_to": "2026-03-31",
        "text": ("An EMI dishonour attracts a charge of ₹400 plus GST per instance. Penal charges of 2% "
                 "per month apply on the overdue instalment for the days it remains unpaid."),
        "params": {"bounce_charge": 400, "gst_pct": 18, "penal_pct_per_month": 2},
    },
    {
        "id": "PAY-BOUNCE-01", "version": "2026.1", "product": LOANS, "topic": "charges",
        "title": "EMI dishonour and penal charges",
        "effective_from": "2026-04-01", "effective_to": None,
        "text": ("An EMI dishonour (NACH bounce) attracts a charge of ₹500 plus GST per instance. Penal "
                 "charges of 2% per month apply on the overdue instalment, pro-rated for the days it "
                 "remains unpaid. Penal charges are not compounded and are not added to the interest "
                 "rate. Outstanding charges are collected with the next EMI debit."),
        "params": {"bounce_charge": 500, "gst_pct": 18, "penal_pct_per_month": 2},
    },
    {
        "id": "PAY-WAIVER-01", "version": "2025.1", "product": LOANS, "topic": "charge_waiver",
        "title": "Waiver of bounce and penal charges",
        "effective_from": "2024-04-01", "effective_to": None,
        "text": ("Bounce and penal charges are waived in full when the payment failed because of a "
                 "bank-side or technical issue (for example a sponsor-bank outage or a mandate "
                 "processing error) rather than insufficient funds. Such waivers are approved "
                 "automatically and credited within 2 working days. Customer-attributable failures "
                 "(such as insufficient funds) may receive one goodwill waiver in any 12-month "
                 "period, subject to review within 7 working days."),
        "params": {"auto_waive_attribution": "bank", "goodwill_per_12m": 1,
                   "auto_credit_days": 2, "review_tat_working_days": 7},
    },
    {
        "id": "PAY-CODES-01", "version": "2025.1", "product": LOANS, "topic": "payment_failures",
        "title": "NACH return reason codes",
        "effective_from": "2024-04-01", "effective_to": None,
        "text": ("NACH return reasons: R01 insufficient funds (customer-attributable); R03 account "
                 "closed or frozen (customer-attributable); TECH sponsor or destination bank technical "
                 "failure (bank-side); MNDT mandate processing error at the bank (bank-side). Failed "
                 "EMIs are re-presented once within 5 days or can be paid via UPI/net banking."),
        "params": {"codes": {
            "R01": {"label": "Insufficient funds in the account", "attribution": "customer"},
            "R03": {"label": "Account closed or frozen", "attribution": "customer"},
            "TECH": {"label": "Bank-side technical failure", "attribution": "bank"},
            "MNDT": {"label": "Mandate processing error at the bank", "attribution": "bank"},
        }},
    },
    {
        "id": "SVC-STMT-01", "version": "2025.1", "product": ALL, "topic": "statements",
        "title": "Statements and certificates",
        "effective_from": "2024-04-01", "effective_to": None,
        "text": ("Repayment statements, interest certificates and card statements are free of charge "
                 "and can be generated at any time for any date range."),
        "params": {},
    },
    {
        "id": "CC-EMI-01", "version": "2025.1", "product": CARD, "topic": "emi_conversion",
        "title": "Converting card purchases to EMI",
        "effective_from": "2024-04-01", "effective_to": None,
        "text": ("Card purchases of ₹2,500 or more made in the last 30 days can be converted into EMIs of "
                 "3, 6, 9 or 12 months. Interest is 15% p.a. for 3 and 6 months and 16% p.a. for 9 and "
                 "12 months. A one-time processing fee of 1% (minimum ₹199) plus GST applies."),
        "params": {"min_amount": 2500, "max_age_days": 30,
                   "rates": {"3": 15.0, "6": 15.0, "9": 16.0, "12": 16.0},
                   "fee_pct": 1, "min_fee": 199, "gst_pct": 18},
    },
    {
        "id": "CC-DISPUTE-01", "version": "2025.1", "product": CARD, "topic": "disputes",
        "title": "Disputing a card transaction",
        "effective_from": "2024-04-01", "effective_to": None,
        "text": ("A card transaction can be disputed within 60 days of the transaction date. A temporary "
                 "credit is issued within 5 working days while the chargeback is investigated with the "
                 "card network; final resolution takes up to 45 days."),
        "params": {"window_days": 60, "temp_credit_working_days": 5, "resolution_days": 45},
    },
    {
        "id": "CC-BLOCK-01", "version": "2025.1", "product": CARD, "topic": "card_block",
        "title": "Blocking a card",
        "effective_from": "2024-04-01", "effective_to": None,
        "text": ("A card can be blocked instantly through any channel. Blocking is permanent. When "
                 "blocked because of loss, theft or suspected fraud, a replacement card with a new "
                 "number is dispatched within 7 working days at no cost."),
        "params": {"replacement_working_days": 7, "replacement_fee": 0},
    },
    {
        "id": "CC-FEES-01", "version": "2025.1", "product": CARD, "topic": "charges",
        "title": "Credit card dues, late fees and finance charges",
        "effective_from": "2024-04-01", "effective_to": None,
        "text": ("The minimum amount due is 5% of the statement balance. Paying only the minimum avoids "
                 "a late fee but finance charges of 3.5% per month apply on the revolved balance. Late "
                 "fee: nil up to ₹500 due, ₹500 up to ₹5,000, ₹750 up to ₹10,000 and ₹1,200 above."),
        "params": {"min_due_pct": 5, "finance_charge_pct_pm": 3.5,
                   "late_fee_slabs": [[500, 0], [5000, 500], [10000, 750], [None, 1200]]},
    },
]

PRODUCT_FAMILY = {"PL_FLOAT": FLOAT, "PL_FIXED": FIXED, "CARD": CARD}


def _effective(c: dict, as_of: date) -> bool:
    start = date.fromisoformat(c["effective_from"])
    end = date.fromisoformat(c["effective_to"]) if c["effective_to"] else date.max
    return start <= as_of <= end


def _applies(c: dict, product: str | None) -> bool:
    if product is None:
        return True
    if c["product"] in (ALL, product):
        return True
    return c["product"] == LOANS and product in (FLOAT, FIXED, LOANS)


def find(product: str | None = None, topic: str | None = None, as_of: date | None = None,
         clause_id: str | None = None) -> list[dict]:
    as_of = as_of or date.today()
    out = []
    for c in CLAUSES:
        if clause_id and c["id"] != clause_id:
            continue
        if topic and c["topic"] != topic:
            continue
        if not _applies(c, product):
            continue
        if not _effective(c, as_of):
            continue
        out.append(c)
    return out


_TOKEN = re.compile(r"[a-z0-9]+")
_STOP = set("a an the of to for and or in on at is are be by with my i me can what how do does if".split())
_SYN = {"foreclose": "foreclosure", "prepay": "prepayment", "prepaying": "prepayment",
        "bounce": "dishonour", "bounced": "dishonour", "fail": "failure", "failed": "failure",
        "penalty": "charges", "fee": "charges", "fees": "charges", "late": "late",
        "rate": "interest", "emi": "emi", "waive": "waiver", "waived": "waiver",
        "block": "blocking", "lost": "blocking", "stolen": "blocking", "dispute": "disputing"}


def _tokens(s: str) -> list[str]:
    toks = [t for t in _TOKEN.findall(s.lower()) if t not in _STOP]
    return [_SYN.get(t, t) for t in toks]


def search(query: str, product: str | None = None, as_of: date | None = None, k: int = 3) -> list[dict]:
    docs = find(product=product, as_of=as_of)
    if not docs:
        return []
    corpus = [_tokens(f"{d['title']} {d['topic'].replace('_', ' ')} {d['text']}") for d in docs]
    avgdl = sum(len(d) for d in corpus) / len(corpus)
    df: Counter = Counter()
    for d in corpus:
        df.update(set(d))
    q = _tokens(query)
    scored = []
    for doc, toks in zip(docs, corpus):
        tf = Counter(toks)
        s = 0.0
        for t in q:
            if t not in tf:
                continue
            idf = math.log(1 + (len(corpus) - df[t] + 0.5) / (df[t] + 0.5))
            s += idf * tf[t] * 2.2 / (tf[t] + 1.2 * (0.25 + 0.75 * len(toks) / avgdl))
        if s > 0:
            scored.append((s, doc))
    scored.sort(key=lambda x: -x[0])
    return [dict(d, score=round(s, 3)) for s, d in scored[:k]]
