# Architecture

This document explains how the Meridian Finance assistant is built: what each layer does, how one conversational turn flows through it, and which design choices keep answers accurate, actions safe and the platform reusable.

The short version: **Claude plans and phrases; systems of record supply facts; versioned policy supplies rules; deterministic calculators supply every number; nothing changes on an account without the customer's explicit confirmation.**

---

## 1. System overview

```
┌──────────────────────────────── Browser (frontend/, no build step) ────────────────────────────────┐
│  index.html · app.js (chat, cards, account panel, "Under the hood")  · voice.js (ASR/TTS, barge-in) │
└───────────────┬───────────────────────────────────────────────┬────────────────────────────────────┘
                │ REST: login, overview, session, ops           │ WebSocket /ws?token=…  (turn events)
┌───────────────▼───────────────────────────────────────────────▼────────────────────────────────────┐
│ Gateway  backend/app/main.py  — JWT auth, session lookup, per-socket turn task, cancellation,       │
│                                rate limit, ops & metrics endpoints, platform wiring                 │
├─────────────────────────────────────────────────────────────────────────────────────────────────────┤
│ PLATFORM  backend/app/platform/            (reused unchanged by every workflow)                     │
│   conversation.py  turn orchestration · engine choice · LLM→rules fallback · spoken confirmations  │
│   engine/llm.py    Claude streaming tool-use      engine/rules.py  deterministic intent engine      │
│   engine/nlu.py    amounts, periods, yes/no       tools.py         tool schema, validation, scopes  │
│   actions.py       propose → confirm → execute → audit (idempotent)                                 │
│   connectors.py    timeouts, retries, breaker, bulkhead, single-flight, cache, stale-on-error       │
│   context.py       session: identity, packs, slots, transcript, pending action                      │
│   packs.py         WorkflowPack registry          telemetry.py     traces, histograms, PII redaction│
├─────────────────────────────────────────────────────────────────────────────────────────────────────┤
│ WORKFLOW PACKS  backend/app/packs/        core (common.py) ← loans.py, cards.py                     │
├─────────────────────────────────────────────────────────────────────────────────────────────────────┤
│ DOMAIN  backend/app/domain/   finance.py (EMI, amortisation, prepayment, foreclosure, card EMI)     │
│                               policies.py (versioned clauses: text + machine params, BM25 search)   │
├─────────────────────────────────────────────────────────────────────────────────────────────────────┤
│ SYSTEMS OF RECORD  backend/app/systems/  (simulated, real HTTP/ASGI app mounted at /systems)        │
│   CRM · LMS · Payments · Policy · Service Ops · Cards — service token, ownership checks,            │
│   idempotency keys, latency profiles and injected failures (chaos)                                  │
└─────────────────────────────────────────────────────────────────────────────────────────────────────┘
```

Everything runs in one Python process for the PoC. Connectors talk to the systems over HTTP, using an in-process ASGI transport by default. Setting `SYSTEMS_BASE_URL` points the same connectors at real services; no code changes are needed.

---

## 2. Life of a turn

Example: Rahul asks *"My EMI increased this month. Why? And if I make a ₹50,000 prepayment today, how much interest would I save?"*

1. **Client → gateway.** `app.js` sends `{"type":"user_message","text":…,"channel":"text"|"voice"}` over the authenticated WebSocket.
2. **Pre-emption.** The gateway cancels any turn still running for this socket (`cancel_current("preempted")`). A new utterance is either a barge-in or a change of intent. It then starts `ConversationService.handle_turn` as its own asyncio task.
3. **Trace starts.** A `TurnTrace` is created and stored in a context variable, so every tool and system call below adds spans to it without passing it around.
4. **Confirmation shortcut.** If an action is pending and the utterance is a plain yes/no with no amount in it, the confirmation path runs. It is deterministic and never goes through the model (see §5).
5. **Engine.** `ENGINE_MODE=auto` picks Claude when credentials exist, otherwise the rules engine.
   - **LLM engine:** sends the system prompt and enabled pack tools to Claude with streaming. When Claude returns several `tool_use` blocks, they run **concurrently** (`asyncio.gather`). The results go back to Claude, which writes the reply; tokens stream to the client as they arrive. The loop is capped at `BM_LLM_MAX_TOOL_ROUNDS` (6).
   - **Rules engine:** matches pack intents by regex. It picks up to three intents that don't overlap in the text (this question gives `explain_emi_change` + `prepay`) and runs their handlers in parallel. The handlers call **the same tools**.
6. **Tools.** Each call goes through `ToolExecutor`: scope check → JSON-schema validation (unknown args such as an injected `customer_id` are dropped) → handler → events. A handler reads systems through connectors and computes figures with `domain/finance.py` using parameters from `domain/policies.py`.
7. **Events to the client**, in order: `turn_start`, `tool_start` (with a friendly label, which voice speaks as a filler), `tool_end` (ok / ms / stale), `card` (structured table + sources), `text_delta`… and finally `turn_end` with latency marks.
8. **Finish.** Latency marks (`first_event`, `first_tool`, `first_text`, `total`) are recorded in histograms and the trace is stored for the "Under the hood" panel.

