"""
Investigation management API — Milestone 2 + 3.

Milestone 2: Create, list, approve, and reject investigations.
Milestone 3: Trigger AI agent runs (non-blocking) and stream progress via SSE.

Human approval requires MCP_HUMAN_TOKEN (different from MCP_BEARER_TOKEN).
The AI agent cannot approve its own findings — it only has MCP_BEARER_TOKEN.

Review audit trail (migration 005):
Every approval or rejection is atomically recorded in review_decisions so that
the status update and the audit row either both commit or both roll back.
Notes are stored server-side only; they are not echoed to the caller in the
standard investigation detail response (requires the authenticated
GET /{id}/review-history endpoint to retrieve).
"""

import asyncio
import json
import os
import uuid
import logging

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Header
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from typing import Optional

from db import get_pool
from api.security import (
    DEMO_RUN_TOKEN as _DEMO_RUN_TOKEN,
    HUMAN_TOKEN as _HUMAN_TOKEN,
    limit_create_requests,
    limit_demo_requests,
    limit_review_requests,
    require_bearer_token,
    require_human_token,
)

# agent.runner imported lazily inside the endpoint to avoid circular imports
# at module load time (agent depends on db which must be initialised first).

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/investigations", tags=["investigations"])

# ---------------------------------------------------------------------------
# In-process SSE event queues: investigation_id → asyncio.Queue
# Queue items are dicts (SSE event payload) or None (end-of-stream sentinel).
# ---------------------------------------------------------------------------
_active_queues: dict[str, asyncio.Queue] = {}

# Single-slot concurrency guard for the demo-run endpoint.
# asyncio is single-threaded — no lock needed; check and set are atomic.
_demo_run_active: bool = False


def _get_or_create_queue(investigation_id: str) -> asyncio.Queue:
    if investigation_id not in _active_queues:
        _active_queues[investigation_id] = asyncio.Queue()
    return _active_queues[investigation_id]


def _remove_queue(investigation_id: str) -> None:
    _active_queues.pop(investigation_id, None)


class CreateInvestigationRequest(BaseModel):
    asset_id: str
    trigger_alarm_id: Optional[str] = None


class ApproveRejectRequest(BaseModel):
    notes: Optional[str] = None


class ReviewProxyRequest(BaseModel):
    action: str  # "approve" or "reject"
    notes: Optional[str] = None
    password: str  # validated server-side against MCP_HUMAN_TOKEN


class DemoRunRequest(BaseModel):
    password: str  # validated server-side against DEMO_RUN_TOKEN


async def _perform_review(
    pool,
    inv_uuid: uuid.UUID,
    new_status: str,
    notes: Optional[str],
) -> dict:
    """
    Atomically transition an investigation from pending_review to new_status
    and append an immutable row to review_decisions.

    Both writes execute inside a single serializable transaction: if either
    fails the other is rolled back, so no orphaned status updates or missing
    audit rows are possible.

    Returns a dict with decision_id and reviewed_at (ISO string).
    Raises HTTPException on auth / state / DB errors so callers can propagate
    them directly.
    """
    persisted_notes = notes.strip() if notes and notes.strip() else None

    async with pool.acquire() as conn:
        async with conn.transaction():
            # SELECT FOR UPDATE prevents a concurrent review from racing this one.
            inv = await conn.fetchrow(
                """
                SELECT status FROM investigations
                WHERE investigation_id = $1
                FOR UPDATE
                """,
                inv_uuid,
            )
            if inv is None:
                raise HTTPException(status_code=404, detail="Investigation not found")
            if inv["status"] != "pending_review":
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"Cannot {new_status}: investigation status is "
                        f"'{inv['status']}', expected 'pending_review'"
                    ),
                )

            await conn.execute(
                "UPDATE investigations SET status = $2 WHERE investigation_id = $1",
                inv_uuid, new_status,
            )

            decision_row = await conn.fetchrow(
                """
                INSERT INTO review_decisions (investigation_id, decision, notes)
                VALUES ($1, $2, $3)
                RETURNING decision_id, reviewed_at
                """,
                inv_uuid, new_status, persisted_notes,
            )

    return {
        "decision_id": str(decision_row["decision_id"]),
        "reviewed_at": decision_row["reviewed_at"].isoformat(),
    }


