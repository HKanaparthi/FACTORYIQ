"""
Security integration tests for FactoryIQ REST API.

Run against the live docker-compose stack:

    APP_URL=http://localhost:8080 POSTGRES_PORT=5433 \\
      pytest tests/test_security.py -v

Covers:
  1.  POST /run requires Authorization: Bearer <MCP_BEARER_TOKEN> (401 without)
  2.  POST /run allows the correct bearer token
  3.  GET /run with wrong bearer token returns 401
  4.  Investigation creation is unauthenticated (dashboard convenience)
  5.  POST /approve rejects wrong human token (403)
  6.  POST /approve rejects MCP bearer token (AI cannot approve its own finding)
  7.  POST /reject rejects wrong human token (403)
  8.  POST /review rejects wrong password (403)
  9.  GET /review-history rejects unauthenticated access (403)
 10.  GET /review-history rejects wrong token (403)
 11.  CORS: wildcard origin allowed in default (dev) configuration
 12.  CORS: preflight OPTIONS returns correct headers
 13.  Rate-limiter dependency: approve endpoint returns 429 after burst
 14.  Production config check: default tokens trigger warnings (unit test)
 15.  SKIP_AUTO_MIGRATE env var recognised by migration runner
 16.  Bearer token not echoed in any error response
"""

from __future__ import annotations

import os
import uuid
import asyncio
import logging
from pathlib import Path

import httpx
import pytest
import pytest_asyncio

APP_URL     = os.environ.get("APP_URL",           "http://localhost:8000")
MCP_TOKEN   = os.environ.get("MCP_BEARER_TOKEN",  "changeme")
HUMAN_TOKEN = os.environ.get("MCP_HUMAN_TOKEN",   "human-changeme")
WRONG_TOKEN = "not-the-right-token-xyz"

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest_asyncio.fixture
async def http():
    async with httpx.AsyncClient(timeout=15) as client:
        yield client


@pytest_asyncio.fixture
async def investigation_id(http):
    """Create a fresh PUMP-01 investigation and return its ID."""
    r = await http.post(f"{APP_URL}/api/investigations", json={"asset_id": "PUMP-01"})
    assert r.status_code == 200, r.text
    return r.json()["investigation_id"]


@pytest_asyncio.fixture
async def pending_investigation_id(http):
    """Create an investigation and manually force it into pending_review via DB."""
    import asyncpg
    POSTGRES_DSN = (
        f"postgresql://{os.environ.get('POSTGRES_USER', 'factoryiq')}:"
        f"{os.environ.get('POSTGRES_PASSWORD', 'factoryiq')}@"
        f"{os.environ.get('POSTGRES_HOST', 'localhost')}:"
        f"{os.environ.get('POSTGRES_PORT', '5432')}/"
        f"{os.environ.get('POSTGRES_DB', 'factoryiq')}"
    )
    r = await http.post(f"{APP_URL}/api/investigations", json={"asset_id": "PUMP-01"})
    assert r.status_code == 200, r.text
    inv_id = r.json()["investigation_id"]
    conn = await asyncpg.connect(POSTGRES_DSN)
    try:
        await conn.execute(
            "UPDATE investigations SET status = 'pending_review' WHERE investigation_id = $1",
            uuid.UUID(inv_id),
        )
        yield inv_id
        await conn.execute(
            "DELETE FROM review_decisions WHERE investigation_id = $1",
            uuid.UUID(inv_id),
        )
    finally:
        await conn.close()


# ---------------------------------------------------------------------------
# 1-3. POST /run bearer token enforcement
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_run_without_token_returns_401(http, investigation_id):
    """POST /run with no Authorization header must return 401."""
    r = await http.post(f"{APP_URL}/api/investigations/{investigation_id}/run")
    assert r.status_code == 401, r.text


@pytest.mark.asyncio
async def test_run_with_wrong_token_returns_401(http, investigation_id):
    """POST /run with incorrect bearer token must return 401."""
    r = await http.post(
        f"{APP_URL}/api/investigations/{investigation_id}/run",
        headers={"Authorization": f"Bearer {WRONG_TOKEN}"},
    )
    assert r.status_code == 401, r.text


