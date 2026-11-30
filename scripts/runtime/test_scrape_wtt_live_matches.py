import copy
import io
import inspect
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import MagicMock, patch


RUNTIME_DIR = Path(__file__).resolve().parent
if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))

import scrape_wtt_live_matches as live


class FetchCdnJsonResultTests(unittest.TestCase):
    @staticmethod
    def response(status: int, body: bytes) -> MagicMock:
        response = MagicMock()
        response.status = status
        response.headers = {}
        response.read.return_value = body
        response.__enter__.return_value = response
        return response

    def test_returns_immutable_result_for_successful_json(self):
        self.assertTrue(hasattr(live, "JsonFetchResult"))
        response = self.response(200, b'{"status": "ok"}')

        with patch.object(live.urllib.request, "urlopen", return_value=response):
            result = live.fetch_cdn_json_result("/success.json", retries=1)

        self.assertTrue(result.ok)
        self.assertEqual(result.payload, {"status": "ok"})
        with self.assertRaises(AttributeError):
            result.ok = False

    def test_reports_http_204_as_unavailable(self):
        self.assertTrue(hasattr(live, "fetch_cdn_json_result"))
        response = self.response(204, b"")

        with patch.object(live.urllib.request, "urlopen", return_value=response):
            result = live.fetch_cdn_json_result("/empty.json", retries=1)

        self.assertFalse(result.ok)
        self.assertIsNone(result.payload)
        self.assertEqual(result.error, "HTTP 204 No Content")

    def test_reports_network_exception(self):
        self.assertTrue(hasattr(live, "fetch_cdn_json_result"))

        with patch.object(live.urllib.request, "urlopen", side_effect=OSError("offline")):
            result = live.fetch_cdn_json_result("/offline.json", retries=1)

        self.assertFalse(result.ok)
        self.assertIn("OSError: offline", result.error)

    def test_reports_decode_and_json_exceptions(self):
        self.assertTrue(hasattr(live, "fetch_cdn_json_result"))
        response = self.response(200, b"unreadable")

        with patch.object(live, "decode_response_body", side_effect=ValueError("bad gzip")):
            with patch.object(live.urllib.request, "urlopen", return_value=response):
                decode_result = live.fetch_cdn_json_result("/compressed.json", retries=1)

        json_response = self.response(200, b"not json")
        with patch.object(live.urllib.request, "urlopen", return_value=json_response):
            json_result = live.fetch_cdn_json_result("/invalid.json", retries=1)

        self.assertFalse(decode_result.ok)
        self.assertIn("ValueError: bad gzip", decode_result.error)
        self.assertFalse(json_result.ok)
        self.assertIn("JSONDecodeError", json_result.error)


