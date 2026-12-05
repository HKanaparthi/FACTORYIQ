"""
Regression tests for scripted investigation evidence consistency.

Background
----------
Investigation d2056021 (PUMP-01, pending_review) exposed two categories of bug:

1. Source contamination: compare_baseline and query_telemetry both returned
   rows from SEED_BASELINE (synthetic 7-day history) alongside live MQTT rows.
   Because the seeder window ends at now-1min, SEED rows overlap the current
   comparison window, diluting fault signals and inflating current_row_count.

2. Finding synthesis ignored compare_baseline tier: _build_scripted_finding
   set `anomaly` from the 5-minute telemetry and alarm count only.  A
   z-score=-6.067 / STATISTICAL_SIGNAL in compare_baseline evidence was
   completely invisible to hypothesis generation, producing an internally
   inconsistent finding ("no clear anomalies" alongside a z=-6.067 evidence item).

Unit tests (no DB, no network)
-------------------------------
Test _build_scripted_finding directly with synthetic tool_results.
Run with:
  pytest tests/test_scripted_evidence_consistency.py -v -m "not integration"

Integration tests (@pytest.mark.integration, require the Docker stack)
-----------------------------------------------------------------------
Verify that the fixed SQL queries exclude SEED_BASELINE rows from the
current-window stats in the live database.
Run with:
  POSTGRES_HOST=localhost POSTGRES_PORT=5433 \\
    pytest tests/test_scripted_evidence_consistency.py -v -m integration
"""

from __future__ import annotations

import os
import sys
from unittest.mock import MagicMock

import pytest

# ---------------------------------------------------------------------------
# Path / import setup
# ---------------------------------------------------------------------------

# Stub out packages that are only installed inside the Docker container so
# the pure-unit tests can import _build_scripted_finding without the stack.
# mcp.server.mcpserver is also stubbed for integration tests that import
# from mcp_server.server directly.
for _stub in (
    "anthropic",
    "mcp",
    "mcp.client",
    "mcp.client.streamable_http",
    "mcp.server",
    "mcp.server.mcpserver",
):
    if _stub not in sys.modules:
        sys.modules[_stub] = MagicMock()

_repo_root = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(_repo_root, "app"))

from agent.runner import _build_scripted_finding  # noqa: E402

# ---------------------------------------------------------------------------
# Constants / helpers shared by unit tests
# ---------------------------------------------------------------------------

POSTGRES_DSN = (
    f"postgresql://{os.environ.get('POSTGRES_USER', 'factoryiq')}:"
    f"{os.environ.get('POSTGRES_PASSWORD', 'factoryiq')}@"
    f"{os.environ.get('POSTGRES_HOST', 'localhost')}:"
    f"{os.environ.get('POSTGRES_PORT', '5432')}/"
    f"{os.environ.get('POSTGRES_DB', 'factoryiq')}"
)


def _pressure_readings(n: int = 299, mean: float = 4.50, stddev: float = 0.05) -> list[dict]:
    """Return *n* mock Good-quality pressure readings centred at *mean*."""
    import random
    rng = random.Random(99)
    return [
        {"value": rng.gauss(mean, stddev), "opc_quality_label": "Good", "unit": "bar"}
        for _ in range(n)
    ]


def _baseline_result(
    z_score: float,
    baseline_mean: float = 4.4995,
    baseline_stddev: float = 0.0503,
    window_minutes: int = 60,
    current_row_count: int = 1984,
) -> dict:
    """
    Build a mock compare_baseline success response.
    evidence_tier is derived from |z_score| using the same thresholds as server.py.
    """
    current_mean = baseline_mean + z_score * baseline_stddev
    if abs(z_score) >= 2.0:
        tier = "STATISTICAL_SIGNAL"
    elif abs(z_score) >= 1.0:
        tier = "WEAK_SIGNAL"
    else:
        tier = "CONFIRMED_OBSERVATION"
    return {
        "data": {
            "baseline_available": True,
            "baseline_mean": baseline_mean,
            "baseline_stddev": baseline_stddev,
            "baseline_row_count": 10080,
            "current_mean": round(current_mean, 4),
            "current_row_count": current_row_count,
            "delta": round(current_mean - baseline_mean, 4),
            "z_score": round(z_score, 3),
            "evidence_tier": tier,
            "window_minutes": window_minutes,
        }
    }


def _base_tool_results(alarm_count: int = 0, fresh_tags: int = 4) -> dict:
    """
    Minimal tool_results dict representing normal operating conditions:
    - 0 alarms (or configurable via alarm_count)
    - pressure readings mean 4.50 bar (normal range, within 2 SD of baseline)
    - no compare_baseline key — callers must add it
    """
    return {
        "get_recent_events": {
            "data": {"count": alarm_count, "events": []}
        },
        "check_data_quality": {
            "data": {
                "tags": [
                    {"tag_name": f"tag{i}", "freshness_status": "FRESH"}
                    for i in range(fresh_tags)
                ]
            }
        },
        "query_equipment_docs": {"data": {"count": 1}},
        "query_telemetry_Pressure_bar": {
            "data": {"readings": _pressure_readings(n=299, mean=4.50)}
        },
        "query_telemetry_FlowRate_Lmin": {
            "data": {"readings": [
                {"value": 120.0, "opc_quality_label": "Good", "unit": "L/min"}
            ] * 10}
        },
    }


# ---------------------------------------------------------------------------
# Unit tests: _build_scripted_finding logic
# ---------------------------------------------------------------------------


def test_no_anomaly_finding_when_baseline_and_telemetry_normal():
    """
    When both telemetry and baseline show no anomaly (z~=0, no low/high pressure,
    0 alarms), the hypothesis must express continued monitoring — not a fault.
    """
    tool_results = _base_tool_results()
    tool_results["compare_baseline"] = _baseline_result(z_score=0.1)

    finding_text, _, _ = _build_scripted_finding("PUMP-01", tool_results)

    assert "does not show clear anomalies" in finding_text, (
        "Expected 'no clear anomalies' hypothesis when both telemetry and baseline normal"
    )


def test_finding_does_not_say_no_anomalies_when_baseline_signal_present():
    """
    Regression for investigation d2056021:
    With compare_baseline returning z=-6.067 / STATISTICAL_SIGNAL and normal
    5-minute telemetry, the finding MUST NOT declare 'no clear anomalies'.

    Before the fix, _build_scripted_finding set `anomaly` only from the 5-minute
    pressure reading and alarm count, so the z-score was silently ignored.
    """
    tool_results = _base_tool_results()
    tool_results["compare_baseline"] = _baseline_result(z_score=-6.067)

    finding_text, _, _ = _build_scripted_finding("PUMP-01", tool_results)

    assert "does not show clear anomalies" not in finding_text, (
        "Finding incorrectly says 'no clear anomalies' despite z-score=-6.067 "
        "in compare_baseline.  The baseline STATISTICAL_SIGNAL must drive the hypothesis."
    )


def test_finding_references_transient_fault_on_baseline_signal_with_normal_telemetry():
    """
    When compare_baseline shows STATISTICAL_SIGNAL but the most recent 5-minute
    readings are normal, the finding must acknowledge the transient-fault /
    partial-recovery interpretation.
    """
    tool_results = _base_tool_results()
    tool_results["compare_baseline"] = _baseline_result(z_score=-6.067)

    finding_text, _, _ = _build_scripted_finding("PUMP-01", tool_results)

    markers = [
        "z-score", "comparison window", "transient", "recovered",
        "statistical deviation", "partially recovered",
    ]
    assert any(m in finding_text for m in markers), (
        f"Finding does not reference z-score, transient fault, or recovery. "
        f"Finding (first 500 chars): {finding_text[:500]}"
    )


def test_baseline_note_includes_z_score_details_when_anomaly_detected():
    """
    DATA QUALITY CAVEATS section must include numeric z-score and means when
    compare_baseline shows a STATISTICAL_SIGNAL — not just a generic message.
    """
    tool_results = _base_tool_results()
    tool_results["compare_baseline"] = _baseline_result(z_score=-6.067)

    finding_text, _, _ = _build_scripted_finding("PUMP-01", tool_results)

    assert "z-score" in finding_text, (
        f"z-score detail missing from finding with baseline STATISTICAL_SIGNAL. "
        f"Finding (first 600 chars): {finding_text[:600]}"
    )


def test_baseline_included_in_supporting_evidence():
    """
    When compare_baseline is available, its result must appear in SUPPORTING EVIDENCE
    so the full evidence chain is visible to the human reviewer.
    """
    tool_results = _base_tool_results()
    tool_results["compare_baseline"] = _baseline_result(z_score=-6.067)

    finding_text, evidence_tiers, _ = _build_scripted_finding("PUMP-01", tool_results)

    assert "compare_baseline" in finding_text, (
        "compare_baseline result missing from SUPPORTING EVIDENCE section"
    )
    assert "STATISTICAL_SIGNAL" in evidence_tiers, (
        "STATISTICAL_SIGNAL from compare_baseline not in returned evidence_tiers list"
    )


def test_telemetry_low_pressure_hypothesis_takes_priority_over_baseline_only_signal():
    """
    When both current telemetry shows low pressure AND compare_baseline shows
    STATISTICAL_SIGNAL, the low-pressure telemetry hypothesis must win — it is
    more specific than the generic baseline-deviation hypothesis.
    """
    tool_results = _base_tool_results()
    tool_results["query_telemetry_Pressure_bar"] = {
        "data": {"readings": [
            {"value": 1.5, "opc_quality_label": "Good", "unit": "bar"}
        ] * 100}
    }
    tool_results["compare_baseline"] = _baseline_result(z_score=-6.067)

    finding_text, _, _ = _build_scripted_finding("PUMP-01", tool_results)

    assert "low-pressure" in finding_text or "abnormal pressure" in finding_text, (
        "Expected low-pressure hypothesis when current telemetry shows min < 2.0 bar"
    )
    assert "does not show clear anomalies" not in finding_text


def test_weak_baseline_signal_does_not_override_normal_finding():
    """
    A WEAK_SIGNAL from compare_baseline (1 ≤ |z| < 2) must NOT trigger the
    transient-fault hypothesis branch — only STATISTICAL_SIGNAL (|z| ≥ 2) does.
    """
    tool_results = _base_tool_results()
    tool_results["compare_baseline"] = _baseline_result(z_score=-1.5)  # WEAK_SIGNAL

    finding_text, _, _ = _build_scripted_finding("PUMP-01", tool_results)

    # With only a WEAK_SIGNAL and no telemetry anomaly, the finding may say
    # "no clear anomalies" or use a cautious statement — both are acceptable.
    # The key constraint is that it does NOT escalate to the transient-fault path.
    assert "transient fault" not in finding_text, (
        "WEAK_SIGNAL (|z|<2) must not trigger the transient-fault hypothesis branch"
    )


def test_finding_still_valid_when_no_baseline_data():
    """
    When compare_baseline is absent (key not in tool_results), the finding must
    degrade gracefully — not KeyError or produce an empty hypothesis.
    """
    tool_results = _base_tool_results()
    # Deliberately omit compare_baseline

    finding_text, _, _ = _build_scripted_finding("PUMP-01", tool_results)

    assert len(finding_text) > 50, "Finding is too short — baseline absence caused failure"
    assert "PUMP-01" in finding_text


# ---------------------------------------------------------------------------
# Unit tests: evidence citation keys in supporting observations
# ---------------------------------------------------------------------------
#
# Each supporting observation in the SUPPORTING EVIDENCE section of the finding
# must embed a [cite:tool_name:tag_name] key so the frontend can resolve the
# correct persisted evidence record by tool_name rather than by array position.
# These tests verify the backend embeds the right key for every observation type.
# ---------------------------------------------------------------------------


def _extract_supporting_items(finding_text: str) -> list[str]:
    """Return raw supporting-evidence lines (without the leading '- ')."""
    in_section = False
    items: list[str] = []
    for line in finding_text.split("\n"):
        stripped = line.strip()
        if stripped == "SUPPORTING EVIDENCE:":
            in_section = True
            continue
        if in_section:
            if stripped.startswith("- "):
                items.append(stripped[2:])
            elif stripped and not stripped.startswith("-"):
                break  # next section header
    return items


def test_pressure_observation_cites_query_telemetry_pressure_bar():
    """
    The Pressure_bar supporting observation must carry
    [cite:query_telemetry:Pressure_bar] so the frontend can resolve the correct
    query_telemetry evidence record (not the positionally-adjacent one).
    """
    tool_results = _base_tool_results()
    tool_results["compare_baseline"] = _baseline_result(z_score=0.1)

    finding_text, _, _ = _build_scripted_finding("PUMP-01", tool_results)
    items = _extract_supporting_items(finding_text)

    pressure_items = [i for i in items if "Pressure_bar" in i and "compare_baseline" not in i]
    assert pressure_items, "No Pressure_bar supporting observation found"
    assert any("[cite:query_telemetry:Pressure_bar]" in i for i in pressure_items), (
        f"Pressure_bar observation missing [cite:query_telemetry:Pressure_bar]. "
        f"Got: {pressure_items}"
    )


def test_flow_observation_cites_query_telemetry_with_correct_tag():
    """
    The FlowRate_Lmin (secondary-tag) observation must carry
    [cite:query_telemetry:FlowRate_Lmin] — not the same key as Pressure_bar.
    """
    tool_results = _base_tool_results()
    tool_results["compare_baseline"] = _baseline_result(z_score=0.1)

    finding_text, _, _ = _build_scripted_finding("PUMP-01", tool_results)
    items = _extract_supporting_items(finding_text)

    flow_items = [i for i in items if "FlowRate_Lmin" in i]
    assert flow_items, "No FlowRate_Lmin supporting observation found"
    assert any("[cite:query_telemetry:FlowRate_Lmin]" in i for i in flow_items), (
        f"FlowRate_Lmin observation missing [cite:query_telemetry:FlowRate_Lmin]. "
        f"Got: {flow_items}"
    )


def test_compare_baseline_observation_cites_compare_baseline():
    """
    The compare_baseline supporting observation must carry [cite:compare_baseline:]
    so the frontend can resolve the compare_baseline evidence record — not the
    query_telemetry record that shares a neighbouring array position.
    """
    tool_results = _base_tool_results()
    tool_results["compare_baseline"] = _baseline_result(z_score=-6.067)

    finding_text, _, _ = _build_scripted_finding("PUMP-01", tool_results)
    items = _extract_supporting_items(finding_text)

    baseline_items = [i for i in items if "compare_baseline" in i]
    assert baseline_items, "No compare_baseline supporting observation found"
    assert any("[cite:compare_baseline:]" in i for i in baseline_items), (
        f"compare_baseline observation missing [cite:compare_baseline:]. "
        f"Got: {baseline_items}"
    )


def test_recent_events_observation_cites_get_recent_events():
    """
    When alarms are present, the events observation must carry
    [cite:get_recent_events:] — not [cite:query_telemetry:...].
    """
    tool_results = _base_tool_results(alarm_count=5)
    tool_results["compare_baseline"] = _baseline_result(z_score=0.1)

    finding_text, _, _ = _build_scripted_finding("PUMP-01", tool_results)
    items = _extract_supporting_items(finding_text)

    event_items = [i for i in items if "recent events" in i]
    assert event_items, "No recent-events supporting observation found despite alarm_count=5"
    assert any("[cite:get_recent_events:]" in i for i in event_items), (
        f"Recent-events observation missing [cite:get_recent_events:]. "
        f"Got: {event_items}"
    )


def test_equipment_docs_observation_cites_query_equipment_docs():
    """
    The equipment-docs supporting observation must carry [cite:query_equipment_docs:]
    so the frontend resolves the query_equipment_docs record — not compare_baseline.
    """
    tool_results = _base_tool_results()
    tool_results["compare_baseline"] = _baseline_result(z_score=0.1)
    # _base_tool_results already sets docs count to 1 via "query_equipment_docs"

    finding_text, _, _ = _build_scripted_finding("PUMP-01", tool_results)
    items = _extract_supporting_items(finding_text)

    doc_items = [i for i in items if "documentation corpus" in i or "Equipment" in i.split(":")[0]]
    assert doc_items, "No equipment-docs supporting observation found"
    assert any("[cite:query_equipment_docs:]" in i for i in doc_items), (
        f"Equipment-docs observation missing [cite:query_equipment_docs:]. "
        f"Got: {doc_items}"
    )


def test_absent_tool_produces_no_cite_tag():
    """
    When alarms are absent (alarm_count=0), no [cite:get_recent_events:] tag
    should appear in SUPPORTING EVIDENCE (the observation is simply not emitted).
    """
    tool_results = _base_tool_results(alarm_count=0)
    tool_results["compare_baseline"] = _baseline_result(z_score=0.1)

    finding_text, _, _ = _build_scripted_finding("PUMP-01", tool_results)
    items = _extract_supporting_items(finding_text)

    assert not any("[cite:get_recent_events:]" in i for i in items), (
        "get_recent_events cite tag present even though alarm_count=0 — "
        "no events observation should be emitted."
    )


