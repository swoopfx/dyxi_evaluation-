"""CLI utility to initialize or upgrade the normalized dyxi_ingest BigQuery schema.

What:
    Loads `BQ_PROJECT_ID`, `BQ_DATASET_ID`, `BQ_LOCATION`, and credentials from
    the root `.env` file (via `config.py`), renders `sql/bigquery_create_tables.sql`,
    and executes every DDL statement in parent-before-child order so BigQuery
    `PRIMARY KEY` and `FOREIGN KEY` (`NOT ENFORCED`) constraints register cleanly.

Why:
    Providing an idempotent, repeatable setup script eliminates manual copy-paste
    errors in BigQuery Console and safely applies additive migrations (such as the
    `is_deprecated` column) on existing datasets.

Usage:
    uv run python scripts/create_bq_tables.py --dry-run  # Preview rendered SQL
    uv run python scripts/create_bq_tables.py            # Create/update tables in BigQuery
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# Ensure both project root (`config.py`) and `src/` (`dyxi_ingest`) are importable
# when invoked directly via `python scripts/create_bq_tables.py`.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
for p in (str(PROJECT_ROOT), str(SRC_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from dyxi_ingest.bigquery_store import (  # noqa: E402
    BigQueryStoreError,
    ensure_bigquery_tables,
    render_create_tables_sql,
)


def main() -> int:
    """Parse CLI flags and either preview (`--dry-run`) or execute BigQuery DDL."""
    parser = argparse.ArgumentParser(
        description="Create normalized BigQuery tables for dyxi_ingest evaluations."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the rendered BigQuery SQL DDL without executing it.",
    )
    args = parser.parse_args()

    try:
        if args.dry_run:
            # Preview rendered SQL so operators can audit target project/dataset before running.
            print(render_create_tables_sql())
            return 0

        created_tables = ensure_bigquery_tables()
        print(f"Successfully ensured {len(created_tables)} BigQuery tables:")
        for table_fqn in created_tables:
            print(f"  - {table_fqn}")
        return 0
    except BigQueryStoreError as exc:
        print(f"BigQuery setup error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
