#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
导入排名数据：ranking_snapshots / ranking_entries / points_breakdown
从 data/rankings/cn/*.json 导入
"""

from __future__ import annotations

import sqlite3
import sys
import json
import re
import argparse
from pathlib import Path

if sys.platform == 'win32':
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    import config
    PROJECT_ROOT = config.PROJECT_ROOT
    DB_PATH = config.DB_PATH
except ImportError:
    PROJECT_ROOT = Path(__file__).parent.parent.parent
    DB_PATH = PROJECT_ROOT / "scripts" / "db" / "ittf.db"

from _points_breakdown import (
    EventMatcher,
    classify_counting_breakdowns,
    resolve_category_name_zh,
    resolve_position_zh,
)
from upgrade_schema_points_breakdown import migrate as migrate_points_breakdown_schema


def _load_dict_event_map() -> dict[str, str]:
    dict_path = PROJECT_ROOT / "scripts" / "data" / "translation_dict_v2.json"
    if not dict_path.exists():
        return {}
    try:
        payload = json.loads(dict_path.read_text(encoding="utf-8"))
        entries = payload.get("entries") if isinstance(payload, dict) else {}
        if not isinstance(entries, dict):
            return {}
        out: dict[str, str] = {}
        for key, entry in entries.items():
            if isinstance(entry, dict) and "events" in (entry.get("categories") or []):
                orig = entry.get("original") or key
                zh = entry.get("translated")
                if orig and zh:
                    out[str(orig)] = str(zh)
        return out
    except Exception:
        return {}


def normalize_expires_date(date_str: str) -> str:
    """将 '2026-May-25' 格式转为 '2026-05-25'"""
    if not date_str:
        return None
    # 已经是 ISO 格式
    if re.match(r'^\d{4}-\d{2}-\d{2}$', date_str):
        return date_str
    # 转换月份
    months = {
        'Jan': '01', 'Feb': '02', 'Mar': '03', 'Apr': '04',
        'May': '05', 'Jun': '06', 'Jul': '07', 'Aug': '08',
        'Sep': '09', 'Oct': '10', 'Nov': '11', 'Dec': '12',
    }
    m = re.match(r'(\d{4})-(\w+)-(\d{1,2})', date_str)
    if m:
        year, month_str, day = m.groups()
        month = months.get(month_str, '01')
        return f"{year}-{month}-{int(day):02d}"
    return date_str


def ranking_date_to_month(ranking_date: str) -> str | None:
    """将 ranking_date 转为 YYYY-MM，用于维护 career_best_month。"""
    if not ranking_date:
        return None
    match = re.match(r'^(\d{4})-(\d{2})-\d{2}$', ranking_date)
    if match:
        return f"{match.group(1)}-{match.group(2)}"
    return None


def update_player_career_best(cursor, player_id: int, rank: int, ranking_date: str) -> bool:
    """仅在本周排名刷新历史最佳时更新 players 摘要字段。"""
    if rank is None:
        return False

    row = cursor.execute("""
        SELECT career_best_rank, career_best_month
        FROM players
        WHERE player_id = ?
    """, (player_id,)).fetchone()
    if row is None:
        return False

    current_best_rank, current_best_month = row
    should_update = current_best_rank is None or rank < current_best_rank
    if not should_update:
        return False

    new_best_month = ranking_date_to_month(ranking_date) or current_best_month
    cursor.execute("""
        UPDATE players
        SET career_best_rank = ?, career_best_month = ?
        WHERE player_id = ?
    """, (rank, new_best_month, player_id))
    return True


def resolve_ranking_files(rankings_dir: str, target_file: str | None = None) -> list[Path]:
    rankings_path = Path(rankings_dir)
    if target_file:
        file_path = Path(target_file)
        if not file_path.is_absolute():
            file_path = PROJECT_ROOT / file_path
        return [file_path]
    return sorted(rankings_path.glob("*.json"))


def cleanup_existing_snapshot(cursor, category: str, ranking_week: str) -> bool:
    """覆盖同周数据前，先清理旧 snapshot 及其明细。"""
    row = cursor.execute("""
        SELECT snapshot_id
        FROM ranking_snapshots
        WHERE category = ? AND ranking_week = ?
    """, (category, ranking_week)).fetchone()
    if row is None:
        return False

    snapshot_id = row[0]
    cursor.execute("DELETE FROM points_breakdown WHERE snapshot_id = ?", (snapshot_id,))
    cursor.execute("DELETE FROM ranking_entries WHERE snapshot_id = ?", (snapshot_id,))
    cursor.execute("DELETE FROM ranking_snapshots WHERE snapshot_id = ?", (snapshot_id,))
    return True


def import_rankings(db_path: str, rankings_dir: str, target_file: str | None = None, dry: bool = False) -> dict:
    result = {
        'snapshots': 0,
        'entries': 0,
        'breakdowns': 0,
        'breakdown_counting_mismatches': [],
        'career_best_updates': 0,
        'replaced_snapshots': 0,
        'unmatched_players': [],
        'unmatched_player_ids': [],
        'players_without_name_zh': [],
        'duplicate_players': [],
        'total_in_file': 0,
        'errors': [],
        'dry_run': dry,
    }

    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys = ON")
    if not dry:
        migrate_points_breakdown_schema(conn)
    cursor = conn.cursor()

    event_matcher = EventMatcher(conn, _load_dict_event_map())

    cursor.execute("SELECT player_id FROM players")
    valid_player_ids = {int(row[0]) for row in cursor.fetchall()}
    print(f"Player IDs: {len(valid_player_ids)} valid IDs")

    json_files = resolve_ranking_files(rankings_dir, target_file)

    for json_file in json_files:
        if not json_file.exists():
            result['errors'].append(f"Ranking file not found: {json_file}")
            continue
        try:
            with open(json_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except Exception as e:
            result['errors'].append(f"Failed to load {json_file.name}: {e}")
            continue

        category = data.get('category', '')
        ranking_week = data.get('ranking_week', '')
        ranking_date = data.get('ranking_date', '')
        scraped_at = data.get('scraped_at', '')
        total_players = data.get('total_players', 0)

        print(f"\nProcessing {json_file.name}")
        print(f"  Category: {category}, Week: {ranking_week}, Date: {ranking_date}")

        # 清理与插入仅在非 dry 模式下执行
        if not dry:
            try:
                if cleanup_existing_snapshot(cursor, category, ranking_week):
                    result['replaced_snapshots'] += 1
                    print("  Existing snapshot found, cleaned up old entries")
            except sqlite3.Error as e:
                result['errors'].append(f"Snapshot cleanup failed: {e}")
                continue

            # 1. 插入 ranking_snapshot
            try:
                cursor.execute("""
                    INSERT INTO ranking_snapshots
                    (category, ranking_week, ranking_date, total_players, scraped_at)
                    VALUES (?, ?, ?, ?, ?)
                """, (category, ranking_week, ranking_date, total_players, scraped_at))
                snapshot_id = cursor.lastrowid
                result['snapshots'] += 1
            except sqlite3.Error as e:
                result['errors'].append(f"Snapshot insert failed: {e}")
                continue
        else:
            snapshot_id = -1  # dry 模式下用占位符

        # 2. 分析所有条目（dry 模式也执行）
        rankings = data.get('rankings', [])
        result['total_in_file'] = len(rankings)
        entries_count = 0
        bd_count = 0
        best_updates_count = 0
        unmatched_in_file = set()
        seen_player_ids = set()
        duplicate_in_file = set()

        for r in rankings:
            name = r.get('name', '')
            country_code = r.get('country_code', '')
            name_zh = r.get('name_zh')

            # 检测无 name_zh 的条目
            if not name_zh:
                result['players_without_name_zh'].append({
                    'rank': r.get('rank'),
                    'name': name,
                    'country_code': country_code,
                })

            # 匹配 player_id：必须使用 JSON 中已有的有效 player_id
            player_id = None
            raw_id = r.get('player_id')
            if raw_id is not None:
                try:
                    pid = int(raw_id)
                    if pid in valid_player_ids:
                        player_id = pid
                    else:
                        result.setdefault('unmatched_player_ids', []).append({
                            'rank': r.get('rank'),
                            'name': name,
                            'country_code': country_code,
                            'json_player_id': pid,
                            'name_zh': name_zh,
                        })
                        continue  # JSON 中的 player_id 不在 DB 中，跳过
                except (ValueError, TypeError):
                    result['unmatched_player_ids'].append({
                        'rank': r.get('rank'),
                        'name': name,
                        'country_code': country_code,
                        'json_player_id': raw_id,
                        'name_zh': name_zh,
                    })
                    continue
            if player_id is None:
                result['unmatched_player_ids'].append({
                    'rank': r.get('rank'),
                    'name': name,
                    'country_code': country_code,
                    'json_player_id': raw_id,
                    'name_zh': name_zh,
                })
                continue  # 跳过无有效 player_id 的球员

            # 检测重复 player_id
            if player_id in seen_player_ids:
                if player_id not in duplicate_in_file:
                    duplicate_in_file.add(player_id)
                result['duplicate_players'].append({
                    'rank': r.get('rank'),
                    'name': name,
                    'country_code': country_code,
                    'name_zh': name_zh,
                    'player_id': player_id,
                })
                if not dry:
                    cursor.execute(
                        "DELETE FROM points_breakdown WHERE snapshot_id=? AND player_id=?",
                        (snapshot_id, player_id),
                    )
            seen_player_ids.add(player_id)

            if dry:
                entries_count += 1
                continue  # dry 模式跳过 DB 写入

            rank = r.get('rank')
            points = r.get('points', 0)
            rank_change = r.get('rank_change', 0)

            # 插入 ranking_entry
            try:
                cursor.execute("""
                    INSERT OR REPLACE INTO ranking_entries
                    (snapshot_id, player_id, rank, points, rank_change)
                    VALUES (?, ?, ?, ?, ?)
                """, (snapshot_id, player_id, rank, points, rank_change))
                entries_count += 1
                if update_player_career_best(cursor, player_id, rank, ranking_date):
                    best_updates_count += 1
            except sqlite3.Error as e:
                result['errors'].append(f"Entry {name}: {e}")
                continue

            # 插入 points_breakdown
            breakdowns = r.get('points_breakdown', []) or []
            classified, matches_total = classify_counting_breakdowns(breakdowns, total_points=points)
            if not matches_total:
                calc_pts = sum(int(breakdowns[i].get('points') or 0) for i, (c, _) in enumerate(classified) if c == 1)
                result['breakdown_counting_mismatches'].append({
                    'rank': rank,
                    'name': name,
                    'player_id': player_id,
                    'actual_points': points,
                    'calculated_points': calc_pts,
                })

            for idx, pb in enumerate(breakdowns, start=1):
                expires_on = normalize_expires_date(pb.get('expires_on'))
                # 优先使用中文版到期日（已经是 ISO 格式）
                if pb.get('expires_on_zh'):
                    expires_on = pb['expires_on_zh']

                is_counting, exclusion_reason = classified[idx - 1]
                event_name = pb.get('event', '')
                event_id, event_name_zh = event_matcher.resolve(
                    event_name,
                    existing_event_id=pb.get('event_id'),
                    existing_event_name_zh=pb.get('event_zh'),
                )
                category_name_zh = resolve_category_name_zh(pb.get('category'), pb.get('category_zh'))
                position_zh = resolve_position_zh(pb.get('position'), pb.get('position_zh'))

                try:
                    cursor.execute("""
                        INSERT INTO points_breakdown
                        (snapshot_id, player_id, event_id, event_name, event_name_zh,
                         event_type_code, category_name_zh,
                         position, position_zh, points, expires_on,
                         sort_order, is_counting, exclusion_reason)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        snapshot_id,
                        player_id,
                        event_id,
                        event_name,
                        event_name_zh,
                        pb.get('category'),
                        category_name_zh,
                        pb.get('position'),
                        position_zh,
                        pb.get('points', 0),
                        expires_on,
                        idx,
                        is_counting,
                        exclusion_reason,
                    ))
                    bd_count += 1
                except sqlite3.Error as e:
                    result['errors'].append(f"Breakdown {name}/{pb.get('event')}: {e}")

        result['entries'] += entries_count
        result['breakdowns'] += bd_count
        result['career_best_updates'] += best_updates_count

        unique_count = len(seen_player_ids)
        print(f"  Entries: {entries_count}/{len(rankings)} (unique: {unique_count})")
        print(f"  Breakdowns: {bd_count}")
        print(f"  Career best updates: {best_updates_count}")
        if unmatched_in_file:
            print(f"  Unmatched players: {len(unmatched_in_file)}")
        if duplicate_in_file:
            print(f"  Duplicate player_ids: {len(duplicate_in_file)}")

    if not dry:
        conn.commit()
    conn.close()
    return result


def verify_rankings(db_path: str):
    conn = sqlite3.connect(str(db_path))
    cursor = conn.cursor()

    cursor.execute("SELECT COUNT(*) FROM ranking_snapshots")
    snapshots = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM ranking_entries")
    entries = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM points_breakdown")
    breakdowns = cursor.fetchone()[0]

    cursor.execute("""
        SELECT rs.ranking_week, rs.ranking_date, COUNT(re.entry_id) as player_count
        FROM ranking_snapshots rs
        LEFT JOIN ranking_entries re ON rs.snapshot_id = re.snapshot_id
        GROUP BY rs.snapshot_id
    """)
    snapshot_details = cursor.fetchall()

    print(f"\nVerification:")
    print(f"  Snapshots:   {snapshots}")
    print(f"  Entries:     {entries}")
    print(f"  Breakdowns:  {breakdowns}")
    print(f"  Avg breakdowns per player: {breakdowns/entries:.1f}" if entries else "")
    for week, date, count in snapshot_details:
        print(f"  Snapshot: {week} ({date}) -> {count} players")

    conn.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="Import ranking snapshots into SQLite.")
    parser.add_argument(
        "--file",
        help="指定要导入的 JSON 文件；可用相对项目根目录或绝对路径",
    )
    parser.add_argument(
        "--dry", "--dry-run",
        action="store_true",
        help="Dry run 模式：不实际写入数据库，只输出分析结果",
    )
    args = parser.parse_args()

    rankings_dir = PROJECT_ROOT / "data" / "rankings" / "cn"

    print("=" * 70)
    print("Import Rankings")
    print("=" * 70)
    print(f"Database:     {DB_PATH}")
    print(f"Rankings dir: {rankings_dir}")
    if args.dry:
        print(f"Mode:         DRY RUN (不修改数据库)")
    print("=" * 70 + "\n")

    if not Path(DB_PATH).exists():
        print(f"[ERROR] Database not found: {DB_PATH}")
        sys.exit(1)

    result = import_rankings(str(DB_PATH), str(rankings_dir), args.file, dry=args.dry)

    print(f"\n{'='*70}")
    print("Results:")
    print(f"  Snapshots:   {result['snapshots']}")
    print(f"  Entries:     {result['entries']}")
    print(f"  Breakdowns:  {result['breakdowns']}")
    print(f"  Career best updates: {result['career_best_updates']}")
    print(f"  Replaced snapshots: {result['replaced_snapshots']}")

    print(f"\n{'='*70}")
    label = "DRY RUN — " if result['dry_run'] else ""
    print(f"{label}DATA INTEGRITY REPORT — 需人工修补的问题")
    print(f"{'='*70}")
    total_issues = 0

    # 1. 无 name_zh 的条目
    if result['players_without_name_zh']:
        print(f"\n  1. 缺少中文名 (name_zh) 的条目：{len(result['players_without_name_zh'])} 条")
        print(f"     {'Rank':>5}  {'Name':30s} {'Country'}")
        print(f"     {'-'*48}")
        for p in result['players_without_name_zh']:
            print(f"     #{p['rank']:>4d}  {p['name']:30s} {p['country_code']}")
            total_issues += 1
        print(f"     → 需要补充中文名翻译后重新导入")

    # 2. 不在 players 表的条目
    if result['unmatched_players']:
        print(f"\n  2. 不在 players 表中的条目（无法匹配）：{len(result['unmatched_players'])} 条")
        print(f"     {'Rank':>5}  {'Name':30s} {'Country'} {'name_zh'}")
        print(f"     {'-'*60}")
        for p in result['unmatched_players']:
            zh = p.get('name_zh') or '(无)'
            print(f"     #{p['rank']:>4d}  {p['name']:30s} {p['country_code']:7s} {zh}")
            total_issues += 1
        print(f"     → 需要先将这些选手导入 players 表，再重新导入排名")

    # 3. JSON 中的 player_id 不在 DB players 表
    if result.get('unmatched_player_ids'):
        print(f"\n  3. JSON 中的 player_id 不在 players 表：{len(result['unmatched_player_ids'])} 条")
        print(f"     {'Rank':>5}  {'Name':30s} {'Country'} {'json_player_id':>14s} {'name_zh'}")
        print(f"     {'-'*70}")
        for p in result['unmatched_player_ids']:
            zh = p.get('name_zh') or '(无)'
            json_player_id = str(p.get('json_player_id') or '(missing)')
            print(f"     #{p['rank']:>4d}  {p['name']:30s} {p['country_code']:7s} {json_player_id:>14s} {zh}")
            total_issues += 1
        print(f"     → 需要先将这些选手导入 players 表，再重新导入排名")

    # 4. 重复的 player_id
    if result['duplicate_players']:
        print(f"\n  4. 重复 player_id 的条目（同一选手多次出现）：{len(result['duplicate_players'])} 条")
        print(f"     {'Rank':>5}  {'Name':30s} {'Country'} {'player_id':>10s} {'name_zh'}")
        print(f"     {'-'*65}")
        for p in result['duplicate_players']:
            zh = p.get('name_zh') or '(无)'
            print(f"     #{p['rank']:>4d}  {p['name']:30s} {p['country_code']:7s} {p['player_id']:>10d} {zh}")
            total_issues += 1
        print(f"     → 需要确认是否应该去重，或修正排名数据后重新导入")

    # 汇总
    need_reimport = bool(result['unmatched_players'] or result.get('unmatched_player_ids') or result['duplicate_players'])
    print(f"\n{'='*70}")
    print(f"  汇总: JSON 中共 {result['total_in_file']} 条排名")
    if result['dry_run']:
        print(f"        可匹配插入 {result['entries']} 条")
    else:
        print(f"        实际插入 {result['entries']} 条（含重复覆盖）")
    print(f"        待修补问题 {total_issues} 条")
    if result['dry_run']:
        print(f"  [DRY RUN] 未修改数据库。以上为预览结果。")
        if need_reimport:
            print(f"  修复后去掉 --dry 运行即可导入")
    else:
        if need_reimport:
            print(f"  [需要重新导入] 请修复上述问题后重新运行导入：--file <文件名>")
            print(f"     导入会自动清理旧 snapshot 并重新插入")
        else:
            print(f"  ✓  无需修补，数据完整")
    print(f"{'='*70}")

    if result['errors']:
        print(f"\n  Errors ({len(result['errors'])}):")
        for e in result['errors'][:10]:
            print(f"    - {e}")

    if not result['dry_run']:
        verify_rankings(str(DB_PATH))

    sys.exit(0 if not result['errors'] else 1)