class NormalizeCdnMatchTests(unittest.TestCase):
    def test_live_matchdata_normalizes_correctly(self):
        card = {
            "eventId": "3242",
            "documentCode": "TTEMSINGLES-----------R32-001100----------",
            "subEventName": "Men's Singles",
            "subEventDescription": "Men's Singles - Round of 32 - Match 11",
            "resultStatus": "LIVE",
            "overallScores": "2-1",
            "resultOverallScores": "2-1",
            "gameScores": "11-5,9-11,11-7,0-0,0-0",
            "tableNumber": "T01",
            "tableName": "Table 1",
            "competitiors": [
                {"competitiorId": "116021", "competitiorName": "JHA Kanak", "competitiorOrg": "USA"},
                {"competitiorId": "121684", "competitiorName": "JARVIS Tom", "competitiorOrg": "ENG"},
            ],
            "matchDateTime": {"startDateUTC": "2026-07-02T03:20:00"},
        }
        result = live.normalize_cdn_match(card, "LIVE", {})
        self.assertEqual(result["match_code"], "TTEMSINGLES-----------R32-001100")
        self.assertEqual(result["source_status"], "LIVE")
        self.assertEqual(result["score"], "2-1")
        self.assertEqual(result["sub_event"], "MS")
        self.assertEqual(result["round"], "R32-")
        self.assertEqual(result["table_no"], "Table 1")
        self.assertEqual(len(result["sides"]), 2)
        self.assertEqual(result["sides"][0]["display_name"], "JHA Kanak")
        self.assertEqual(result["sides"][1]["display_name"], "JARVIS Tom")
        self.assertEqual(result["winner_side"], "A")

    def test_official_match_has_no_winner_side_when_tied(self):
        card = {
            "documentCode": "TTEMSINGLES-----------R32-001100----------",
            "resultStatus": "OFFICIAL",
            "overallScores": "0-0",
        }
        result = live.normalize_cdn_match(card, "OFFICIAL", {})
        self.assertIsNone(result["winner_side"])

    def test_sub_event_code_mapping(self):
        self.assertEqual(live.sub_event_code_from_name("Men's Singles"), "MS")
        self.assertEqual(live.sub_event_code_from_name("Women's Doubles"), "WD")
        self.assertEqual(live.sub_event_code_from_name("Mixed Doubles"), "XD")
        self.assertEqual(live.sub_event_code_from_name("Men's Teams"), "MT")
        self.assertIsNone(live.sub_event_code_from_name(None))
        self.assertIsNone(live.sub_event_code_from_name("Unknown Event"))

    def test_round_code_from_description(self):
        self.assertEqual(live.round_code_from_description("Men's Singles - Quarterfinal - Match 1"), "QFNL")
        self.assertEqual(live.round_code_from_description("Mixed Doubles - Semifinal - Match 2"), "SFNL")
        self.assertEqual(live.round_code_from_description("Women's Singles - Round of 32 - Match 11"), "R32-")
        self.assertEqual(live.round_code_from_description("Men's Doubles - Final"), "FNL")
        self.assertIsNone(live.round_code_from_description(None))

    def test_build_sides_from_empty_competitors(self):
        self.assertEqual(live.build_sides_from_competitors({"competitiors": []}), [])
        self.assertEqual(live.build_sides_from_competitors({}), [])

    def test_full_document_code_pads_to_42_chars(self):
        code = "TTEMSINGLESR32001100"
        result = live.full_document_code(code)
        self.assertEqual(len(result), 42)
        self.assertTrue(result.startswith(code))
        self.assertTrue(result.endswith("--"))

    def test_cdn_matchdata_without_competitors_returns_empty_sides(self):
        card = {
            "documentCode": "TTEMSINGLES-----------R32-001100----------",
            "subEventName": "Men's Singles",
            "resultStatus": "LIVE",
        }
        result = live.normalize_cdn_match(card, "LIVE", {})
        self.assertEqual(result["sides"], [])

    def test_official_result_from_take_10_structure(self):
        payload = {
            "eventId": "3242",
            "documentCode": "TTEMSINGLES-----------R32-001100----------",
            "subEventName": "Men's Singles",
            "subEventDescription": "Men's Singles - Round of 32 - Match 11",
            "resultStatus": "OFFICIAL",
            "overallScores": "3-1",
            "resultOverallScores": "3-1",
            "gameScores": "11-2,11-3,6-11,11-4,0-0",
            "tableName": "Table 1",
            "competitiors": [
                {"competitiorId": "116021", "competitiorName": "JHA Kanak", "competitiorOrg": "USA"},
                {"competitiorId": "121684", "competitiorName": "JARVIS Tom", "competitiorOrg": "ENG"},
            ],
            "matchDateTime": {"startDateUTC": "2026-07-02T03:20:00"},
        }
        result = live.normalize_cdn_match(payload, "OFFICIAL", {})
        self.assertEqual(result["source_status"], "OFFICIAL")
        self.assertEqual(result["score"], "3-1")
        self.assertEqual(result["games"], ["11-2", "11-3", "6-11", "11-4", "0-0"])

    def test_mixed_team_match_uses_summary_score_and_extracts_rubbers(self):
        card = {
            "eventId": "3378",
            "documentCode": "TTEXTEAM--------------GP0100060000--------",
            "subEventName": "Mixed Teams",
            "subEventDescription": "Mixed Teams - Group 1 - Match 6",
            "resultStatus": "OFFICIAL",
            "overallScores": "3-2",
            "resultOverallScores": "1-1",
            "teamMatchScoresSummary": "8-6",
            "tableName": "Table 1",
            "competitiors": [
                {"competitiorId": "1001", "competitiorName": "Hong Kong, China", "competitiorOrg": "HKG"},
                {"competitiorId": "1002", "competitiorName": "Sweden", "competitiorOrg": "SWE"},
            ],
            "teamParentData": {
                "extended_info": {
                    "matches": [
                        {
                            "match_result": {
                                "documentCode": "TTEXTEAM--------------GP0100060005--------",
                                "competitiors": [
                                    {"competitiorName": "LAM Siu Hang / CHAN Baldwin", "competitiorOrg": "HKG"},
                                    {"competitiorName": "Mattias KARLSSON / Anton KALLBERG", "competitiorOrg": "SWE"},
                                ],
                                "resultOverallScores": "1-1",
                                "resultsGameScores": "15-17,11-8,0-0",
                            }
                        }
                    ]
                }
            },
        }
        result = live.normalize_cdn_match(card, "OFFICIAL", {})
        self.assertEqual(result["sub_event"], "XT")
        self.assertEqual(result["score"], "8-6")
        self.assertEqual(result["winner_side"], "A")
        self.assertEqual(len(result["individual_matches"]), 1)
        self.assertEqual(result["individual_matches"][0]["games"], ["15-17", "11-8"])