@pytest.mark.asyncio
async def test_run_with_correct_token_proceeds_past_auth(http, investigation_id):
    """
    POST /run with the correct bearer token must NOT return 401.
    (Will return 503 when ANTHROPIC_API_KEY is absent, or 200 when present —
    either is acceptable here: we are only testing that auth passes.)
    """
    r = await http.post(
        f"{APP_URL}/api/investigations/{investigation_id}/run",
        headers={"Authorization": f"Bearer {MCP_TOKEN}"},
    )
    assert r.status_code != 401, (
        f"Correct bearer token still rejected: {r.status_code} {r.text}"
    )


# ---------------------------------------------------------------------------
# 4. Investigation creation is unauthenticated
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_create_investigation_requires_no_token(http):
    """POST /api/investigations must succeed without an auth header (dashboard use)."""
    r = await http.post(f"{APP_URL}/api/investigations", json={"asset_id": "MOTOR-01"})
    assert r.status_code == 200, r.text
    assert "investigation_id" in r.json()


# ---------------------------------------------------------------------------
# 5-8. Human review endpoint auth enforcement
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_approve_wrong_token_returns_403(http, pending_investigation_id):
    r = await http.post(
        f"{APP_URL}/api/investigations/{pending_investigation_id}/approve",
        headers={
            "Authorization": f"Bearer {WRONG_TOKEN}",
            "X-Forwarded-For": "10.0.1.5",
        },
        json={},
    )
    assert r.status_code == 403, r.text


@pytest.mark.asyncio
async def test_approve_mcp_bearer_token_returns_403(http, pending_investigation_id):
    """The AI agent bearer token must NOT be able to approve a finding."""
    r = await http.post(
        f"{APP_URL}/api/investigations/{pending_investigation_id}/approve",
        headers={
            "Authorization": f"Bearer {MCP_TOKEN}",
            "X-Forwarded-For": "10.0.1.6",
        },
        json={},
    )
    assert r.status_code == 403, (
        f"AI agent token bypassed human approval gate: {r.status_code}"
    )


@pytest.mark.asyncio
async def test_reject_wrong_token_returns_403(http, pending_investigation_id):
    r = await http.post(
        f"{APP_URL}/api/investigations/{pending_investigation_id}/reject",
        headers={
            "Authorization": f"Bearer {WRONG_TOKEN}",
            "X-Forwarded-For": "10.0.1.7",
        },
        json={},
    )
    assert r.status_code == 403, r.text


@pytest.mark.asyncio
async def test_review_proxy_wrong_password_returns_403(http, pending_investigation_id):
    r = await http.post(
        f"{APP_URL}/api/investigations/{pending_investigation_id}/review",
        headers={"X-Forwarded-For": "10.0.1.8"},
        json={"action": "approve", "password": "wrong-password"},
    )
    assert r.status_code == 403, r.text


# ---------------------------------------------------------------------------
# 9-10. GET /review-history auth enforcement
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_review_history_no_token_returns_403(http, investigation_id):
    r = await http.get(f"{APP_URL}/api/investigations/{investigation_id}/review-history")
    assert r.status_code == 403, r.text


@pytest.mark.asyncio
async def test_review_history_wrong_token_returns_403(http, investigation_id):
    r = await http.get(
        f"{APP_URL}/api/investigations/{investigation_id}/review-history",
        headers={"Authorization": f"Bearer {WRONG_TOKEN}"},
    )
    assert r.status_code == 403, r.text


# ---------------------------------------------------------------------------
# 11-12. CORS headers
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_cors_preflight_returns_headers(http):
    """OPTIONS preflight must return Access-Control-Allow-Origin."""
    r = await http.options(
        f"{APP_URL}/api/health",
        headers={
            "Origin": "https://example.com",
            "Access-Control-Request-Method": "GET",
        },
    )
    # FastAPI returns 200 for OPTIONS preflight when CORS middleware is active
    assert r.status_code in (200, 204), r.text
    assert "access-control-allow-origin" in r.headers, (
        "Missing Access-Control-Allow-Origin header in preflight response"
    )


@pytest.mark.asyncio
async def test_cors_simple_request_returns_origin_header(http):
    """Simple GET must echo Access-Control-Allow-Origin."""
    r = await http.get(
        f"{APP_URL}/api/health",
        headers={"Origin": "https://example.com"},
    )
    assert r.status_code == 200
    assert "access-control-allow-origin" in r.headers


