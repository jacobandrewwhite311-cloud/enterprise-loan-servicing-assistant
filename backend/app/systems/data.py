from __future__ import annotations

import copy
import random
from datetime import date, timedelta

from ..domain import finance as F
from ..domain import policies as P

DUE_DAY = 5


def _last_due_on_or_before(today: date) -> date:
    d = date(today.year, today.month, DUE_DAY)
    return d if d <= today else F.add_months(d, -1, DUE_DAY)


def _build_loan(loan_id: str, customer_id: str, product_code: str, product_name: str, principal: float,
                tenure: int, disbursal: date, rate_events: list[dict], today: date) -> dict:
    first_due = F.add_months(disbursal, 1, DUE_DAY)
    bal = principal
    rate = None
    cur_emi = 0.0
    installments = []
    history = []
    for k in range(1, tenure + 1):
        due = F.add_months(first_due, k - 1, DUE_DAY)
        ev = [e for e in rate_events if date.fromisoformat(e["effective_from"]) <= due][-1]
        if ev["rate"] != rate:
            rate = ev["rate"]
            cur_emi = F.emi(bal, rate, tenure - (k - 1))
            history.append({**ev, "emi_after": cur_emi, "first_installment_affected": k,
                            "balance_at_reset": F.r2(bal), "remaining_months_at_reset": tenure - (k - 1)})
        interest = F.r2(bal * rate / 1200)
        prin = F.r2(min(cur_emi - interest, bal))
        amount = cur_emi
        if k == tenure or prin >= bal - 0.005:
            prin = F.r2(bal)
            amount = F.r2(prin + interest)
        closing = F.r2(bal - prin)
        installments.append({
            "installment_no": k, "due_date": due.isoformat(), "rate_pct": rate, "emi": F.r2(amount),
            "interest": interest, "principal": prin, "opening_balance": F.r2(bal), "closing_balance": closing,
            "status": "paid" if due <= today else "upcoming",
        })
        bal = closing
        if bal <= 0.005:
            break
    return {
        "loan_id": loan_id, "customer_id": customer_id, "product_code": product_code,
        "product_name": product_name, "rate_type": "floating" if product_code == "PL_FLOAT" else "fixed",
        "sanctioned_amount": principal, "disbursal_date": disbursal.isoformat(), "tenure_months": tenure,
        "rate_history": history, "installments": installments, "charges": [],
        "mandate": {"type": "NACH", "bank": "HDFC Bank", "account": "XXXXXX" + loan_id[-4:]},
        "status": "Active", "policy_family": P.PRODUCT_FAMILY[product_code],
    }


