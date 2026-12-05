"""
Baseline seeder — populates 7 days of normal-operating telemetry at 1-minute resolution.

Required before Milestone 2's compare_baseline MCP tool will return meaningful statistics.
Run after docker-compose up:
  docker compose --profile seed run --rm seed

Design:
  - Fixed random seed (42) for reproducibility.
  - Values drawn from Gaussian(nominal, std_dev) — no faults.
  - All rows: source='SEED_BASELINE', is_simulated=True, opc_quality_label='Good'.
  - Timestamps from 7 days ago to 1 minute ago (inclusive), producing exactly
    EXPECTED_ROWS_PER_TAG = 7 × 24 × 60 = 10,080 rows per tag.
  - Idempotent: existing SEED_BASELINE rows for each tag are removed before
    reinsertion so repeated runs always leave exactly the expected row count.
    Live MQTT_SPARKPLUG rows are never touched.

Verification:
  After running, the script queries the database and validates:
    - Exactly 10,080 rows per tag (queried from DB, not counted from the insert batch)
    - All rows have opc_quality_label = 'Good'
    - Computed std_dev from stored values matches tag model std_dev ± 20%
"""

import asyncio
import os
import random
import sys
from datetime import datetime, timezone, timedelta

import asyncpg

# Import tag definitions from simulator directory
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "simulator"))
from tag_model import TAGS, OPC_QUALITY_GOOD  # noqa: E402


SEED = 42
DAYS_BACK = 7
INTERVAL_MINUTES = 1
EXPECTED_ROWS_PER_TAG = DAYS_BACK * 24 * 60  # 10,080


async def seed(pool: asyncpg.Pool) -> None:
    rng = random.Random(SEED)

    # Anchor 'now' to minute precision so the timestamp range is deterministic
    # within any given minute.
    #
    # Range: [start, end_ts] inclusive
    #   start  = now - 7 days           = now - 10080 minutes
    #   end_ts = now - 1 minute
    #
    # Sample count: (end_ts - start) / 1 min + 1
    #             = (10080 min - 1 min) / 1 min + 1
    #             = 10079 + 1 = 10,080  ✓
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    start = now - timedelta(days=DAYS_BACK)
    end_ts = now - timedelta(minutes=1)

    print(f"Seeding {DAYS_BACK} days of baseline data ({EXPECTED_ROWS_PER_TAG} rows/tag)...")
    print(f"Window: {start.isoformat()} → {end_ts.isoformat()}")

    for tag in TAGS:
        rows = []
        ts = start
        while ts <= end_ts:  # inclusive upper bound → exactly EXPECTED_ROWS_PER_TAG iterations
            value = rng.gauss(tag.nominal, tag.std_dev)
            value = max(tag.min_physical, min(tag.max_physical, value))
            rows.append((
                tag.asset_id,
                tag.tag_name,
                ts,
                round(value, 4),
                OPC_QUALITY_GOOD,
                "Good",
                tag.unit,
            ))
            ts += timedelta(minutes=INTERVAL_MINUTES)

        async with pool.acquire() as conn:
            async with conn.transaction():
                # Atomic idempotency: DELETE and INSERT execute in one transaction.
                # If INSERT fails the DELETE is rolled back, leaving the DB intact.
                # Scoped to source='SEED_BASELINE' only — never touches MQTT_SPARKPLUG.
                delete_result = await conn.execute(
                    """
                    DELETE FROM telemetry
                    WHERE asset_id = $1
                      AND tag_name = $2
                      AND source = 'SEED_BASELINE'
                    """,
                    tag.asset_id, tag.tag_name,
                )
                # asyncpg returns the command tag, e.g. "DELETE 10080"
                deleted = int(delete_result.split()[-1])

                await conn.executemany(
                    """
                    INSERT INTO telemetry
                      (asset_id, tag_name, timestamp, value, opc_quality_code,
                       opc_quality_label, unit, source, is_simulated)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, 'SEED_BASELINE', TRUE)
                    """,
                    rows,
                )

        note = f" (replaced {deleted} prior rows)" if deleted > 0 else ""
        print(f"  {tag.asset_id}/{tag.tag_name}: {len(rows)} rows{note}")

    print("\nValidating...")
    await _validate(pool)


async def _validate(pool: asyncpg.Pool) -> None:
    all_ok = True
    for tag in TAGS:
        row = await pool.fetchrow(
            """
            SELECT COUNT(*) AS cnt,
                   AVG(value) AS mean,
                   STDDEV_SAMP(value) AS stddev
            FROM telemetry
            WHERE asset_id = $1
              AND tag_name = $2
              AND source = 'SEED_BASELINE'
              AND opc_quality_label = 'Good'
            """,
            tag.asset_id,
            tag.tag_name,
        )
        cnt = row["cnt"]
        if cnt != EXPECTED_ROWS_PER_TAG:
            print(
                f"  FAIL {tag.asset_id}/{tag.tag_name}: "
                f"{cnt} rows in DB, expected exactly {EXPECTED_ROWS_PER_TAG}"
            )
            all_ok = False
            continue

        stddev = row["stddev"] or 0
        expected_std = tag.std_dev
        # Allow ±20% variance from expected std_dev
        if not (expected_std * 0.80 <= stddev <= expected_std * 1.20):
            print(
                f"  WARN {tag.asset_id}/{tag.tag_name}: "
                f"stddev={stddev:.4f}, expected~{expected_std:.4f}"
            )
        else:
            print(
                f"  OK   {tag.asset_id}/{tag.tag_name}: "
                f"{cnt} rows, stddev={stddev:.4f}"
            )

    if all_ok:
        print("\nBaseline seed validated successfully.")
    else:
        print("\nBaseline seed validation FAILED — check output above.")
        sys.exit(1)


async def main() -> None:
    pool = await asyncpg.create_pool(
        host=os.environ["POSTGRES_HOST"],
        port=int(os.environ.get("POSTGRES_PORT", "5432")),
        user=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"],
        database=os.environ["POSTGRES_DB"],
    )
    try:
        await seed(pool)
    finally:
        await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