Failure paths are explicit:

| What happens | Result |
|---|---|
| Claude fails **before** any text reaches the customer | `LLMUnavailable` → the turn is re-run by the rules engine, with a "degraded" notice |
| Claude fails **mid-answer** | The partial answer is kept, followed by a short apology |
| Customer interrupts | Task cancelled; the transcript records *"[The customer interrupted…]"* so the next turn has consistent context |
| Any other exception | A safe apology plus an offer to escalate; the customer is never left without a reply |

---

## 3. Accuracy: where every fact comes from

The challenge asks for precise, customer-specific answers. The design makes it structurally hard to invent a number.

| Kind of fact | Source | Why it's reliable |
|---|---|---|
| Account data (balance, rate, EMI, payments) | Systems of record via connectors | Fetched for the authenticated customer only. Each card shows the system, record and fetch time |
| Rules (charges, lock-ins, waiver eligibility) | `domain/policies.py` | **Versioned** clauses with `effective_from/to`; selected by date, so an outdated rule is never applied |
| Calculations | `domain/finance.py` | Pure functions: EMI, amortisation, prepayment (reduce tenure vs reduce EMI), accrued interest, foreclosure, penal charges, card EMI |
| Wording | Claude (or rules templates) | Told never to state a figure no tool returned and never to do arithmetic itself |

**Policy is the single source of truth.** Each clause has human-readable `text` (cited in answers, e.g. *"policy LN-PREPAY-01"*) and machine-readable `params` that the calculators read. Change a charge in one place and both the explanation and the arithmetic change together. `PAY-BOUNCE-01` exists in two versions (2023.1, 2026.1) to show date-based selection.

**Answers are self-checking.** The EMI-change tool doesn't only report the new rate. It recomputes the EMI at the *old* rate on the *same* balance and shows that the whole difference comes from the reset (visible in the screenshot in the README).

**Policy search** uses BM25 over clause text, filtered by product and effective date. It covers open-ended questions that no specific tool handles.

---

## 4. Reliability: the connector layer

Backends are slow and occasionally fail (the simulator injects both). Every system gets the same protection from `platform/connectors.py`, configured per system in `main.py`:

| Mechanism | Detail |
|---|---|
| Timeout budget | Per system (1.0 s policy … 3.0 s service ops) |
| Retries | Two retries for timeouts, 5xx and 429, with jittered exponential backoff (50 ms base, 400 ms cap). Never for 4xx |
| Circuit breaker | Opens after 5 consecutive failures and half-opens after 8 s, so a down system fails fast instead of stacking latency |
| Bulkhead | At most 64 in-flight calls per system |
| Single-flight | Parallel tools asking for the same record share one backend call |
| Read-through cache | TTL per system (CRM 300 s, LMS 30 s, payments 20 s, policy 600 s, service ops 0) |
| Stale-on-error | If a call fails and a cached copy is < 15 min old, it is served and **flagged `stale`**. The UI marks it, and Claude is told to mention it |
| Write safety | POSTs carry an `Idempotency-Key`; a successful write invalidates that customer's cache |
| Login prefetch | CRM, loans and cards are fetched in parallel at login, which warms the cache and decides which packs the customer is eligible for |

Error messages are mapped to customer-safe language (`SystemError_.customer_message()`), e.g. *"The payments system is not responding right now."* Raw errors never reach the customer.

---

## 5. Actions: propose → confirm → execute

Six actions exist: `request_prepayment`, `request_charge_waiver`, `create_service_ticket`, `raise_card_dispute`, `convert_to_emi` and `block_card`. All of them go through `platform/actions.py`:

1. **Propose.** The engine calls the action's tool. It runs a **preview** only (eligibility, amounts, warnings, policy sources), creates a `PendingAction` with a 5-minute TTL, and returns a confirmation card. The tool result tells Claude explicitly: *"Do NOT claim this is done."* A newer proposal supersedes the older one.
2. **Confirm.** Only the customer can confirm: by pressing **Confirm** (`action_decision` message) or by saying "yes, confirm". The spoken case is matched by `nlu.is_affirmative` in `conversation.py`, **before** any model runs, so the model can never confirm on the customer's behalf. Confirmation checks that the session and customer match, the action hasn't expired, and the session has the required scopes.
3. **Execute.** The action id is the idempotency key at the system of record, so a retry after a network failure can't create a duplicate. On failure the action goes back to `pending` and the customer can tap Confirm again.
4. **Audit.** `proposed`, `cancelled`, `executed`, `failed` and `rejected_scope` events are recorded with PII redacted. They appear in the **Audit** tab.

---

## 6. Real-time voice

