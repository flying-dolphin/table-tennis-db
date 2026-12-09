#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for points_breakdown schema migration, rules engine, and event matcher."""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

DB_SCRIPTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = DB_SCRIPTS_DIR.parent
PROJECT_ROOT = SCRIPTS_DIR.parent
sys.path.insert(0, str(DB_SCRIPTS_DIR))
sys.path.insert(0, str(SCRIPTS_DIR))

from _points_breakdown import (
    EventMatcher,
    classify_counting_breakdowns,
    normalize_event_name,
    resolve_category_name_zh,
    resolve_position_zh,
)
from import_rankings import import_rankings
from scrape_rankings import _extract_event_id_from_url, _parse_breakdown_row
from translate_rankings import translate_rankings
from upgrade_schema_points_breakdown import get_existing_columns, migrate


class PointsBreakdownRulesTests(unittest.TestCase):
    def test_wang_manyu_continental_cap_excludes_second_continental_event(self) -> None:
        items = [
            {"event_name": "Europe Smash - Sweden 2026", "event_type_code": "GS", "position": "W", "points": 2000},
            {"event_name": "China Smash 2026", "event_type_code": "GS", "position": "W", "points": 2000},
            {"event_name": "WTT Finals Hong Kong 2025", "event_type_code": "CF", "position": "W", "points": 1500},
            {"event_name": "Singapore Smash 2026", "event_type_code": "GS", "position": "F", "points": 1400},
            {"event_name": "World Cup Macao 2026", "event_type_code": "WC", "position": "F", "points": 1050},
            {"event_name": "Asian Games Aichi-Nagoya 2026", "event_type_code": "CG", "position": "W", "points": 500},
            {"event_name": "WTTC Team London 2026", "event_type_code": "WTTC", "position": "W-21%", "points": 417},
            {"event_name": "ITTF-ATTU Asian Cup Haikou 2026", "event_type_code": "CCUP", "position": "F", "points": 350},
            {"event_name": "WTT Champions Doha 2026", "event_type_code": "CS", "position": "QF", "points": 300},
            {"event_name": "WTT Champions Montpellier 2026", "event_type_code": "CS", "position": "R16", "points": 140},
        ]
        classified, matches = classify_counting_breakdowns(items, total_points=9167)
        self.assertTrue(matches)
        self.assertEqual(classified[5], (1, None))  # Asian Games counts
        self.assertEqual(classified[7], (0, "continental_limit"))  # Asian Cup excluded
        self.assertEqual(classified[8], (1, None))  # Champions Doha enters
        self.assertEqual(classified[9], (0, "over_limit_8"))
        self.assertEqual(sum(items[i]["points"] for i, (c, _) in enumerate(classified) if c == 1), 9167)

    def test_zpp_occupies_counting_slot_ahead_of_higher_point_ninth_event(self) -> None:
        items = [
            {"event_name": f"Event {i}", "event_type_code": "FEE", "position": "W", "points": 100 - i}
            for i in range(7)
        ] + [
            {"event_name": "WTT Feeder Berlin 2026", "event_type_code": "FEE", "position": "ZPP", "points": 0},
            {"event_name": "WTT Feeder Düsseldorf 2026", "event_type_code": "FEE", "position": "SF", "points": 60},
        ]
        expected_total = sum(100 - i for i in range(7))
        classified, matches = classify_counting_breakdowns(items, total_points=expected_total)
        self.assertTrue(matches)
        self.assertEqual(classified[7], (1, None))  # ZPP counts
        self.assertEqual(classified[8], (0, "over_limit_8"))  # 60 pts bumped out

    def test_u21cc_is_not_counted_against_u19_youth_four_limit(self) -> None:
        items = [
            {"event_name": "WTT Feeder Varazdin 2026", "event_type_code": "FEE", "position": "QF", "points": 48},
            {"event_name": "ETTU European U21 Championships 2026", "event_type_code": "U21CC", "position": "W", "points": 20},
            {"event_name": "WTT Youth Star Contender Tunis 2026", "event_type_code": "YSC", "position": "SF", "points": 12},
            {"event_name": "WTT Youth Star Contender Metz 2026", "event_type_code": "YSC", "position": "SF", "points": 12},
            {"event_name": "WTT Feeder Istanbul 2026", "event_type_code": "FEE", "position": "R32", "points": 10},
            {"event_name": "WTT Youth Contender Panagyurishte 2026", "event_type_code": "YC", "position": "F", "points": 7},
            {"event_name": "WTT Youth Contender Linz 2026", "event_type_code": "YC", "position": "SF", "points": 5},
            {"event_name": "ITTF World Youth Championships 2026", "event_type_code": "WYC", "position": "R16", "points": 4},
        ]
        classified, matches = classify_counting_breakdowns(items, total_points=114)
        self.assertTrue(matches)
        self.assertEqual(classified[1], (1, None))  # U21CC counts
        self.assertEqual(classified[7], (0, "youth_limit"))  # 5th U19 youth excluded

    def test_fisu_world_university_games_exempt_from_continental_cap(self) -> None:
        items = [
            {"event_name": "FISU World University Games Rhine-Ruhr 2025", "event_type_code": "MSG", "position": "SF", "points": 35},
            {"event_name": "ITTF-ATTU Asian Team Championships 2025", "event_type_code": "CC", "position": "QF-50%", "points": 23},
        ]
        classified, matches = classify_counting_breakdowns(items, total_points=58)
        self.assertTrue(matches)
        self.assertEqual(classified, [(1, None), (1, None)])

    def test_explicit_dom_is_counting_takes_precedence_when_consistent(self) -> None:
        items = [
            {"event_name": "Event A", "event_type_code": "GS", "position": "W", "points": 2000, "is_counting": True},
            {"event_name": "Event B", "event_type_code": "GS", "position": "F", "points": 1400, "is_counting": False},
        ]
        classified, matches = classify_counting_breakdowns(items, total_points=2000)
        self.assertTrue(matches)
        self.assertEqual(classified, [(1, None), (0, "other")])


