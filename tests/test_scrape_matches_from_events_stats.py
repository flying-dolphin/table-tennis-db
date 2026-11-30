import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import scrape_matches_from_events as scraper


def stats_data():
    return {
        "n": {"1": "TAULER Norbert", "2": "GUNDUZ Ibrahim", "3": "PARTNER One", "4": "PARTNER Two"},
        "m": {"10667994": {
            "e": "MS", "r": "Preliminary", "k": 100, "gn": 0,
            "a": [[1, "ESP"]], "x": [[2, "TUR"]],
            "ra": 2, "rx": 3, "w": "X",
            "g": [[2, 11], [4, 11], [14, 12], [11, 9], [4, 11]],
        }},
    }


class EventStatsTests(unittest.TestCase):
    def test_new_and_legacy_event_ids(self):
        self.assertEqual(scraper.event_id_from_url("https://results.ittf.link/index.php/event-stats?tid=3257"), "3257")
        self.assertEqual(scraper.event_id_from_url("https://results.ittf.link/index.php/event-matches/list/68?abc=460"), "460")

    def test_preserves_original_sides_scores_and_winner(self):
        match = scraper.parse_event_stats_data(stats_data(), "Event 2026")[0]
        self.assertEqual(match["source_row_id"], "10667994")
        self.assertEqual(match["side_a"], ["TAULER Norbert (ESP)"])
        self.assertEqual(match["side_b"], ["GUNDUZ Ibrahim (TUR)"])
        self.assertEqual(match["match_score"], "2-3")
        self.assertEqual(match["games"][0], {"player": 2, "opponent": 11})
        self.assertEqual(match["games_display"][0], "2:11")
        self.assertEqual(match["winner"], "GUNDUZ Ibrahim (TUR)")
        self.assertEqual(match["round"], "Preliminary")
        self.assertEqual(match["stage"], "")
        self.assertEqual(match["event"], "Event 2026")

    def test_doubles_keep_both_players_per_side(self):
        data = stats_data()
        m = data["m"]["10667994"]
        m.update(e="XD", a=[[1, "ESP"], [3, "ESP"]], x=[[2, "TUR"], [4, "TUR"]])
        match = scraper.parse_event_stats_data(data, "Event 2026")[0]
        self.assertEqual(len(match["side_a"]), 2)
        self.assertEqual(len(match["side_b"]), 2)
        self.assertEqual(match["winner"], "GUNDUZ Ibrahim (TUR) / PARTNER Two (TUR)")

    def test_rejects_missing_names_or_incomplete_match_data(self):
        for field in ("a", "ra", "g", "w"):
            data = stats_data()
            del data["m"]["10667994"][field]
            with self.subTest(field=field), self.assertRaises(ValueError):
                scraper.parse_event_stats_data(data, "Event 2026")
        data = stats_data()
        del data["n"]["1"]
        with self.assertRaises(ValueError):
            scraper.parse_event_stats_data(data, "Event 2026")

    def test_empty_matches_are_valid_but_missing_map_is_not(self):
        data = stats_data()
        data["m"] = {}
        self.assertEqual(scraper.parse_event_stats_data(data, "Event 2026"), [])
        with self.assertRaises(ValueError):
            scraper.parse_event_stats_data({}, "Event 2026")

    def test_rejects_inconsistent_winner_and_game_scores(self):
        for change in ({"w": "A"}, {"ra": 1}, {"g": [[11, 2]]}):
            data = stats_data()
            data["m"]["10667994"].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                scraper.parse_event_stats_data(data, "Event 2026")

    def test_stats_path_bypasses_legacy_pagination_and_checks_total(self):
        page = MagicMock()
        page.url = "https://results.ittf.link/index.php/event-stats?tid=3257"
        page.locator.return_value.count.return_value = 1
        page.locator.return_value.first.inner_text.return_value = "1"
        page.locator.return_value.first.text_content.return_value = json.dumps(stats_data())
        with tempfile.TemporaryDirectory() as directory, patch.object(scraper, "guarded_goto"), patch.object(
            scraper, "get_event_title_from_page", return_value="Event 2026"
        ), patch.object(scraper, "read_initial_page_info") as legacy:
            payload = scraper.scrape_event_url(page, page.url, Path(directory), scraper.DelayConfig(0, 0, 0, 0), 500)
            self.assertEqual(len(payload["matches"]), 1)
            self.assertTrue(Path(payload["output_file"]).exists())
            legacy.assert_not_called()
            page.locator.return_value.first.inner_text.return_value = "2"
            with patch.object(scraper, "DEFAULT_PROBLEMATIC_OUTPUT_DIR", directory), self.assertRaisesRegex(RuntimeError, "Record count mismatch"):
                scraper.scrape_event_url(page, page.url, Path(directory), scraper.DelayConfig(0, 0, 0, 0), 500)


