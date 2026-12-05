"""Statistics snapshot job: tick() rebuilds resolved facts when the data source key moved.

A rebuild runs when `data_generation` (ingestion, enrichment, identity) differs from the newest
settled snapshot build. One REPEATABLE READ transaction builds; a separate transaction publishes
atomically (strictly newer only); the previous published snapshot stays readable until then.
Retention: current + 1 previous; older ones are retired, then deleted in batches.
Skipped in fixture mode (MUSIC_FIXTURE_MODE true, the default).
"""

import logging
import os


def _fixture_mode() -> bool:
    return os.environ.get("MUSIC_FIXTURE_MODE", "true").lower() in {"true", "1", "yes"}


def tick() -> str:
    if _fixture_mode():
        return "fixture-idle"
    from music_dashboard.infrastructure.persistence.database import create_db_engine
    from music_dashboard.infrastructure.persistence.repositories.stats_snapshot import (
        StatsSnapshotRepository,
    )

    engine = create_db_engine()
    try:
        return StatsSnapshotRepository(engine).tick()
    except Exception:
        # No exception text or SQL is logged; the old snapshot stays current. Retry next tick.
        logging.error("Stats snapshot tick failed; retry on next tick")
        return "error"
    finally:
        engine.dispose()
