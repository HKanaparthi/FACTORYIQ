"""
Review audit trail integration tests.

REQUIRES: migration 005_review_audit.sql applied to the test database before
running.  Apply it with:

    docker exec factoryiq-db psql -U factoryiq -d factoryiq \
        -f /docker-entrypoint-initdb.d/005_review_audit.sql

or, if you mount migrations at a different path, run:

    PGPASSWORD=factoryiq psql -h localhost -p 5433 -U factoryiq -d factoryiq \
        -f migrations/005_review_audit.sql

Run the tests:

    APP_URL=http://localhost:8080 POSTGRES_PORT=5433 \\
      pytest tests/test_review_audit.py -v

Covers:
  1. Approval persists a review_decisions row (approve endpoint)
  2. Rejection persists a review_decisions row (reject endpoint)
  3. Review proxy (POST /review) persists a review_decisions row
  4. Notes are stored verbatim
  5. Empty / whitespace-only notes stored as NULL
  6. Unauthorized attempts (wrong token / no token) return 403
  7. Duplicate decision (already approved) returns 409 without side-effects
  8. Transaction atomicity: no orphaned decisions when status update would fail
  9. GET /review-history requires Authorization header
 10. GET /review-history returns full history including notes (authenticated)
 11. GET /{id} includes review_decision without notes
"""

import os
import uuid

import asyncpg
import httpx
import pytest
import pytest_asyncio

APP_URL     = os.environ.get("APP_URL",           "http://localhost:8000")
HUMAN_TOKEN = os.environ.get("MCP_HUMAN_TOKEN",   "human-changeme")
WRONG_TOKEN = "not-the-right-token"

POSTGRES_DSN = (
    f"postgresql://{os.environ.get('POSTGRES_USER', 'factoryiq')}:"
    f"{os.environ.get('POSTGRES_PASSWORD', 'factoryiq')}@"
    f"{os.environ.get('POSTGRES_HOST', 'localhost')}:"
    f"{os.environ.get('POSTGRES_PORT', '5432')}/"
    f"{os.environ.get('POSTGRES_DB', 'factoryiq')}"
)

# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------

@pytest_asyncio.fixture(scope="function")
async def db():
    conn = await asyncpg.connect(POSTGRES_DSN)
    yield conn
    await conn.close()


@pytest_asyncio.fixture(scope="function")
async def http():
    async with httpx.AsyncClient(timeout=15) as client:
        yield client


@pytest_asyncio.fixture(scope="function")
async def investigation_pending(http, db):
    """Create an investigation and force it into pending_review status."""
    r = await http.post(f"{APP_URL}/api/investigations", json={"asset_id": "PUMP-01"})
    assert r.status_code == 200, r.text
    inv_id = r.json()["investigation_id"]
    inv_uuid = uuid.UUID(inv_id)

    await db.execute(
        "UPDATE investigations SET status = 'pending_review' WHERE investigation_id = $1",
        inv_uuid,
    )
    yield inv_id

    # Clean up: remove audit rows first (FK), then optionally leave the investigation
    await db.execute(
        "DELETE FROM review_decisions WHERE investigation_id = $1", inv_uuid
    )


# ---------------------------------------------------------------------------
# Helper: count review_decisions rows for an investigation
# ---------------------------------------------------------------------------

async def _decision_count(db, inv_id: str) -> int:
    return await db.fetchval(
        "SELECT COUNT(*) FROM review_decisions WHERE investigation_id = $1",
        uuid.UUID(inv_id),
    )


async def _latest_decision(db, inv_id: str):
    return await db.fetchrow(
        """
        SELECT decision, notes, reviewed_at
        FROM review_decisions
        WHERE investigation_id = $1
        ORDER BY reviewed_at DESC
        LIMIT 1
        """,
        uuid.UUID(inv_id),
    )


