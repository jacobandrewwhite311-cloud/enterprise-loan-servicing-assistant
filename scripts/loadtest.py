"""Concurrent-conversation load test over the real WebSocket protocol.

Each virtual customer logs in, opens a WebSocket and runs a multi-turn journey (the brief's example
utterances), measuring client-observed time-to-first-text and turn completion. Backend chaos
(latency distributions + intermittent failures) stays ON, so numbers include retries.

    python scripts/loadtest.py --base http://127.0.0.1:8000 --levels 1,50,200 --out docs/perf
"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
from pathlib import Path

import httpx
from websockets.asyncio.client import connect

JOURNEYS = {
    "C1001": ["My EMI increased this month. Why? And if I make a ₹50,000 prepayment today, how much interest would I save?",
              "What's my next EMI?", "Actually, check my last payment first.",
              "Okay, now tell me whether paying ₹20,000 extra would reduce my tenure.",
              "Am I eligible for foreclosure without a penalty?"],
    "C1002": ["Why was my previous EMI different from my current one?",
              "Show me the payments that failed in the last six months and explain what happened.",
              "Am I eligible for foreclosure without a penalty?",
              "Based on my current loan and applicable terms, what are my options?",
              "What's my credit card due?"],
}


def pct(xs: list[float], p: float) -> float | None:
    if not xs:
        return None
    s = sorted(xs)
    return round(s[min(len(s) - 1, int(round(p / 100 * (len(s) - 1))))], 1)


async def one(h: httpx.AsyncClient, base: str, cid: str, persona: str, idx: int, rows: list, errors: list, think_s: float) -> None:
    try:
        r = await h.post("/api/auth/login", json={"customer_id": cid, "otp": "123456"})
        r.raise_for_status()
        tok = r.json()["token"]
        ws_url = base.replace("http", "ws", 1) + f"/ws?token={tok}"
        async with connect(ws_url, max_size=None, open_timeout=30) as ws:
            json.loads(await ws.recv())
            for text in JOURNEYS[persona]:
                t0 = time.perf_counter()
                first = None
                tools_failed = 0
                await ws.send(json.dumps({"type": "user_message", "text": text, "channel": "voice" if idx % 2 else "text"}))
                while True:
                    ev = json.loads(await asyncio.wait_for(ws.recv(), timeout=60))
                    if ev["type"] == "text_delta" and first is None:
                        first = (time.perf_counter() - t0) * 1000
                    if ev["type"] == "tool_end" and not ev["ok"]:
                        tools_failed += 1
                    if ev["type"] == "turn_end":
                        total = (time.perf_counter() - t0) * 1000
                        rows.append({"first_text_ms": first, "total_ms": total, "status": ev["status"],
                                     "engine": ev["engine"], "tool_failures": tools_failed, "server": ev.get("marks", {})})
                        break
                if think_s:
                    await asyncio.sleep(think_s)
    except Exception as e:  # noqa: BLE001
        errors.append(f"{type(e).__name__}: {e}")


async def level(base: str, n: int, ramp_s: float, think_s: float, offset: int = 0) -> dict:
    async with httpx.AsyncClient(base_url=base) as h:
        await h.post("/api/ops/metrics/reset")
    rows: list = []
    errors: list = []
    t0 = time.perf_counter()
    # one shared HTTP client: creating a client per virtual user costs ~100 ms of CPU (TLS context)
    # and would make the load generator, not the server, the bottleneck.
    async with httpx.AsyncClient(base_url=base, timeout=60, limits=httpx.Limits(max_connections=2000)) as h:
        async def delayed(i):
            await asyncio.sleep(ramp_s * i / max(1, n))
            await one(h, base, f"L{offset + i:05d}", "C1001" if i % 2 == 0 else "C1002", i, rows, errors, think_s)
        await asyncio.gather(*(delayed(i) for i in range(n)))
    wall = time.perf_counter() - t0
    async with httpx.AsyncClient(base_url=base) as h:
        m = (await h.get("/api/metrics")).json()
    ft = [r["first_text_ms"] for r in rows if r["first_text_ms"] is not None]
    tot = [r["total_ms"] for r in rows]
    degraded = sum(1 for r in rows if r["tool_failures"])
    sysm = {k.split(".")[1]: {"p50": v["p50"], "p95": v["p95"], "n": v["count"]}
            for k, v in m["histograms"].items() if k.startswith("system.") and k.endswith(".ms") and "attempt" not in k}
    cnt = m["counters"]
    return {
        "concurrent_conversations": n, "turns": len(rows), "conversation_errors": len(errors), "wall_s": round(wall, 1),
        "turns_per_s": round(len(rows) / wall, 1) if wall else None,
        "first_text_ms": {"p50": pct(ft, 50), "p90": pct(ft, 90), "p95": pct(ft, 95), "p99": pct(ft, 99),
                          "mean": round(statistics.mean(ft), 1) if ft else None},
        "turn_total_ms": {"p50": pct(tot, 50), "p95": pct(tot, 95), "p99": pct(tot, 99)},
        "turns_with_a_failed_tool": degraded,
        "resilience": {"retries": sum(v for k, v in cnt.items() if k.endswith(".retry")),
                       "retryable_errors": sum(v for k, v in cnt.items() if k.endswith(".retryable_error")),
                       "calls_failed_after_retries": sum(v for k, v in cnt.items() if k.endswith(".failed")),
                       "stale_served": sum(v for k, v in cnt.items() if k.endswith(".stale_served")),
                       "cache_hits": sum(v for k, v in cnt.items() if k.endswith(".cache_hit")),
                       "coalesced": sum(v for k, v in cnt.items() if k.endswith(".coalesced"))},
        "backend_system_ms": sysm, "sample_errors": errors[:3],
    }


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    ap.add_argument("--levels", default="1,50,200")
    ap.add_argument("--ramp", type=float, default=5.0)
    ap.add_argument("--think", type=float, default=0.5, help="pause between turns (s)")
    ap.add_argument("--failure-multiplier", type=float, default=1.0)
    ap.add_argument("--latency-multiplier", type=float, default=1.0)
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    async with httpx.AsyncClient(base_url=a.base) as h:
        await h.post("/api/ops/chaos", json={"enabled": True, "failure_multiplier": a.failure_multiplier,
                                             "latency_multiplier": a.latency_multiplier, "down": []})
        health = (await h.get("/api/ops/health")).json()
        seeded = (await h.post("/api/ops/seed", json={"count": sum(int(x) for x in a.levels.split(","))})).json()
        print("synthetic customers:", seeded)
    results = []
    offset = 0
    for n in [int(x) for x in a.levels.split(",")]:
        r = await level(a.base, n, a.ramp, a.think, offset)   # fresh customers per level: no warm caches
        offset += n
        results.append(r)
        print(f"\n== {n} concurrent conversations ==")
        print(json.dumps(r, indent=2, ensure_ascii=False))
    report = {"engine": health["engine"], "model": health.get("model") if health["engine"] == "llm" else None,
              "chaos": {"failure_multiplier": a.failure_multiplier, "latency_multiplier": a.latency_multiplier},
              "results": results}
    if a.out:
        out = Path(a.out)
        out.mkdir(parents=True, exist_ok=True)
        tag = f"{health['engine']}_fail{a.failure_multiplier:g}"
        (out / f"loadtest_{tag}.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"\nwrote {out / f'loadtest_{tag}.json'}")


if __name__ == "__main__":
    asyncio.run(main())