@router.post("")
async def create_investigation(
    body: CreateInvestigationRequest,
    _rl: None = Depends(limit_create_requests),
):
    """Create a new investigation. Returns investigation_id for use in MCP tool calls."""
    allowed = {"CONVEYOR-01", "PUMP-01", "MOTOR-01", "FILL-01"}
    if body.asset_id not in allowed:
        raise HTTPException(status_code=422, detail=f"Unknown asset_id '{body.asset_id}'")

    alarm_uuid: Optional[uuid.UUID] = None
    if body.trigger_alarm_id:
        try:
            alarm_uuid = uuid.UUID(body.trigger_alarm_id)
        except ValueError:
            raise HTTPException(status_code=422, detail="Invalid trigger_alarm_id UUID")

    pool = get_pool()

    if alarm_uuid:
        exists = await pool.fetchval(
            "SELECT 1 FROM alarms WHERE alarm_id = $1", alarm_uuid
        )
        if not exists:
            raise HTTPException(status_code=404, detail="Alarm not found")

    row = await pool.fetchrow(
        """
        INSERT INTO investigations (asset_id, trigger_alarm_id)
        VALUES ($1, $2)
        RETURNING investigation_id, asset_id, status, started_at
        """,
        body.asset_id, alarm_uuid,
    )
    return {
        "investigation_id": str(row["investigation_id"]),
        "asset_id": row["asset_id"],
        "status": row["status"],
        "started_at": row["started_at"].isoformat(),
    }


@router.get("")
async def list_investigations(status: Optional[str] = None):
    """List investigations, optionally filtered by status."""
    pool = get_pool()
    if status:
        rows = await pool.fetch(
            """
            SELECT investigation_id, asset_id, status, started_at, completed_at,
                   finding_text
            FROM investigations WHERE status = $1 ORDER BY started_at DESC LIMIT 50
            """,
            status,
        )
    else:
        rows = await pool.fetch(
            """
            SELECT investigation_id, asset_id, status, started_at, completed_at,
                   finding_text
            FROM investigations ORDER BY started_at DESC LIMIT 50
            """
        )
    return {
        "count": len(rows),
        "investigations": [
            {
                "investigation_id": str(r["investigation_id"]),
                "asset_id": r["asset_id"],
                "status": r["status"],
                "started_at": r["started_at"].isoformat(),
                "completed_at": r["completed_at"].isoformat() if r["completed_at"] else None,
                "has_finding": r["finding_text"] is not None,
            }
            for r in rows
        ],
    }


