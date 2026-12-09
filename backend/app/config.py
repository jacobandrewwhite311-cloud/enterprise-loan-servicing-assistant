from __future__ import annotations

import os
from dataclasses import dataclass


def _bool(name: str, default: str) -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    # Security
    jwt_secret: str = os.getenv("JWT_SECRET", "dev-only-secret-change-me-in-production-32b")
    jwt_ttl_minutes: int = int(os.getenv("JWT_TTL_MINUTES", "30"))
    service_token: str = os.getenv("SERVICE_TOKEN", "svc-dev-token")
    demo_otp: str = os.getenv("DEMO_OTP", "123456")
    ops_key: str = os.getenv("OPS_KEY", "")            # empty = ops endpoints open (local demo)
    max_messages_per_minute: int = int(os.getenv("MAX_MESSAGES_PER_MINUTE", "30"))

    # Conversational engine: auto (LLM if credentials present, else rules) | llm | rules
    engine_mode: str = os.getenv("ENGINE_MODE", "auto").lower()
    claude_model: str = os.getenv("BM_CLAUDE_MODEL", "claude-opus-5-5")
    claude_effort: str = os.getenv("BM_CLAUDE_EFFORT", "low")
    claude_fallbacks: bool = _bool("BM_CLAUDE_FALLBACKS", "1")
    llm_max_tool_rounds: int = int(os.getenv("BM_LLM_MAX_TOOL_ROUNDS", "6"))

    # Integrations
    systems_base_url: str = os.getenv("SYSTEMS_BASE_URL", "")  # empty = in-process ASGI transport
    chaos_enabled: bool = _bool("CHAOS", "1")


settings = Settings()


def llm_credentials_present() -> bool:
    return bool(os.getenv("ANTHROPIC_API_KEY") or os.getenv("ANTHROPIC_AUTH_TOKEN"))


def effective_engine() -> str:
    if settings.engine_mode in ("llm", "rules"):
        return settings.engine_mode
    return "llm" if llm_credentials_present() else "rules"