class FetchRecentOfficialTests(unittest.TestCase):
    def test_uses_nonempty_take_10_without_full_official_fallback(self):
        self.assertTrue(hasattr(live, "fetch_recent_official"))
        take_10 = SimpleNamespace(
            url="https://cdn.test/take-10.json",
            ok=True,
            payload=[{"documentCode": "MATCH-1"}],
            error=None,
        )

        with (
            patch.object(live, "fetch_cdn_json_result", return_value=take_10, create=True),
            patch.object(live, "fetch_all_official_results", create=True) as fallback,
        ):
            result = live.fetch_recent_official(3242)

        self.assertEqual(result.items, take_10.payload)
        self.assertEqual(result.selected_source, "take_10")
        self.assertFalse(result.degraded)
        self.assertEqual(result.sources["take_10"]["count"], 1)
        fallback.assert_not_called()

    def test_uses_empty_take_10_without_full_official_fallback(self):
        self.assertTrue(hasattr(live, "fetch_recent_official"))
        take_10 = SimpleNamespace(
            url="https://cdn.test/take-10.json",
            ok=True,
            payload=[],
            error=None,
        )

        with (
            patch.object(live, "fetch_cdn_json_result", return_value=take_10, create=True),
            patch.object(live, "fetch_all_official_results", create=True) as fallback,
        ):
            result = live.fetch_recent_official(3242)

        self.assertEqual(result.items, [])
        self.assertEqual(result.selected_source, "take_10")
        self.assertFalse(result.degraded)
        self.assertEqual(result.sources["take_10"]["count"], 0)
        fallback.assert_not_called()

    def test_unavailable_take_10_uses_full_official_fallback(self):
        self.assertTrue(hasattr(live, "fetch_recent_official"))
        take_10 = SimpleNamespace(
            url="https://cdn.test/take-10.json",
            ok=False,
            payload=None,
            error="HTTP 204 No Content",
        )
        fallback_meta = {
            "url": "https://api.test/official-results",
            "ok": True,
            "count": 2,
            "pages": 1,
        }
        fallback_items = [{"documentCode": "MATCH-1"}, {"documentCode": "MATCH-2"}]

        with (
            patch.object(live, "fetch_cdn_json_result", return_value=take_10, create=True),
            patch.object(
                live,
                "fetch_all_official_results",
                return_value=(fallback_meta, fallback_items),
                create=True,
            ) as fallback,
        ):
            result = live.fetch_recent_official(3242)

        self.assertEqual(result.items, fallback_items)
        self.assertEqual(result.selected_source, "full_official_fallback")
        self.assertFalse(result.degraded)
        self.assertEqual(result.sources["full_official_fallback"]["pages"], 1)
        fallback.assert_called_once_with(3242)

    def test_invalid_take_10_uses_full_official_fallback(self):
        self.assertTrue(hasattr(live, "fetch_recent_official"))
        take_10 = SimpleNamespace(
            url="https://cdn.test/take-10.json",
            ok=True,
            payload={"unexpected": "object"},
            error=None,
        )
        fallback_meta = {
            "url": "https://api.test/official-results",
            "ok": True,
            "count": 1,
            "pages": 1,
        }
        fallback_items = [{"documentCode": "MATCH-1"}]

        with (
            patch.object(live, "fetch_cdn_json_result", return_value=take_10, create=True),
            patch.object(
                live,
                "fetch_all_official_results",
                return_value=(fallback_meta, fallback_items),
                create=True,
            ) as fallback,
        ):
            result = live.fetch_recent_official(3242)

        self.assertEqual(result.items, fallback_items)
        self.assertEqual(result.selected_source, "full_official_fallback")
        self.assertIn("expected list", result.sources["take_10"]["error"])
        fallback.assert_called_once_with(3242)

    def test_marks_result_degraded_when_take_10_and_full_official_fail(self):
        self.assertTrue(hasattr(live, "fetch_recent_official"))
        take_10 = SimpleNamespace(
            url="https://cdn.test/take-10.json",
            ok=False,
            payload=None,
            error="JSONDecodeError: invalid JSON",
        )
        fallback_meta = {
            "url": "https://api.test/official-results",
            "ok": False,
            "count": 0,
            "pages": 0,
            "error": "upstream unavailable",
        }

        with (
            patch.object(live, "fetch_cdn_json_result", return_value=take_10, create=True),
            patch.object(
                live,
                "fetch_all_official_results",
                return_value=(fallback_meta, []),
                create=True,
            ),
        ):
            result = live.fetch_recent_official(3242)

        self.assertEqual(result.items, [])
        self.assertIsNone(result.selected_source)
        self.assertTrue(result.degraded)
        self.assertEqual(result.sources["full_official_fallback"]["error"], "upstream unavailable")


