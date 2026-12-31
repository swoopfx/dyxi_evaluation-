"""CLI utility to initialize or upgrade the normalized PostgreSQL/MySQL dyxi_ingest schema.

What:
    Loads database settings (`DATABASE_URL` or `DB_DIALECT`, `DB_HOST`, `DB_PORT`,
    `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_INSTANCE_CONNECTION_NAME`) from the
    root `.env` file (or Cloud Run env + Secret Manager), and either prints the
    dialect-native DDL script (`--dry-run`) or creates/verifies all 11 normalized
    relational tables and indexes directly in PostgreSQL or MySQL.

Why:
    Provides an idempotent, repeatable setup CLI for both PostgreSQL and MySQL
    deployments (local TCP or Google Cloud SQL Unix sockets).

Usage:
    uv run python scripts/create_db_tables.py --dry-run                 # Preview SQL for configured dialect
    uv run python scripts/create_db_tables.py --dry-run --dialect mysql # Preview MySQL DDL
    uv run python scripts/create_db_tables.py                           # Create/update tables in active DB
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

from dyxi_ingest.database_store import (  # noqa: E402
    DatabaseStoreError,
    ensure_database_tables,
    get_create_tables_sql,
)


def main() -> int:
    """Parse CLI flags and either preview (`--dry-run`) or apply the relational DB schema."""
    parser = argparse.ArgumentParser(
        description="Create normalized PostgreSQL or MySQL tables for dyxi_ingest evaluations."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the SQL DDL script without executing it.",
    )
    parser.add_argument(
        "--dialect",
        choices=("postgresql", "mysql"),
        default=None,
        help="Dialect for --dry-run SQL preview (defaults to DB_DIALECT / DATABASE_URL).",
    )
    args = parser.parse_args()

    try:
        if args.dry_run:
            print(get_create_tables_sql(dialect=args.dialect))
            return 0

        ensured_tables = ensure_database_tables()
        print(f"Successfully ensured {len(ensured_tables)} relational database tables:")
        for table_name in ensured_tables:
            print(f"  - {table_name}")
        return 0
    except DatabaseStoreError as exc:
        print(f"Database setup error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
