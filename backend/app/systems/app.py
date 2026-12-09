from __future__ import annotations

import asyncio
import random
import uuid
from datetime import date, datetime, timedelta

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from ..config import settings
from ..domain import finance as F
from ..domain import policies as P
from . import data as D

DEFAULT_PROFILES = {
    "crm": (60, 160, 0.02, 900, 0.02),
    "lms": (120, 320, 0.05, 1200, 0.03),
    "payments": (180, 600, 0.08, 1800, 0.06),
    "policy": (40, 110, 0.0, 0, 0.01),
    "serviceops": (250, 550, 0.05, 1500, 0.03),
    "cards": (90, 260, 0.03, 900, 0.03),
}


class Chaos:
    def __init__(self) -> None:
        self.enabled = settings.chaos_enabled
        self.latency_multiplier = 1.0
        self.failure_multiplier = 1.0
        self.down: set[str] = set()
        self.rng = random.Random()

    def to_dict(self) -> dict:
        return {"enabled": self.enabled, "latency_multiplier": self.latency_multiplier,
                "failure_multiplier": self.failure_multiplier, "down": sorted(self.down),
                "profiles": {k: dict(zip(["min_ms", "max_ms", "tail_p", "tail_ms", "failure_rate"], v))
                             for k, v in DEFAULT_PROFILES.items()}}


chaos = Chaos()
systems_app = FastAPI(title="Meridian Finance - simulated enterprise systems", version="1.0")


@systems_app.middleware("http")
async def _gateway(request: Request, call_next):
    path = request.url.path
    root = request.scope.get("root_path", "")
    if root and path.startswith(root):
        path = path[len(root):]
    system = path.strip("/").split("/")[0]
    if system in ("admin", "docs", "openapi.json", "redoc"):
        return await call_next(request)
    if request.headers.get("x-service-token") != settings.service_token:
        return JSONResponse({"error": "invalid service token"}, status_code=401)
    if system in chaos.down:
        return JSONResponse({"error": f"{system} unavailable (forced)"}, status_code=503)
    prof = DEFAULT_PROFILES.get(system)
    if prof and chaos.enabled:
        lo, hi, tail_p, tail_ms, fail = prof
        ms = chaos.rng.uniform(lo, hi)
        if chaos.rng.random() < tail_p:
            ms += tail_ms
        await asyncio.sleep(ms * chaos.latency_multiplier / 1000)
        if chaos.rng.random() < fail * chaos.failure_multiplier:
            return JSONResponse({"error": f"{system} temporarily unavailable"}, status_code=503)
    return await call_next(request)


def _today() -> date:
    return date.fromisoformat(D.DB["today"])


def _own(resource_customer: str, caller: str | None) -> None:
    # Data-layer authorisation: a session can only ever read its own customer's records.
    if caller is None or caller != resource_customer:
        raise HTTPException(403, "resource does not belong to the calling customer")


@systems_app.get("/crm/customers/{cid}")
def crm_customer(cid: str, x_customer_id: str | None = Header(None)):
    c = D.DB["customers"].get(cid)
    if not c:
        raise HTTPException(404, "customer not found")
    _own(cid, x_customer_id)
    return c


def _loan_summary(l: dict) -> dict:
    today = _today()
    paid = [i for i in l["installments"] if date.fromisoformat(i["due_date"]) <= today]
    upcoming = [i for i in l["installments"] if date.fromisoformat(i["due_date"]) > today]
    last = paid[-1] if paid else None
    nxt = upcoming[0] if upcoming else None
    cur = l["rate_history"][-1]
    return {
        "loan_id": l["loan_id"], "product_code": l["product_code"], "product_name": l["product_name"],
        "rate_type": l["rate_type"], "policy_family": l["policy_family"], "status": l["status"],
        "sanctioned_amount": l["sanctioned_amount"], "disbursal_date": l["disbursal_date"],
        "tenure_months": l["tenure_months"], "current_rate_pct": cur["rate"],
        "benchmark": cur.get("benchmark"), "benchmark_rate_pct": cur.get("benchmark_rate"), "spread_pct": cur.get("spread"),
        "current_emi": nxt["emi"] if nxt else (last["emi"] if last else 0),
        "principal_outstanding": last["closing_balance"] if last else l["sanctioned_amount"],
        "emis_paid": len(paid), "emis_remaining": len(upcoming),
        "last_due_date": last["due_date"] if last else None,
        "next_due_date": nxt["due_date"] if nxt else None, "next_due_amount": nxt["emi"] if nxt else 0,
        "mandate": l["mandate"],
    }


