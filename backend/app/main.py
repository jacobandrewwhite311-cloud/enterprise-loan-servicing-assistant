"""HTTP + WebSocket gateway for the Meridian Finance AI servicing PoC (built on the Blue Machines platform)."""
from __future__ import annotations

import asyncio
import contextlib
import logging
from pathlib import Path

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles

from . import security
from .config import effective_engine, llm_credentials_present, settings
from .packs.cards import cards_pack
from .packs.common import core_pack
from .packs.loans import loans_pack
from .platform.actions import ActionManager
from .platform.connectors import ConnectorConfig, ConnectorRegistry, SystemConnector, SystemError_
from .platform.context import Session, SessionStore
from .platform.conversation import ConversationService
from .platform.packs import PackRegistry
from .platform.telemetry import metrics, traces
from .systems import data as D
from .systems.app import chaos, systems_app

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
FRONTEND = Path(__file__).resolve().parents[2] / "frontend"

app = FastAPI(title="Blue Machines - Meridian Finance AI Servicing PoC", version="1.0")
app.mount("/systems", systems_app)          # browsable: /systems/docs

# ------------------------------------------------------------------ platform wiring (config, not code)
CONNECTORS = [
    ConnectorConfig("crm", timeout_s=1.5, retries=2, cache_ttl_s=300),
    ConnectorConfig("lms", timeout_s=2.0, retries=2, cache_ttl_s=30),
    ConnectorConfig("payments", timeout_s=2.5, retries=2, cache_ttl_s=20),
    ConnectorConfig("policy", timeout_s=1.0, retries=2, cache_ttl_s=600),
    ConnectorConfig("serviceops", timeout_s=3.0, retries=2, cache_ttl_s=0),
    ConnectorConfig("cards", timeout_s=1.5, retries=2, cache_ttl_s=30),
]
if settings.systems_base_url:
    _client = httpx.AsyncClient(base_url=settings.systems_base_url, limits=httpx.Limits(max_connections=200))
else:
    _client = httpx.AsyncClient(transport=httpx.ASGITransport(app=systems_app), base_url="http://systems")
connectors = ConnectorRegistry()
for cfg in CONNECTORS:
    connectors.register(SystemConnector(cfg, _client, settings.service_token))

actions = ActionManager()
registry = PackRegistry(actions)
for pack in (core_pack(), loans_pack(), cards_pack()):
    registry.register(pack)
conversation = ConversationService(registry, actions, connectors)
sessions = SessionStore()

DEMO_CUSTOMERS = [
    {"customer_id": "C1001", "name": "Rahul Mehta", "persona": "Floating-rate personal loan - EMI just went up after a rate reset. Platinum credit card."},
    {"customer_id": "C1002", "name": "Ananya Iyer", "persona": "Fixed-rate personal loan with two failed EMI debits and charges. Rewards card with a duplicate charge."},
]


def current_session(claims: dict = Depends(security.bearer)) -> Session:
    s = sessions.get(claims["sid"])
    if not s or s.customer_id != claims["sub"]:
        raise HTTPException(401, "session expired")
    return s


# ------------------------------------------------------------------ auth & session
@app.get("/api/demo/customers")
def demo_customers():
    return {"customers": DEMO_CUSTOMERS, "otp_hint": "Demo OTP: " + settings.demo_otp}


async def _prefetch(customer_id: str) -> dict:
    """Warm caches for the systems every conversation touches (cuts first-answer latency)."""
    async def safe(coro):
        try:
            return (await coro).data
        except SystemError_:
            return None
    crm, loans, cards = await asyncio.gather(
        safe(connectors.crm.get(f"/customers/{customer_id}", customer_id=customer_id)),
        safe(connectors.lms.get("/loans", customer_id=customer_id, params={"customer_id": customer_id})),
        safe(connectors.cards.get("/cards", customer_id=customer_id, params={"customer_id": customer_id})))
    products = [f"{l['product_name']} {l['loan_id']}" for l in (loans or {}).get("loans", [])]
    products += [f"{c['product']} credit card ending {c['masked'][-4:]}" for c in (cards or {}).get("cards", [])]
    return {"name": (crm or {}).get("name"), "products": products,
            "has_loan": bool((loans or {}).get("loans")), "has_card": bool((cards or {}).get("cards"))}


