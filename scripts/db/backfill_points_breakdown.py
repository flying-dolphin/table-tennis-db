#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""回填 points_breakdown 历史快照字段：sort_order / is_counting / exclusion_reason / event_id / event_name_zh / category_name_zh / position_zh。

用法：
    python scripts/db/backfill_points_breakdown.py --dry-run
    python scripts/db/backfill_points_breakdown.py
    python scripts/db/backfill_points_breakdown.py --snapshot-id 39
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

if sys.platform == "win32":
    import io

    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")

DB_SCRIPTS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = DB_SCRIPTS_DIR.parent.parent
sys.path.insert(0, str(DB_SCRIPTS_DIR))

try:
    import config

    DEFAULT_DB_PATH = Path(config.DB_PATH)
except ImportError:
    DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "db" / "ittf.db"

DEFAULT_DICT_PATH = PROJECT_ROOT / "scripts" / "data" / "translation_dict_v2.json"

from _points_breakdown import (
    EventMatcher,
    classify_counting_breakdowns,
    resolve_category_name_zh,
    resolve_position_zh,
)
from upgrade_schema_points_breakdown import migrate


def load_dict_event_map(dict_path: Path) -> dict[str, str]:
    if not dict_path.exists():
        return {}
    payload = json.loads(dict_path.read_text(encoding="utf-8"))
    entries = payload.get("entries") if isinstance(payload, dict) else {}
    if not isinstance(entries, dict):
        return {}
    result: dict[str, str] = {}
    for key, entry in entries.items():
        if not isinstance(entry, dict):
            continue
        cats = entry.get("categories") or []
        if "events" in cats:
            orig = entry.get("original") or key
            zh = entry.get("translated")
            if orig and zh:
                result[str(orig)] = str(zh)
    return result


