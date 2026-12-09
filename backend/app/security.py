"""Customer authentication and authorisation.

PoC flow: choose a demo customer + OTP -> short-lived HS256 JWT bound to a server-side session.
Controls that matter in production and are already enforced here:
  * identity comes only from the verified token; tools never accept a customer id from the model
  * every backend call carries X-Customer-Id and systems enforce record ownership (403 otherwise)
  * scopes gate tools/actions (account:read, service:write)
  * side-effecting actions require explicit customer confirmation, expire after 5 minutes and are
    idempotent and audited
  * PII is masked at source (CRM) and redacted from traces/logs
  * per-session message rate limiting
Production: replace OTP stub with the bank's IdP (OIDC/SAML SSO), RS256/JWKS, mTLS to systems.
"""
from __future__ import annotations

import time

import jwt
from fastapi import HTTPException, Request

from .config import settings

ALG = "HS256"


def issue(customer_id: str, session_id: str, scopes: list[str]) -> str:
    now = int(time.time())
    return jwt.encode({"sub": customer_id, "sid": session_id, "scopes": scopes, "iat": now,
                       "exp": now + settings.jwt_ttl_minutes * 60, "iss": "meridian-ai-poc"},
                      settings.jwt_secret, algorithm=ALG)


def verify(token: str) -> dict:
    try:
        return jwt.decode(token, settings.jwt_secret, algorithms=[ALG], issuer="meridian-ai-poc")
    except jwt.PyJWTError as e:
        raise HTTPException(401, f"invalid token: {e}")


def bearer(request: Request) -> dict:
    h = request.headers.get("authorization", "")
    if not h.lower().startswith("bearer "):
        raise HTTPException(401, "missing bearer token")
    return verify(h[7:])


def ops_guard(request: Request) -> None:
    if settings.ops_key and request.headers.get("x-ops-key") != settings.ops_key:
        raise HTTPException(403, "ops key required")
