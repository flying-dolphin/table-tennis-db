import sqlite3
import sys
import unittest
from pathlib import Path


RUNTIME_DIR = Path(__file__).resolve().parent
if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))

from import_current_event_official_results import (
    ensure_official_tie_sides,
    official_match_score,
    parse_rubber,
    upsert_official_individual_match,
)
from import_current_event_completed import upsert_completed_rubber


SCHEMA = """
CREATE TABLE current_event_team_ties (
    current_team_tie_id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id INTEGER NOT NULL,
    sub_event_type_code TEXT NOT NULL
);
CREATE TABLE current_event_matches (
    current_match_id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id INTEGER NOT NULL,
    current_team_tie_id INTEGER,
    sub_event_type_code TEXT NOT NULL,
    stage_label TEXT,
    stage_code TEXT,
    round_label TEXT,
    round_code TEXT,
    group_code TEXT,
    external_match_code TEXT,
    scheduled_local_at TEXT,
    scheduled_utc_at TEXT,
    table_no TEXT,
    session_label TEXT,
    status TEXT NOT NULL DEFAULT 'scheduled',
    source_status TEXT,
    source_schedule_status TEXT,
    match_score TEXT,
    games TEXT,
    winner_side TEXT,
    winner_name TEXT,
    raw_source_payload TEXT,
    last_synced_at TEXT,
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE current_event_match_sides (
    current_match_side_id INTEGER PRIMARY KEY AUTOINCREMENT,
    current_match_id INTEGER NOT NULL,
    side_no INTEGER NOT NULL,
    team_code TEXT,
    seed INTEGER,
    qualifier INTEGER,
    placeholder_text TEXT,
    is_winner INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE current_event_match_side_players (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    current_match_side_id INTEGER NOT NULL,
    player_order INTEGER NOT NULL,
    player_id INTEGER,
    player_name TEXT NOT NULL,
    player_country TEXT
);
"""


def competitor(name: str, org: str, player_id: str) -> dict:
    return {
        "competitiorName": name,
        "competitiorOrg": org,
        "players": [
            {
                "playerId": player_id,
                "playerName": name,
                "playerOrgCode": org,
                "playerPosition": 1,
            }
        ],
    }


class ImportCurrentEventOfficialResultsTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    def tearDown(self):
        self.conn.close()

    def test_official_singles_result_imports_as_current_match(self):
        item = {
            "documentCode": "TTEMSINGLES-----------RND1000100--",
            "subEventType": "Men's Singles",
            "match_card": {
                "documentCode": "TTEMSINGLES-----------RND1000100--",
                "subEventName": "Men's Singles",
                "subEventDescription": "Men's Singles - Qualifying Round 1 - Match 1",
                "tableName": "Table 2",
                "competitiors": [
                    competitor("LEFT Player", "USA", "1001"),
                    competitor("RIGHT Player", "IND", "1002"),
                ],
                "resultOverallScores": "3-1",
                "resultsGameScores": "11:8,8:11,11:6,11:5",
                "matchDateTime": {"startDateLocal": "06/26/2026 10:00:00"},
            },
        }

        upsert_official_individual_match(
            self.conn.cursor(),
            event_id=3242,
            item=item,
            sub_event_type_code="MS",
            category="Men's Singles - Qualifying Round 1",
            # 1001 is known in players; 1002 is not, so it must fall back to NULL.
            player_ids={1001: 1001},
            event_time_zone="America/Los_Angeles",
        )

        self.assertEqual(0, self.conn.execute("SELECT COUNT(*) FROM current_event_team_ties").fetchone()[0])
        match = self.conn.execute("SELECT * FROM current_event_matches").fetchone()
        self.assertEqual("MS", match["sub_event_type_code"])
        self.assertEqual("completed", match["status"])
        self.assertEqual("Official", match["source_status"])
        self.assertEqual("3-1", match["match_score"])
        self.assertEqual("A", match["winner_side"])
        self.assertEqual("LEFT Player", match["winner_name"])
        self.assertEqual("T02", match["table_no"])
        self.assertEqual("PRELIMINARY", match["stage_code"])
        self.assertEqual("R1", match["round_code"])
        self.assertEqual("2026-06-26T17:00:00+00:00", match["scheduled_utc_at"])
        self.assertEqual(2, self.conn.execute("SELECT COUNT(*) FROM current_event_match_sides").fetchone()[0])
        self.assertEqual(2, self.conn.execute("SELECT COUNT(*) FROM current_event_match_side_players").fetchone()[0])

        # player_id resolved from the source playerId (no name matching).
        resolved = dict(
            self.conn.execute(
                "SELECT player_name, player_id FROM current_event_match_side_players ORDER BY player_name"
            ).fetchall()
        )
        self.assertEqual(1001, resolved["LEFT Player"])
        self.assertIsNone(resolved["RIGHT Player"])

    def test_official_match_score_prefers_summary_for_mixed_team_only(self):
        xt_card = {
            "documentCode": "TTEXTEAM--------------GP0100060000--------",
            "subEventName": "Mixed Teams",
            "resultOverallScores": "1-1",
            "overallScores": "3-2",
            "teamMatchScoresSummary": "8-6",
            "teamParentData": {"extended_info": {"final_result": [{"value": "3-2"}]}},
        }
        self.assertEqual("8-6", official_match_score(xt_card))

        mt_card = {
            "documentCode": "TTEMTEAM--------------QFNL00020000--------",
            "subEventName": "Men's Teams",
            "resultOverallScores": "0-5",
            "overallScores": "3-1",
            "teamMatchScoresSummary": "0",
            "teamParentData": {"extended_info": {"final_result": [{"value": "3-1"}]}},
        }
        self.assertEqual("3-1", official_match_score(mt_card))

    def test_mixed_team_rubber_cleans_zero_games_and_keeps_player_ids(self):
        rubber = parse_rubber(
            {
                "documentCode": "TTEXTEAM--------------GP0100060005--------",
                "subEventName": "Mixed Teams",
                "overallScores": "1-1",
                "resultOverallScores": "1-1",
                "resultsGameScores": "15-17,11-8,0-0",
                "competitiors": [
                    {
                        "competitiorName": "LAM Siu Hang / CHAN Baldwin",
                        "competitiorOrg": "HKG",
                        "players": [
                            {"playerId": "2001", "playerName": "LAM Siu Hang", "playerOrgCode": "HKG"},
                            {"playerId": "2002", "playerName": "CHAN Baldwin", "playerOrgCode": "HKG"},
                        ],
                    },
                    {
                        "competitiorName": "Mattias KARLSSON / Anton KALLBERG",
                        "competitiorOrg": "SWE",
                        "players": [
                            {"playerId": "3001", "playerName": "Mattias KARLSSON", "playerOrgCode": "SWE"},
                            {"playerId": "3002", "playerName": "Anton KALLBERG", "playerOrgCode": "SWE"},
                        ],
                    },
                ],
            }
        )
        self.assertIsNotNone(rubber)
        self.assertEqual(rubber["setScores"], "15-17,11-8")
        self.assertEqual(rubber["gameScore"], "1-1")
        self.assertEqual([p["player_id"] for p in rubber["players1"]], [2001, 2002])

        self.conn.executescript(
            """
            CREATE TABLE current_event_team_tie_sides (
                current_team_tie_side_id INTEGER PRIMARY KEY AUTOINCREMENT,
                current_team_tie_id INTEGER NOT NULL,
                side_no INTEGER NOT NULL,
                team_code TEXT
            );
            INSERT INTO current_event_team_ties (current_team_tie_id, event_id, sub_event_type_code)
            VALUES (1, 3378, 'XT');
            INSERT INTO current_event_team_tie_sides (current_team_tie_id, side_no, team_code)
            VALUES (1, 1, 'HKG'), (1, 2, 'SWE');
            """
        )
        tie_row = {
            "current_team_tie_id": 1,
            "sub_event_type_code": "XT",
            "stage_label": "Preliminary",
            "stage_code": "PRELIMINARY",
            "round_label": "GP01",
            "round_code": "G1",
            "group_code": "GP01",
            "external_match_code": "TTEXTEAM--------------GP0100060000",
            "scheduled_local_at": "2026-11-29T13:00:00",
            "scheduled_utc_at": "2026-11-29T05:00:00+00:00",
            "table_no": "T01",
            "session_label": "Match 6",
            "source_schedule_status": "Official",
        }
        upsert_completed_rubber(
            self.conn.cursor(),
            event_id=3378,
            tie_row=tie_row,
            team1_is_side_a=True,
            game=rubber,
            game_order=5,
            roster={},
            player_ids={2001: 2001, 3001: 3001},
        )
        match = self.conn.execute("SELECT * FROM current_event_matches").fetchone()
        self.assertEqual(match["sub_event_type_code"], "XT")
        self.assertEqual(match["match_score"], "1-1")
        self.assertEqual(match["games"], '["15-17", "11-8"]')
        self.assertIsNone(match["winner_side"])

        resolved = dict(
            self.conn.execute(
                "SELECT player_name, player_id FROM current_event_match_side_players"
            ).fetchall()
        )
        self.assertEqual(resolved["LAM Siu Hang"], 2001)
        self.assertIsNone(resolved["CHAN Baldwin"])
        self.assertEqual(resolved["Mattias KARLSSON"], 3001)
        self.assertIsNone(resolved["Anton KALLBERG"])

    def test_ensure_official_tie_sides_backfills_missing_and_null_placeholder_sides(self):
        self.conn.executescript(
            """
            CREATE TABLE current_event_team_tie_sides (
                current_team_tie_side_id INTEGER PRIMARY KEY AUTOINCREMENT,
                current_team_tie_id INTEGER NOT NULL,
                side_no INTEGER NOT NULL,
                team_code TEXT,
                team_name TEXT,
                seed INTEGER,
                qualifier INTEGER,
                is_winner INTEGER NOT NULL DEFAULT 0
            );
            INSERT INTO current_event_team_ties (current_team_tie_id, event_id, sub_event_type_code)
            VALUES (10, 3378, 'XT'), (11, 3378, 'XT');
            INSERT INTO current_event_team_tie_sides (current_team_tie_id, side_no, team_code, team_name)
            VALUES (11, 1, NULL, 'TBD'), (11, 2, 'TBD', 'TBD');
            """
        )
        cur = self.conn.cursor()

        # Case 1: no sides rows yet -> inserts both sides in official order
        self.assertEqual(("GBR", "ROU"), ensure_official_tie_sides(cur, 10, "GBR", "ROU"))
        rows_10 = cur.execute(
            "SELECT side_no, team_code, team_name FROM current_event_team_tie_sides WHERE current_team_tie_id = 10 ORDER BY side_no"
        ).fetchall()
        self.assertEqual([(1, "GBR", "GBR"), (2, "ROU", "ROU")], [tuple(r) for r in rows_10])

        # Case 2: placeholder NULL/TBD sides -> backfills in place
        self.assertEqual(("IND", "SWE"), ensure_official_tie_sides(cur, 11, "IND", "SWE"))
        rows_11 = cur.execute(
            "SELECT side_no, team_code, team_name FROM current_event_team_tie_sides WHERE current_team_tie_id = 11 ORDER BY side_no"
        ).fetchall()
        self.assertEqual([(1, "IND", "IND"), (2, "SWE", "SWE")], [tuple(r) for r in rows_11])


if __name__ == "__main__":
    unittest.main()