def _payments_for(loan: dict, today: date, failures: dict[int, dict], gst: float = 18.0) -> list[dict]:
    pays: list[dict] = []
    pending_charges: list[dict] = []
    seq = 0
    for inst in loan["installments"]:
        due = date.fromisoformat(inst["due_date"])
        if due > today:
            break
        n = inst["installment_no"]
        extra = sum(c["total"] for c in pending_charges)
        collected = pending_charges
        pending_charges = []
        if n in failures:
            f = failures[n]
            seq += 1
            pays.append({
                "payment_id": f"PMT{loan['loan_id'][-5:]}{seq:03d}", "loan_id": loan["loan_id"],
                "installment_no": n, "due_date": inst["due_date"], "date": inst["due_date"],
                "amount": F.r2(inst["emi"] + extra), "emi_component": inst["emi"], "charges_component": F.r2(extra),
                "method": "NACH auto-debit", "status": "failed", "failure_code": f["code"],
                "failure_reason": f["reason"], "reference": f"NACH{due:%y%m%d}{n:03d}",
            })
            paid_on = due + timedelta(days=f["paid_after_days"])
            seq += 1
            pays.append({
                "payment_id": f"PMT{loan['loan_id'][-5:]}{seq:03d}", "loan_id": loan["loan_id"],
                "installment_no": n, "due_date": inst["due_date"], "date": paid_on.isoformat(),
                "amount": F.r2(inst["emi"] + extra), "emi_component": inst["emi"], "charges_component": F.r2(extra),
                "method": f["method"], "status": "success", "failure_code": None, "failure_reason": None,
                "reference": f"{'UPI' if 'UPI' in f['method'] else 'NACH'}{paid_on:%y%m%d}{n:03d}",
            })
            for c in collected:
                c.update(status="collected", collected_with=pays[-1]["payment_id"])
            clause = P.find(product=P.LOANS, topic="charges", as_of=due)[0]
            bounce = clause["params"]["bounce_charge"]
            penal = F.penal_charge(inst["emi"], clause["params"]["penal_pct_per_month"], f["paid_after_days"])
            fail_id = pays[-2]["payment_id"]
            for typ, amt, desc in (("bounce_charge", bounce, "EMI dishonour charge"),
                                   ("penal_charge", penal, f"Penal charge, {f['paid_after_days']} days overdue")):
                g = F.r2(amt * gst / 100) if typ == "bounce_charge" else 0.0
                ch = {
                    "charge_id": f"CHG{loan['loan_id'][-5:]}{n:02d}{'B' if typ == 'bounce_charge' else 'P'}",
                    "loan_id": loan["loan_id"], "type": typ, "description": desc, "amount": F.r2(amt),
                    "gst": g, "total": F.r2(amt + g), "levied_on": paid_on.isoformat(),
                    "installment_no": n, "linked_payment_id": fail_id, "policy": f"{clause['id']} v{clause['version']}",
                    "status": "pending_collection", "collected_with": None,
                }
                loan["charges"].append(ch)
                pending_charges.append(ch)
        else:
            seq += 1
            pays.append({
                "payment_id": f"PMT{loan['loan_id'][-5:]}{seq:03d}", "loan_id": loan["loan_id"],
                "installment_no": n, "due_date": inst["due_date"], "date": inst["due_date"],
                "amount": F.r2(inst["emi"] + extra), "emi_component": inst["emi"], "charges_component": F.r2(extra),
                "method": "NACH auto-debit", "status": "success", "failure_code": None, "failure_reason": None,
                "reference": f"NACH{due:%y%m%d}{n:03d}",
            })
            for c in collected:
                c.update(status="collected", collected_with=pays[-1]["payment_id"])
    return pays


def _card_txns(card_id: str, today: date, seed: int, specials: list[dict]) -> list[dict]:
    rng = random.Random(seed)
    merchants = [("SWIGGY", "Food"), ("ZOMATO", "Food"), ("BIGBASKET", "Groceries"), ("UBER INDIA", "Travel"),
                 ("AMAZON.IN", "Shopping"), ("HP PETROL PUMP", "Fuel"), ("BOOKMYSHOW", "Entertainment"),
                 ("APOLLO PHARMACY", "Health"), ("MYNTRA", "Shopping"), ("IRCTC", "Travel")]
    txns = []
    for i in range(18):
        m, cat = rng.choice(merchants)
        d = today - timedelta(days=rng.randint(1, 45))
        txns.append({"merchant": m, "category": cat, "amount": float(rng.randrange(180, 4200, 10)), "date": d.isoformat()})
    for s in specials:
        txns.append({**s, "date": (today - timedelta(days=s.pop("days_ago"))).isoformat()})
    txns.sort(key=lambda t: t["date"], reverse=True)
    for i, t in enumerate(txns, 1):
        t.update(txn_id=f"TXN{card_id[-4:]}{i:03d}", card_id=card_id, status=t.get("status", "posted"),
                 emi_converted=False, disputed=False)
    return txns


