import json
import sys
import unittest
from pathlib import Path


RUNTIME_DIR = Path(__file__).resolve().parent
if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))

import scrape_wtt_pool_standings as standings


class ScrapeWttPoolStandingsTests(unittest.TestCase):
    def test_classify_team_code_supports_mteam_wteam_xteam(self):
        self.assertEqual(standings.classify_team_code("TTEMTEAM--------------GP01--------"), "MTEAM")
        self.assertEqual(standings.classify_team_code("TTEWTEAM--------------GP02--------"), "WTEAM")
        self.assertEqual(standings.classify_team_code("TTEXTEAM--------------GP01--------"), "XTEAM")
        self.assertEqual(standings.classify_team_code("TTEXTEAM--------------------------"), "XTEAM")
        self.assertIsNone(standings.classify_team_code("TTEMSINGLES-----------------------"))

    def test_normalize_team_row_falls_back_to_won_lost_games(self):
        xt_row = {
            "Group": "GP02",
            "Rank": "1",
            "Played": 1,
            "Won": None,
            "Lost": None,
            "Result": 2,
            "WonGames": 8,
            "LostGames": 2,
            "For": 49,
            "Against": 32,
            "Competitor": {
                "Code": "100271316",
                "Organization": "JPN",
                "Description": {"TeamName": "Japan Table Tennis Association 2"},
                "Composition": {"Athlete": []},
            },
        }
        normalized = standings.normalize_team_row(xt_row)
        self.assertEqual(normalized["games_won"], 8)
        self.assertEqual(normalized["games_lost"], 2)
        self.assertEqual(normalized["won"], 1)
        self.assertEqual(normalized["lost"], 0)

        mt_row = {
            "Group": "GP01",
            "Rank": "1",
            "Played": 3,
            "Won": 3,
            "Lost": 0,
            "Result": 6,
            "GamesWon": 0,
            "GamesLost": 0,
            "WonGames": 9,
            "LostGames": 1,
            "Competitor": {"Organization": "SWE", "Composition": {"Athlete": []}},
        }
        normalized_mt = standings.normalize_team_row(mt_row)
        self.assertEqual(normalized_mt["games_won"], 0)
        self.assertEqual(normalized_mt["games_lost"], 0)
        self.assertEqual(normalized_mt["won"], 3)
        self.assertEqual(normalized_mt["lost"], 0)

    def test_normalize_team_row_derives_won_lost_from_opponents_and_points(self):
        # Primary: derive from Competitor.Opponent when Won/Lost are null (mixed team XTEAM feed)
        row_with_opponents = {
            "Group": "GP02",
            "Rank": "3",
            "Played": 3,
            "Won": None,
            "Lost": None,
            "Result": 5,
            "ResultType": "POINTS",
            "WonGames": 20,
            "LostGames": 12,
            "Competitor": {
                "Organization": "GER",
                "Composition": {"Athlete": []},
                "Opponent": [
                    {"Organization": "JPN", "Result": "4-8 (1:0,1:1,1:2)"},
                    {"Organization": "RUS", "Result": "8-4 (1:0,2:0,3:0)"},
                    {"Organization": "SVK", "Result": "8-0 (1:0,2:0,3:0)"},
                    {"Organization": "TPE", "Result": "0-0 (0:0,0:0,0:0)"},
                ],
            },
        }
        normalized = standings.normalize_team_row(row_with_opponents)
        self.assertEqual(normalized["won"], 2)
        self.assertEqual(normalized["lost"], 1)

        # Opponent scores win over points formula even if a forfeit gave 0 points (e.g. Result=2 for 1W 1L)
        row_with_forfeit_opponent = {
            "Group": "GP01",
            "Rank": "5",
            "Played": 2,
            "Won": None,
            "Lost": None,
            "Result": 2,
            "ResultType": "POINTS",
            "Competitor": {
                "Organization": "BRA",
                "Composition": {"Athlete": []},
                "Opponent": [
                    {"Organization": "IND", "Result": "8-5 (1:0,2:0,3:0)"},
                    {"Organization": "CHN", "Result": "0-8 (0:1,0:2,0:3)"},
                ],
            },
        }
        normalized_forfeit = standings.normalize_team_row(row_with_forfeit_opponent)
        self.assertEqual(normalized_forfeit["won"], 1)
        self.assertEqual(normalized_forfeit["lost"], 1)

        # Zero matches played -> 0 wins, 0 losses
        row_zero = {
            "Group": "GP01",
            "Rank": "9",
            "Played": 0,
            "Won": None,
            "Lost": None,
            "Result": 0,
            "ResultType": "POINTS",
            "Competitor": {"Organization": "GBR", "Composition": {"Athlete": []}},
        }
        normalized_zero = standings.normalize_team_row(row_zero)
        self.assertEqual(normalized_zero["won"], 0)
        self.assertEqual(normalized_zero["lost"], 0)

        # Fallback: derive from Played/Result when Opponent list is absent
        row_points_only = {
            "Group": "GP01",
            "Rank": "4",
            "Played": 8,
            "Won": None,
            "Lost": None,
            "Result": 13,
            "ResultType": "POINTS",
            "Competitor": {"Organization": "HKG", "Composition": {"Athlete": []}},
        }
        normalized_pts = standings.normalize_team_row(row_points_only)
        self.assertEqual(normalized_pts["won"], 5)
        self.assertEqual(normalized_pts["lost"], 3)

    def test_aggregate_by_team_merges_xteam_wrappers_with_latest_timestamp(self):
        stale_all = {
            "MessagePayload": json.dumps(
                {
                    "DocumentCode": "TTEXTEAM--------------------------",
                    "ResultStatus": "INTERMEDIATE",
                    "LocalDate": "2026-11-29",
                    "LocalTime": "081603040",
                    "Competition": {
                        "Result": [
                            {
                                "Group": "GP01",
                                "Rank": "0",
                                "Played": 0,
                                "Result": 0,
                                "WonGames": 0,
                                "LostGames": 0,
                                "Competitor": {"Organization": "CHN", "Composition": {"Athlete": []}},
                            }
                        ]
                    },
                }
            )
        }
        fresh_gp01 = {
            "MessagePayload": json.dumps(
                {
                    "DocumentCode": "TTEXTEAM--------------GP01--------",
                    "ResultStatus": "INTERMEDIATE",
                    "LocalDate": "2026-11-29",
                    "LocalTime": "151443708",
                    "Competition": {
                        "Result": [
                            {
                                "Group": "GP01",
                                "Rank": "1",
                                "Played": 1,
                                "Result": 2,
                                "WonGames": 8,
                                "LostGames": 1,
                                "Competitor": {"Organization": "CHN", "Composition": {"Athlete": []}},
                            }
                        ]
                    },
                }
            )
        }

        by_team = standings.aggregate_by_team([fresh_gp01, stale_all])
        self.assertIn("XTEAM", by_team)
        snapshot = standings.build_team_snapshot(by_team["XTEAM"])
        self.assertEqual(len(snapshot["rows"]), 1)
        self.assertEqual(snapshot["rows"][0]["organization"], "CHN")
        self.assertEqual(snapshot["rows"][0]["games_won"], 8)
        self.assertEqual(snapshot["rows"][0]["games_lost"], 1)


if __name__ == "__main__":
    unittest.main()
