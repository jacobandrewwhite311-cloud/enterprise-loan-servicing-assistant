from __future__ import annotations

import asyncio
import json
import random
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from .telemetry import maybe_span, metrics


class SystemError_(Exception):
    def __init__(self, system: str, kind: str, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.system, self.kind, self.status = system, kind, status

    def customer_message(self) -> str:
        if self.kind == "forbidden":
            return "That record isn't linked to your profile."
        if self.kind == "not_found":
            return "I couldn't find that record."
        return f"The {DISPLAY.get(self.system, self.system)} system is not responding right now."


DISPLAY = {"crm": "customer profile", "lms": "loan management", "payments": "payments",
           "policy": "policy knowledge", "serviceops": "service operations", "cards": "cards"}


@dataclass
class CircuitBreaker:
    failure_threshold: int = 5
    reset_after_s: float = 8.0
    failures: int = 0
    opened_at: float | None = None
    state: str = "closed"

    def allow(self) -> bool:
        if self.state == "open":
            if time.monotonic() - (self.opened_at or 0) >= self.reset_after_s:
                self.state = "half_open"
                return True
            return False
        return True

    def success(self) -> None:
        self.failures, self.state, self.opened_at = 0, "closed", None

    def failure(self) -> None:
        self.failures += 1
        if self.state == "half_open" or self.failures >= self.failure_threshold:
            self.state, self.opened_at = "open", time.monotonic()


@dataclass
class Result:
    data: Any
    system: str
    latency_ms: float
    attempts: int = 1
    cached: bool = False
    stale: bool = False
    fetched_at: float = field(default_factory=time.time)

    def source(self, record: str) -> dict:
        return {"system": self.system, "record": record, "fetched_at": self.fetched_at,
                "cached": self.cached, "stale": self.stale}


@dataclass
class ConnectorConfig:
    name: str
    timeout_s: float = 2.0
    retries: int = 2
    cache_ttl_s: float = 0.0
    stale_ttl_s: float = 900.0
    max_concurrency: int = 64


class SystemConnector:
    def __init__(self, cfg: ConnectorConfig, client: httpx.AsyncClient, service_token: str) -> None:
        self.cfg = cfg
        self.client = client
        self.token = service_token
        self.breaker = CircuitBreaker()
        self.bulkhead = asyncio.Semaphore(cfg.max_concurrency)
        self._cache: dict[str, tuple[float, Any]] = {}
        self._inflight: dict[str, asyncio.Future] = {}

    @property
    def name(self) -> str:
        return self.cfg.name

    def _key(self, customer_id: str | None, path: str, params: dict | None) -> str:
        return f"{customer_id}|{path}|{json.dumps(params or {}, sort_keys=True)}"

    def invalidate(self, customer_id: str | None = None) -> None:
        for k in list(self._cache):
            if customer_id is None or k.startswith(f"{customer_id}|"):
                del self._cache[k]

    async def get(self, path: str, *, customer_id: str | None = None, params: dict | None = None,
                  use_cache: bool = True) -> Result:
        key = self._key(customer_id, path, params)
        if use_cache and self.cfg.cache_ttl_s > 0:
            hit = self._cache.get(key)
            if hit and time.time() - hit[0] < self.cfg.cache_ttl_s:
                metrics.inc(f"system.{self.name}.cache_hit")
                return Result(hit[1], self.name, 0.0, attempts=0, cached=True, fetched_at=hit[0])
        if key in self._inflight:                       # single-flight
            metrics.inc(f"system.{self.name}.coalesced")
            return await asyncio.shield(self._inflight[key])
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._inflight[key] = fut
        try:
            res = await self._call("GET", path, customer_id=customer_id, params=params)
            if self.cfg.cache_ttl_s > 0 or self.cfg.stale_ttl_s > 0:
                self._cache[key] = (res.fetched_at, res.data)
            fut.set_result(res)
            return res
        except SystemError_ as e:
            hit = self._cache.get(key)
            if hit and e.kind not in ("forbidden", "not_found") and time.time() - hit[0] < self.cfg.stale_ttl_s:
                metrics.inc(f"system.{self.name}.stale_served")
                res = Result(hit[1], self.name, 0.0, attempts=0, cached=True, stale=True, fetched_at=hit[0])
                fut.set_result(res)
                return res
            fut.set_exception(e)
            fut.exception()  # mark retrieved
            raise
        finally:
            self._inflight.pop(key, None)

    async def post(self, path: str, body: dict, *, customer_id: str | None, idempotency_key: str) -> Result:
        res = await self._call("POST", path, customer_id=customer_id, json_body=body,
                               headers={"Idempotency-Key": idempotency_key})
        self.invalidate(customer_id)
        return res

    async def _call(self, method: str, path: str, *, customer_id: str | None, params: dict | None = None,
                    json_body: dict | None = None, headers: dict | None = None) -> Result:
        if not self.breaker.allow():
            metrics.inc(f"system.{self.name}.circuit_open")
            raise SystemError_(self.name, "circuit_open", f"{self.name} circuit open")
        h = {"X-Service-Token": self.token, **(headers or {})}
        if customer_id:
            h["X-Customer-Id"] = customer_id
        attempts = 0
        last: SystemError_ | None = None
        t_start = time.perf_counter()
        async with maybe_span(f"{self.name} {method} {path}", "system", system=self.name) as span:
            while attempts <= self.cfg.retries:
                attempts += 1
                t0 = time.perf_counter()
                try:
                    async with self.bulkhead:
                        resp = await asyncio.wait_for(
                            self.client.request(method, f"/{self.name}{path}",
                                                params=params, json=json_body, headers=h),
                            timeout=self.cfg.timeout_s)
                    ms = (time.perf_counter() - t0) * 1000
                    metrics.observe(f"system.{self.name}.attempt_ms", ms)
                    if resp.status_code < 400:
                        self.breaker.success()
                        total = (time.perf_counter() - t_start) * 1000
                        metrics.observe(f"system.{self.name}.ms", total)
                        metrics.inc(f"system.{self.name}.ok")
                        span["attrs"].update(attempts=attempts, status=resp.status_code)
                        ctype = resp.headers.get("content-type", "")
                        data = resp.json() if "json" in ctype else resp.text
                        return Result(data, self.name, round(total, 1), attempts=attempts)
                    if resp.status_code in (401, 403):
                        raise SystemError_(self.name, "forbidden", resp.text, resp.status_code)
                    if resp.status_code == 404:
                        raise SystemError_(self.name, "not_found", resp.text, 404)
                    if resp.status_code < 500 and resp.status_code != 429:
                        raise SystemError_(self.name, "bad_request", resp.text, resp.status_code)
                    last = SystemError_(self.name, "unavailable", f"HTTP {resp.status_code}", resp.status_code)
                except asyncio.TimeoutError:
                    last = SystemError_(self.name, "timeout", f"{self.name} timed out after {self.cfg.timeout_s}s")
                except httpx.HTTPError as e:
                    last = SystemError_(self.name, "unavailable", str(e))
                metrics.inc(f"system.{self.name}.retryable_error")
                if attempts <= self.cfg.retries:
                    metrics.inc(f"system.{self.name}.retry")
                    await asyncio.sleep(min(0.4, 0.05 * 2 ** (attempts - 1)) * (0.5 + random.random()))
            self.breaker.failure()
            metrics.inc(f"system.{self.name}.failed")
            span["attrs"].update(attempts=attempts, error=last.kind if last else "unknown")
            assert last is not None
            raise last

    def health(self) -> dict:
        return {"system": self.name, "breaker": self.breaker.state, "consecutive_failures": self.breaker.failures,
                "cache_entries": len(self._cache), "timeout_s": self.cfg.timeout_s, "retries": self.cfg.retries,
                "cache_ttl_s": self.cfg.cache_ttl_s}


class ConnectorRegistry:
    def __init__(self) -> None:
        self._c: dict[str, SystemConnector] = {}

    def register(self, c: SystemConnector) -> SystemConnector:
        self._c[c.name] = c
        return c

    def __getattr__(self, name: str) -> SystemConnector:
        try:
            return self.__dict__["_c"][name]
        except KeyError:
            raise AttributeError(name)

    def __getitem__(self, name: str) -> SystemConnector:
        return self._c[name]

    def all(self) -> list[SystemConnector]:
        return list(self._c.values())

    def invalidate_customer(self, customer_id: str) -> None:
        for c in self._c.values():
            if c.name != "policy":
                c.invalidate(customer_id)