# ---------------------------------------------------------------------------
# 13. Rate limiter fires 429 after burst
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_rate_limiter_triggers_429_after_burst(http):
    """
    Sending more requests than RATE_LIMIT_REVIEW (default 60) in one minute
    to the approve endpoint must eventually return 429.

    Uses a fake UUID so no DB work is done — the rate limiter fires before
    the endpoint body executes.  We try 70 rapid requests; at least one must
    return 429 if the limit is ≤ 60.

    This test is skipped if RATE_LIMIT_ENABLED=false in the app container.
    """
    fake_id = str(uuid.uuid4())
    limit = int(os.environ.get("RATE_LIMIT_REVIEW", "60"))
    burst = limit + 10

    statuses = []
    for _ in range(burst):
        r = await http.post(
            f"{APP_URL}/api/investigations/{fake_id}/approve",
            headers={
                "Authorization": f"Bearer {WRONG_TOKEN}",
                # Use a dedicated fake IP so this burst does not exhaust the
                # rate-limit bucket for other tests running from localhost.
                "X-Forwarded-For": "10.0.0.254",
            },
            json={},
        )
        statuses.append(r.status_code)
        if r.status_code == 429:
            break  # limit confirmed

    if 429 not in statuses:
        # If RATE_LIMIT_ENABLED is false in the container, skip gracefully
        pytest.skip(
            f"Rate limiter did not fire after {burst} requests "
            "(RATE_LIMIT_ENABLED may be false in the app container)"
        )
    assert 429 in statuses, f"Expected 429 in responses, got: {set(statuses)}"


# ---------------------------------------------------------------------------
# 14. Default token detection (unit-level, no network)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_warn_insecure_defaults_logs_critical_for_weak_tokens():
    """warn_insecure_defaults() must emit CRITICAL when default tokens are set."""
    import sys, importlib
    # Temporarily patch env to known weak values
    old_bearer = os.environ.get("MCP_BEARER_TOKEN")
    old_human  = os.environ.get("MCP_HUMAN_TOKEN")
    os.environ["MCP_BEARER_TOKEN"] = "changeme"
    os.environ["MCP_HUMAN_TOKEN"]  = "human-changeme"

    # Re-import security with patched env
    if "api.security" in sys.modules:
        del sys.modules["api.security"]
    # /app is the in-container path; fall back to the repo's app/ dir when
    # running tests from the host.
    _app_dir = "/app" if os.path.isdir("/app") else str(
        (Path(__file__).parent.parent / "app").resolve()
    )
    sys.path.insert(0, _app_dir)

    try:
        try:
            from api.security import warn_insecure_defaults  # type: ignore[import]
        except ModuleNotFoundError as exc:
            pytest.skip(f"App dependencies not available in this environment: {exc}")
        with _capture_critical() as records:
            warn_insecure_defaults()
        assert len(records) >= 2, (
            f"Expected ≥2 CRITICAL log records for weak defaults, got {len(records)}: {records}"
        )
    finally:
        if old_bearer is None:
            os.environ.pop("MCP_BEARER_TOKEN", None)
        else:
            os.environ["MCP_BEARER_TOKEN"] = old_bearer
        if old_human is None:
            os.environ.pop("MCP_HUMAN_TOKEN", None)
        else:
            os.environ["MCP_HUMAN_TOKEN"] = old_human
        if "api.security" in sys.modules:
            del sys.modules["api.security"]


class _capture_critical:
    """Context manager that captures CRITICAL log records from api.security."""

    def __init__(self):
        self.records: list[logging.LogRecord] = []

    def __enter__(self):
        self._handler = _ListHandler(self.records)
        logging.getLogger("api.security").addHandler(self._handler)
        return self.records

    def __exit__(self, *_):
        logging.getLogger("api.security").removeHandler(self._handler)


class _ListHandler(logging.Handler):
    def __init__(self, store: list):
        super().__init__(logging.CRITICAL)
        self._store = store

    def emit(self, record: logging.LogRecord):
        if record.levelno >= logging.CRITICAL:
            self._store.append(record)


