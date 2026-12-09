#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""幂等迁移：为 points_breakdown 表增加 event_id / sort_order / is_counting / exclusion_reason 列与复合索引。

变更：
- 新增列：event_id (INTEGER)、sort_order (INTEGER NOT NULL DEFAULT 0)、
         is_counting (INTEGER NOT NULL DEFAULT 1)、exclusion_reason (TEXT)
- 新增索引：idx_points_breakdown_snapshot_player(snapshot_id, player_id, sort_order)、
           idx_points_breakdown_event(event_id)

幂等：可重复执行；已迁移的列与索引自动跳过。运行前默认备份数据库。

用法：
    python scripts/db/upgrade_schema_points_breakdown.py
    python scripts/db/upgrade_schema_points_breakdown.py --db /path/to/ittf.db
    python scripts/db/upgrade_schema_points_breakdown.py --no-backup
"""

from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

if sys.platform == "win32":
    import io

    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")

sys.path.insert(0, str(Path(__file__).parent))
try:
    import config

    DEFAULT_DB_PATH = Path(config.DB_PATH)
except ImportError:
    DEFAULT_DB_PATH = Path(__file__).parent.parent.parent / "data" / "db" / "ittf.db"


REQUIRED_COLUMNS: list[tuple[str, str]] = [
    ("event_id", "INTEGER REFERENCES events(event_id)"),
    ("sort_order", "INTEGER NOT NULL DEFAULT 0"),
    ("is_counting", "INTEGER NOT NULL DEFAULT 1"),
    ("exclusion_reason", "TEXT"),
]

REQUIRED_INDEXES: list[str] = [
    """
    CREATE INDEX IF NOT EXISTS idx_points_breakdown_snapshot_player
        ON points_breakdown(snapshot_id, player_id, sort_order)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_points_breakdown_event
        ON points_breakdown(event_id)
    """,
]


def backup_database(db_path: Path) -> Path:
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = db_path.with_suffix(f"{db_path.suffix}.backup.{timestamp}")
    shutil.copy2(db_path, backup_path)
    return backup_path


def get_existing_columns(cursor: sqlite3.Cursor, table: str) -> set[str]:
    return {row[1] for row in cursor.execute(f"PRAGMA table_info({table})").fetchall()}


def migrate(conn: sqlite3.Connection) -> dict:
    cursor = conn.cursor()
    exists = cursor.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='points_breakdown'"
    ).fetchone()
    if not exists:
        raise RuntimeError("points_breakdown table does not exist; initialize database first.")

    existing = get_existing_columns(cursor, "points_breakdown")
    added_columns: list[str] = []
    for col_name, col_def in REQUIRED_COLUMNS:
        if col_name not in existing:
            cursor.execute(f"ALTER TABLE points_breakdown ADD COLUMN {col_name} {col_def}")
            added_columns.append(col_name)

    for idx_sql in REQUIRED_INDEXES:
        cursor.execute(idx_sql)

    conn.commit()
    return {
        "added_columns": added_columns,
        "already_up_to_date": len(added_columns) == 0,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Upgrade points_breakdown schema (idempotent).")
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH), help="Path to SQLite database")
    parser.add_argument("--no-backup", action="store_true", help="Skip pre-migration backup")
    args = parser.parse_args()

    db_path = Path(args.db)
    if not db_path.exists():
        print(f"[ERROR] Database not found: {db_path}")
        return 1

    if not args.no_backup:
        backup_path = backup_database(db_path)
        print(f"Backup created: {backup_path}")

    conn = sqlite3.connect(str(db_path))
    try:
        result = migrate(conn)
    finally:
        conn.close()

    if result["already_up_to_date"]:
        print("points_breakdown schema is already up to date (indexes ensured).")
    else:
        print(f"Added columns to points_breakdown: {', '.join(result['added_columns'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
