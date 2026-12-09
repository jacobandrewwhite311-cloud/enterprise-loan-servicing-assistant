# Performance

Measured results for the PoC under concurrent load, with simulated backend latency and failures switched **on**. The raw results are in [`perf/`](perf/).

## Summary

| Concurrent conversations | Turns | Conversation errors | Throughput | First text p50 | First text p95 | First text p99 | Turns with a failed tool |
|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 5 | 0 | 1.2 turns/s | 95 ms | 559 ms | 559 ms | 0 |
| 100 | 500 | 0 | 41 turns/s | 179 ms | 2.0 s | 2.4 s | 0 |
| 500 | 2,500 | 0 | 168 turns/s | 178 ms | 2.4 s | 3.6 s | 0 |
| 1,000 | 5,000 | 0 | 180 turns/s | 663 ms | 5.4 s | 8.0 s | 3 (0.06%) |

Source: `perf/loadtest_rules_fail1.json`. Engine: deterministic (rules). Latency is measured on the client, from sending the message to the first streamed text.

**What the results show:**

- **No conversation failed at any level**, including 1,000 concurrent customers each running a five-turn journey.
- **Up to 500 concurrent conversations, the median answer stays under 200 ms.** The p95 of ~2 s comes from the simulated backends, not from the platform: payments has an 8% chance of a +1.8 s tail and LMS a 5% chance of +1.2 s, and retries for injected 503s add to that.
- **At 1,000 the single process saturates on backend calls.** Throughput levels off at ~180 turns/s, and LMS/payments call latency rises from ~250 ms to ~3 s at p50. CRM and cards stay flat (~125 ms and ~200 ms), so the process itself isn't overloaded. The likely cause is calls waiting for the per-system bulkhead (64 in-flight calls per system). That limit is deliberate backpressure that protects the systems of record. In production, the fix is more gateway replicas and a larger limit agreed with each system's owner (see [Scaling](#scaling-to-production)).
- **Resilience absorbed the failures.** At 1,000 conversations there were 284 retryable backend errors; 281 were retried and only 3 surfaced to a customer, as a graceful "system not responding" message.

## Resilience under 5× failure rate

The same journeys at 100 concurrent conversations, with every system's injected failure rate multiplied by 5 (payments fails 30% of calls, LMS 15%).

| Metric | Normal (1×) | Stress (5×) |
|---|---:|---:|
| Conversation errors | 0 | 0 |
| First text p50 / p95 | 179 ms / 2.0 s | 186 ms / 2.0 s |
| Retryable backend errors | 28 | 190 |
| Recovered by retry | 28 | 183 |
| Served from stale cache (flagged to the customer) | 0 | 5 |
| Failed after retries | 0 | 7 |
| Turns with a failed tool | 0 | 2 (0.4%) |

Source: `perf/loadtest_rules_fail5.json`.

Even with failures multiplied by 5, the median and p95 barely moved. Most errors were recovered by retries. Of the 7 calls that still failed, 5 were answered from a recent cached copy that was marked as possibly stale, and only 2 turns out of 500 told the customer a system was unavailable.

## Connector efficiency

Counts are for the 1,000-conversation run:

| Mechanism | Count | Effect |
|---|---:|---|
| Cache hits | 15,495 | Most follow-up turns reuse data fetched earlier in the conversation, within the per-system TTL |
| Coalesced calls (single-flight) | 1,000 | Parallel tools in a multi-intent turn shared one backend call instead of each making its own |
| Retries | 281 | Transient 503s and timeouts hidden from customers |

## Test setup

| | |
|---|---|
| Command | `python run.py --no-access-log` then `python scripts/loadtest.py --levels 1,100,500,1000 --out docs/perf` |
| Stress run | `python scripts/loadtest.py --levels 100 --failure-multiplier 5 --out docs/perf` |
| Machine | One Windows 11 workstation, Intel Core (Raptor Lake, 28 logical cores), Python 3.12. Load generator and server on the same machine |
| Server | One Python process, one asyncio event loop, simulated systems in-process (`CHAOS` on) |
| Journeys | Each virtual customer logs in, opens a WebSocket and runs the five brief utterances for its persona (Rahul-type or Ananya-type), with a 0.5 s pause between turns. Half the conversations use the voice channel flag |
| Ramp | Conversations start evenly over 5 s |
| Customers | Fresh synthetic customers for every level, so no level benefits from the previous level's cache |

Simulated backend profiles (`systems/app.py`), before multipliers:

| System | Base latency | Tail | Failure rate |
|---|---|---|---:|
| CRM | 60–160 ms | 2% × +900 ms | 2% |
| LMS | 120–320 ms | 5% × +1.2 s | 3% |
| Payments | 180–600 ms | 8% × +1.8 s | 6% |
| Policy | 40–110 ms | – | 1% |
| Service Ops | 250–550 ms | 5% × +1.5 s | 3% |
| Cards | 90–260 ms | 3% × +900 ms | 3% |

## What is not measured here

- **Claude latency.** These runs use the deterministic engine because the build environment has no API key. The LLM engine adds model time-to-first-token and one extra model round after tool results. Its latency is recorded live (`llm.ttft_ms`, `llm.round_ms` and per-round spans in the trace), and the load test records `engine` and `model`. To measure it, set `ANTHROPIC_API_KEY` and run the same command; the results are written to `perf/loadtest_llm_fail1.json`. Expect model provider rate limits, not the platform, to set the concurrency ceiling for that run.
- **Voice audio latency.** The load test drives the WebSocket protocol directly. In the browser, speech-end → first audio and barge-in stop time are measured on the client and shown in the **Latency** tab (`client.voice.first_audio_ms`, `client.voice.barge_in_stop_ms`). The ~1 s end-of-turn silence wait is a deliberate design choice and comes on top of that.

## Latency budget for a voice turn

Where the time goes in a typical voice turn, and what the platform does about each part:

| Stage | Typical | Mitigation |
|---|---|---|
| End-of-turn silence wait | ~1.0 s | Tuned so customers can pause mid-thought; a barge-in skips it |
| Backend lookups | 100–600 ms per system, in parallel | Parallel tools, login prefetch, cache, single-flight |
| Model planning and first token (LLM engine) | not measured here | Streaming, prompt caching of the static prompt and tools, `low` effort by default |
| First spoken audio | first sentence only | Streaming TTS per sentence; a spoken filler if nothing is ready after ~700 ms |

## Scaling to production

The single-process ceiling (~180 turns/s against these simulated backends) is set by the per-system bulkhead and the backend latency, not by CPU. To scale out:

1. Move sessions and pending actions to Redis (`SessionStore` is already an interface), then run N stateless gateway replicas behind a WebSocket-aware load balancer.
2. Size each connector's `max_concurrency` with the owner of that system of record, and move the read cache to a shared store.
3. Export telemetry over OTLP and alert on `first_text` p95, breaker opens and `stale_served`.
4. For the LLM engine, budget for provider rate limits and use prompt caching. The rules engine is already wired in as the automatic fallback.
