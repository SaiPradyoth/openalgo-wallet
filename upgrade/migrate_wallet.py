#!/usr/bin/env python3
"""
Migration: Wallet-capped auto-trading

Adds the four tables backing the wallet guard and /wallet:

- wallet                capital, wallet-wide caps, kill switch, mode, consent
- wallet_tier           risk-bucket sub-allocation (e.g. safe/medium/risky)
- wallet_ledger         every reservation, release and rejection - the audit trail
- wallet_daily_summary  one row per trading day, the nightly AI debrief

All four are new, so there is nothing to backfill and no existing value to
preserve. init_db() in database/wallet_db.py creates them too, but that only
helps an installation whose database is opened after this ships; this script
is what reaches a deployment that upgrades with `git pull`.

The DDL is taken from the ORM metadata rather than written out by hand, for
the same reason migrate_strategy_module.py gives: a hand-written CREATE TABLE
that drifts from the model is the worst kind of bug, because the app starts
and the query compiles while a column silently holds the wrong thing.

This migration is idempotent - safe to run multiple times.

Usage:
    cd upgrade
    uv run migrate_wallet.py           # Apply migration
    uv run migrate_wallet.py --status  # Check status without changing anything
"""

import argparse
import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

sys.path.insert(0, PROJECT_ROOT)
import _pragmas  # noqa: F401,E402
from sqlalchemy import create_engine, inspect
from sqlalchemy.pool import NullPool

TABLES = (
    "wallet",
    "wallet_tier",
    "wallet_ledger",
    "wallet_daily_summary",
)


def resolve_sqlite_path(db_url):
    """Make a relative sqlite:/// path absolute against the project root.

    See migrate_strategy_module.py's identical helper for why: the
    documented invocation is `cd upgrade && uv run migrate_wallet.py`, and a
    relative DATABASE_URL left as-is would resolve against upgrade/, not the
    project root the running app uses.
    """
    prefix = "sqlite:///"
    if not db_url.startswith(prefix):
        return db_url
    path = db_url[len(prefix) :]
    if os.path.isabs(path):
        return db_url
    return prefix + os.path.join(PROJECT_ROOT, path).replace("\\", "/")


def get_database_url():
    from dotenv import load_dotenv

    load_dotenv(os.path.join(PROJECT_ROOT, ".env"))
    return resolve_sqlite_path(os.getenv("DATABASE_URL", "sqlite:///db/openalgo.db"))


def load_metadata():
    from database.wallet_db import Base

    return Base.metadata


def missing_tables(engine):
    present = set(inspect(engine).get_table_names())
    return [t for t in TABLES if t not in present]


def status(engine):
    inspector = inspect(engine)
    present = set(inspector.get_table_names())

    print("\nWallet table status")
    print("-" * 46)
    for table in TABLES:
        if table in present:
            count = len(inspector.get_indexes(table))
            print(f"  {table:<26} present, {count} index(es)")
        else:
            print(f"  {table:<26} MISSING")
    print("-" * 46)

    absent = [t for t in TABLES if t not in present]
    if not absent:
        print("Up to date. Nothing to do.")
        return True

    print(f"Migration needed. Would create {len(absent)} table(s):")
    for table in absent:
        print(f"  {table}")
    return False


def apply(engine):
    """Create whatever is missing. Existing tables keep their rows."""
    absent = missing_tables(engine)
    if not absent:
        print("  All wallet tables already present.")
        return True

    metadata = load_metadata()
    # checkfirst=True is what makes this safe to re-run: a table that already
    # exists is skipped rather than raising, so a partially-applied migration
    # (interrupted midway) completes cleanly on the next run.
    metadata.create_all(bind=engine, checkfirst=True)

    still_missing = missing_tables(engine)
    if still_missing:
        print(f"  [FAIL] These tables were not created: {', '.join(still_missing)}")
        return False

    for table in absent:
        print(f"  [OK] Created {table}")
    return True


def main():
    parser = argparse.ArgumentParser(description="Wallet schema migration")
    parser.add_argument(
        "--status",
        action="store_true",
        help="Report what would change without changing anything",
    )
    args = parser.parse_args()

    db_url = get_database_url()
    shown = db_url if not db_url.startswith("sqlite") else "sqlite://..."
    print("\nWallet Migration")
    print("-" * 46)
    print(f"Database: {shown}")

    engine = create_engine(db_url, poolclass=NullPool)
    try:
        if args.status:
            status(engine)
            return 0

        print("\nApplying migration...")
        ok = apply(engine)
        print("-" * 46)
        if ok:
            print("Migration complete.")
            return 0
        print("Migration failed. See the messages above.")
        return 1
    finally:
        # A migration is a short-lived process, but disposing is what keeps
        # the SQLite file unlocked for the app that may be waiting on it.
        engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