@router.get("/{investigation_id}")
async def get_investigation(investigation_id: str):
    """Get full investigation detail including evidence items."""
    try:
        inv_uuid = uuid.UUID(investigation_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid investigation_id UUID")

    pool = get_pool()
    inv = await pool.fetchrow(
        """
        SELECT investigation_id, asset_id, trigger_alarm_id, status,
               finding_text, evidence_summary, alt_hypotheses,
               started_at, completed_at, is_simulated,
               agent_model, agent_error, agent_tool_calls
        FROM investigations WHERE investigation_id = $1
        """,
        inv_uuid,
    )
    if inv is None:
        raise HTTPException(status_code=404, detail="Investigation not found")

    evidence = await pool.fetch(
        """
        SELECT evidence_id, sequence_num, tool_name, tool_inputs, tool_output,
               evidence_tier, recorded_at, citation_text
        FROM evidence_items WHERE investigation_id = $1 ORDER BY sequence_num ASC
        """,
        inv_uuid,
    )

    # Latest review decision — decision and timestamp only (notes omitted to
    # prevent public exposure; use GET /{id}/review-history with auth for notes).
    # Wrapped in try/except so the endpoint degrades gracefully before migration
    # 005 has been applied to the database.
    latest_decision = None
    try:
        latest_decision = await pool.fetchrow(
            """
            SELECT decision_id, decision, reviewed_at
            FROM review_decisions
            WHERE investigation_id = $1
            ORDER BY reviewed_at DESC
            LIMIT 1
            """,
            inv_uuid,
        )
    except Exception:
        pass  # table does not exist yet — omit field rather than 500

    return {
        "investigation_id": str(inv["investigation_id"]),
        "asset_id": inv["asset_id"],
        "trigger_alarm_id": str(inv["trigger_alarm_id"]) if inv["trigger_alarm_id"] else None,
        "status": inv["status"],
        "finding_text": inv["finding_text"],
        "evidence_summary": inv["evidence_summary"],
        "alt_hypotheses": inv["alt_hypotheses"],
        "started_at": inv["started_at"].isoformat(),
        "completed_at": inv["completed_at"].isoformat() if inv["completed_at"] else None,
        "is_simulated": inv["is_simulated"],
        "agent_model": inv["agent_model"],
        "agent_error": inv["agent_error"],
        "agent_tool_calls": inv["agent_tool_calls"],
        "evidence_items": [
            {
                "evidence_id": str(e["evidence_id"]),
                "sequence_num": e["sequence_num"],
                "tool_name": e["tool_name"],
                "tool_inputs": e["tool_inputs"],
                "tool_output": e["tool_output"],
                "evidence_tier": e["evidence_tier"],
                "recorded_at": e["recorded_at"].isoformat(),
                "citation_text": e["citation_text"],
            }
            for e in evidence
        ],
        "review_decision": {
            "decision_id": str(latest_decision["decision_id"]),
            "decision": latest_decision["decision"],
            "reviewed_at": latest_decision["reviewed_at"].isoformat(),
        } if latest_decision else None,
    }


@router.post("/{investigation_id}/approve")
async def approve_investigation(
    investigation_id: str,
    body: ApproveRejectRequest,
    authorization: str = Header(default=""),
    _rl: None = Depends(limit_review_requests),
):
    """
    Approve a pending finding. Requires human session token (MCP_HUMAN_TOKEN).
    The AI agent does not have this token — it cannot approve its own findings.
    Atomically updates investigation status and records the decision in review_decisions.
    """
    require_human_token(authorization)

    try:
        inv_uuid = uuid.UUID(investigation_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid investigation_id UUID")

    pool = get_pool()
    decision = await _perform_review(pool, inv_uuid, "approved", body.notes)
    logger.info("Investigation %s approved by human", investigation_id)
    return {"investigation_id": investigation_id, "status": "approved", **decision}


@router.post("/{investigation_id}/reject")
async def reject_investigation(
    investigation_id: str,
    body: ApproveRejectRequest,
    authorization: str = Header(default=""),
    _rl: None = Depends(limit_review_requests),
):
    """
    Reject a pending finding. Requires human session token.
    Atomically updates investigation status and records the decision in review_decisions.
    """
    require_human_token(authorization)

    try:
        inv_uuid = uuid.UUID(investigation_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid investigation_id UUID")

    pool = get_pool()
    decision = await _perform_review(pool, inv_uuid, "rejected", body.notes)
    logger.info("Investigation %s rejected by human", investigation_id)
    return {"investigation_id": investigation_id, "status": "rejected", **decision}


# ---------------------------------------------------------------------------
# Human review proxy — MCP_HUMAN_TOKEN lives server-side only
# ---------------------------------------------------------------------------

@router.post("/{investigation_id}/review")
async def review_investigation_proxy(
    investigation_id: str,
    body: ReviewProxyRequest,
    _rl: None = Depends(limit_review_requests),
):
    """
    Server-side proxy for approve/reject used by the browser frontend.
    The reviewer's password is validated here server-side so it never appears
    in browser code, Vite env vars, or the JS bundle.
    Atomically updates investigation status and records the decision in review_decisions.
    """
    if body.action not in ("approve", "reject"):
        raise HTTPException(status_code=422, detail="action must be 'approve' or 'reject'")

    if body.password != _HUMAN_TOKEN:
        raise HTTPException(status_code=403, detail="Invalid review password")

    try:
        inv_uuid = uuid.UUID(investigation_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid investigation_id UUID")

    new_status = "approved" if body.action == "approve" else "rejected"
    pool = get_pool()
    decision = await _perform_review(pool, inv_uuid, new_status, body.notes)
    logger.info("Investigation %s %s via review proxy", investigation_id, new_status)
    return {"investigation_id": investigation_id, "status": new_status, **decision}


# ---------------------------------------------------------------------------
# Review audit history (authenticated read)
# ---------------------------------------------------------------------------

@router.get("/{investigation_id}/review-history")
async def get_review_history(
    investigation_id: str,
    authorization: str = Header(default=""),
):
    """
    Return the full review audit trail for an investigation, including reviewer
    notes.  Requires the human session token (Authorization: Bearer <token>).

    Notes are withheld from the standard GET /{id} response to prevent
    unauthenticated callers from reading them.
    """
    require_human_token(authorization)

    try:
        inv_uuid = uuid.UUID(investigation_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid investigation_id UUID")

    pool = get_pool()
    inv = await pool.fetchrow(
        "SELECT investigation_id FROM investigations WHERE investigation_id = $1",
        inv_uuid,
    )
    if inv is None:
        raise HTTPException(status_code=404, detail="Investigation not found")

    decisions = await pool.fetch(
        """
        SELECT decision_id, decision, notes, reviewed_at
        FROM review_decisions
        WHERE investigation_id = $1
        ORDER BY reviewed_at ASC
        """,
        inv_uuid,
    )
    return {
        "investigation_id": investigation_id,
        "decisions": [
            {
                "decision_id": str(d["decision_id"]),
                "decision": d["decision"],
                "notes": d["notes"],
                "reviewed_at": d["reviewed_at"].isoformat(),
            }
            for d in decisions
        ],
    }


# ---------------------------------------------------------------------------
# Milestone 3: AI agent trigger + SSE progress stream
# ---------------------------------------------------------------------------

@router.post("/{investigation_id}/run")
async def run_investigation(
    investigation_id: str,
    background_tasks: BackgroundTasks,
    _auth: None = Depends(require_bearer_token),
):
    """
    Trigger the AI investigation agent for an existing investigation.
    Requires MCP_BEARER_TOKEN (Authorization: Bearer <token>).
    Returns immediately; the agent runs as a background task.
    Stream progress via GET /{investigation_id}/stream.
    """
    try:
        inv_uuid = uuid.UUID(investigation_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid investigation_id UUID")

    pool = get_pool()
    inv = await pool.fetchrow(
        "SELECT asset_id, trigger_alarm_id, status FROM investigations WHERE investigation_id = $1",
        inv_uuid,
    )
    if inv is None:
        raise HTTPException(status_code=404, detail="Investigation not found")

    if inv["status"] not in ("in_progress",):
        raise HTTPException(
            status_code=409,
            detail=(
                f"Cannot run agent: investigation status is '{inv['status']}'. "
                "Only 'in_progress' investigations can be started."
            ),
        )

    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise HTTPException(
            status_code=503,
            detail="ANTHROPIC_API_KEY is not configured — agent unavailable.",
        )

    # Create the SSE queue before starting the task so early SSE connects don't miss events
    queue = _get_or_create_queue(investigation_id)

    # Import here to keep module-load order safe (db pool may not exist at import time)
    from agent.runner import run_investigation as _run  # noqa: PLC0415

    trigger_alarm_id = (
        str(inv["trigger_alarm_id"]) if inv["trigger_alarm_id"] else None
    )

    background_tasks.add_task(
        _run,
        investigation_id,
        inv["asset_id"],
        trigger_alarm_id,
        queue,
    )

    return {
        "investigation_id": investigation_id,
        "status": "running",
        "stream_url": f"/api/investigations/{investigation_id}/stream",
    }


@router.post("/{investigation_id}/scripted-run")
async def scripted_run_investigation(
    investigation_id: str,
    background_tasks: BackgroundTasks,
    fail_before_flag: bool = False,
):
    """
    Deterministic scripted investigation — no Anthropic API call.
    Only available when ALLOW_SCRIPTED_RUNNER=true (dev/test environments).
    Used by regression tests to exercise the full pipeline without API credits.
    """
    if os.environ.get("ALLOW_SCRIPTED_RUNNER", "").lower() != "true":
        raise HTTPException(status_code=404, detail="Not found")

    try:
        inv_uuid = uuid.UUID(investigation_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid investigation_id UUID")

    pool = get_pool()
    inv = await pool.fetchrow(
        "SELECT asset_id, trigger_alarm_id, status FROM investigations WHERE investigation_id = $1",
        inv_uuid,
    )
    if inv is None:
        raise HTTPException(status_code=404, detail="Investigation not found")
    if inv["status"] not in ("in_progress",):
        raise HTTPException(
            status_code=409,
            detail=f"Cannot run agent: investigation status is '{inv['status']}'",
        )

    queue = _get_or_create_queue(investigation_id)

    from agent.runner import run_scripted_investigation as _run_scripted  # noqa: PLC0415

    trigger_alarm_id = (
        str(inv["trigger_alarm_id"]) if inv["trigger_alarm_id"] else None
    )

    background_tasks.add_task(
        _run_scripted,
        investigation_id,
        inv["asset_id"],
        trigger_alarm_id,
        queue,
        fail_before_flag,
    )

    return {
        "investigation_id": investigation_id,
        "status": "running",
        "mode": "scripted",
        "stream_url": f"/api/investigations/{investigation_id}/stream",
    }


async def _run_demo_and_release(
    run_scripted_fn,
    investigation_id: str,
    asset_id: str,
    trigger_alarm_id: Optional[str],
    queue: asyncio.Queue,
) -> None:
    """Wrapper that guarantees _demo_run_active is cleared after the scripted runner exits."""
    global _demo_run_active
    try:
        await run_scripted_fn(investigation_id, asset_id, trigger_alarm_id, queue)
    finally:
        _demo_run_active = False


@router.post("/{investigation_id}/demo-run")
async def demo_run_investigation(
    investigation_id: str,
    body: DemoRunRequest,
    background_tasks: BackgroundTasks,
    _rl: None = Depends(limit_demo_requests),
):
    """
    Authenticated demo execution path for production demonstrations.
    Runs the same deterministic scripted runner as /scripted-run but:
      - Requires DEMO_RUN_TOKEN password in request body (never in the JS bundle)
      - Works in production (ALLOW_SCRIPTED_RUNNER state is irrelevant)
      - Rejects concurrent executions (409) to prevent overlap during demos
      - Rate-limited to 5 requests/minute/IP

    FindingReport.tsx already renders the [SCRIPTED DEMONSTRATION] badge and
    SIMULATED DATA NOTICE for findings produced by this runner.
    """
    global _demo_run_active

    if not body.password:
        raise HTTPException(status_code=422, detail="password is required")
    if body.password != _DEMO_RUN_TOKEN:
        raise HTTPException(status_code=403, detail="Invalid demo password")

    if _demo_run_active:
        raise HTTPException(
            status_code=409,
            detail="A demo run is already in progress. Please wait for it to complete.",
        )

    try:
        inv_uuid = uuid.UUID(investigation_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid investigation_id UUID")

    pool = get_pool()
    inv = await pool.fetchrow(
        "SELECT asset_id, trigger_alarm_id, status FROM investigations WHERE investigation_id = $1",
        inv_uuid,
    )
    if inv is None:
        raise HTTPException(status_code=404, detail="Investigation not found")
    if inv["status"] not in ("in_progress",):
        raise HTTPException(
            status_code=409,
            detail=f"Cannot run demo: investigation status is '{inv['status']}'",
        )

    _demo_run_active = True
    queue = _get_or_create_queue(investigation_id)

    from agent.runner import run_scripted_investigation as _run_scripted  # noqa: PLC0415

    trigger_alarm_id = (
        str(inv["trigger_alarm_id"]) if inv["trigger_alarm_id"] else None
    )

    background_tasks.add_task(
        _run_demo_and_release,
        _run_scripted,
        investigation_id,
        inv["asset_id"],
        trigger_alarm_id,
        queue,
    )

    logger.info("Demo run started for investigation %s", investigation_id)
    return {
        "investigation_id": investigation_id,
        "status": "running",
        "mode": "scripted-demo",
        "stream_url": f"/api/investigations/{investigation_id}/stream",
    }


@router.get("/{investigation_id}/stream")
async def stream_investigation(investigation_id: str):
    """
    Server-Sent Events stream for investigation progress.
    Each event is a JSON-encoded dict with a 'type' field.
    Event types: tool_call, tool_result, warning, complete, error, heartbeat, done.
    Stream closes after the investigation ends (done event) or on client disconnect.
    """
    try:
        uuid.UUID(investigation_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid investigation_id UUID")

    queue = _get_or_create_queue(investigation_id)

    async def generate():
        try:
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=30.0)
                except asyncio.TimeoutError:
                    # Send heartbeat to keep the connection alive
                    yield f"data: {json.dumps({'type': 'heartbeat'})}\n\n"
                    continue

                if event is None:
                    # End-of-stream sentinel from the agent runner
                    yield f"data: {json.dumps({'type': 'done'})}\n\n"
                    break

                yield f"data: {json.dumps(event)}\n\n"

        except asyncio.CancelledError:
            pass
        finally:
            _remove_queue(investigation_id)

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )
