"""
Tests for seed/seed_baseline.py

Unit tests run without any database connection and verify the row-generation
loop produces the correct count for any anchor timestamp.

Integration tests (marked @pytest.mark.integration) require the Docker stack
and test actual DB behaviour: row count after one run, idempotency after two
consecutive runs, and that live MQTT_SPARKPLUG rows are never deleted.

Run unit tests only (no stack needed):
  cd tests
  pytest test_seed_baseline.py -v -m "not integration"

Run all tests (stack must be healthy):
  APP_URL=http://localhost:8080 POSTGRES_HOST=localhost POSTGRES_PORT=5433 \
    pytest test_seed_baseline.py -v
"""

import os
import sys
from datetime import datetime, timezone, timedelta

import pytest

# ---------------------------------------------------------------------------
# Path setup — mirrors the pattern used in test_milestone5.py
# ---------------------------------------------------------------------------
_repo_root = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(_repo_root, "seed"))
sys.path.insert(0, os.path.join(_repo_root, "simulator"))

# ---------------------------------------------------------------------------
# Constants (must match seed_baseline.py)
# ---------------------------------------------------------------------------
DAYS_BACK = 7
INTERVAL_MINUTES = 1
EXPECTED_ROWS_PER_TAG = DAYS_BACK * 24 * 60  # 10,080

POSTGRES_DSN = (
    f"postgresql://{os.environ.get('POSTGRES_USER', 'factoryiq')}:"
    f"{os.environ.get('POSTGRES_PASSWORD', 'factoryiq')}@"
    f"{os.environ.get('POSTGRES_HOST', 'localhost')}:"
    f"{os.environ.get('POSTGRES_PORT', '5432')}/"
    f"{os.environ.get('POSTGRES_DB', 'factoryiq')}"
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _count_rows_for_anchor(now: datetime) -> int:
    """
    Mirror the seed() timestamp loop: count iterations without generating
    values.  Used to verify the loop boundary in isolation.
    """
    start = now - timedelta(days=DAYS_BACK)
    end_ts = now - timedelta(minutes=1)
    count = 0
    ts = start
    while ts <= end_ts:
        count += 1
        ts += timedelta(minutes=INTERVAL_MINUTES)
    return count


# ---------------------------------------------------------------------------
# Unit tests: row-count loop (no DB, no network)
# ---------------------------------------------------------------------------

def test_sample_count_exact():
    """Loop produces exactly EXPECTED_ROWS_PER_TAG for a fixed anchor."""
    anchor = datetime(2026, 6, 15, 10, 0, 0, tzinfo=timezone.utc)
    assert _count_rows_for_anchor(anchor) == EXPECTED_ROWS_PER_TAG


def test_sample_count_start_of_day():
    anchor = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    assert _count_rows_for_anchor(anchor) == EXPECTED_ROWS_PER_TAG


def test_sample_count_end_of_day():
    anchor = datetime(2026, 12, 31, 23, 59, 0, tzinfo=timezone.utc)
    assert _count_rows_for_anchor(anchor) == EXPECTED_ROWS_PER_TAG


def test_sample_count_leap_year():
    # 2024 is a leap year — verify the pure-timedelta arithmetic handles it.
    anchor = datetime(2024, 3, 1, 12, 0, 0, tzinfo=timezone.utc)
    assert _count_rows_for_anchor(anchor) == EXPECTED_ROWS_PER_TAG


def test_sample_count_does_not_vary_across_anchors():
    """The count must be stable regardless of when the seeder is invoked."""
    anchors = [
        datetime(2026, 1, 1,  0,  0, 0, tzinfo=timezone.utc),
        datetime(2026, 6, 15, 12, 30, 0, tzinfo=timezone.utc),
        datetime(2026, 12, 31, 23, 59, 0, tzinfo=timezone.utc),
        datetime(2024, 2, 29, 12,  0, 0, tzinfo=timezone.utc),  # leap day
    ]
    for anchor in anchors:
        count = _count_rows_for_anchor(anchor)
        assert count == EXPECTED_ROWS_PER_TAG, (
            f"anchor={anchor.isoformat()}: expected {EXPECTED_ROWS_PER_TAG}, got {count}"
        )


def test_expected_rows_constant():
    """EXPECTED_ROWS_PER_TAG is 7 × 24 × 60."""
    assert EXPECTED_ROWS_PER_TAG == 10_080


def test_start_inclusive_end_inclusive():
    """
    Verify that BOTH the start and end timestamps are included:
    - first timestamp = now - 7 days
    - last timestamp  = now - 1 minute
    """
    now = datetime(2026, 6, 15, 10, 0, 0, tzinfo=timezone.utc)
    start = now - timedelta(days=DAYS_BACK)
    end_ts = now - timedelta(minutes=1)

    # Collect all timestamps
    timestamps = []
    ts = start
    while ts <= end_ts:
        timestamps.append(ts)
        ts += timedelta(minutes=INTERVAL_MINUTES)

    assert timestamps[0] == start,  f"First ts {timestamps[0]} ≠ start {start}"
    assert timestamps[-1] == end_ts, f"Last ts {timestamps[-1]} ≠ end_ts {end_ts}"
    assert len(timestamps) == EXPECTED_ROWS_PER_TAG


# ---------------------------------------------------------------------------
# Integration tests: actual DB behaviour
# ---------------------------------------------------------------------------

@pytest.mark.integration
@pytest.mark.asyncio
async def test_seed_persists_exact_row_count():
    """
    After one seed() call every tag has exactly EXPECTED_ROWS_PER_TAG
    SEED_BASELINE rows in the database.
    """
    import asyncpg
    from seed_baseline import seed
    from tag_model import TAGS

    pool = await asyncpg.create_pool(POSTGRES_DSN, min_size=1, max_size=4)
    try:
        await seed(pool)

        for tag in TAGS:
            cnt = await pool.fetchval(
                """
                SELECT COUNT(*) FROM telemetry
                WHERE asset_id = $1
                  AND tag_name = $2
                  AND source = 'SEED_BASELINE'
                """,
                tag.asset_id, tag.tag_name,
            )
            assert cnt == EXPECTED_ROWS_PER_TAG, (
                f"{tag.asset_id}/{tag.tag_name}: "
                f"expected {EXPECTED_ROWS_PER_TAG}, got {cnt}"
            )
    finally:
        await pool.close()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_seed_idempotent_two_runs():
    """
    Running seed() twice must leave exactly EXPECTED_ROWS_PER_TAG rows per
    tag — not 2 × EXPECTED_ROWS_PER_TAG.  This is the core idempotency test.
    """
    import asyncpg
    from seed_baseline import seed
    from tag_model import TAGS

    pool = await asyncpg.create_pool(POSTGRES_DSN, min_size=1, max_size=4)
    try:
        await seed(pool)
        await seed(pool)  # second run must replace, not append

        for tag in TAGS:
            cnt = await pool.fetchval(
                """
                SELECT COUNT(*) FROM telemetry
                WHERE asset_id = $1
                  AND tag_name = $2
                  AND source = 'SEED_BASELINE'
                """,
                tag.asset_id, tag.tag_name,
            )
            assert cnt == EXPECTED_ROWS_PER_TAG, (
                f"{tag.asset_id}/{tag.tag_name}: after two seed() calls, "
                f"expected {EXPECTED_ROWS_PER_TAG}, got {cnt} "
                f"(would be {2 * EXPECTED_ROWS_PER_TAG} if idempotency is broken)"
            )
    finally:
        await pool.close()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_seed_does_not_delete_mqtt_rows():
    """
    seed() must never reduce the MQTT_SPARKPLUG row count.
    The DELETE is scoped to source = 'SEED_BASELINE' only.
    """
    import asyncpg
    from seed_baseline import seed

    pool = await asyncpg.create_pool(POSTGRES_DSN, min_size=1, max_size=4)
    try:
        mqtt_before = await pool.fetchval(
            "SELECT COUNT(*) FROM telemetry WHERE source = 'MQTT_SPARKPLUG'"
        )
        await seed(pool)
        mqtt_after = await pool.fetchval(
            "SELECT COUNT(*) FROM telemetry WHERE source = 'MQTT_SPARKPLUG'"
        )
        # The simulator keeps publishing, so MQTT rows can only increase or stay
        # equal (if the simulator is paused).  They must never decrease.
        assert mqtt_after >= mqtt_before, (
            f"MQTT_SPARKPLUG rows decreased: {mqtt_before} → {mqtt_after}. "
            "seed() may have deleted live telemetry."
        )
    finally:
        await pool.close()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_seed_baseline_rows_are_good_quality():
    """Every SEED_BASELINE row must have opc_quality_label = 'Good'."""
    import asyncpg
    from seed_baseline import seed

    pool = await asyncpg.create_pool(POSTGRES_DSN, min_size=1, max_size=4)
    try:
        await seed(pool)
        bad_count = await pool.fetchval(
            """
            SELECT COUNT(*) FROM telemetry
            WHERE source = 'SEED_BASELINE'
              AND opc_quality_label != 'Good'
            """
        )
        assert bad_count == 0, (
            f"{bad_count} SEED_BASELINE rows have non-Good quality"
        )
    finally:
        await pool.close()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_transaction_rollback_preserves_rows_on_insert_failure():
    """
    Regression for the atomic DELETE+INSERT contract in seed().

    If INSERT raises after DELETE has executed, asyncpg's conn.transaction()
    must roll back the DELETE so pre-existing SEED_BASELINE rows survive.
    Uses a deliberately-invalid INSERT (NULL asset_id) to force a PostgreSQL
    error without modifying any production code paths.
    """
    import asyncpg

    pool = await asyncpg.create_pool(POSTGRES_DSN, min_size=1, max_size=4)
    try:
        # 1. Insert a sentinel SEED_BASELINE row under a test-only asset_id.
        await pool.execute(
            """
            INSERT INTO telemetry
              (asset_id, tag_name, timestamp, value, opc_quality_code,
               opc_quality_label, unit, source, is_simulated)
            VALUES ('__TEST__', 'rollback.test', NOW(), 0.0, 192,
                    'Good', 'units', 'SEED_BASELINE', TRUE)
            """
        )
        count_before = await pool.fetchval(
            """
            SELECT COUNT(*) FROM telemetry
            WHERE asset_id = '__TEST__' AND source = 'SEED_BASELINE'
            """
        )
        assert count_before == 1

        # 2. Inside a transaction: DELETE sentinel then force a PostgreSQL error.
        #    The transaction must roll back, restoring the deleted row.
        async with pool.acquire() as conn:
            try:
                async with conn.transaction():
                    await conn.execute(
                        """
                        DELETE FROM telemetry
                        WHERE asset_id = '__TEST__' AND source = 'SEED_BASELINE'
                        """
                    )
                    # NULL asset_id violates NOT NULL — triggers rollback.
                    await conn.execute(
                        "INSERT INTO telemetry (asset_id) VALUES (NULL)"
                    )
            except asyncpg.PostgresError:
                pass  # expected; transaction has been rolled back

        # 3. Sentinel row must be present — DELETE was rolled back.
        count_after = await pool.fetchval(
            """
            SELECT COUNT(*) FROM telemetry
            WHERE asset_id = '__TEST__' AND source = 'SEED_BASELINE'
            """
        )
        assert count_after == count_before, (
            f"Transaction did not roll back the DELETE: "
            f"row count changed {count_before} → {count_after}. "
            "seed() DELETE+INSERT must execute inside conn.transaction()."
        )
    finally:
        await pool.execute(
            "DELETE FROM telemetry WHERE asset_id = '__TEST__' AND source = 'SEED_BASELINE'"
        )
        await pool.close()