def _get_loan(loan_id: str, caller: str | None) -> dict:
    l = D.DB["loans"].get(loan_id)
    if not l:
        raise HTTPException(404, "loan not found")
    _own(l["customer_id"], caller)
    return l


@systems_app.get("/lms/loans")
def lms_loans(customer_id: str, x_customer_id: str | None = Header(None)):
    _own(customer_id, x_customer_id)
    return {"loans": [_loan_summary(l) for l in D.DB["loans"].values() if l["customer_id"] == customer_id]}


@systems_app.get("/lms/loans/{loan_id}")
def lms_loan(loan_id: str, x_customer_id: str | None = Header(None)):
    l = _get_loan(loan_id, x_customer_id)
    return {**_loan_summary(l), "rate_history": l["rate_history"], "charges": l["charges"]}


@systems_app.get("/lms/loans/{loan_id}/schedule")
def lms_schedule(loan_id: str, x_customer_id: str | None = Header(None)):
    l = _get_loan(loan_id, x_customer_id)
    return {"loan_id": loan_id, "installments": l["installments"]}


@systems_app.get("/payments/loans/{loan_id}")
def payments(loan_id: str, since: str | None = None, x_customer_id: str | None = Header(None)):
    _get_loan(loan_id, x_customer_id)
    rows = D.DB["payments"].get(loan_id, [])
    if since:
        rows = [p for p in rows if p["date"] >= since]
    return {"loan_id": loan_id, "payments": sorted(rows, key=lambda p: (p["date"], p["payment_id"]), reverse=True)}


@systems_app.get("/policy/clauses")
def policy_clauses(product: str | None = None, topic: str | None = None, as_of: str | None = None,
                   clause_id: str | None = None):
    d = date.fromisoformat(as_of) if as_of else _today()
    return {"as_of": d.isoformat(), "clauses": P.find(product=product, topic=topic, as_of=d, clause_id=clause_id)}


@systems_app.get("/policy/search")
def policy_search(q: str, product: str | None = None, k: int = 3):
    return {"query": q, "results": P.search(q, product=product, as_of=_today(), k=k)}


@systems_app.get("/serviceops/requests")
def sr_list(customer_id: str, x_customer_id: str | None = Header(None)):
    _own(customer_id, x_customer_id)
    rows = [r for r in D.DB["service_requests"] if r["customer_id"] == customer_id]
    return {"requests": sorted(rows, key=lambda r: r["created_at"], reverse=True)}


SR_SLA = {"PART_PREPAYMENT": "Payment link valid 48 hours; principal reduced on receipt of funds",
          "CHARGE_WAIVER": None, "CARD_BLOCK": "Replacement card in 7 working days",
          "CARD_DISPUTE": "Temporary credit within 5 working days", "EMI_CONVERSION": "Reflects in next statement",
          "GENERAL": "Response within 2 working days", "FORECLOSURE": "Foreclosure letter within 1 working day"}


