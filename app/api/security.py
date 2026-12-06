"""
Shared security utilities for the FactoryIQ REST API.

Centralises:
  - Token configuration (read once at module import, never echoed to callers)
  - Startup warnings and production-mode hard validation
  - FastAPI Depends-compatible auth helpers
  - In-process sliding-window rate limiters for sensitive endpoints

Rate-limiter notes
------------------
  * Per-process, in-memory — resets on restart.
  * Suitable for single-container deployment.
  * Multi-replica deployments must replace with a shared store (Redis, etc.)
    before scaling out.
  * Limits are configurable via env vars; default values are sized to allow
    integration-test suites to pass.  Lower them in production:
      RATE_LIMIT_REVIEW=15   (approve / reject / review endpoints)
      RATE_LIMIT_CREATE=20   (investigation creation)

X-Forwarded-For trust
---------------------
  By default the rate limiter trusts the X-Forwarded-For header
  unconditionally, which allows test suites to isolate per-test IP buckets.
  Set TRUSTED_PROXY_IPS to a comma-separated list of proxy IP addresses
  (e.g. the nginx container IP) to restrict trust to known proxies only.
  When set, direct clients that are NOT in the list cannot spoof their IP
  via X-Forwarded-For.  nginx.conf already overwrites X-Forwarded-For with
  $remote_addr, so production deployments behind nginx are safe regardless.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from collections import deque

from fastapi import Header, HTTPException, Request

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Token configuration
# ---------------------------------------------------------------------------

BEARER_TOKEN: str    = os.environ.get("MCP_BEARER_TOKEN", "changeme")
HUMAN_TOKEN: str     = os.environ.get("MCP_HUMAN_TOKEN",  "human-changeme")
SIMULATOR_TOKEN: str = os.environ.get("SIMULATOR_TOKEN",  "sim-changeme")
DEMO_RUN_TOKEN: str  = os.environ.get("DEMO_RUN_TOKEN",   "demo-changeme")

_KNOWN_WEAK: frozenset[str] = frozenset({
    "changeme", "human-changeme", "sim-changeme", "demo-changeme",
    "secret", "password", "token", "",
})

RATE_LIMIT_ENABLED: bool = (
    os.environ.get("RATE_LIMIT_ENABLED", "true").lower() != "false"
)

# IPs from which X-Forwarded-For is trusted (e.g. "172.18.0.5" for nginx).
# Empty string (default) → trust XFF from all peers (dev / legacy behaviour).
# In production, set to the IP(s) of your reverse proxy.
TRUSTED_PROXY_IPS: frozenset[str] = frozenset(
    ip.strip()
    for ip in os.environ.get("TRUSTED_PROXY_IPS", "").split(",")
    if ip.strip()
)

# When true, weak defaults and open CORS abort startup instead of just warning.
PRODUCTION_MODE: bool = os.environ.get("PRODUCTION_MODE", "").lower() == "true"


def warn_insecure_defaults() -> None:
    """
    Emit CRITICAL log lines if development-default tokens are still active.

    Does not block startup — local dev must continue to work.  Call once
    from the application lifespan setup so the warning is visible in logs.
    """
    if BEARER_TOKEN in _KNOWN_WEAK:
        logger.critical(
            "SECURITY: MCP_BEARER_TOKEN is set to the insecure default %r. "
            "Set a strong random secret in .env before public deployment.",
            BEARER_TOKEN,
        )
    if HUMAN_TOKEN in _KNOWN_WEAK:
        logger.critical(
            "SECURITY: MCP_HUMAN_TOKEN is set to the insecure default %r. "
            "Set a strong random secret in .env before public deployment.",
            HUMAN_TOKEN,
        )
    if SIMULATOR_TOKEN in _KNOWN_WEAK:
        logger.critical(
            "SECURITY: SIMULATOR_TOKEN is set to the insecure default %r. "
            "Set a strong random secret in .env before public deployment.",
            SIMULATOR_TOKEN,
        )
    if DEMO_RUN_TOKEN in _KNOWN_WEAK:
        logger.critical(
            "SECURITY: DEMO_RUN_TOKEN is set to the insecure default %r. "
            "Set a strong random secret in .env before public deployment.",
            DEMO_RUN_TOKEN,
        )


def validate_production_config() -> None:
    """
    When PRODUCTION_MODE=true, abort startup if any security invariant is
    violated.  Logs each violation at CRITICAL before exiting.

    In development (PRODUCTION_MODE not set or false) this is a no-op — the
    standard warn_insecure_defaults() warnings are emitted instead.
    """
    if not PRODUCTION_MODE:
        return

    errors: list[str] = []

    if BEARER_TOKEN in _KNOWN_WEAK:
        errors.append(
            f"MCP_BEARER_TOKEN is set to insecure default {BEARER_TOKEN!r}"
        )
    if HUMAN_TOKEN in _KNOWN_WEAK:
        errors.append(
            f"MCP_HUMAN_TOKEN is set to insecure default {HUMAN_TOKEN!r}"
        )
    if SIMULATOR_TOKEN in _KNOWN_WEAK:
        errors.append(
            f"SIMULATOR_TOKEN is set to insecure default {SIMULATOR_TOKEN!r}"
        )
    if DEMO_RUN_TOKEN in _KNOWN_WEAK:
        errors.append(
            f"DEMO_RUN_TOKEN is set to insecure default {DEMO_RUN_TOKEN!r}"
        )

    allowed_origins = os.environ.get("ALLOWED_ORIGINS", "*").strip()
    if allowed_origins == "*":
        errors.append(
            "ALLOWED_ORIGINS is '*' — set a specific origin in production "
            "(e.g. ALLOWED_ORIGINS=https://factoryiq.example.com)"
        )

    if errors:
        for msg in errors:
            logger.critical("PRODUCTION CONFIG ERROR: %s", msg)
        sys.exit(
            "Startup aborted: production configuration has security violations "
            "(see CRITICAL log messages above)."
        )


# ---------------------------------------------------------------------------
# FastAPI dependencies — authentication
# ---------------------------------------------------------------------------

def require_bearer_token(authorization: str = Header(default="")) -> None:
    """
    Require MCP_BEARER_TOKEN in ``Authorization: Bearer <token>`` header.

    Returns 401 on missing or wrong token.  Used to protect server-to-server
    endpoints (e.g. POST /run) that must not be reachable from an anonymous
    browser.
    """
    token = authorization.removeprefix("Bearer ").strip()
    if token != BEARER_TOKEN:
        raise HTTPException(status_code=401, detail="Bearer token required")


def require_human_token(authorization: str = Header(default="")) -> None:
    """
    Require MCP_HUMAN_TOKEN in ``Authorization: Bearer <token>`` header.

    Returns 403 on missing or wrong token.  Human review endpoints only —
    the AI agent does not hold this token and cannot approve its own findings.
    """
    token = authorization.removeprefix("Bearer ").strip()
    if token != HUMAN_TOKEN:
        raise HTTPException(status_code=403, detail="Human session token required")


# ---------------------------------------------------------------------------
# In-memory sliding-window rate limiter
# ---------------------------------------------------------------------------

class _SlidingWindow:
    """Asyncio-safe per-key sliding-window rate limiter."""

    def __init__(self, limit: int, window_seconds: int) -> None:
        self._limit = limit
        self._window = window_seconds
        self._store: dict[str, deque[float]] = {}
        self._lock = asyncio.Lock()

    async def is_allowed(self, key: str) -> bool:
        """Return True if the key is within its rate limit, False if exceeded."""
        now = time.monotonic()
        cutoff = now - self._window
        async with self._lock:
            bucket = self._store.setdefault(key, deque())
            while bucket and bucket[0] < cutoff:
                bucket.popleft()
            if len(bucket) >= self._limit:
                return False
            bucket.append(now)
            return True


def _make_rate_limit_dep(limiter: _SlidingWindow):
    """Return a FastAPI dependency callable that enforces *limiter*."""
    async def _dep(request: Request) -> None:
        if not RATE_LIMIT_ENABLED:
            return
        peer = request.client.host if request.client else "unknown"
        # Trust X-Forwarded-For only when:
        #   (a) TRUSTED_PROXY_IPS is empty (dev/test: unconditional trust,
        #       matches the behaviour tests rely on for per-test IP isolation)
        # OR
        #   (b) the actual connecting peer is a known proxy.
        # In production, set TRUSTED_PROXY_IPS to your nginx/proxy IP(s) so
        # direct clients cannot spoof their address via this header.
        if not TRUSTED_PROXY_IPS or peer in TRUSTED_PROXY_IPS:
            forwarded = request.headers.get("X-Forwarded-For", "")
            key = forwarded.split(",")[0].strip() if forwarded else peer
        else:
            key = peer
        if not await limiter.is_allowed(key):
            raise HTTPException(
                status_code=429,
                detail="Too many requests — please wait before retrying.",
                headers={"Retry-After": str(limiter._window)},
            )
    return _dep


# ---------------------------------------------------------------------------
# Rate-limiter singletons (shared across all requests in this process)
# ---------------------------------------------------------------------------

# Defaults sized for integration-test suites.  Lower in production via env.
_review_limit = int(os.environ.get("RATE_LIMIT_REVIEW", "60"))
_create_limit = int(os.environ.get("RATE_LIMIT_CREATE", "60"))
_demo_limit   = int(os.environ.get("RATE_LIMIT_DEMO",   "5"))

_review_limiter = _SlidingWindow(limit=_review_limit, window_seconds=60)
_create_limiter = _SlidingWindow(limit=_create_limit, window_seconds=60)
_demo_limiter   = _SlidingWindow(limit=_demo_limit,   window_seconds=60)

limit_review_requests = _make_rate_limit_dep(_review_limiter)
limit_create_requests = _make_rate_limit_dep(_create_limiter)
limit_demo_requests   = _make_rate_limit_dep(_demo_limiter)
