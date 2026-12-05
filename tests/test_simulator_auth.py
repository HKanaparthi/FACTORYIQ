"""
Simulator authentication integration tests.

Run against the live docker-compose stack:

    SIM_URL=http://localhost:8001 SIMULATOR_TOKEN=sim-changeme \\
      pytest tests/test_simulator_auth.py -v

Covers:
  1.  POST /inject-fault without token returns 401
  2.  POST /inject-fault with wrong token returns 401
  3.  POST /inject-fault with correct token injects a fault (200)
  4.  DELETE /faults/{id} without token returns 401
  5.  DELETE /faults/{id} with wrong token returns 401
  6.  DELETE /faults/{id} with correct token and valid fault_id returns 200
  7.  GET /faults requires no auth (read-only)
  8.  GET /health requires no auth (used by Docker healthcheck)
  9.  Simulator token not echoed in 401 response body
 10.  POST /inject-fault validates asset_id (422 on unknown asset)
"""

from __future__ import annotations

import os
import uuid

import httpx
import pytest
import pytest_asyncio

SIM_URL   = os.environ.get("SIM_URL",          "http://localhost:8001")
SIM_TOKEN = os.environ.get("SIMULATOR_TOKEN",  "sim-changeme")
WRONG_TOKEN = "not-the-right-sim-token-xyz"

_VALID_FAULT_PAYLOAD = {
    "asset_id": "PUMP-01",
    "fault_type": "bearing_wear",
    "duration_seconds": 5,
}


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest_asyncio.fixture
async def http():
    async with httpx.AsyncClient(timeout=10) as client:
        yield client


@pytest_asyncio.fixture
async def injected_fault_id(http):
    """Inject a short-lived fault and return its fault_id for cleanup tests."""
    r = await http.post(
        f"{SIM_URL}/inject-fault",
        headers={"Authorization": f"Bearer {SIM_TOKEN}"},
        json=_VALID_FAULT_PAYLOAD,
    )
    assert r.status_code == 200, f"Setup failed: {r.text}"
    fault_id = r.json()["fault_id"]
    yield fault_id
    # Cleanup: attempt to remove; ignore if already gone.
    await http.delete(
        f"{SIM_URL}/faults/{fault_id}",
        headers={"Authorization": f"Bearer {SIM_TOKEN}"},
    )


# ---------------------------------------------------------------------------
# 1-2. POST /inject-fault — unauthorized
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_inject_fault_no_token_returns_401(http):
    """POST /inject-fault without an Authorization header must return 401."""
    r = await http.post(f"{SIM_URL}/inject-fault", json=_VALID_FAULT_PAYLOAD)
    assert r.status_code == 401, r.text


@pytest.mark.asyncio
async def test_inject_fault_wrong_token_returns_401(http):
    """POST /inject-fault with an incorrect token must return 401."""
    r = await http.post(
        f"{SIM_URL}/inject-fault",
        headers={"Authorization": f"Bearer {WRONG_TOKEN}"},
        json=_VALID_FAULT_PAYLOAD,
    )
    assert r.status_code == 401, r.text


# ---------------------------------------------------------------------------
# 3. POST /inject-fault — authorized
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_inject_fault_correct_token_returns_200(http):
    """POST /inject-fault with the correct token must return 200 and fault_id."""
    r = await http.post(
        f"{SIM_URL}/inject-fault",
        headers={"Authorization": f"Bearer {SIM_TOKEN}"},
        json=_VALID_FAULT_PAYLOAD,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert "fault_id" in body
    assert body["fault_type"] == "bearing_wear"
    assert body["asset_id"] == "PUMP-01"
    # Cleanup
    await http.delete(
        f"{SIM_URL}/faults/{body['fault_id']}",
        headers={"Authorization": f"Bearer {SIM_TOKEN}"},
    )


# ---------------------------------------------------------------------------
# 4-5. DELETE /faults/{id} — unauthorized
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_delete_fault_no_token_returns_401(http):
    """DELETE /faults/{id} without an Authorization header must return 401."""
    fake_id = str(uuid.uuid4())
    r = await http.delete(f"{SIM_URL}/faults/{fake_id}")
    assert r.status_code == 401, r.text


@pytest.mark.asyncio
async def test_delete_fault_wrong_token_returns_401(http):
    """DELETE /faults/{id} with an incorrect token must return 401."""
    fake_id = str(uuid.uuid4())
    r = await http.delete(
        f"{SIM_URL}/faults/{fake_id}",
        headers={"Authorization": f"Bearer {WRONG_TOKEN}"},
    )
    assert r.status_code == 401, r.text


# ---------------------------------------------------------------------------
# 6. DELETE /faults/{id} — authorized, real fault
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_delete_fault_correct_token_returns_200(http, injected_fault_id):
    """DELETE /faults/{id} with correct token and a real fault_id returns 200."""
    r = await http.delete(
        f"{SIM_URL}/faults/{injected_fault_id}",
        headers={"Authorization": f"Bearer {SIM_TOKEN}"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["removed"] == injected_fault_id


# ---------------------------------------------------------------------------
# 7. GET /faults — no auth required
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_list_faults_requires_no_auth(http):
    """GET /faults must succeed without an Authorization header."""
    r = await http.get(f"{SIM_URL}/faults")
    assert r.status_code == 200, r.text
    assert "active_faults" in r.json()


# ---------------------------------------------------------------------------
# 8. GET /health — no auth required
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_health_requires_no_auth(http):
    """GET /health must succeed without an Authorization header (Docker healthcheck)."""
    r = await http.get(f"{SIM_URL}/health")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "ok"


# ---------------------------------------------------------------------------
# 9. Token not echoed in 401 response
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_simulator_token_not_leaked_in_401(http):
    """401 response body must not echo the submitted or correct token."""
    r = await http.post(
        f"{SIM_URL}/inject-fault",
        headers={"Authorization": f"Bearer {WRONG_TOKEN}"},
        json=_VALID_FAULT_PAYLOAD,
    )
    assert r.status_code == 401
    body = r.text
    assert SIM_TOKEN not in body, "Correct SIMULATOR_TOKEN leaked in 401 response"
    assert WRONG_TOKEN not in body, "Submitted token echoed in 401 response"


# ---------------------------------------------------------------------------
# 10. Input validation still works (auth passes, payload rejected)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_inject_fault_unknown_asset_returns_422(http):
    """POST /inject-fault with correct token but unknown asset_id returns 422."""
    r = await http.post(
        f"{SIM_URL}/inject-fault",
        headers={"Authorization": f"Bearer {SIM_TOKEN}"},
        json={
            "asset_id": "UNKNOWN-ASSET-999",
            "fault_type": "bearing_wear",
            "duration_seconds": 5,
        },
    )
    assert r.status_code == 422, r.text
