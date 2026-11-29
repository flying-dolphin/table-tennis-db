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
