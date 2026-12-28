"""Create the normalized dyxi_ingest BigQuery dataset and tables from .env configuration.

Usage:
    uv run python scripts/create_bq_tables.py            # Execute DDL against BigQuery
    uv run python scripts/create_bq_tables.py --dry-run  # Print rendered SQL without executing
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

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