def backfill_points_breakdown(
    db_path: Path | str,
    dict_path: Path | str = DEFAULT_DICT_PATH,
    snapshot_id: int | None = None,
    dry_run: bool = False,
) -> dict:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys = ON")

    if not dry_run:
        migrate(conn)

    dict_events = load_dict_event_map(Path(dict_path))
    matcher = EventMatcher(conn, dict_events)
    cur = conn.cursor()

    if snapshot_id is not None:
        snapshots = cur.execute(
            "SELECT snapshot_id, ranking_week FROM ranking_snapshots WHERE snapshot_id = ? ORDER BY snapshot_id",
            (snapshot_id,),
        ).fetchall()
    else:
        snapshots = cur.execute(
            "SELECT snapshot_id, ranking_week FROM ranking_snapshots ORDER BY snapshot_id"
        ).fetchall()

    summary = {
        "snapshots_processed": 0,
        "players_processed": 0,
        "players_exact_match": 0,
        "players_mismatch": 0,
        "rows_updated": 0,
        "rows_with_event_id": 0,
        "rows_with_event_name_zh": 0,
        "rows_total": 0,
        "sample_mismatches": [],
        "dry_run": dry_run,
    }

    for snap_id, week in snapshots:
        summary["snapshots_processed"] += 1
        entries = cur.execute(
            """
            SELECT re.player_id, re.rank, re.points, p.name
            FROM ranking_entries re
            JOIN players p ON p.player_id = re.player_id
            WHERE re.snapshot_id = ?
            ORDER BY re.rank, re.player_id
            """,
            (snap_id,),
        ).fetchall()

        snap_matched = 0
        snap_total = len(entries)
        updates: list[tuple] = []

        for player_id, rank, total_points, player_name in entries:
            summary["players_processed"] += 1
            rows = cur.execute(
                """
                SELECT breakdown_id, event_id, event_name, event_name_zh,
                       event_type_code, category_name_zh, position, position_zh, points
                FROM points_breakdown
                WHERE snapshot_id = ? AND player_id = ?
                ORDER BY breakdown_id ASC
                """,
                (snap_id, player_id),
            ).fetchall()

            items = [
                {
                    "breakdown_id": r[0],
                    "event_id": r[1],
                    "event_name": r[2],
                    "event_name_zh": r[3],
                    "event_type_code": r[4],
                    "category_name_zh": r[5],
                    "position": r[6],
                    "position_zh": r[7],
                    "points": r[8],
                }
                for r in rows
            ]
            classified, matches = classify_counting_breakdowns(items, total_points=total_points)
            if matches:
                summary["players_exact_match"] += 1
                snap_matched += 1
            else:
                summary["players_mismatch"] += 1
                if len(summary["sample_mismatches"]) < 20:
                    calc_pts = sum(items[i]["points"] for i, (c, _) in enumerate(classified) if c == 1)
                    summary["sample_mismatches"].append(
                        {
                            "snapshot_id": snap_id,
                            "week": week,
                            "rank": rank,
                            "player": player_name,
                            "actual": total_points,
                            "calculated": calc_pts,
                        }
                    )

            for idx, item in enumerate(items, start=1):
                is_counting, exclusion_reason = classified[idx - 1]
                event_id, event_name_zh = matcher.resolve(
                    item["event_name"],
                    existing_event_id=item["event_id"],
                    existing_event_name_zh=item["event_name_zh"],
                )
                category_name_zh = resolve_category_name_zh(
                    item["event_type_code"], item["category_name_zh"]
                )
                position_zh = resolve_position_zh(item["position"], item["position_zh"])

                summary["rows_total"] += 1
                if event_id is not None:
                    summary["rows_with_event_id"] += 1
                if event_name_zh:
                    summary["rows_with_event_name_zh"] += 1

                updates.append(
                    (
                        idx,
                        is_counting,
                        exclusion_reason,
                        event_id,
                        event_name_zh,
                        category_name_zh,
                        position_zh,
                        item["breakdown_id"],
                    )
                )

        if not dry_run and updates:
            cur.executemany(
                """
                UPDATE points_breakdown
                SET sort_order = ?,
                    is_counting = ?,
                    exclusion_reason = ?,
                    event_id = ?,
                    event_name_zh = ?,
                    category_name_zh = ?,
                    position_zh = ?
                WHERE breakdown_id = ?
                """,
                updates,
            )
            summary["rows_updated"] += len(updates)

        pct = (snap_matched / snap_total * 100.0) if snap_total else 100.0
        print(f"Snapshot {snap_id:2d} ({week}): {snap_matched}/{snap_total} ({pct:.2f}%) exact match, {len(updates)} rows")

    if not dry_run:
        conn.commit()
    conn.close()
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Backfill points_breakdown counting flags and event links.")
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH), help="Path to SQLite database")
    parser.add_argument("--dict-path", default=str(DEFAULT_DICT_PATH), help="Path to translation_dict_v2.json")
    parser.add_argument("--snapshot-id", type=int, default=None, help="Only backfill a specific snapshot_id")
    parser.add_argument("--dry-run", action="store_true", help="Analyze without modifying database")
    args = parser.parse_args()

    result = backfill_points_breakdown(
        db_path=args.db,
        dict_path=args.dict_path,
        snapshot_id=args.snapshot_id,
        dry_run=args.dry_run,
    )
    print("\nSummary:")
    print(f"  Snapshots:          {result['snapshots_processed']}")
    print(f"  Players exact/all:  {result['players_exact_match']}/{result['players_processed']}")
    print(f"  Rows total:         {result['rows_total']}")
    if result["rows_total"]:
        print(f"  Rows w/ event_id:   {result['rows_with_event_id']} ({result['rows_with_event_id']/result['rows_total']*100:.1f}%)")
        print(f"  Rows w/ name_zh:    {result['rows_with_event_name_zh']} ({result['rows_with_event_name_zh']/result['rows_total']*100:.1f}%)")
    if not result["dry_run"]:
        print(f"  Rows updated:       {result['rows_updated']}")
    else:
        print("  [DRY RUN] No changes written.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