# ---------------------------------------------------------------------------
# 1. Approve endpoint persists review_decisions row
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_approve_persists_review_decision(http, db, investigation_pending):
    inv_id = investigation_pending

    r = await http.post(
        f"{APP_URL}/api/investigations/{inv_id}/approve",
        json={"notes": "Looks good — no signs of real fault."},
        headers={"Authorization": f"Bearer {HUMAN_TOKEN}"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "approved"
    assert "decision_id" in body
    assert "reviewed_at" in body

    count = await _decision_count(db, inv_id)
    assert count == 1, f"Expected 1 review_decisions row, got {count}"

    row = await _latest_decision(db, inv_id)
    assert row["decision"] == "approved"
    assert row["reviewed_at"] is not None


# ---------------------------------------------------------------------------
# 2. Reject endpoint persists review_decisions row
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_reject_persists_review_decision(http, db, investigation_pending):
    inv_id = investigation_pending

    r = await http.post(
        f"{APP_URL}/api/investigations/{inv_id}/reject",
        json={"notes": "Finding lacks sufficient evidence."},
        headers={"Authorization": f"Bearer {HUMAN_TOKEN}"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "rejected"
    assert "decision_id" in body
    assert "reviewed_at" in body

    count = await _decision_count(db, inv_id)
    assert count == 1

    row = await _latest_decision(db, inv_id)
    assert row["decision"] == "rejected"


# ---------------------------------------------------------------------------
# 3. Review proxy (POST /review) persists review_decisions row
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_review_proxy_persists_decision(http, db, investigation_pending):
    inv_id = investigation_pending

    r = await http.post(
        f"{APP_URL}/api/investigations/{inv_id}/review",
        json={"action": "approve", "notes": "Via proxy endpoint.", "password": HUMAN_TOKEN},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "approved"
    assert "decision_id" in body
    assert "reviewed_at" in body

    count = await _decision_count(db, inv_id)
    assert count == 1


# ---------------------------------------------------------------------------
# 4. Notes are persisted verbatim
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_notes_persisted_verbatim(http, db, investigation_pending):
    inv_id = investigation_pending
    note_text = "Reviewer note: low-pressure transient confirmed by maintenance log #4521."

    await http.post(
        f"{APP_URL}/api/investigations/{inv_id}/approve",
        json={"notes": note_text},
        headers={"Authorization": f"Bearer {HUMAN_TOKEN}"},
    )

    # Verify via authenticated review-history endpoint
    r = await http.get(
        f"{APP_URL}/api/investigations/{inv_id}/review-history",
        headers={"Authorization": f"Bearer {HUMAN_TOKEN}"},
    )
    assert r.status_code == 200, r.text
    decisions = r.json()["decisions"]
    assert len(decisions) == 1
    assert decisions[0]["notes"] == note_text


# ---------------------------------------------------------------------------
# 5. Empty / whitespace-only notes stored as NULL
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_blank_notes_stored_as_null(http, db, investigation_pending):
    inv_id = investigation_pending

    await http.post(
        f"{APP_URL}/api/investigations/{inv_id}/approve",
        json={"notes": "   "},  # whitespace-only
        headers={"Authorization": f"Bearer {HUMAN_TOKEN}"},
    )

    row = await _latest_decision(db, inv_id)
    assert row["notes"] is None, (
        f"Expected NULL for whitespace-only notes, got: {row['notes']!r}"
    )


@pytest.mark.asyncio
async def test_missing_notes_stored_as_null(http, db, investigation_pending):
    inv_id = investigation_pending

    await http.post(
        f"{APP_URL}/api/investigations/{inv_id}/approve",
        json={},  # notes key absent
        headers={"Authorization": f"Bearer {HUMAN_TOKEN}"},
    )

    row = await _latest_decision(db, inv_id)
    assert row["notes"] is None


# ---------------------------------------------------------------------------
# 6. Unauthorized attempts return 403 and do NOT create audit rows
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_approve_wrong_token_returns_403(http, db, investigation_pending):
    inv_id = investigation_pending

    r = await http.post(
        f"{APP_URL}/api/investigations/{inv_id}/approve",
        json={"notes": "should not persist"},
        headers={"Authorization": f"Bearer {WRONG_TOKEN}"},
    )
    assert r.status_code == 403, r.text
    assert await _decision_count(db, inv_id) == 0, "Audit row must not be created on 403"


@pytest.mark.asyncio
async def test_approve_no_token_returns_403(http, db, investigation_pending):
    inv_id = investigation_pending

    r = await http.post(
        f"{APP_URL}/api/investigations/{inv_id}/approve",
        json={},
    )
    assert r.status_code == 403, r.text
    assert await _decision_count(db, inv_id) == 0


@pytest.mark.asyncio
async def test_review_proxy_wrong_password_returns_403(http, db, investigation_pending):
    inv_id = investigation_pending

    r = await http.post(
        f"{APP_URL}/api/investigations/{inv_id}/review",
        json={"action": "approve", "password": "wrong-password"},
    )
    assert r.status_code == 403, r.text
    assert await _decision_count(db, inv_id) == 0


# ---------------------------------------------------------------------------
# 7. Duplicate decision returns 409; no extra audit rows
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_already_approved_returns_409(http, db, investigation_pending):
    inv_id = investigation_pending

    # First approval
    r1 = await http.post(
        f"{APP_URL}/api/investigations/{inv_id}/approve",
        json={"notes": "First approval."},
        headers={"Authorization": f"Bearer {HUMAN_TOKEN}"},
    )
    assert r1.status_code == 200

    # Second attempt — investigation is now 'approved', not 'pending_review'
    r2 = await http.post(
        f"{APP_URL}/api/investigations/{inv_id}/approve",
        json={"notes": "Duplicate."},
        headers={"Authorization": f"Bearer {HUMAN_TOKEN}"},
    )
    assert r2.status_code == 409, r2.text

    # Only one audit row (the first approval)
    count = await _decision_count(db, inv_id)
    assert count == 1, f"Expected 1 audit row after duplicate attempt, got {count}"


@pytest.mark.asyncio
async def test_reject_after_approve_returns_409(http, db, investigation_pending):
    inv_id = investigation_pending

    await http.post(
        f"{APP_URL}/api/investigations/{inv_id}/approve",
        headers={"Authorization": f"Bearer {HUMAN_TOKEN}"},
        json={},
    )

    r = await http.post(
        f"{APP_URL}/api/investigations/{inv_id}/reject",
        headers={"Authorization": f"Bearer {HUMAN_TOKEN}"},
        json={},
    )
    assert r.status_code == 409, r.text
    assert await _decision_count(db, inv_id) == 1


# ---------------------------------------------------------------------------
# 8. Transaction atomicity: approval of non-existent investigation leaves
#    no orphaned review_decisions row.
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_nonexistent_investigation_returns_404(http, db):
    fake_id = str(uuid.uuid4())

    r = await http.post(
        f"{APP_URL}/api/investigations/{fake_id}/approve",
        json={},
        headers={"Authorization": f"Bearer {HUMAN_TOKEN}"},
    )
    assert r.status_code == 404, r.text

    # Confirm no orphaned row
    count = await db.fetchval(
        "SELECT COUNT(*) FROM review_decisions WHERE investigation_id = $1",
        uuid.UUID(fake_id),
    )
    assert count == 0


# ---------------------------------------------------------------------------
# 9. GET /review-history requires Authorization header
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_review_history_requires_auth(http, db, investigation_pending):
    inv_id = investigation_pending

    # No header
    r = await http.get(f"{APP_URL}/api/investigations/{inv_id}/review-history")
    assert r.status_code == 403, r.text

    # Wrong token
    r2 = await http.get(
        f"{APP_URL}/api/investigations/{inv_id}/review-history",
        headers={"Authorization": f"Bearer {WRONG_TOKEN}"},
    )
    assert r2.status_code == 403, r2.text


# ---------------------------------------------------------------------------
# 10. GET /review-history returns full history with notes (authenticated)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_review_history_returns_decisions_with_notes(http, db, investigation_pending):
    inv_id = investigation_pending

    await http.post(
        f"{APP_URL}/api/investigations/{inv_id}/approve",
        json={"notes": "Confirmed by field team."},
        headers={"Authorization": f"Bearer {HUMAN_TOKEN}"},
    )

    r = await http.get(
        f"{APP_URL}/api/investigations/{inv_id}/review-history",
        headers={"Authorization": f"Bearer {HUMAN_TOKEN}"},
    )
    assert r.status_code == 200, r.text
    body = r.json()

    assert body["investigation_id"] == inv_id
    assert len(body["decisions"]) == 1
    d = body["decisions"][0]
    assert d["decision"] == "approved"
    assert d["notes"] == "Confirmed by field team."
    assert "reviewed_at" in d
    assert "decision_id" in d


@pytest.mark.asyncio
async def test_review_history_empty_before_any_decision(http, db, investigation_pending):
    inv_id = investigation_pending

    r = await http.get(
        f"{APP_URL}/api/investigations/{inv_id}/review-history",
        headers={"Authorization": f"Bearer {HUMAN_TOKEN}"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["decisions"] == []


# ---------------------------------------------------------------------------
# 11. GET /{id} includes review_decision (without notes) after a decision
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_investigation_detail_includes_review_decision(http, db, investigation_pending):
    inv_id = investigation_pending

    # Before any decision
    r_before = await http.get(f"{APP_URL}/api/investigations/{inv_id}")
    assert r_before.status_code == 200
    assert r_before.json().get("review_decision") is None

    # After approval
    await http.post(
        f"{APP_URL}/api/investigations/{inv_id}/approve",
        json={"notes": "Sensitive reviewer note."},
        headers={"Authorization": f"Bearer {HUMAN_TOKEN}"},
    )

    r_after = await http.get(f"{APP_URL}/api/investigations/{inv_id}")
    assert r_after.status_code == 200
    rd = r_after.json().get("review_decision")
    assert rd is not None
    assert rd["decision"] == "approved"
    assert "reviewed_at" in rd
    assert "decision_id" in rd
    # Notes must NOT be present in the unauthenticated response
    assert "notes" not in rd, (
        "review_decision in GET /{id} must not expose notes to unauthenticated callers"
    )