def test_non_pump_asset_secondary_tag_uses_dynamic_cite_key():
    """
    _build_scripted_finding picks the secondary tag dynamically from the
    tool_results keys (the first key that is not query_telemetry_Pressure_bar).
    For MOTOR-01 the scripted runner supplies query_telemetry_Temperature_degC as
    the first key, so the cite key must be [cite:query_telemetry:Temperature_degC].

    This test verifies that the cite key is built from flow_tag at runtime, not
    hard-coded to FlowRate_Lmin.
    """
    motor_results = {
        "get_recent_events":    {"data": {"count": 0, "events": []}},
        "check_data_quality":   {"data": {"tags": [{"tag_name": "Temperature_degC", "freshness_status": "FRESH"}]}},
        "query_equipment_docs": {"data": {"count": 0}},
        "query_telemetry_Temperature_degC": {
            "data": {"readings": [
                {"value": 72.0, "opc_quality_label": "Good", "unit": "degC"}
            ] * 10}
        },
        "query_telemetry_Current_A": {
            "data": {"readings": [
                {"value": 5.2, "opc_quality_label": "Good", "unit": "A"}
            ] * 10}
        },
    }

    finding_text, _, _ = _build_scripted_finding("MOTOR-01", motor_results)
    items = _extract_supporting_items(finding_text)

    # The first non-Pressure_bar key is Temperature_degC; it becomes the "flow" tag.
    temp_items = [i for i in items if "Temperature_degC" in i]
    assert temp_items, (
        "No Temperature_degC supporting observation found for MOTOR-01. "
        f"All items: {items}"
    )
    assert any("[cite:query_telemetry:Temperature_degC]" in i for i in temp_items), (
        f"MOTOR-01 Temperature_degC observation missing "
        f"[cite:query_telemetry:Temperature_degC] — cite key may be hard-coded. "
        f"Got: {temp_items}"
    )


def test_cite_keys_are_distinct_for_two_query_telemetry_calls():
    """
    Pressure_bar and FlowRate_Lmin observations must carry DIFFERENT cite keys
    so the frontend can resolve them to two distinct evidence records.
    """
    tool_results = _base_tool_results()
    tool_results["compare_baseline"] = _baseline_result(z_score=0.1)

    finding_text, _, _ = _build_scripted_finding("PUMP-01", tool_results)
    items = _extract_supporting_items(finding_text)

    pressure_key_items = [i for i in items if "[cite:query_telemetry:Pressure_bar]" in i]
    flow_key_items     = [i for i in items if "[cite:query_telemetry:FlowRate_Lmin]" in i]

    assert pressure_key_items, "No item with [cite:query_telemetry:Pressure_bar]"
    assert flow_key_items,     "No item with [cite:query_telemetry:FlowRate_Lmin]"
    assert pressure_key_items != flow_key_items, (
        "Pressure and flow observations share the same supporting-item text — "
        "cite keys are not distinct."
    )


