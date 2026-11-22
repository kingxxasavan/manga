"""Versioned schema changes for anexis.db.

`PRAGMA user_version` holds the version a database is at. Each migration runs
once, in order, inside one transaction: it either lands whole or not at all.
Before a database that already holds the owner's data is upgraded, a full copy
is written next to it (the last few are kept), so a bad migration can never
cost the owner their memory.

Version 1 is the schema Anexis had before migrations existed (store.SCHEMA and
the sync columns). Those are still created the old way on every start, so a
database from any earlier version arrives here at version 0 with that schema
in place, and version 1 only records it.

To change the schema: add a function and append it to MIGRATIONS. Never edit
one that has shipped.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from pathlib import Path

KEEP_BACKUPS = 3


def _columns(db: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in db.execute(f"PRAGMA table_info({table})")}


def _v1_baseline(db: sqlite3.Connection) -> None:
    """The schema from before migrations. Already created by store.SCHEMA."""


def _v2_tasks_usage_audit_provenance(db: sqlite3.Connection) -> None:
    statements = [
        # Work the agent does, kept so it survives a restart and can be resumed
        # without redoing finished steps (core/tasks.py).
        """CREATE TABLE IF NOT EXISTS tasks (
          id TEXT PRIMARY KEY,
          session_id TEXT,
          objective TEXT NOT NULL,
          kind TEXT NOT NULL DEFAULT 'turn',
          status TEXT NOT NULL,
          created_at REAL NOT NULL,
          updated_at REAL NOT NULL,
          finished_at REAL,
          steps_done INTEGER NOT NULL DEFAULT 0,
          result TEXT NOT NULL DEFAULT '',
          error TEXT NOT NULL DEFAULT '',
          checkpoint TEXT,
          meta TEXT NOT NULL DEFAULT '{}'
        )""",
        "CREATE INDEX IF NOT EXISTS tasks_status ON tasks (status, updated_at)",
        """CREATE TABLE IF NOT EXISTS task_steps (
          id INTEGER PRIMARY KEY,
          task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
          n INTEGER NOT NULL,
          kind TEXT NOT NULL,
          name TEXT NOT NULL,
          args TEXT NOT NULL DEFAULT '{}',
          status TEXT NOT NULL,
          output TEXT NOT NULL DEFAULT '',
          started_at REAL NOT NULL,
          finished_at REAL,
          ms REAL
        )""",
        "CREATE INDEX IF NOT EXISTS task_steps_task ON task_steps (task_id, n)",
        # Every model call: who answered, how many tokens, how long, did it fail.
        """CREATE TABLE IF NOT EXISTS model_usage (
          id INTEGER PRIMARY KEY,
          at REAL NOT NULL,
          provider TEXT NOT NULL,
          model TEXT NOT NULL,
          role TEXT NOT NULL,
          call TEXT NOT NULL,
          ok INTEGER NOT NULL,
          input_tokens INTEGER NOT NULL DEFAULT 0,
          output_tokens INTEGER NOT NULL DEFAULT 0,
          reasoning_tokens INTEGER NOT NULL DEFAULT 0,
          cached_tokens INTEGER NOT NULL DEFAULT 0,
          ms REAL NOT NULL DEFAULT 0,
          retries INTEGER NOT NULL DEFAULT 0,
          items INTEGER NOT NULL DEFAULT 0,
          error_kind TEXT NOT NULL DEFAULT ''
        )""",
        "CREATE INDEX IF NOT EXISTS model_usage_at ON model_usage (at)",
        # Every tool decision and how it ended, kept for good (security/audit.py).
        """CREATE TABLE IF NOT EXISTS audit_log (
          id INTEGER PRIMARY KEY,
          at REAL NOT NULL,
          session_id TEXT,
          task_id TEXT,
          tool TEXT NOT NULL,
          args TEXT NOT NULL DEFAULT '{}',
          risk TEXT NOT NULL DEFAULT '',
          verdict TEXT NOT NULL,
          reason TEXT NOT NULL DEFAULT '',
          outcome TEXT NOT NULL,
          ms REAL,
          preview TEXT NOT NULL DEFAULT ''
        )""",
        "CREATE INDEX IF NOT EXISTS audit_at ON audit_log (at)",
    ]
    for sql in statements:
        db.execute(sql)
    # Where a memory came from: which conversation and message, and how.
    if "origin" not in _columns(db, "memories"):
        db.execute("ALTER TABLE memories ADD COLUMN origin TEXT")


MIGRATIONS: list[tuple[int, str, Callable[[sqlite3.Connection], None]]] = [
    (1, "baseline schema", _v1_baseline),
    (2, "tasks, model usage, audit log, memory provenance", _v2_tasks_usage_audit_provenance),
]
LATEST = MIGRATIONS[-1][0]


def version(db: sqlite3.Connection) -> int:
    return int(db.execute("PRAGMA user_version").fetchone()[0])


def _holds_data(db: sqlite3.Connection) -> bool:
    for table in ("memories", "messages", "items"):
        try:
            if db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                return True
        except sqlite3.OperationalError:
            continue
    return False


def backup(db: sqlite3.Connection, path: Path, label: str) -> Path:
    """A consistent copy of the live database, taken through SQLite itself
    (safe with WAL), next to it. Only the newest KEEP_BACKUPS are kept."""
    target = path.with_name(f"{path.name}.{label}-{time.strftime('%Y%m%d-%H%M%S')}.bak")
    copy = sqlite3.connect(target)
    try:
        db.backup(copy)
    finally:
        copy.close()
    old = sorted(path.parent.glob(f"{path.name}.pre-v*.bak"), key=lambda p: p.stat().st_mtime)
    for stale in old[:-KEEP_BACKUPS]:
        stale.unlink(missing_ok=True)
    return target


def migrate(db: sqlite3.Connection, path: Path | None = None, upto: int | None = None) -> dict:
    """Brings the database up to date. Returns what was done."""
    current = version(db)
    target = LATEST if upto is None else upto
    pending = [m for m in MIGRATIONS if current < m[0] <= target]
    report: dict = {"from": current, "to": current, "applied": [], "backup": ""}
    if not pending:
        return report
    db.commit()
    if path is not None and path.is_file() and _holds_data(db) and any(n > 1 for n, _, _ in pending):
        report["backup"] = str(backup(db, path, f"pre-v{pending[-1][0]}"))
    for number, title, step in pending:
        db.execute("BEGIN")
        try:
            step(db)
            db.execute(f"PRAGMA user_version={int(number)}")
            db.commit()
        except Exception:
            db.rollback()
            raise
        report["applied"].append(f"{number}: {title}")
        report["to"] = number
    return report