@systems_app.post("/serviceops/requests")
async def sr_create(request: Request, x_customer_id: str | None = Header(None),
                    idempotency_key: str | None = Header(None)):
    body = await request.json()
    _own(body.get("customer_id"), x_customer_id)
    if not idempotency_key:
        raise HTTPException(400, "Idempotency-Key header required")
    if idempotency_key in D.DB["idempotency"]:
        return D.DB["idempotency"][idempotency_key]      # safe retry: same request, same result
    typ = body.get("type", "GENERAL")
    rid = f"SR-{random.randint(300000, 999999)}"
    now = datetime.now().replace(microsecond=0)
    status = body.get("initial_status") or "Open"
    rec = {"request_id": rid, "customer_id": body["customer_id"], "type": typ, "status": status,
           "created_at": now.isoformat(), "summary": body.get("summary", ""), "details": body.get("details", {}),
           "sla": body.get("sla") or SR_SLA.get(typ)}
    # Side effects in the systems of record
    det = body.get("details", {})
    if typ == "PART_PREPAYMENT":
        rec["details"]["payment_link"] = f"https://pay.meridian.example/p/{uuid.uuid4().hex[:10]}"
        rec["details"]["link_expires"] = (now + timedelta(hours=48)).isoformat()
    if typ == "CHARGE_WAIVER" and status.startswith("Approved"):
        for l in D.DB["loans"].values():
            for c in l["charges"]:
                if c["charge_id"] in det.get("charge_ids", []):
                    c["status"] = "waiver_approved"
    if typ == "CARD_BLOCK":
        D.DB["cards"][det["card_id"]]["status"] = "Blocked"
    if typ in ("CARD_DISPUTE", "EMI_CONVERSION"):
        for t in D.DB["cards"][det["card_id"]]["transactions"]:
            if t["txn_id"] == det.get("txn_id"):
                t["disputed" if typ == "CARD_DISPUTE" else "emi_converted"] = True
    D.DB["service_requests"].append(rec)
    D.DB["idempotency"][idempotency_key] = rec
    return rec


@systems_app.post("/serviceops/documents")
async def doc_create(request: Request, x_customer_id: str | None = Header(None)):
    body = await request.json()
    _own(body.get("customer_id"), x_customer_id)
    did = f"DOC-{uuid.uuid4().hex[:12]}"
    D.DB["documents"][did] = {"doc_id": did, "customer_id": body["customer_id"], "title": body["title"],
                              "html": body["html"], "created_at": datetime.now().isoformat()}
    return {"doc_id": did, "title": body["title"]}


@systems_app.get("/serviceops/documents/{doc_id}", response_class=HTMLResponse)
def doc_get(doc_id: str, x_customer_id: str | None = Header(None)):
    d = D.DB["documents"].get(doc_id)
    if not d:
        raise HTTPException(404, "document not found")
    _own(d["customer_id"], x_customer_id)
    return d["html"]


@systems_app.get("/cards/cards")
def cards(customer_id: str, x_customer_id: str | None = Header(None)):
    _own(customer_id, x_customer_id)
    out = []
    for c in D.DB["cards"].values():
        if c["customer_id"] == customer_id:
            s = {k: v for k, v in c.items() if k != "transactions"}
            s["available_limit"] = F.r2(c["credit_limit"] - c["statement_balance"] - c["unbilled"])
            out.append(s)
    return {"cards": out}


@systems_app.get("/cards/cards/{card_id}/transactions")
def card_txns(card_id: str, days: int = 30, x_customer_id: str | None = Header(None)):
    c = D.DB["cards"].get(card_id)
    if not c:
        raise HTTPException(404, "card not found")
    _own(c["customer_id"], x_customer_id)
    since = (_today() - timedelta(days=days)).isoformat()
    return {"card_id": card_id, "transactions": [t for t in c["transactions"] if t["date"] >= since]}


@systems_app.get("/admin/chaos")
def get_chaos():
    return chaos.to_dict()


@systems_app.post("/admin/chaos")
async def set_chaos(request: Request):
    body = await request.json()
    if "enabled" in body:
        chaos.enabled = bool(body["enabled"])
    if "latency_multiplier" in body:
        chaos.latency_multiplier = max(0.0, float(body["latency_multiplier"]))
    if "failure_multiplier" in body:
        chaos.failure_multiplier = max(0.0, float(body["failure_multiplier"]))
    if "down" in body:
        chaos.down = set(body["down"])
    return chaos.to_dict()