def build(today: date | None = None) -> dict:
    today = today or date.today()
    last_due = _last_due_on_or_before(today)
    reset2 = last_due.replace(day=1)                      # EBLR hike: applies from this month's EMI
    reset1 = F.add_months(reset2, -8, 1)                   # earlier small cut

    disb_r = F.add_months(last_due, -14, 20)
    rahul_loan = _build_loan(
        "LN50021", "C1001", "PL_FLOAT", "Flexi Personal Loan (floating)", 800000, 48, disb_r,
        [
            {"effective_from": disb_r.isoformat(), "benchmark": "Meridian EBLR", "benchmark_rate": 8.50, "spread": 2.00, "rate": 10.50, "reason": "Rate at sanction"},
            {"effective_from": reset1.isoformat(), "benchmark": "Meridian EBLR", "benchmark_rate": 8.25, "spread": 2.00, "rate": 10.25, "reason": "EBLR reduced by 0.25% following RBI repo rate cut"},
            {"effective_from": reset2.isoformat(), "benchmark": "Meridian EBLR", "benchmark_rate": 9.00, "spread": 2.00, "rate": 11.00, "reason": "EBLR increased by 0.75% following RBI repo rate hike"},
        ], today)
    rahul_pays = _payments_for(rahul_loan, today, {})

    disb_a = F.add_months(last_due, -9, 12)
    ananya_loan = _build_loan(
        "LN61007", "C1002", "PL_FIXED", "Personal Loan (fixed rate)", 500000, 36, disb_a,
        [{"effective_from": disb_a.isoformat(), "benchmark": None, "benchmark_rate": None, "spread": None, "rate": 13.75, "reason": "Fixed rate at sanction"}],
        today)
    n_last = max(i["installment_no"] for i in ananya_loan["installments"] if date.fromisoformat(i["due_date"]) <= today)
    ananya_pays = _payments_for(ananya_loan, today, {
        n_last - 4: {"code": "TECH", "reason": "Sponsor bank technical failure (NPCI return code TECH)", "paid_after_days": 2, "method": "NACH re-presentation"},
        n_last - 2: {"code": "R01", "reason": "Insufficient funds in the account (NPCI return code R01)", "paid_after_days": 4, "method": "UPI (customer initiated)"},
    })

    customers = {
        "C1001": {
            "customer_id": "C1001", "name": "Rahul Mehta", "first_name": "Rahul", "city": "Pune",
            "phone": "+91 98XXXXX412", "email": "ra***@gmail.com", "pan": "XXXXX1234X",
            "segment": "Salaried - Preferred", "preferred_language": "English", "kyc_status": "Verified",
            "customer_since": "2019-06-14", "products": ["LN50021", "CC4821"],
            "interactions": [
                {"date": (reset2 - timedelta(days=34)).isoformat(), "channel": "Email + SMS",
                 "summary": "Rate revision notice: EBLR rising from 8.25% to 9.00%; loan rate 10.25% -> 11.00% from " + reset2.strftime("%d %b %Y") + "."},
                {"date": (reset1 - timedelta(days=33)).isoformat(), "channel": "Email + SMS",
                 "summary": "Rate revision notice: EBLR reduced to 8.25%; loan rate 10.50% -> 10.25%."},
                {"date": (today - timedelta(days=120)).isoformat(), "channel": "Mobile app",
                 "summary": "Downloaded interest certificate for FY 2025-26."},
            ],
        },
        "C1002": {
            "customer_id": "C1002", "name": "Ananya Iyer", "first_name": "Ananya", "city": "Bengaluru",
            "phone": "+91 99XXXXX087", "email": "an***@outlook.com", "pan": "XXXXX6789Y",
            "segment": "Salaried", "preferred_language": "English", "kyc_status": "Verified",
            "customer_since": "2022-01-09", "products": ["LN61007", "CC7730"],
            "interactions": [
                {"date": ananya_pays[[p['installment_no'] for p in ananya_pays].index(n_last - 4)]["date"],
                 "channel": "Contact centre call (11 min)",
                 "summary": "Asked why a bounce charge was levied when her bank confirmed funds were available. Told to raise a written complaint; no ticket created."},
                {"date": (today - timedelta(days=40)).isoformat(), "channel": "Chatbot",
                 "summary": "Asked about foreclosure charges; received generic FAQ answer. Session abandoned."},
            ],
        },
    }

    cards = {
        "CC4821": {
            "card_id": "CC4821", "customer_id": "C1001", "product": "Meridian Platinum", "masked": "XXXX XXXX XXXX 4821",
            "network": "Visa", "credit_limit": 300000.0, "status": "Active",
            "statement_date": F.add_months(today, -1, 28).isoformat(), "due_date": F.add_months(today, 0, 18).isoformat(),
            "statement_balance": 48210.0, "min_due": 2411.0, "unbilled": 9340.0, "rewards_points": 12840,
            "transactions": _card_txns("CC4821", today, 7, [
                {"merchant": "MAKEMYTRIP", "category": "Travel", "amount": 38450.0, "days_ago": 9},
            ]),
        },
        "CC7730": {
            "card_id": "CC7730", "customer_id": "C1002", "product": "Meridian Rewards", "masked": "XXXX XXXX XXXX 7730",
            "network": "Mastercard", "credit_limit": 150000.0, "status": "Active",
            "statement_date": F.add_months(today, -1, 28).isoformat(), "due_date": F.add_months(today, 0, 18).isoformat(),
            "statement_balance": 81645.0, "min_due": 4083.0, "unbilled": 5120.0, "rewards_points": 4310,
            "transactions": _card_txns("CC7730", today, 11, [
                {"merchant": "CROMA ELECTRONICS", "category": "Electronics", "amount": 64990.0, "days_ago": 12},
                {"merchant": "SWIGGY INSTAMART", "category": "Groceries", "amount": 1240.0, "days_ago": 6, "note": "possible duplicate"},
                {"merchant": "SWIGGY INSTAMART", "category": "Groceries", "amount": 1240.0, "days_ago": 6, "note": "possible duplicate"},
            ]),
        },
    }

    service_requests = [
        {"request_id": "SR-240117", "customer_id": "C1002", "type": "ADDRESS_UPDATE", "status": "Closed",
         "created_at": (today - timedelta(days=210)).isoformat() + "T10:12:00", "summary": "Communication address updated",
         "details": {}, "sla": None},
    ]

    return {
        "today": today.isoformat(),
        "customers": customers,
        "loans": {rahul_loan["loan_id"]: rahul_loan, ananya_loan["loan_id"]: ananya_loan},
        "payments": {rahul_loan["loan_id"]: rahul_pays, ananya_loan["loan_id"]: ananya_pays},
        "cards": cards,
        "service_requests": service_requests,
        "documents": {},
        "idempotency": {},
    }