@app.post("/api/auth/login")
async def login(body: dict):
    cid = str(body.get("customer_id", ""))
    match = next((c for c in DEMO_CUSTOMERS if c["customer_id"] == cid), None)
    if not match and D.DB["customers"].get(cid, {}).get("synthetic"):      # load-test customers
        match = {"customer_id": cid, "name": D.DB["customers"][cid]["name"]}
    if not match or str(body.get("otp", "")) != settings.demo_otp:
        metrics.inc("auth.failed")
        raise HTTPException(401, "invalid customer or OTP")
    snap = await _prefetch(cid)
    packs = [p.id for p in registry.packs.values() if p.id != "core" and p.eligible(snap)]
    s = sessions.put(Session(customer_id=cid, customer_name=snap.get("name") or match["name"],
                             scopes=["account:read", "service:write"], packs=packs, snapshot=snap))
    metrics.inc("auth.login")
    return {"token": security.issue(cid, s.session_id, s.scopes), "session": session_info(s)}


@app.post("/api/auth/logout")
def logout(s: Session = Depends(current_session)):
    sessions.delete(s.session_id)
    return {"ok": True}


def session_info(s: Session) -> dict:
    enabled = registry.resolve(s.packs)
    return {"customer_id": s.customer_id, "customer_name": s.customer_name, "packs": s.packs, "scopes": s.scopes,
            "available_packs": [{"id": p.id, "name": p.name, "tagline": p.tagline} for p in registry.packs.values()
                                if p.id != "core" and p.eligible(s.snapshot)],
            "suggestions": {p.id: p.suggestions for p in enabled if p.suggestions},
            "engine": effective_engine(), "model": settings.claude_model if effective_engine() == "llm" else None,
            "products": s.snapshot.get("products", [])}


@app.get("/api/session")
def get_session(s: Session = Depends(current_session)):
    return session_info(s)


@app.post("/api/session/packs")
def set_packs(body: dict, s: Session = Depends(current_session)):
    allowed = {p.id for p in registry.packs.values() if p.id != "core" and p.eligible(s.snapshot)}
    s.packs = [p for p in body.get("packs", []) if p in allowed]
    return session_info(s)


@app.get("/api/overview")
async def overview(s: Session = Depends(current_session)):
    from .platform.tools import ToolContext

    async def noop(ev):
        return None
    ctx = ToolContext(s, connectors, noop)
    out: dict = {}

    async def run(pid, fn):
        try:
            out[pid] = await fn(ctx)
        except SystemError_ as e:
            out[pid] = {"error": e.customer_message()}
    jobs = [run(p.id, p.overview) for p in registry.resolve(s.packs) if p.overview]
    async def reqs():
        try:
            r = await connectors.serviceops.get("/requests", customer_id=s.customer_id, params={"customer_id": s.customer_id})
            out["requests"] = r.data["requests"][:5]
        except SystemError_ as e:
            out["requests_error"] = e.customer_message()
    await asyncio.gather(*jobs, reqs())
    return out


@app.get("/api/documents/{doc_id}", response_class=HTMLResponse)
async def document(doc_id: str, token: str):
    claims = security.verify(token)
    try:
        r = await connectors.serviceops.get(f"/documents/{doc_id}", customer_id=claims["sub"], use_cache=False)
    except SystemError_ as e:
        raise HTTPException(404 if e.kind in ("not_found", "forbidden") else 503, e.customer_message())
    return r.data