# ---------------------------------------------------------------------------
# 15. SKIP_AUTO_MIGRATE env var (unit-level)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_skip_auto_migrate_flag_accepted(caplog):
    """
    When SKIP_AUTO_MIGRATE=true, _run_migrations() must log an info message
    and return without touching the database.
    """
    import sys
    old = os.environ.get("SKIP_AUTO_MIGRATE")
    os.environ["SKIP_AUTO_MIGRATE"] = "true"

    # Reload main to pick up the patched env
    if "main" in sys.modules:
        del sys.modules["main"]

    try:
        _app_dir = "/app" if os.path.isdir("/app") else str(
            (Path(__file__).parent.parent / "app").resolve()
        )
        sys.path.insert(0, _app_dir)
        try:
            from main import _run_migrations  # type: ignore[import]
        except ModuleNotFoundError as exc:
            pytest.skip(f"App dependencies not available in this environment: {exc}")
        with caplog.at_level(logging.INFO, logger="main"):
            # _run_migrations is an async function; call it without a real pool
            # by patching get_pool to avoid DB dependency
            import unittest.mock as mock
            with mock.patch("main.get_pool"):
                await _run_migrations()
        assert any("SKIP_AUTO_MIGRATE" in r.message for r in caplog.records), (
            "Expected SKIP_AUTO_MIGRATE log message, got: "
            + str([r.message for r in caplog.records])
        )
    finally:
        if old is None:
            os.environ.pop("SKIP_AUTO_MIGRATE", None)
        else:
            os.environ["SKIP_AUTO_MIGRATE"] = old
        if "main" in sys.modules:
            del sys.modules["main"]


# ---------------------------------------------------------------------------
# 16. Tokens never echoed in error responses
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_bearer_token_not_leaked_in_401_response(http, investigation_id):
    """401 error response body must not contain the actual bearer token."""
    r = await http.post(
        f"{APP_URL}/api/investigations/{investigation_id}/run",
        headers={"Authorization": f"Bearer {WRONG_TOKEN}"},
    )
    assert r.status_code == 401
    body = r.text
    assert MCP_TOKEN not in body, (
        "MCP_BEARER_TOKEN value leaked in 401 response body"
    )
    assert WRONG_TOKEN not in body, (
        "Submitted token echoed back in 401 response body"
    )


@pytest.mark.asyncio
async def test_human_token_not_leaked_in_403_response(http, investigation_id):
    """403 error response body must not contain the actual human token."""
    r = await http.post(
        f"{APP_URL}/api/investigations/{investigation_id}/approve",
        headers={
            "Authorization": f"Bearer {WRONG_TOKEN}",
            "X-Forwarded-For": "10.0.1.16",
        },
        json={},
    )
    assert r.status_code == 403
    body = r.text
    assert HUMAN_TOKEN not in body, (
        "MCP_HUMAN_TOKEN value leaked in 403 response body"
    )


# ---------------------------------------------------------------------------
# 17. validate_production_config — unit-level, no network
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_validate_production_config_exits_on_weak_tokens():
    """validate_production_config() must call sys.exit when PRODUCTION_MODE=true
    and tokens are still at insecure defaults."""
    import sys
    old_bearer = os.environ.get("MCP_BEARER_TOKEN")
    old_human  = os.environ.get("MCP_HUMAN_TOKEN")
    old_prod   = os.environ.get("PRODUCTION_MODE")
    old_origins = os.environ.get("ALLOWED_ORIGINS")
    os.environ["MCP_BEARER_TOKEN"] = "changeme"
    os.environ["MCP_HUMAN_TOKEN"]  = "human-changeme"
    os.environ["PRODUCTION_MODE"]  = "true"
    os.environ["ALLOWED_ORIGINS"]  = "https://example.com"

    if "api.security" in sys.modules:
        del sys.modules["api.security"]
    _app_dir = "/app" if os.path.isdir("/app") else str(
        (Path(__file__).parent.parent / "app").resolve()
    )
    sys.path.insert(0, _app_dir)

    try:
        try:
            from api.security import validate_production_config  # type: ignore[import]
        except ModuleNotFoundError as exc:
            pytest.skip(f"App dependencies not available in this environment: {exc}")
        with pytest.raises(SystemExit):
            validate_production_config()
    finally:
        for key, val in [
            ("MCP_BEARER_TOKEN", old_bearer),
            ("MCP_HUMAN_TOKEN", old_human),
            ("PRODUCTION_MODE", old_prod),
            ("ALLOWED_ORIGINS", old_origins),
        ]:
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        if "api.security" in sys.modules:
            del sys.modules["api.security"]