DB: dict = build()


def reset(today: date | None = None) -> None:
    global DB
    DB.clear()
    DB.update(copy.deepcopy(build(today)))


def seed_synthetic(count: int) -> int:
    base = [("C1001", "LN50021", "CC4821"), ("C1002", "LN61007", "CC7730")]
    added = 0
    for i in range(count):
        cid = f"L{i:05d}"
        if cid in DB["customers"]:
            continue
        c0, l0, k0 = base[i % 2]
        lid, kid = f"LT{i:05d}", f"CT{i:05d}"
        cust = copy.deepcopy(DB["customers"][c0])
        cust.update(customer_id=cid, name=f"Synthetic Customer {i}", first_name="Customer", products=[lid, kid], synthetic=True)
        loan = copy.deepcopy(DB["loans"][l0])
        loan.update(loan_id=lid, customer_id=cid)
        for ch in loan["charges"]:
            ch["loan_id"] = lid
        pays = copy.deepcopy(DB["payments"][l0])
        for p in pays:
            p["loan_id"] = lid
        card = copy.deepcopy(DB["cards"][k0])
        card.update(card_id=kid, customer_id=cid)
        for t in card["transactions"]:
            t["card_id"] = kid
        DB["customers"][cid], DB["loans"][lid], DB["payments"][lid], DB["cards"][kid] = cust, loan, pays, card
        added += 1
    return added