class EventMatcherAndMigrationTests(unittest.TestCase):
    def test_event_matcher_resolves_variants_and_rejects_collisions(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE events (event_id INTEGER PRIMARY KEY, name TEXT, name_zh TEXT)")
        conn.execute("CREATE TABLE events_calendar (calendar_id INTEGER PRIMARY KEY, name TEXT, name_zh TEXT, event_id INTEGER)")
        conn.executemany(
            "INSERT INTO events VALUES (?, ?, ?)",
            [
                (3216, "ITTF World Team Championships Finals London 2026", "2026年伦敦世乒赛团体赛"),
                (3219, "Youth Olympic Games Dakar 2026", "2026年达喀尔青年奥林匹克运动会"),
                (3246, "Europe Smash – Sweden 2026", "2026年瑞典欧洲大满贯赛"),
                (3249, "China Smash 2026", "2026年中国大满贯赛"),
                (3352, "WTT Feeder Düsseldorf II 2026", "2026年WTT支线赛杜塞尔多夫站II"),
            ],
        )
        conn.execute(
            "INSERT INTO events_calendar VALUES (1, 'WTT Star Contender Astana 2026', '2026年WTT球星挑战赛阿斯塔纳站', NULL)"
        )
        matcher = EventMatcher(conn, {"Custom Event 2026": "2026年自定义赛事"})

        # Exact + sponsor stripped
        self.assertEqual(
            matcher.resolve("China Smash 2026 Presented by Beijing Shijingshan Culture & Tourism Group"),
            (3249, "2026年中国大满贯赛"),
        )
        # En-dash vs hyphen
        self.assertEqual(matcher.resolve("Europe Smash - Sweden 2026"), (3246, "2026年瑞典欧洲大满贯赛"))
        # Canonical signature (Table Tennis omitted / reordered tokens)
        self.assertEqual(
            matcher.resolve("ITTF World Team Table Tennis Championships Finals London 2026 Presented by ACN"),
            (3216, "2026年伦敦世乒赛团体赛"),
        )
        self.assertEqual(matcher.resolve("Dakar 2026 Youth Olympic Games"), (3219, "2026年达喀尔青年奥林匹克运动会"))
        # Edition II must not match edition I
        self.assertEqual(matcher.resolve("WTT Feeder Düsseldorf 2026"), (None, None))
        # Explicit valid event_id wins
        self.assertEqual(matcher.resolve("Some Renamed Event", existing_event_id=3249), (3249, "2026年中国大满贯赛"))
        # Invalid explicit event_id falls back cleanly
        self.assertEqual(matcher.resolve("China Smash 2026", existing_event_id=999999), (3249, "2026年中国大满贯赛"))
        # Calendar fallback
        self.assertEqual(
            matcher.resolve("WTT Star Contender Astana 2026"),
            (None, "2026年WTT球星挑战赛阿斯塔纳站"),
        )
        # Dictionary fallback
        self.assertEqual(matcher.resolve("Custom Event 2026"), (None, "2026年自定义赛事"))
        conn.close()

    def test_label_fallbacks(self) -> None:
        self.assertEqual(resolve_category_name_zh("CG"), "洲际运动会")
        self.assertEqual(resolve_category_name_zh("YOG"), "青年奥运会")
        self.assertEqual(resolve_position_zh("G3L"), "小组第三")
        self.assertEqual(resolve_position_zh("GR3-33%"), "小组第3名-33%")
        self.assertEqual(resolve_position_zh("15th-12%"), "第15名-12%")
        self.assertEqual(normalize_event_name("China Smash 2026 Presented by Foo"), "china smash 2026")

    def test_schema_migration_is_idempotent_and_fresh_schema_valid(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            # 1. Legacy schema migration
            legacy_db = Path(tmpdir) / "legacy.db"
            conn = sqlite3.connect(str(legacy_db))
            conn.execute("CREATE TABLE events (event_id INTEGER PRIMARY KEY)")
            conn.execute("CREATE TABLE ranking_snapshots (snapshot_id INTEGER PRIMARY KEY)")
            conn.execute("CREATE TABLE players (player_id INTEGER PRIMARY KEY)")
            conn.execute(
                """
                CREATE TABLE points_breakdown (
                    breakdown_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    snapshot_id INTEGER NOT NULL,
                    player_id INTEGER NOT NULL,
                    event_name TEXT NOT NULL,
                    event_name_zh TEXT,
                    event_type_code TEXT,
                    category_name_zh TEXT,
                    position TEXT,
                    position_zh TEXT,
                    points INTEGER NOT NULL,
                    expires_on TEXT
                )
                """
            )
            first = migrate(conn)
            self.assertFalse(first["already_up_to_date"])
            self.assertEqual(
                set(first["added_columns"]),
                {"event_id", "sort_order", "is_counting", "exclusion_reason"},
            )
            cols = get_existing_columns(conn.cursor(), "points_breakdown")
            self.assertTrue({"event_id", "sort_order", "is_counting", "exclusion_reason"}.issubset(cols))
            second = migrate(conn)
            self.assertTrue(second["already_up_to_date"])
            conn.close()

            # 2. Fresh schema.sql execution
            fresh_db = Path(tmpdir) / "fresh.db"
            fresh_conn = sqlite3.connect(str(fresh_db))
            fresh_conn.executescript((PROJECT_ROOT / "scripts" / "db" / "schema.sql").read_text(encoding="utf-8"))
            fresh_cols = get_existing_columns(fresh_conn.cursor(), "points_breakdown")
            self.assertTrue({"event_id", "sort_order", "is_counting", "exclusion_reason"}.issubset(fresh_cols))
            fresh_conn.close()


class PipelineIntegrationTests(unittest.TestCase):
    def test_scrape_breakdown_row_extracts_optional_event_id_and_is_counting(self) -> None:
        self.assertEqual(_extract_event_id_from_url("https://www.worldtabletennis.com/eventInfo?eventId=3249"), 3249)
        self.assertEqual(_extract_event_id_from_url("/events/3216/overview"), 3216)
        self.assertIsNone(_extract_event_id_from_url("https://example.com/no-id"))

        def make_cell(text: str, *, href: str | None = None, attrs: dict | None = None) -> MagicMock:
            cell = MagicMock()
            cell.inner_text.return_value = text
            attrs = attrs or {}
            cell.get_attribute.side_effect = lambda name: attrs.get(name)
            link = MagicMock()
            if href:
                link.count.return_value = 1
                link.get_attribute.side_effect = lambda name: href if name == "href" else None
            else:
                link.count.return_value = 0
            cell.locator.return_value.first = link
            return cell

        cells_list = [
            make_cell("China Smash 2026", href="https://www.worldtabletennis.com/eventInfo?eventId=3249"),
            make_cell("GS"),
            make_cell("2027-Oct-18"),
            make_cell("W"),
            make_cell("2000"),
        ]
        cells_locator = MagicMock()
        cells_locator.count.return_value = len(cells_list)
        cells_locator.nth.side_effect = lambda idx: cells_list[idx]

        row = MagicMock()
        row.locator.return_value = cells_locator
        row.get_attribute.side_effect = lambda name: "not-counted" if name == "class" else ""

        col_map = {"event": 0, "category": 1, "expires_on": 2, "position": 3, "points": 4}
        entry = _parse_breakdown_row(row, col_map)
        self.assertIsNotNone(entry)
        self.assertEqual(entry["event"], "China Smash 2026")
        self.assertEqual(entry["event_id"], 3249)
        self.assertEqual(entry["event_url"], "https://www.worldtabletennis.com/eventInfo?eventId=3249")
        self.assertEqual(entry["is_counting"], False)
        self.assertEqual(entry["points"], 2000)

    def test_translate_rankings_translates_breakdown_event_names(self) -> None:
        class StubTranslator:
            stopped = False

            def translate(self, text: str, category: str) -> str:
                mapping = {
                    ("players", "WANG Manyu"): "王曼昱",
                    ("countries", "CHN"): "中国",
                    ("locations", "CHN"): "中国",
                    ("events", "China Smash 2026"): "2026年中国大满贯赛",
                    ("terms_others", "GS"): "大满贯",
                    ("terms_others", "CG"): "洲际运动会",
                    ("position", "W"): "冠军",
                    ("position", "G3L"): "小组第三",
                }
                return mapping.get((category, text), text)

        payload = {
            "rankings": [
                {
                    "name": "WANG Manyu",
                    "country": "CHN",
                    "location": "CHN",
                    "points_breakdown": [
                        {
                            "event": "China Smash 2026 Presented by Beijing Shijingshan Culture & Tourism Group",
                            "category": "GS",
                            "expires_on": "2027-Oct-18",
                            "position": "W",
                            "points": 2000,
                        },
                        {
                            "event": "Unknown Event 2026",
                            "category": "CG",
                            "expires_on": "2027-Oct-11",
                            "position": "G3L",
                            "points": 500,
                        },
                    ],
                }
            ]
        }
        translated = translate_rankings(payload, StubTranslator(), "test_week")
        pb0, pb1 = translated["rankings"][0]["points_breakdown"]
        self.assertEqual(pb0.get("event_zh"), "2026年中国大满贯赛")
        self.assertEqual(pb0.get("category_zh"), "大满贯")
        self.assertEqual(pb0.get("position_zh"), "冠军")
        self.assertEqual(pb1.get("category_zh"), "洲际运动会")
        self.assertEqual(pb1.get("position_zh"), "小组第三")
        self.assertNotIn("event_zh", pb1)

    def test_import_rankings_persists_counting_flags_and_event_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_path = root / "test.db"
            conn = sqlite3.connect(str(db_path))
            conn.executescript((PROJECT_ROOT / "scripts" / "db" / "schema.sql").read_text(encoding="utf-8"))
            conn.execute(
                "INSERT INTO players (player_id, name, name_zh, slug, country_code) VALUES (121411, 'WANG Manyu', '王曼昱', 'wang-manyu', 'CHN')"
            )
            conn.executemany(
                "INSERT INTO events (event_id, year, name, name_zh) VALUES (?, ?, ?, ?)",
                [
                    (3249, 2026, "China Smash 2026", "2026年中国大满贯赛"),
                    (3473, 2026, "Asian Games Aichi-Nagoya 2026", "爱知·名古屋亚洲运动会"),
                    (3471, 2026, "ITTF-ATTU Asian Cup Haikou 2026", "2026年海口亚洲杯"),
                ],
            )
            conn.commit()
            conn.close()

            ranking_file = root / "week_test.json"
            ranking_file.write_text(
                json.dumps(
                    {
                        "category": "women_singles",
                        "ranking_week": "Week 50, 2026",
                        "ranking_date": "2026-12-07",
                        "total_players": 1,
                        "rankings": [
                            {
                                "rank": 1,
                                "name": "WANG Manyu",
                                "name_zh": "王曼昱",
                                "country_code": "CHN",
                                "player_id": "121411",
                                "points": 2500,
                                "rank_change": 0,
                                "points_breakdown": [
                                    {
                                        "event": "China Smash 2026 Presented by Sponsor",
                                        "category": "GS",
                                        "category_zh": "大满贯",
                                        "expires_on": "2027-Oct-18",
                                        "expires_on_zh": "2027-10-18",
                                        "position": "W",
                                        "position_zh": "冠军",
                                        "points": 2000,
                                    },
                                    {
                                        "event": "Asian Games Aichi-Nagoya 2026",
                                        "category": "CG",
                                        "expires_on": "2027-Oct-11",
                                        "position": "W",
                                        "position_zh": "冠军",
                                        "points": 500,
                                    },
                                    {
                                        "event": "ITTF-ATTU Asian Cup Haikou 2026",
                                        "category": "CCUP",
                                        "category_zh": "洲际杯",
                                        "expires_on": "2027-Feb-15",
                                        "position": "F",
                                        "position_zh": "决赛",
                                        "points": 350,
                                    },
                                ],
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            res = import_rankings(str(db_path), str(root), str(ranking_file), dry=False)
            self.assertEqual(res["errors"], [])
            self.assertEqual(res["breakdown_counting_mismatches"], [])
            self.assertEqual(res["breakdowns"], 3)

            conn = sqlite3.connect(str(db_path))
            rows = conn.execute(
                """
                SELECT sort_order, event_id, event_name_zh, category_name_zh, is_counting, exclusion_reason, points
                FROM points_breakdown
                ORDER BY sort_order
                """
            ).fetchall()
            conn.close()
            self.assertEqual(
                rows,
                [
                    (1, 3249, "2026年中国大满贯赛", "大满贯", 1, None, 2000),
                    (2, 3473, "爱知·名古屋亚洲运动会", "洲际运动会", 1, None, 500),
                    (3, 3471, "2026年海口亚洲杯", "洲际杯", 0, "continental_limit", 350),
                ],
            )


if __name__ == "__main__":
    unittest.main()
