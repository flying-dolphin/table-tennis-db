import io
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch


RUNTIME_DIR = Path(__file__).resolve().parent
if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))

import wtt_scrape_shared as shared


class WttScrapeSharedTests(unittest.TestCase):
    def test_default_official_results_page_size_covers_large_individual_events(self):
        self.assertGreaterEqual(shared.OFFICIAL_RESULTS_PAGE_SIZE, 5000)

    def test_official_results_falls_back_when_large_take_fails(self):
        calls = []

        def fake_fetch_json_value(url):
            calls.append(url)
            if "take=5000" in url:
                return None
            if "take=1000" in url:
                return [
                    {
                        "documentCode": "TTEWSINGLES-----------R64-001700----------",
                        "match_card": {"resultOverallScores": "2-3"},
                    }
                ]
            return []

        with patch.object(shared, "fetch_json_value", side_effect=fake_fetch_json_value):
            meta, results = shared.fetch_all_official_results(3242)

        self.assertTrue(meta["ok"])
        self.assertEqual(1, len(results))
        self.assertIn("take=5000", calls[0])
        self.assertTrue(any("take=1000" in call for call in calls))

    def test_fetch_json_value_returns_none_for_invalid_json(self):
        with patch.object(shared, "fetch_json", return_value=b"not json"):
            self.assertIsNone(shared.fetch_json_value("https://example.test/bad.json"))

    def test_extract_match_score_prefers_mixed_team_summary_score(self):
        xt_card = {
            "documentCode": "TTEXTEAM--------------GP0100060000--------",
            "subEventName": "Mixed Teams",
            "resultOverallScores": "1-1",
            "overallScores": "3-2",
            "teamMatchScoresSummary": "8-6",
        }
        self.assertEqual("8-6", shared.extract_match_score(xt_card))

        mt_card = {
            "documentCode": "TTEMTEAM--------------QFNL00020000--------",
            "subEventName": "Men's Teams",
            "overallScores": "3-1",
            "resultOverallScores": "0-5",
            "teamMatchScoresSummary": "0",
        }
        self.assertEqual("3-1", shared.extract_match_score(mt_card))

    def test_running_schedule_status_has_live_priority(self):
        self.assertEqual(shared.unit_status_priority({"ScheduleStatus": "Running"}), 50)
        self.assertGreater(
            shared.unit_status_priority({"ScheduleStatus": "Running"}),
            shared.unit_status_priority({"ScheduleStatus": "Start List"}),
        )

    def test_extract_team_individual_matches_filters_placeholder_zero_games(self):
        card = {
            "teamParentData": {
                "extended_info": {
                    "matches": [
                        {
                            "match_result": {
                                "documentCode": "TTEXTEAM--------------GP0200010004--------",
                                "competitiors": [
                                    {"competitiorName": "Hina HAYATA / Miwa HARIMOTO"},
                                    {"competitiorName": "Elizabet ABRAAMIAN / Vlada VORONINA"},
                                ],
                                "resultOverallScores": "1-0",
                                "resultsGameScores": "11-3,0-0,0-0",
                            }
                        }
                    ]
                }
            }
        }
        rubbers = shared.extract_team_individual_matches(card)
        self.assertEqual(1, len(rubbers))
        self.assertEqual(rubbers[0]["match_score"], "1-0")
        self.assertEqual(rubbers[0]["games"], ["11-3"])

    def test_extract_team_individual_matches_supports_pascal_case_live_cards_and_player_ids(self):
        card = {
            "teamParentData": {
                "extended_info": {
                    "matches": [
                        {
                            "Value": "TTEXTEAM--------------GP0100100001--------",
                            "match_result": {
                                "DocumentCode": "TTEXTEAM--------------GP0100100001--------",
                                "ResultStatus": "OFFICIAL",
                                "OverallScores": "2-1",
                                "ResultOverallScores": "2-1",
                                "GameScores": "12-10,11-8,10-12",
                                "ResultsGameScores": "12-10,11-8,10-12",
                                "Competitiors": [
                                    {
                                        "CompetitiorName": "SUN Yingsha / WANG Chuqin",
                                        "CompetitiorOrg": "CHN",
                                        "Players": [
                                            {"PlayerId": "131163", "PlayerName": "SUN Yingsha", "PlayerOrgCode": "CHN"},
                                            {"PlayerId": "121558", "PlayerName": "WANG Chuqin", "PlayerOrgCode": "CHN"},
                                        ],
                                    },
                                    {
                                        "CompetitiorName": "Diya CHITALE / Manush SHAH",
                                        "CompetitiorOrg": "IND",
                                        "Players": [
                                            {"PlayerId": "131395", "PlayerName": "Diya CHITALE", "PlayerOrgCode": "IND"},
                                            {"PlayerId": "131879", "PlayerName": "Manush SHAH", "PlayerOrgCode": "IND"},
                                        ],
                                    },
                                ],
                            },
                        },
                        {
                            "Value": "TTEXTEAM--------------GP0100100002--------",
                            "match_result": {
                                "DocumentCode": "TTEXTEAM--------------GP0100100002--------",
                                "ResultStatus": "LIVE",
                                "OverallScores": "0-0",
                                "ResultOverallScores": "0-0",
                                "GameScores": "9-5,0-0,0-0",
                                "ResultsGameScores": "0-0",
                                "Competitiors": [
                                    {
                                        "CompetitiorName": "WANG Manyu",
                                        "CompetitiorOrg": "CHN",
                                        "Players": [
                                            {"PlayerId": "121411", "PlayerName": "WANG Manyu", "PlayerOrgCode": "CHN"},
                                        ],
                                    },
                                    {
                                        "CompetitiorName": "Yashaswini GHORPADE",
                                        "CompetitiorOrg": "IND",
                                        "Players": [
                                            {"PlayerId": "137850", "PlayerName": "Yashaswini GHORPADE", "PlayerOrgCode": "IND"},
                                        ],
                                    },
                                ],
                            },
                        },
                    ]
                }
            }
        }
        rubbers = shared.extract_team_individual_matches(card)
        self.assertEqual(2, len(rubbers))
        self.assertEqual(rubbers[0]["source_status"], "OFFICIAL")
        self.assertEqual(rubbers[0]["games"], ["12-10", "11-8", "10-12"])
        self.assertEqual([p["player_id"] for p in rubbers[0]["players_a"]], ["131163", "121558"])
        self.assertEqual(rubbers[1]["source_status"], "LIVE")
        self.assertEqual(rubbers[1]["games"], ["9-5"])
        self.assertEqual([p["player_id"] for p in rubbers[1]["players_b"]], ["137850"])

    def test_extract_team_individual_matches_prefers_fresher_live_overall_score(self):
        card = {
            "teamParentData": {
                "extended_info": {
                    "matches": [
                        {
                            "match_result": {
                                "documentCode": "TTEXTEAM--------------GP0100100002--------",
                                "resultStatus": "LIVE",
                                "overallScores": "2-0",
                                "resultOverallScores": "1-0",
                                "gameScores": "11-5,11-8,0-0",
                                "resultsGameScores": "11-5",
                                "competitiors": [
                                    {"competitiorName": "WANG Manyu", "competitiorOrg": "CHN"},
                                    {"competitiorName": "Yashaswini GHORPADE", "competitiorOrg": "IND"},
                                ],
                            }
                        }
                    ]
                }
            }
        }
        rubbers = shared.extract_team_individual_matches(card)
        self.assertEqual(1, len(rubbers))
        self.assertEqual(rubbers[0]["match_score"], "2-0")
        self.assertEqual(rubbers[0]["games"], ["11-5", "11-8"])

    def test_fetch_json_retries_on_http_500_and_succeeds(self):
        http_500 = urllib.error.HTTPError(
            "https://example.test/api", 500, "Internal Server Error", {}, io.BytesIO(b"")
        )
        ok_resp = MagicMock()
        ok_resp.status = 200
        ok_resp.read.return_value = b'{"ok": true}'
        ok_resp.__enter__.return_value = ok_resp

        with (
            patch.object(shared.urllib.request, "urlopen", side_effect=[http_500, ok_resp]) as mocked,
            patch.object(shared.time, "sleep") as sleep_mock,
        ):
            body = shared.fetch_json("https://example.test/api", retries=3, backoff=1.0)

        self.assertEqual(body, b'{"ok": true}')
        self.assertEqual(mocked.call_count, 2)
        sleep_mock.assert_called_once()

    def test_fetch_json_does_not_retry_on_http_404(self):
        http_404 = urllib.error.HTTPError(
            "https://example.test/missing", 404, "Not Found", {}, io.BytesIO(b"")
        )

        with (
            patch.object(shared.urllib.request, "urlopen", side_effect=http_404) as mocked,
            patch.object(shared.time, "sleep") as sleep_mock,
        ):
            body = shared.fetch_json("https://example.test/missing", retries=3, backoff=1.0)

        self.assertIsNone(body)
        self.assertEqual(mocked.call_count, 1)
        sleep_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