# ------------------------------------------------------------------ realtime conversation channel
@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket, token: str = ""):
    try:
        claims = security.verify(token)
    except HTTPException:
        await ws.close(code=4401)
        return
    session = sessions.get(claims["sid"])
    if not session or session.customer_id != claims["sub"]:
        await ws.close(code=4401)
        return
    await ws.accept()
    queue: asyncio.Queue = asyncio.Queue()

    async def emit(ev: dict) -> None:
        await queue.put(ev)

    async def sender() -> None:
        while True:
            ev = await queue.get()
            await ws.send_json(ev)

    send_task = asyncio.create_task(sender())
    current: asyncio.Task | None = None

    async def cancel_current(reason: str) -> None:
        nonlocal current
        if current and not current.done():
            current.cancel()
            metrics.inc(f"turn.{reason}")
            await asyncio.gather(current, return_exceptions=True)

    await emit({"type": "ready", "engine": effective_engine(), "customer": session.customer_name})
    try:
        while True:
            msg = await ws.receive_json()
            typ = msg.get("type")
            if typ == "user_message":
                text = str(msg.get("text", "")).strip()[:1000]
                if not text:
                    continue
                if session.rate_limited(settings.max_messages_per_minute):
                    await emit({"type": "error", "text": "You're sending messages very quickly - please wait a moment."})
                    continue
                await cancel_current("preempted")            # new utterance = barge-in / change of intent
                channel = "voice" if msg.get("channel") == "voice" else "text"
                current = asyncio.create_task(conversation.handle_turn(session, text, channel, emit))
            elif typ == "cancel":
                await cancel_current("barge_in")
            elif typ == "action_decision":
                await cancel_current("preempted")
                decision = "confirm" if msg.get("decision") == "confirm" else "cancel"
                current = asyncio.create_task(conversation.confirm_from_ui(session, str(msg.get("action_id")), decision, emit))
            elif typ == "ping":
                await emit({"type": "pong", "t": msg.get("t")})
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        if current and not current.done():
            current.cancel()
        send_task.cancel()


# ------------------------------------------------------------------ ops / observability
@app.get("/api/metrics", dependencies=[Depends(security.ops_guard)])
def get_metrics():
    return {**metrics.snapshot(), "sessions": sessions.count(), "engine": effective_engine()}


@app.post("/api/metrics/client")
def client_metric(body: dict, s: Session = Depends(current_session)):
    name = str(body.get("name", ""))
    if name in ("voice.response_ms", "voice.first_audio_ms", "text.first_text_ms", "voice.barge_in_stop_ms", "voice.first_text_ms"):
        metrics.observe(f"client.{name}", float(body.get("ms", 0)))
    return {"ok": True}


@app.get("/api/traces", dependencies=[Depends(security.ops_guard)])
def get_traces(request: Request, limit: int = 30, mine: bool = False):
    sid = None
    if mine:                                  # the in-app console shows only the caller's own session
        sid = security.bearer(request)["sid"]
    return {"traces": traces.recent(limit, session_prefix=sid)}


@app.get("/api/ops/health", dependencies=[Depends(security.ops_guard)])
def health():
    return {"systems": [c.health() for c in connectors.all()], "chaos": chaos.to_dict(), "engine": effective_engine(),
            "llm_credentials": llm_credentials_present(), "model": settings.claude_model}


@app.post("/api/ops/chaos", dependencies=[Depends(security.ops_guard)])
async def set_chaos(body: dict):
    if "enabled" in body:
        chaos.enabled = bool(body["enabled"])
    if "latency_multiplier" in body:
        chaos.latency_multiplier = max(0.0, float(body["latency_multiplier"]))
    if "failure_multiplier" in body:
        chaos.failure_multiplier = max(0.0, float(body["failure_multiplier"]))
    if "down" in body:
        chaos.down = set(body["down"])
    return chaos.to_dict()


@app.post("/api/ops/seed", dependencies=[Depends(security.ops_guard)])
def seed(body: dict):
    n = max(0, min(int(body.get("count", 0)), 20000))
    return {"added": D.seed_synthetic(n), "customers": len(D.DB["customers"])}


@app.post("/api/ops/metrics/reset", dependencies=[Depends(security.ops_guard)])
def reset_metrics():
    metrics.reset()
    return {"ok": True}


@app.get("/api/ops/audit", dependencies=[Depends(security.ops_guard)])
def audit():
    return {"audit": list(actions.audit)[:50]}


@app.get("/api/packs")
def packs():
    return {"packs": registry.public()}


@app.get("/healthz")
def healthz():
    return {"ok": True}


class FrontendFiles(StaticFiles):
    """Serve the web client with `no-cache` so browsers revalidate (ETag/304) and never run a stale
    stylesheet or script against fresh HTML after a deploy."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


if FRONTEND.exists():
    app.mount("/", FrontendFiles(directory=FRONTEND, html=True), name="frontend")