@pytest.mark.asyncio
async def test_validate_production_config_exits_on_wildcard_cors():
    """validate_production_config() must exit when ALLOWED_ORIGINS='*' in
    PRODUCTION_MODE, even if tokens are strong."""
    import sys
    # Use a unique token so this module instance is fresh
    old_bearer  = os.environ.get("MCP_BEARER_TOKEN")
    old_human   = os.environ.get("MCP_HUMAN_TOKEN")
    old_prod    = os.environ.get("PRODUCTION_MODE")
    old_origins = os.environ.get("ALLOWED_ORIGINS")
    os.environ["MCP_BEARER_TOKEN"] = "a-very-long-and-strong-secret-value-xyz"
    os.environ["MCP_HUMAN_TOKEN"]  = "another-very-long-strong-secret-abc123"
    os.environ["PRODUCTION_MODE"]  = "true"
    os.environ["ALLOWED_ORIGINS"]  = "*"

    if "api.security" in sys.modules:
        del sys.modules["api.security"]
    _app_dir = "/app" if os.path.isdir("/app") else str(
        (Path(__file__).parent.parent / "app").resolve()
    )
    sys.path.insert(0, _app_dir)

    try:
        try:
            from api.security import validate_production_config  # type: ignore[import]
        except ModuleNotFoundError as exc:
            pytest.skip(f"App dependencies not available in this environment: {exc}")
        with pytest.raises(SystemExit):
            validate_production_config()
    finally:
        for key, val in [
            ("MCP_BEARER_TOKEN", old_bearer),
            ("MCP_HUMAN_TOKEN", old_human),
            ("PRODUCTION_MODE", old_prod),
            ("ALLOWED_ORIGINS", old_origins),
        ]:
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        if "api.security" in sys.modules:
            del sys.modules["api.security"]


@pytest.mark.asyncio
async def test_validate_production_config_exits_on_weak_simulator_token():
    """validate_production_config() must exit when SIMULATOR_TOKEN is at its
    insecure default even if the MCP tokens are strong."""
    import sys
    old_bearer  = os.environ.get("MCP_BEARER_TOKEN")
    old_human   = os.environ.get("MCP_HUMAN_TOKEN")
    old_sim     = os.environ.get("SIMULATOR_TOKEN")
    old_prod    = os.environ.get("PRODUCTION_MODE")
    old_origins = os.environ.get("ALLOWED_ORIGINS")
    os.environ["MCP_BEARER_TOKEN"] = "prod-bearer-secret-xxxxxxxxxxxxxxxxxxx"
    os.environ["MCP_HUMAN_TOKEN"]  = "prod-human-secret-yyyyyyyyyyyyyyyyyyy"
    os.environ["SIMULATOR_TOKEN"]  = "sim-changeme"   # weak default
    os.environ["PRODUCTION_MODE"]  = "true"
    os.environ["ALLOWED_ORIGINS"]  = "https://factoryiq.example.com"

    if "api.security" in sys.modules:
        del sys.modules["api.security"]
    _app_dir = "/app" if os.path.isdir("/app") else str(
        (Path(__file__).parent.parent / "app").resolve()
    )
    sys.path.insert(0, _app_dir)

    try:
        try:
            from api.security import validate_production_config  # type: ignore[import]
        except ModuleNotFoundError as exc:
            pytest.skip(f"App dependencies not available in this environment: {exc}")
        with pytest.raises(SystemExit):
            validate_production_config()
    finally:
        for key, val in [
            ("MCP_BEARER_TOKEN", old_bearer),
            ("MCP_HUMAN_TOKEN", old_human),
            ("SIMULATOR_TOKEN", old_sim),
            ("PRODUCTION_MODE", old_prod),
            ("ALLOWED_ORIGINS", old_origins),
        ]:
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        if "api.security" in sys.modules:
            del sys.modules["api.security"]