# ---------------------------------------------------------------------------
# Integration tests: source filter in DB queries (require Docker stack)
#
# Design: each test inserts a fixture row inside a manually-started transaction
# on a single connection, then calls the PRODUCTION helper function
# (_fetch_telemetry_rows / _fetch_current_telemetry_stats) on THAT SAME
# connection so the uncommitted fixture is visible.  The transaction is always
# rolled back in `finally`, so nothing ever persists.
#
# This eliminates the time-dependency of checking for seeder rows in a rolling
# window and verifies the production SQL rather than a hand-written copy.
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.asyncio
async def test_query_telemetry_source_filter_excludes_seed_rows():
    """
    Deterministic regression for the query_telemetry source filter.

    Strategy
    --------
    1. Open one DB connection and start a transaction manually.
    2. Insert a SEED_BASELINE fixture row at now-2min — squarely inside the
       5-minute scripted-runner window.
    3. Confirm the fixture IS visible in an unfiltered query on the same
       connection (proving the test is not trivially passing on empty data).
    4. Call _fetch_telemetry_rows — the shared function used by the production
       query_telemetry MCP tool — on the same connection.
    5. Assert no SEED_BASELINE row appears in the result.
    6. Roll back unconditionally in `finally`.  The fixture never commits.
    """
    import asyncpg
    from datetime import datetime, timezone, timedelta

    # Import the production SQL function (not a copy of the SQL).
    from mcp_server.server import _fetch_telemetry_rows

    pool = await asyncpg.create_pool(POSTGRES_DSN, min_size=1, max_size=2)
    try:
        async with pool.acquire() as conn:
            txn = conn.transaction()
            await txn.start()
            try:
                fixture_ts = datetime.now(timezone.utc) - timedelta(minutes=2)
                await conn.execute(
                    """
                    INSERT INTO telemetry
                      (asset_id, tag_name, timestamp, value, opc_quality_code,
                       opc_quality_label, unit, source, is_simulated)
                    VALUES ('PUMP-01', 'Pressure_bar', $1, 4.50, 192,
                            'Good', 'bar', 'SEED_BASELINE', TRUE)
                    """,
                    fixture_ts,
                )

                now = datetime.now(timezone.utc)
                start = now - timedelta(minutes=5)

                # Step 3: confirm the fixture is visible WITHOUT the filter,
                # so a passing test is meaningful rather than vacuously true.
                unfiltered = await conn.fetch(
                    """
                    SELECT source FROM telemetry
                    WHERE asset_id = 'PUMP-01' AND tag_name = 'Pressure_bar'
                      AND timestamp >= $1 AND timestamp <= $2
                    """,
                    start, now,
                )
                seed_unfiltered = [r for r in unfiltered if r["source"] == "SEED_BASELINE"]
                assert len(seed_unfiltered) >= 1, (
                    "Test setup error: fixture SEED_BASELINE row is not visible "
                    "in an unfiltered query on the same connection. "
                    "The subsequent assertion would trivially pass for the wrong reason."
                )

                # Step 4: call the production function on the same connection.
                rows = await _fetch_telemetry_rows(conn, "PUMP-01", "Pressure_bar", start, now, 500)

                # Step 5: the fixture must not appear in the filtered result.
                seed_in_result = [r for r in rows if r["source"] == "SEED_BASELINE"]
                assert len(seed_in_result) == 0, (
                    f"_fetch_telemetry_rows returned {len(seed_in_result)} SEED_BASELINE "
                    f"row(s). The AND source != 'SEED_BASELINE' filter is not active."
                )

            finally:
                # Step 6: always roll back — fixture never reaches the DB.
                await txn.rollback()
    finally:
        await pool.close()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_seed_baseline_rows_excluded_from_compare_baseline_current_window():
    """
    Deterministic regression for the compare_baseline current-window source filter.

    Uses an outlier fixture value (999.0 bar) so the test can detect contamination
    via MAX(value) rather than a row count, which is more robust when live MQTT
    data is also present.  Same transaction-rollback contract as the test above.
    """
    import asyncpg
    from datetime import datetime, timezone, timedelta

    from mcp_server.server import _fetch_current_telemetry_stats

    pool = await asyncpg.create_pool(POSTGRES_DSN, min_size=1, max_size=2)
    try:
        async with pool.acquire() as conn:
            txn = conn.transaction()
            await txn.start()
            try:
                # Fixture at now-30min — squarely inside the 60-minute current window.
                fixture_ts = datetime.now(timezone.utc) - timedelta(minutes=30)
                await conn.execute(
                    """
                    INSERT INTO telemetry
                      (asset_id, tag_name, timestamp, value, opc_quality_code,
                       opc_quality_label, unit, source, is_simulated)
                    VALUES ('PUMP-01', 'Pressure_bar', $1, 999.0, 192,
                            'Good', 'bar', 'SEED_BASELINE', TRUE)
                    """,
                    fixture_ts,
                )

                now = datetime.now(timezone.utc)
                current_start = now - timedelta(minutes=60)

                # Confirm the outlier IS visible without any source filter.
                unfiltered = await conn.fetchrow(
                    """
                    SELECT MAX(value) AS max_val FROM telemetry
                    WHERE asset_id = 'PUMP-01' AND tag_name = 'Pressure_bar'
                      AND timestamp >= $1 AND timestamp <= $2
                      AND opc_quality_label = 'Good'
                    """,
                    current_start, now,
                )
                assert (
                    unfiltered["max_val"] is not None
                    and float(unfiltered["max_val"]) >= 999.0
                ), (
                    "Test setup error: 999.0-bar fixture not visible in unfiltered "
                    "query on the same connection."
                )

                # Call the production function on the same connection.
                stats = await _fetch_current_telemetry_stats(
                    conn, "PUMP-01", "Pressure_bar", current_start, now
                )

                # With the source filter active, 999.0 bar must not appear.
                # If cnt == 0 (no MQTT rows), max_val is NULL — also correct
                # (fixture was excluded); if cnt > 0, max_val must be < 999.0.
                assert stats["max_val"] is None or float(stats["max_val"]) < 999.0, (
                    f"_fetch_current_telemetry_stats max_val={stats['max_val']} includes "
                    f"the 999.0-bar SEED_BASELINE fixture. "
                    f"The AND source != 'SEED_BASELINE' filter is not active."
                )

            finally:
                await txn.rollback()
    finally:
        await pool.close()