class OfficialResultMergeTests(unittest.TestCase):
    @staticmethod
    def normalized_match(code: str, status: str, table: str = "Table 1") -> dict:
        return {
            "match_code": code,
            "source_status": status,
            "table_no": table,
            "score": "3-1" if status == "OFFICIAL" else "2-1",
        }

    def test_official_match_replaces_live_match_with_the_same_code(self):
        live_match = self.normalized_match("MATCH-1", "LIVE")
        official_match = self.normalized_match("MATCH-1", "OFFICIAL")

        self.assertTrue(hasattr(live, "merge_normalized_matches"))
        merged = live.merge_normalized_matches([live_match], [official_match])

        self.assertEqual(merged, [official_match])

    def test_keeps_different_match_codes_in_existing_deterministic_order(self):
        live_match = self.normalized_match("MATCH-2", "LIVE", "Table 2")
        official_match = self.normalized_match("MATCH-1", "OFFICIAL", "Table 1")

        self.assertTrue(hasattr(live, "merge_normalized_matches"))
        merged = live.merge_normalized_matches([live_match], [official_match])

        self.assertEqual(merged, [live_match, official_match])

    def test_scrape_uses_recent_official_and_normalizes_full_fallback_item(self):
        live_card = {
            "documentCode": "MATCH-1",
            "resultStatus": "LIVE",
            "overallScores": "2-1",
            "tableName": "Live Table",
        }
        fallback_item = {
            "documentCode": "MATCH-1",
            "fullResults": "OFFICIAL",
            "match_card": {
                "documentCode": "MATCH-CARD-CONFLICT",
                "resultStatus": "OFFICIAL",
                "resultOverallScores": "3-1",
                "gameScores": "11-8,11-7,9-11,11-5",
                "tableName": "Official Table",
            },
        }
        original_fallback_item = copy.deepcopy(fallback_item)
        official_result = live.RecentOfficialResult(
            items=[fallback_item],
            selected_source="full_official_fallback",
            sources={"full_official_fallback": {"ok": True, "count": 1}},
            degraded=False,
        )

        with (
            patch.object(live, "fetch_live_match_ids", return_value=[{"documentCode": "MATCH-1"}]),
            patch.object(live, "fetch_matchdata_card", return_value=live_card),
            patch.object(live, "fetch_recent_official", return_value=official_result) as fetch_official,
        ):
            scraped = live.scrape_event_matches(
                3242,
                include_official=True,
            )

        self.assertIsInstance(scraped, tuple)
        matches, returned_official_result, *metadata = scraped
        fetch_official.assert_called_once_with(3242)
        self.assertIs(returned_official_result, official_result)
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["match_code"], "MATCH-1")
        self.assertEqual(matches[0]["source_status"], "OFFICIAL")
        self.assertEqual(matches[0]["score"], "3-1")
        self.assertEqual(matches[0]["table_no"], "Official Table")
        self.assertEqual(fallback_item, original_fallback_item)
        self.assertEqual(metadata, [1])

    def test_scrape_uses_outer_code_when_match_card_code_is_blank(self):
        fallback_item = {
            "documentCode": "MATCH-2",
            "match_card": {
                "documentCode": "   ",
                "resultStatus": "OFFICIAL",
                "resultOverallScores": "3-0",
            },
        }
        original_fallback_item = copy.deepcopy(fallback_item)
        official_result = live.RecentOfficialResult(
            items=[fallback_item],
            selected_source="full_official_fallback",
            sources={"full_official_fallback": {"ok": True, "count": 1}},
            degraded=False,
        )

        with (
            patch.object(live, "fetch_live_match_ids", return_value=[]),
            patch.object(live, "fetch_recent_official", return_value=official_result),
        ):
            scraped = live.scrape_event_matches(3242, include_official=True)

        matches, _, *metadata = scraped
        self.assertEqual([match["match_code"] for match in matches], ["MATCH-2"])
        self.assertEqual(fallback_item, original_fallback_item)
        self.assertEqual(metadata, [0])

    def test_failed_official_sources_leave_live_output_and_write_only_warning(self):
        live_card = {
            "documentCode": "MATCH-1",
            "resultStatus": "LIVE",
            "overallScores": "2-1",
        }
        official_result = live.RecentOfficialResult(
            items=[],
            selected_source=None,
            sources={
                "take_10": {"ok": False, "error": "HTTP 204 No Content"},
                "full_official_fallback": {"ok": False, "error": "upstream unavailable"},
            },
            degraded=True,
        )

        with (
            patch.object(live, "fetch_live_match_ids", return_value=[{"documentCode": "MATCH-1"}]),
            patch.object(live, "fetch_matchdata_card", return_value=live_card),
            patch.object(live, "fetch_recent_official", return_value=official_result),
            tempfile.TemporaryDirectory() as tmp_dir,
        ):
            scraped = live.scrape_event_matches(
                3242,
                include_official=True,
            )
            self.assertIsInstance(scraped, tuple)
            matches, returned_official_result, *metadata = scraped
            self.assertEqual(metadata, [1])
            live.write_outputs(
                Path(tmp_dir),
                3242,
                matches,
                official_result=returned_official_result,
                live_matches_count=metadata[0],
                schedule_cache_used=False,
                with_debug_files=False,
            )
            summary = json.loads(
                (Path(tmp_dir) / "_scrape_summary_live.json").read_text(encoding="utf-8")
            )

        self.assertEqual([match["match_code"] for match in matches], ["MATCH-1"])
        self.assertEqual(summary["errors"], [])
        self.assertEqual(len(summary["warnings"]), 1)
        self.assertTrue(summary["degraded"])
        self.assertIsNone(summary["selected_official_source"])
        self.assertEqual(summary["official_sources"], official_result.sources)

    def test_scrape_without_official_returns_empty_official_result(self):
        with (
            patch.object(live, "fetch_live_match_ids", return_value=[]),
            patch.object(live, "fetch_recent_official") as fetch_official,
        ):
            scraped = live.scrape_event_matches(3242)

        self.assertIsInstance(scraped, tuple)
        matches, official_result, *metadata = scraped
        self.assertEqual(matches, [])
        self.assertEqual(official_result, live.RecentOfficialResult([], None, {}, False))
        self.assertEqual(metadata, [0])
        fetch_official.assert_not_called()

    def test_write_outputs_counts_only_live_normalized_matches(self):
        self.assertIn("live_matches_count", inspect.signature(live.write_outputs).parameters)
        matches = [
            self.normalized_match("MATCH-1", "LIVE"),
            self.normalized_match("MATCH-2", "OFFICIAL"),
        ]

        with tempfile.TemporaryDirectory() as tmp_dir:
            live.write_outputs(
                Path(tmp_dir),
                3242,
                matches,
                official_result=live.RecentOfficialResult([], None, {}, False),
                live_matches_count=1,
                schedule_cache_used=False,
                with_debug_files=False,
            )
            normalized = json.loads(
                (Path(tmp_dir) / "GetLiveResult.json").read_text(encoding="utf-8")
            )

        self.assertEqual(normalized["summary"]["sources"]["cdn_live_matches"]["count"], 1)

    def test_schedule_window_probes_live_matchdata_when_livematchids_is_empty(self):
        schedule_payload = [
            {
                "Competition": {
                    "Unit": [
                        {
                            "Code": "TTEXTEAM--------------GP0100100000",
                            "SubEvent": "Mixed Teams",
                            "Round": "GP01",
                            "StartDate": "2026-11-29T19:30:00",
                            "Location": "T01",
                            "ScheduleStatus": "Start List",
                        },
                        {
                            "Code": "TTEXTEAM--------------GP0100990000",
                            "SubEvent": "Mixed Teams",
                            "Round": "GP01",
                            "StartDate": "2026-11-30T10:00:00",
                            "Location": "T01",
                            "ScheduleStatus": "Scheduled",
                        },
                    ]
                }
            }
        ]
        live_card = {
            "eventId": "3378",
            "documentCode": "TTEXTEAM--------------GP0100100000--------",
            "subEventName": "Mixed Teams",
            "subEventDescription": "Mixed Teams - Group 1 - Match 10",
            "resultStatus": "LIVE",
            "overallScores": "0-0",
            "resultOverallScores": "0-0,0-0,0-0",
            "teamMatchScoresSummary": "2-0",
            "tableName": "Table 1",
            "competitiors": [
                {"competitiorName": "China", "competitiorOrg": "CHN"},
                {"competitiorName": "India", "competitiorOrg": "IND"},
            ],
            "teamParentData": {
                "extended_info": {
                    "matches": [
                        {
                            "match_result": {
                                "documentCode": "TTEXTEAM--------------GP0100100001--------",
                                "competitiors": [
                                    {"competitiorName": "SUN Yingsha / WANG Chuqin", "competitiorOrg": "CHN"},
                                    {"competitiorName": "Manika BATRA / Sathiyan GNANASEKARAN", "competitiorOrg": "IND"},
                                ],
                                "resultOverallScores": "2-0",
                                "resultsGameScores": "12-10,11-8",
                            }
                        }
                    ]
                }
            },
        }
        fetched_codes = []

        def fake_fetch_card(event_id, code):
            fetched_codes.append(code)
            if code == "TTEXTEAM--------------GP0100100000":
                return live_card
            return None

        now_utc = live.datetime(2026, 11, 29, 11, 58, tzinfo=live.timezone.utc)
        with (
            patch.object(live, "fetch_live_match_ids", return_value=[]),
            patch.object(live, "fetch_matchdata_card", side_effect=fake_fetch_card),
        ):
            matches, _official, live_count = live.scrape_event_matches(
                3378,
                include_official=False,
                schedule_payload=schedule_payload,
                event_time_zone="Asia/Shanghai",
                now_utc=now_utc,
            )

        self.assertEqual(fetched_codes, ["TTEXTEAM--------------GP0100100000"])
        self.assertEqual(live_count, 1)
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["source_status"], "LIVE")
        self.assertEqual(matches[0]["score"], "2-0")
        self.assertEqual(len(matches[0]["individual_matches"]), 1)

    def test_fetch_live_match_ids_prefers_running_events_and_falls_back_to_legacy(self):
        running_items = [{"e": "3378", "d": "TTEXTEAM--------------GP0100130000--------", "s": "Mixed Team"}]
        seen_paths = []

        def fake_running_ok(path, retries=2):
            seen_paths.append(path)
            return live.JsonFetchResult(url=f"{live.CDN_BASE}{path}", ok=True, payload=running_items, error=None)

        with patch.object(live, "fetch_cdn_json_result", side_effect=fake_running_ok):
            result = live.fetch_live_match_ids(3378)

        self.assertEqual(result, running_items)
        self.assertEqual(len(seen_paths), 1)
        self.assertIn("/websitestaticapifiles/running-events/3378/3378_livematchids.json?q=", seen_paths[0])

        fallback_paths = []

        def fake_running_404(path, retries=2):
            fallback_paths.append(path)
            if "/running-events/" in path:
                return live.JsonFetchResult(url=f"{live.CDN_BASE}{path}", ok=False, payload=None, error="HTTPError: 404")
            return live.JsonFetchResult(
                url=f"{live.CDN_BASE}{path}",
                ok=True,
                payload=[{"documentCode": "LEGACY-1"}],
                error=None,
            )

        with patch.object(live, "fetch_cdn_json_result", side_effect=fake_running_404):
            fallback_result = live.fetch_live_match_ids(3242)

        self.assertEqual(fallback_result, [{"documentCode": "LEGACY-1"}])
        self.assertEqual(len(fallback_paths), 2)
        self.assertIn("/running-events/3242/", fallback_paths[0])
        self.assertIn("/websitestaticapifiles/3242/3242_livematchids.json", fallback_paths[1])

    def test_scrape_accepts_compact_d_field_in_running_events_livematchids(self):
        live_card = {
            "documentCode": "TTEXTEAM--------------GP0100130000--------",
            "subEventName": "Mixed Teams",
            "resultStatus": "LIVE",
            "teamMatchScoresSummary": "6-2",
            "competitiors": [
                {"competitiorName": "KOR", "competitiorOrg": "KOR"},
                {"competitiorName": "SWE", "competitiorOrg": "SWE"},
            ],
        }
        with (
            patch.object(
                live,
                "fetch_live_match_ids",
                return_value=[{"e": "3378", "d": "TTEXTEAM--------------GP0100130000--------"}],
            ),
            patch.object(live, "fetch_matchdata_card", return_value=live_card) as fetch_card,
        ):
            matches, _, live_count = live.scrape_event_matches(3378, include_official=False)

        fetch_card.assert_called_once_with(3378, "TTEXTEAM--------------GP0100130000")
        self.assertEqual(live_count, 1)
        self.assertEqual(matches[0]["score"], "6-2")

    def test_fetch_matchdata_card_uses_utc_timestamp_and_falls_back_to_cms_on_empty_rubbers(self):
        cdn_empty_shell = {
            "documentCode": "TTEXTEAM--------------GP0200110000--------",
            "resultStatus": "LIVE",
            "teamMatchScoresSummary": "5-3",
            "teamParentData": {
                "extended_info": {
                    "matches": [
                        {"value": "TTEXTEAM--------------GP0200110001--------", "match_result": None},
                        {"value": "TTEXTEAM--------------GP0200110002--------", "match_result": None},
                    ]
                }
            },
        }
        cms_complete = {
            "documentCode": "TTEXTEAM--------------GP0200110000--------",
            "resultStatus": "LIVE",
            "teamMatchScoresSummary": "5-3",
            "teamParentData": {
                "extended_info": {
                    "matches": [
                        {
                            "value": "TTEXTEAM--------------GP0200110001--------",
                            "match_result": {
                                "documentCode": "TTEXTEAM--------------GP0200110001--------",
                                "resultStatus": "OFFICIAL",
                                "overallScores": "3-0",
                                "gameScores": "11-7,11-9,11-8",
                                "competitiors": [
                                    {"competitiorName": "Player A", "competitiorOrg": "RUS"},
                                    {"competitiorName": "Player B", "competitiorOrg": "POL"},
                                ],
                            },
                        },
                        {
                            "value": "TTEXTEAM--------------GP0200110002--------",
                            "match_result": {
                                "documentCode": "TTEXTEAM--------------GP0200110002--------",
                                "resultStatus": "LIVE",
                                "overallScores": "1-1",
                                "gameScores": "8-11,11-5,5-9",
                                "competitiors": [
                                    {"competitiorName": "Player C", "competitiorOrg": "RUS"},
                                    {"competitiorName": "Player D", "competitiorOrg": "POL"},
                                ],
                            },
                        },
                    ]
                }
            },
        }
        seen_paths = []

        def fake_cdn(path, retries=2):
            seen_paths.append(path)
            return cdn_empty_shell

        with (
            patch.object(live, "utc_cache_bust_token", return_value="2026-11-30T11:01:52.000Z"),
            patch.object(live, "fetch_cdn_json", side_effect=fake_cdn),
            patch.object(live, "fetch_cms_match_card_details", return_value=cms_complete) as cms_mock,
        ):
            card = live.fetch_matchdata_card(3378, "TTEXTEAM--------------GP0200110000")

        self.assertEqual(
            seen_paths,
            ["/matchdata/3378/TTEXTEAM--------------GP0200110000--------.json?q=2026-11-30T11:01:52.000Z"],
        )
        cms_mock.assert_called_once_with(3378, "TTEXTEAM--------------GP0200110000")
        self.assertIs(card, cms_complete)

    def test_fetch_recent_official_uses_minimal_cdn_and_skips_existing_official_codes(self):
        minimal_payload = [
            {"documentCode": "TTEXTEAM--------------GP0100120000--------", "fullResults": "OFFICIAL"},
            {"documentCode": "TTEXTEAM--------------GP0100010000--------", "fullResults": "OFFICIAL"},
        ]
        new_card = {
            "documentCode": "TTEXTEAM--------------GP0100120000--------",
            "resultStatus": "OFFICIAL",
            "teamMatchScoresSummary": "8-1",
        }

        def fake_cdn_result(path, retries=2):
            if "take_10" in path:
                return live.JsonFetchResult(url=f"{live.CDN_BASE}{path}", ok=False, payload=None, error="HTTPError: 404")
            if "officialresult_minimal.json" in path:
                return live.JsonFetchResult(url=f"{live.CDN_BASE}{path}", ok=True, payload=minimal_payload, error=None)
            raise AssertionError(f"unexpected path: {path}")

        with (
            patch.object(live, "fetch_cdn_json_result", side_effect=fake_cdn_result),
            patch.object(live, "fetch_matchdata_card", return_value=new_card) as fetch_card,
            patch.object(live, "fetch_all_official_results") as full_fallback,
        ):
            result = live.fetch_recent_official(
                3378,
                existing_official_codes={"TTEXTEAM--------------GP0100010000"},
            )

        self.assertFalse(result.degraded)
        self.assertEqual(result.selected_source, "officialresult_minimal")
        self.assertEqual(result.items, [new_card])
        self.assertEqual(result.sources["officialresult_minimal"]["total"], 2)
        self.assertEqual(result.sources["officialresult_minimal"]["candidate_count"], 1)
        fetch_card.assert_called_once_with(3378, "TTEXTEAM--------------GP0100120000")
        full_fallback.assert_not_called()

    def test_load_existing_official_codes_requires_rubbers_for_non_walkover_team_ties(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "ittf.db"
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE current_event_team_ties (
                    current_team_tie_id INTEGER PRIMARY KEY,
                    event_id INTEGER,
                    external_match_code TEXT,
                    status TEXT,
                    source_status TEXT,
                    match_score TEXT
                );
                CREATE TABLE current_event_matches (
                    current_match_id INTEGER PRIMARY KEY,
                    event_id INTEGER,
                    current_team_tie_id INTEGER,
                    external_match_code TEXT,
                    status TEXT,
                    source_status TEXT,
                    match_score TEXT
                );
                INSERT INTO current_event_team_ties VALUES
                    (1, 3378, 'TIE-DONE', 'completed', 'OFFICIAL', '8-1'),
                    (2, 3378, 'TIE-NO-RUBBERS', 'completed', 'OFFICIAL', '8-2'),
                    (3, 3378, 'TIE-WO', 'walkover', 'OFFICIAL', '8-0'),
                    (4, 3378, 'TIE-LIVE', 'live', 'LIVE', '5-1');
                INSERT INTO current_event_matches VALUES
                    (10, 3378, 1, 'TIE-DONE::R1', 'completed', 'OFFICIAL', '3-0'),
                    (11, 3378, NULL, 'INDIV-DONE', 'completed', 'OFFICIAL', '3-1'),
                    (12, 3378, NULL, 'INDIV-LIVE', 'live', 'LIVE', '1-1');
                """
            )
            conn.commit()
            conn.close()

            codes = live.load_existing_official_codes(db_path, 3378)

        self.assertEqual(codes, {"TIE-DONE", "TIE-WO", "INDIV-DONE"})

    def test_main_prints_degradation_warnings_to_stdout(self):
        official_result = live.RecentOfficialResult(
            items=[],
            selected_source=None,
            sources={
                "take_10": {"ok": False, "error": "HTTPError: 404"},
                "officialresult_minimal": {"ok": False, "error": "HTTPError: 404"},
                "full_official_fallback": {"ok": False, "error": "upstream unavailable"},
            },
            degraded=True,
        )
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp_dir:
            argv = [
                "scrape_wtt_live_matches.py",
                "--event-id",
                "3378",
                "--live-event-data-root",
                tmp_dir,
                "--db-path",
                str(Path(tmp_dir) / "missing.db"),
                "--include-official",
            ]
            with (
                patch.object(sys, "argv", argv),
                patch.object(live, "scrape_event_matches", return_value=([], official_result, 0)),
                redirect_stdout(stdout),
            ):
                rc = live.main()

        self.assertEqual(rc, 0)
        output = stdout.getvalue()
        self.assertIn("WARNING: Official results are unavailable", output)
        self.assertIn("WARNING source=full_official_fallback error=upstream unavailable", output)


if __name__ == "__main__":
    unittest.main()