class EventMatchesRiskHardeningTests(unittest.TestCase):
    def _base_args(self, root: Path, urls: list[str], **overrides):
        args = scraper.build_parser().parse_args([
            "--output-dir", str(root / "orig"),
            "--checkpoint", str(root / "checkpoint.json"),
            "--db-path", str(root / "ittf.db"),
            "--storage-state", str(root / "storage.json"),
            "--min-delay", "0",
            "--max-delay", "0",
            "--min-event-gap", "0",
            "--max-event-gap", "0",
            *[arg for u in urls for arg in ("--url", u)],
        ])
        for key, value in overrides.items():
            setattr(args, key, value)
        return args

    def test_filter_skips_filtering_only_events_without_opening_browser(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_path = root / "ittf.db"
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE event_categories (id INTEGER PRIMARY KEY, filtering_only INTEGER)")
            conn.execute("CREATE TABLE events (event_id INTEGER PRIMARY KEY, event_category_id INTEGER)")
            conn.execute("INSERT INTO event_categories VALUES (1, 1)")
            conn.execute("INSERT INTO events VALUES (3257, 1)")
            conn.commit()
            conn.close()

            args = self._base_args(
                root,
                ["https://results.ittf.link/index.php/event-stats?tid=3257"],
                filter=True,
            )
            with patch("scrape_matches_from_events.open_browser_page") as open_browser:
                rc = scraper.run(args)

        self.assertEqual(rc, 0)
        open_browser.assert_not_called()

    def test_active_cooldown_aborts_before_opening_browser(self):
        from datetime import datetime, timedelta, timezone
        from lib.checkpoint import CheckpointStore

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            ck_path = root / "checkpoint.json"
            ck = CheckpointStore(ck_path)
            until = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
            ck.mark_failed("event-matches|event:3257", "HTTP 429", meta={"resume_not_before": until})

            args = self._base_args(
                root,
                ["https://results.ittf.link/index.php/event-stats?tid=3257"],
            )
            with patch("scrape_matches_from_events.open_browser_page") as open_browser:
                rc = scraper.run(args)

        self.assertEqual(rc, 3)
        open_browser.assert_not_called()

    def test_guarded_goto_uses_sleep_first_and_no_retries(self):
        page = MagicMock()
        page.url = "https://results.ittf.link/index.php/event-stats?tid=3257"
        page.locator.return_value.count.return_value = 1
        page.locator.return_value.first.inner_text.return_value = "1"
        page.locator.return_value.first.text_content.return_value = json.dumps(stats_data())
        with tempfile.TemporaryDirectory() as directory, patch.object(
            scraper, "guarded_goto"
        ) as goto_mock, patch.object(scraper, "get_event_title_from_page", return_value="Event 2026"):
            scraper.scrape_event_url(page, page.url, Path(directory), scraper.DelayConfig(5, 10, 25, 45), 500)
        self.assertTrue(goto_mock.call_args.kwargs["sleep_first"])
        self.assertEqual(goto_mock.call_args.kwargs["retries"], 0)
        self.assertFalse(goto_mock.call_args.kwargs["retry_risk_responses"])

    def test_batch_auto_sleeps_and_forwards_cdp_only(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            urls = [f"https://results.ittf.link/index.php/event-stats?tid={tid}" for tid in (101, 102, 103)]
            args = self._base_args(
                root,
                urls,
                cdp_only=True,
                max_events_per_run=2,
                batch_wait_minutes=10.0,
            )
            page = MagicMock()
            with (
                patch("patchright.sync_api.sync_playwright"),
                patch("scrape_matches_from_events.open_browser_page", return_value=(True, MagicMock(), MagicMock(), page)) as open_browser,
                patch("scrape_matches_from_events.verify_cdp_session_or_prompt"),
                patch("scrape_matches_from_events.scrape_event_url", return_value={"matches": []}) as scrape_mock,
                patch("scrape_matches_from_events.human_sleep"),
                patch("scrape_matches_from_events.time.sleep") as sleep_mock,
                patch("scrape_matches_from_events.close_browser_page"),
            ):
                rc = scraper.run(args)

        self.assertEqual(rc, 0)
        self.assertTrue(open_browser.call_args.kwargs["cdp_only"])
        self.assertEqual(scrape_mock.call_count, 3)
        sleep_mock.assert_called_once_with(600.0)

    def test_consecutive_errors_circuit_breaker_stops_early(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            urls = [f"https://results.ittf.link/index.php/event-stats?tid={tid}" for tid in (101, 102, 103, 104)]
            args = self._base_args(root, urls, max_consecutive_errors=2)
            page = MagicMock()
            with (
                patch("patchright.sync_api.sync_playwright"),
                patch("scrape_matches_from_events.open_browser_page", return_value=(True, MagicMock(), MagicMock(), page)),
                patch("scrape_matches_from_events.verify_cdp_session_or_prompt"),
                patch("scrape_matches_from_events.scrape_event_url", side_effect=RuntimeError("boom")) as scrape_mock,
                patch("scrape_matches_from_events.raise_if_event_risk"),
                patch("scrape_matches_from_events.human_sleep"),
                patch("scrape_matches_from_events.close_browser_page"),
            ):
                rc = scraper.run(args)

        self.assertEqual(rc, 4)
        self.assertEqual(scrape_mock.call_count, 2)

    def test_suspension_records_cooldown_in_checkpoint(self):
        from lib.anti_bot import RiskControlTriggered

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            urls = ["https://results.ittf.link/index.php/event-stats?tid=3257"]
            args = self._base_args(root, urls)
            page = MagicMock()
            page.url = urls[0]
            page.inner_text.return_value = (
                "Access suspended. Your access to this page is suspended until 11 Dec 2026, 10:55 UTC."
            )
            page.title.return_value = "Access suspended"
            with (
                patch("patchright.sync_api.sync_playwright"),
                patch("scrape_matches_from_events.open_browser_page", return_value=(True, MagicMock(), MagicMock(), page)),
                patch("scrape_matches_from_events.verify_cdp_session_or_prompt"),
                patch(
                    "scrape_matches_from_events.scrape_event_url",
                    side_effect=RiskControlTriggered("risk text detected: access suspended", status=403, retry_after_sec=3600.0),
                ),
                patch("scrape_matches_from_events.close_browser_page"),
            ):
                rc = scraper.run(args)

            ck_data = json.loads((root / "checkpoint.json").read_text(encoding="utf-8"))
            self.assertEqual(rc, 3)
            self.assertIn("resume_not_before", ck_data["failed"]["event-matches|event:3257"]["meta"])


if __name__ == "__main__":
    unittest.main()