Voice reuses the text pipeline. The differences are the channel flag (which changes Claude's style to one to three spoken sentences with no markdown) and the client controller in `frontend/voice.js`:

| Behaviour | How |
|---|---|
| Continuous listening | Browser speech recognition stays open while the assistant thinks and speaks |
| End-of-turn detection | Waits ~1 s of silence after a final phrase (1.8 s while interim words are still arriving), so a pause mid-thought doesn't cut the customer off |
| Barge-in | Two or more words of speech while the assistant is talking stops TTS immediately; the next utterance pre-empts the server turn. "Stop", "wait" and "never mind" cancel without starting a new turn |
| Echo guard | Ignores recognised text that matches what the assistant just said (heuristic; headphones recommended) |
| Streaming TTS | Speaks sentence by sentence as `text_delta`s arrive, not after the full answer |
| Fillers for slow backends | If nothing is spoken within ~700 ms, the tool's label is read out ("Checking your payment history") |
| Speakable text | ₹ amounts → "rupees", loan ids read digit by digit, EMI → "E M I", markdown stripped |
| Measurement | Speech-end → first audio and barge-in stop time are posted to `/api/metrics/client` |

The server side of interruption is the same as for text: one task per turn, cancelled on a new utterance or a `cancel` message, with the transcript repaired.

---

## 7. Reuse: workflow packs

A `WorkflowPack` (`platform/packs.py`) is the unit of extensibility. It is a declarative bundle:

- a system-prompt fragment
- tools and actions (`ActionSpec`: preview + execute)
- deterministic intents for the rules engine
- UI suggestion chips, an account-overview provider, an `eligible(snapshot)` rule and dependencies (`requires=["core"]`)

Everything else is platform: connectors and resilience, sessions and context, both engines, confirmation and audit, streaming, voice, telemetry and the UI shell.

| Pack | Tools | Actions | Intents |
|---|---|---|---|
| `core` | profile, policy search, service requests | service ticket / call-back | greet, help, human, requests, thanks |
| `loans` | loans, loan details, schedule, payment history, EMI-change explanation, prepayment simulation, foreclosure quote, servicing options, statement | prepayment, charge waiver | 12 |
| `cards` (second workflow) | card summary, transactions (duplicate detection), card-EMI quote | dispute, EMI conversion, block | 5 |

**The cards pack is the proof of reuse.** It is ~300 lines of domain logic and made **zero changes** to the platform. It gets resilient connectors, confirmation and audit, voice, tracing, the rules engine fallback and the UI cards for free. A customer only sees the packs they're eligible for (Ananya and Rahul both hold a card, so both see the Credit cards chip), and the pack chips in the top bar turn workflows on and off per session.

Adding a third workflow (e.g. home loans or collections) means: register a connector config, write one pack module, register it in `main.py`.

---

## 8. Security and privacy

| Control | Where |
|---|---|
| Identity only from the verified token | Short-lived HS256 JWT bound to a server-side session. Tools never accept a customer id from the model; schema validation drops unknown args |
| Ownership enforced by the systems too | Every backend call carries `X-Customer-Id`; the systems return 403 for records owned by someone else (defence in depth) |
| Scopes | `account:read` for lookups, `service:write` for actions; checked on every tool call and again at confirmation |
| Human-in-the-loop writes | Propose/confirm/execute with expiry, idempotency and audit (§5) |
| Prompt-injection hygiene | Tool results are passed as data, and the prompt tells Claude to ignore instructions inside them |
| PII | Masked at source (CRM) and redacted from traces and audit (PAN, phone, email, account numbers) |
| Abuse | Per-session rate limit (30 messages/min); input capped at 1,000 characters |
| Ops endpoints | Protected by `OPS_KEY` when set |

Production would replace the OTP stub with the bank's IdP (OIDC/SAML), use RS256/JWKS and mTLS to systems, and add step-up authentication before actions.

---

## 9. Observability

`platform/telemetry.py` is dependency-free but OpenTelemetry-shaped (span names and attributes map 1:1 to OTLP):

- **Traces:** one per turn, with spans for each LLM round (tokens, cache reads, stop reason), tool and system call (attempts, status). Shown as a waterfall in the **Trace** tab.
- **Histograms and counters:** turn latency by channel, per-system latency, retries, breaker opens, cache hits, coalesced calls, stale serves, LLM time-to-first-token, fallbacks, executed actions. Available at `/api/metrics` and in the **Latency** tab.
- **Chaos controls:** the **Systems & chaos** tab (`/api/ops/chaos`) changes latency, failure rate, or takes a system down live, to show degradation during a demo.

---

## 10. Scaling beyond the PoC

The gateway holds no state except through `SessionStore`, so horizontal scale is mostly configuration:

| PoC | Production |
|---|---|
| In-memory `SessionStore`, pending actions, traces | Redis for sessions and pending actions (sticky WebSockets or a pub/sub fan-out); OTLP exporter for traces and metrics |
| Per-process connector cache | Shared cache (Redis) with the same TTL and stale rules |
| Simulated systems over in-process ASGI | `SYSTEMS_BASE_URL` / per-system base URLs with mTLS |
| Browser speech APIs | Telephony / WebRTC with streaming ASR and TTS and server-side VAD, keeping the same event protocol |
| One process | N stateless gateway replicas behind a WebSocket-aware load balancer |

Measured capacity of a single process is in [PERFORMANCE.md](PERFORMANCE.md).