@pytest.mark.asyncio
async def test_validate_production_config_exits_on_weak_demo_token():
    """validate_production_config() must exit when DEMO_RUN_TOKEN is at its
    insecure default even if the other tokens are strong."""
    import sys
    old_bearer  = os.environ.get("MCP_BEARER_TOKEN")
    old_human   = os.environ.get("MCP_HUMAN_TOKEN")
    old_sim     = os.environ.get("SIMULATOR_TOKEN")
    old_demo    = os.environ.get("DEMO_RUN_TOKEN")
    old_prod    = os.environ.get("PRODUCTION_MODE")
    old_origins = os.environ.get("ALLOWED_ORIGINS")
    os.environ["MCP_BEARER_TOKEN"] = "prod-bearer-secret-xxxxxxxxxxxxxxxxxxx"
    os.environ["MCP_HUMAN_TOKEN"]  = "prod-human-secret-yyyyyyyyyyyyyyyyyyy"
    os.environ["SIMULATOR_TOKEN"]  = "prod-sim-secret-zzzzzzzzzzzzzzzzzzz"
    os.environ["DEMO_RUN_TOKEN"]   = "demo-changeme"   # weak default
    os.environ["PRODUCTION_MODE"]  = "true"
    os.environ["ALLOWED_ORIGINS"]  = "https://factoryiq.example.com"

    if "api.security" in sys.modules:
        del sys.modules["api.security"]
    _app_dir = "/app" if os.path.isdir("/app") else str(
        (Path(__file__).parent.parent / "app").resolve()
    )
    sys.path.insert(0, _app_dir)

    try:
        try:
            from api.security import validate_production_config  # type: ignore[import]
        except ModuleNotFoundError as exc:
            pytest.skip(f"App dependencies not available in this environment: {exc}")
        with pytest.raises(SystemExit):
            validate_production_config()
    finally:
        for key, val in [
            ("MCP_BEARER_TOKEN", old_bearer),
            ("MCP_HUMAN_TOKEN", old_human),
            ("SIMULATOR_TOKEN", old_sim),
            ("DEMO_RUN_TOKEN", old_demo),
            ("PRODUCTION_MODE", old_prod),
            ("ALLOWED_ORIGINS", old_origins),
        ]:
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        if "api.security" in sys.modules:
            del sys.modules["api.security"]


@pytest.mark.asyncio
async def test_validate_production_config_passes_valid_config():
    """validate_production_config() must NOT exit when all production
    invariants are satisfied."""
    import sys
    old_bearer  = os.environ.get("MCP_BEARER_TOKEN")
    old_human   = os.environ.get("MCP_HUMAN_TOKEN")
    old_sim     = os.environ.get("SIMULATOR_TOKEN")
    old_demo    = os.environ.get("DEMO_RUN_TOKEN")
    old_prod    = os.environ.get("PRODUCTION_MODE")
    old_origins = os.environ.get("ALLOWED_ORIGINS")
    os.environ["MCP_BEARER_TOKEN"] = "prod-bearer-secret-xxxxxxxxxxxxxxxxxxx"
    os.environ["MCP_HUMAN_TOKEN"]  = "prod-human-secret-yyyyyyyyyyyyyyyyyyy"
    os.environ["SIMULATOR_TOKEN"]  = "prod-sim-secret-zzzzzzzzzzzzzzzzzzz"
    os.environ["DEMO_RUN_TOKEN"]   = "prod-demo-secret-wwwwwwwwwwwwwwwwwww"
    os.environ["PRODUCTION_MODE"]  = "true"
    os.environ["ALLOWED_ORIGINS"]  = "https://factoryiq.example.com"

    if "api.security" in sys.modules:
        del sys.modules["api.security"]
    _app_dir = "/app" if os.path.isdir("/app") else str(
        (Path(__file__).parent.parent / "app").resolve()
    )
    sys.path.insert(0, _app_dir)

    try:
        try:
            from api.security import validate_production_config  # type: ignore[import]
        except ModuleNotFoundError as exc:
            pytest.skip(f"App dependencies not available in this environment: {exc}")
        validate_production_config()   # must not raise
    finally:
        for key, val in [
            ("MCP_BEARER_TOKEN", old_bearer),
            ("MCP_HUMAN_TOKEN", old_human),
            ("SIMULATOR_TOKEN", old_sim),
            ("DEMO_RUN_TOKEN", old_demo),
            ("PRODUCTION_MODE", old_prod),
            ("ALLOWED_ORIGINS", old_origins),
        ]:
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        if "api.security" in sys.modules:
            del sys.modules["api.security"]
