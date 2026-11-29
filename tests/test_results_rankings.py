import sys
import json
import sqlite3
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import MagicMock, patch


SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from lib.checkpoint import CheckpointStore
from lib.anti_bot import RiskControlTriggered
import scrape_results_rankings as rankings
from scrape_results_rankings import (
    add_risk_meta,
    build_results_resume_url,
    build_results_checkpoint_meta,
    click_results_page_offset,
    build_output_payload,
    describe_results_page_html,
    extract_results_reported_total,
    extract_results_page_urls,
    find_completed_results_output,
    find_resumable_results_output,
    get_completed_results_offsets,
    find_db_profile_candidates,
    is_results_snapshot_complete,
    is_results_snapshot_usable,
    log_existing_results_tabs,
    parse_results_ranking_html,
    plan_missing_results_page_offsets,
    recover_missing_players_from_db,
    recover_missing_profiles_with_browser,
    recover_missing_results_pages,
    navigate_results_page_offset,
    parse_wr_data_rankings,
    require_results_display_100,
    scrape_results_rankings,
    select_profiles_to_refresh,
    select_results_display_100,
    wait_for_results_page_html,
    wait_for_results_page_ready,
    validate_partial_results_snapshot,
    validate_live_page_against_partial,
    validate_scraped_results_count,
)


class ParseResultsRankingHtmlTests(unittest.TestCase):
    def test_extracts_player_id_country_code_and_profile_url_from_ranking_table(self):
        html = """
        <table id="list_58_com_fabrik_58">
          <tbody>
            <tr class="fabrik_row">
              <td></td><td>1</td><td></td><td>9875</td>
              <td><a href="../index.php/player-profile/list/60?resetfilters=1&amp;vw_profiles___player_id_raw=131163&amp;vw_profiles___Name_raw=SUN Yingsha">SUN Yingsha</a></td>
              <td><img title="CHN" src="/images/stories/flags/CHN.png"></td>
              <td>CHINA</td><td>ASIA</td>
            </tr>
          </tbody>
        </table>
        """

        rows = parse_results_ranking_html(html, top_n=10)

        self.assertEqual(
            rows,
            [
                {
                    "rank": 1,
                    "name": "SUN Yingsha",
                    "english_name": "SUN Yingsha",
                    "points": 9875,
                    "country": "CHINA",
                    "country_code": "CHN",
                    "continent": "ASIA",
                    "player_id": "131163",
                    "profile_url": "https://results.ittf.link/index.php/player-profile/list/60?resetfilters=1&vw_profiles___player_id_raw=131163&vw_profiles___Name_raw=SUN Yingsha",
                }
            ],
        )

    def test_extracts_player_id_from_pid_profile_url(self):
        html = """
        <table id="list_58_com_fabrik_58">
          <tbody>
            <tr class="fabrik_row">
              <td></td><td>901</td><td></td><td>1</td>
              <td><a href="/../index.php/player-profile?pid=220550">SEAL Manisha</a></td>
              <td><img title="IND" src="/images/stories/flags/IND.png"></td>
              <td>INDIA</td><td>ASIA</td>
            </tr>
          </tbody>
        </table>
        """

        rows = parse_results_ranking_html(html, top_n=10)

        self.assertEqual(rows[0]["player_id"], "220550")
        self.assertEqual(
            rows[0]["profile_url"],
            "https://results.ittf.link/index.php/player-profile?pid=220550",
        )

    def test_falls_back_to_embedded_fabrik_json_when_dom_rows_are_missing(self):
        html = """
        <script>
        {"data":{"fab_rank_ws___Num":2,"fab_rank_ws___Position_raw":2,
        "fab_rank_ws___Points_raw":8865,
        "fab_rank_ws___Name":"<a href='..\\/index.php\\/player-profile\\/list\\/60?resetfilters=1&vw_profiles___player_id_raw=121411&vw_profiles___Name_raw=WANG Manyu'>WANG Manyu<\\/a>",
        "fab_rank_ws___Name_raw":"WANG Manyu",
        "fab_rank_ws___Flag":"<img title='CHN'>",
        "fab_rank_ws___Country_raw":"CHN",
        "fab_rank_ws___Country":"CHINA",
        "fab_rank_ws___ITTF_raw":"ASIA",
        "fab_rank_ws___PID_raw":121411}}
        </script>
        """

        rows = parse_results_ranking_html(html, top_n=10)

        self.assertEqual(rows[0]["rank"], 2)
        self.assertEqual(rows[0]["name"], "WANG Manyu")
        self.assertEqual(rows[0]["country_code"], "CHN")
        self.assertEqual(rows[0]["player_id"], "121411")


class ProfileScopeSelectionTests(unittest.TestCase):
    @staticmethod
    def _row(rank: int, country_code: str) -> dict:
        return {
            "rank": rank,
            "name": f"Player {rank}",
            "country_code": country_code,
            "player_id": str(100000 + rank),
            "profile_url": f"https://results.ittf.link/profile?vw_profiles___player_id_raw={100000 + rank}",
        }

    def test_weekly_selects_top_100_and_all_chn_players(self):
        rankings = [
            self._row(1, "JPN"),
            self._row(100, "KOR"),
            self._row(101, "GER"),
            self._row(250, "CHN"),
            self._row(900, "CHN"),
            self._row(901, "USA"),
        ]

        selected = select_profiles_to_refresh(rankings, "weekly")

        self.assertEqual([row["rank"] for row in selected], [1, 100, 250, 900])

    def test_monthly_selects_every_ranked_player(self):
        rankings = [self._row(rank, "AAA") for rank in range(1, 5)]

        selected = select_profiles_to_refresh(rankings, "monthly")

        self.assertEqual(len(selected), 4)

    def test_unknown_scope_defaults_to_weekly(self):
        rankings = [self._row(1, "JPN"), self._row(150, "CHN"), self._row(500, "USA")]

        selected = select_profiles_to_refresh(rankings, None)

        self.assertEqual([row["rank"] for row in selected], [1, 150])

    def test_weekly_respects_custom_top_n(self):
        rankings = [self._row(rank, "AAA") for rank in range(1, 11)]

        selected = select_profiles_to_refresh(rankings, "weekly", weekly_top_n=5)

        self.assertEqual([row["rank"] for row in selected], [1, 2, 3, 4, 5])


class ResultsDisplaySizeTests(unittest.TestCase):
    def setUp(self):
        ready = patch("scrape_results_rankings.wait_for_results_display_ready", return_value=True)
        ready.start()
        self.addCleanup(ready.stop)

    @staticmethod
    def _ranking_html(row_count: int, total_pages: int = 10, total: int = 958) -> str:
        rows = "".join(
            f"""
            <tr><td></td><td>{rank}</td><td></td><td>1</td>
              <td><a href="/profile?vw_profiles___player_id_raw={100000 + rank}">Player {rank}</a></td>
              <td><img title="AAA"></td><td>AAA</td><td>EUROPE</td>
            </tr>
            """
            for rank in range(1, row_count + 1)
        )
        return (
            f'<div class="list-footer">Page 1 of {total_pages} Total: {total}</div>'
            f'<table id="list_58_com_fabrik_58"><tbody>{rows}</tbody></table>'
        )

    def test_selects_display_100_and_verifies_rows_and_pagination(self):
        page = MagicMock()
        locator = MagicMock()
        locator.count.return_value = 1
        locator.is_visible.return_value = True
        locator.input_value.side_effect = ["25", "100"]
        page.locator.return_value.first = locator
        page.content.return_value = self._ranking_html(100)

        selected = select_results_display_100(page, timeout_sec=0.1, poll_sec=0)

        self.assertTrue(selected)
        locator.select_option.assert_called_once_with("100")

    def test_reports_existing_manual_ranking_tab_without_navigation(self):
        manual = MagicMock()
        manual.url = "https://results.ittf.link/index.php/ittf-rankings/ittf-ranking-women-singles/list/58?limitstart58=0"
        manual.content.return_value = self._ranking_html(100)
        manual.locator.return_value.first.count.return_value = 1
        manual.locator.return_value.first.input_value.return_value = "100"
        active = MagicMock()
        context = MagicMock()
        context.pages = [manual, active]

        with self.assertLogs("ittf_results_rankings", level="INFO") as logs:
            log_existing_results_tabs(context, active, "women")

        self.assertIn("selected=100", logs.output[0])
        self.assertIn("dom_valid_rows': 100", logs.output[0])
        manual.goto.assert_not_called()

    def test_rejects_display_100_when_page_still_contains_25_rows(self):
        page = MagicMock()
        locator = MagicMock()
        locator.count.return_value = 1
        locator.is_visible.return_value = True
        locator.input_value.return_value = "100"
        page.locator.return_value.first = locator
        page.content.return_value = self._ranking_html(25, total_pages=39)

        page.url = "https://results.ittf.link/ranking"
        with self.assertLogs("ittf_results_rankings", level="WARNING") as logs:
            selected = select_results_display_100(page, timeout_sec=0, poll_sec=0)

        self.assertFalse(selected)
        self.assertIn("selected=100", logs.output[-1])
        self.assertIn("dom_valid_rows': 25", logs.output[-1])

    def test_rejects_100_row_table_with_stale_25_row_pagination_links(self):
        page = MagicMock()
        page.url = "https://results.ittf.link/ranking"
        locator = MagicMock()
        locator.count.return_value = 1
        locator.is_visible.return_value = True
        locator.input_value.return_value = "100"
        page.locator.return_value.first = locator
        page.content.return_value = self._ranking_html(100) + (
            '<div class="pagination"><a rel="next" href="/ranking?limitstart58=25">Next</a></div>'
        )

        with self.assertLogs("ittf_results_rankings", level="WARNING") as logs:
            selected = select_results_display_100(page, timeout_sec=0, poll_sec=0)

        self.assertFalse(selected)
        self.assertIn("pagination_offsets': [25]", logs.output[-1])

    def test_requires_verified_display_100(self):
        page = MagicMock()
        with patch("scrape_results_rankings.select_results_display_100", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "Display # = 100"):
                require_results_display_100(page)

    def test_navigates_distant_page_using_pagination_controls(self):
        page = MagicMock()
        page.url = "https://results.ittf.link/ranking"
        current_page = 1

        def current_html():
            return f'<div class="list-footer">Page {current_page} of 10 Total: 997</div>'

        def click(_page, *, offset, **_kwargs):
            nonlocal current_page
            if offset != current_page * 100:
                return False
            current_page += 1
            return True

        page.content.side_effect = current_html
        with patch("scrape_results_rankings.click_results_page_offset", side_effect=click) as clicks, patch(
            "scrape_results_rankings.wait_for_results_page_html", side_effect=lambda *_a, **_kw: current_html()
        ):
            navigate_results_page_offset(
                page,
                offset=300,
                page_size=100,
                reported_total=997,
                delay_cfg=MagicMock(),
            )

        self.assertEqual(current_page, 4)
        attempted_offsets = [call.kwargs["offset"] for call in clicks.call_args_list]
        self.assertIn(100, attempted_offsets)
        self.assertIn(200, attempted_offsets)
        self.assertEqual(attempted_offsets[-1], 300)

    def test_verifies_display_100_while_browser_is_on_last_page(self):
        page = MagicMock()
        locator = MagicMock()
        locator.count.return_value = 1
        locator.is_visible.return_value = True
        locator.input_value.return_value = "100"
        page.locator.return_value.first = locator
        page.content.return_value = self._ranking_html(58, total_pages=10).replace(
            "Page 1 of 10 Total: 958",
            "Page 10 of 10 Total: 958",
        )

        selected = select_results_display_100(page, timeout_sec=0, poll_sec=0)

        self.assertTrue(selected)

    def test_waits_for_table_to_finish_rendering_after_active_page_changes(self):
        page = MagicMock()
        page.url = "https://results.ittf.link/ranking/list/58?limitstart58=100"
        page.content.side_effect = [
            self._ranking_html(35).replace(
                "Page 1 of 10 Total: 958",
                "Page 2 of 10 Total: 980",
            ),
            self._ranking_html(35).replace(
                "Page 1 of 10 Total: 958",
                "Page 2 of 10 Total: 980",
            ),
            self._ranking_html(100).replace(
                "Page 1 of 10 Total: 958",
                "Page 2 of 10 Total: 980",
            ),
            self._ranking_html(100).replace(
                "Page 1 of 10 Total: 958",
                "Page 2 of 10 Total: 980",
            ),
        ]

        with patch("scrape_results_rankings.time.sleep"):
            ready = wait_for_results_page_ready(
                page,
                expected_page=2,
                page_size=100,
                reported_total=980,
                timeout_sec=1,
                poll_sec=0,
            )

        self.assertTrue(ready)
        self.assertEqual(page.content.call_count, 4)

    def test_page_wait_stops_immediately_on_rate_limit_and_uses_site_countdown(self):
        page = MagicMock()
        page.url = "https://results.ittf.link/ranking"
        page.inner_text.return_value = "429 Too many requests. 3525s remaining"
        page.title.return_value = "Too many requests"

        with self.assertRaises(RiskControlTriggered) as raised:
            wait_for_results_page_html(
                page,
                expected_page=2,
                page_size=100,
                reported_total=997,
                timeout_sec=0,
            )

        self.assertEqual(raised.exception.status, 429)
        self.assertEqual(raised.exception.retry_after_sec, 3525)
        page.content.assert_not_called()

    def test_does_not_accept_embedded_rows_when_dom_table_is_incomplete(self):
        page = MagicMock()
        page.content.return_value = self._ranking_html(35).replace(
            "Page 1 of 10 Total: 958",
            "Page 2 of 10 Total: 980",
        )
        fake_rows = [{"rank": rank} for rank in range(101, 201)]

        with patch("scrape_results_rankings.parse_results_ranking_html", return_value=fake_rows):
            self.assertIsNone(
                wait_for_results_page_html(
                    page,
                    expected_page=2,
                    page_size=100,
                    reported_total=980,
                    timeout_sec=0,
                    poll_sec=0,
                )
            )

    def test_describes_dom_and_parser_counts_for_incomplete_page(self):
        page_html = self._ranking_html(35).replace(
            "Page 1 of 10 Total: 958",
            "Page 3 of 10 Total: 980",
        )

        diagnostics = describe_results_page_html(page_html, top_n=100)

        self.assertEqual(diagnostics["html_length"], len(page_html))
        self.assertEqual(diagnostics["pagination"], (3, 10, 980))
        self.assertEqual(diagnostics["dom_tr_count"], 35)
        self.assertEqual(diagnostics["dom_valid_rows"], 35)
        self.assertEqual(diagnostics["first_rank"], 1)
        self.assertEqual(diagnostics["last_rank"], 35)
        self.assertEqual(diagnostics["embedded_rows"], 0)

    def test_accepts_non_ranking_tbody_row_when_100_ranking_rows_are_valid(self):
        page = MagicMock()
        page_html = self._ranking_html(100).replace(
            "Page 1 of 10 Total: 958",
            "Page 3 of 10 Total: 980",
        ).replace(
            "</tbody>",
            "<tr><td>table filter placeholder</td></tr></tbody>",
        )
        page.content.return_value = page_html

        ready_html = wait_for_results_page_html(
            page,
            expected_page=3,
            page_size=100,
            reported_total=980,
            timeout_sec=0,
            poll_sec=0,
            stable_samples=1,
        )

        self.assertEqual(ready_html, page_html)


class ResultsTargetPagePlannerTests(unittest.TestCase):
    def test_ignores_complete_checkpoints_with_incomplete_page_metadata(self):
        checkpoints = {
            "0": {
                "status": "complete",
                "row_count": 100,
                "parsed_count": 100,
                "first_rank": 1,
                "last_rank": 100,
            },
            "100": {
                "status": "complete",
                "row_count": 35,
                "parsed_count": 35,
                "first_rank": 101,
                "last_rank": 135,
            },
            "900": {
                "status": "complete",
                "row_count": 39,
                "parsed_count": 39,
                "first_rank": 901,
                "last_rank": 939,
            },
        }

        self.assertEqual(
            get_completed_results_offsets(checkpoints, page_size=100, reported_total=980),
            {0},
        )

    @staticmethod
    def _weekly_row(index: int, rank: int | None = None) -> dict:
        return {
            "rank": rank if rank is not None else index + 1,
            "name": f"Player {index + 1}",
            "country_code": "AAA",
            "points": 1000 - index,
        }

    @classmethod
    def _results_row(cls, index: int, rank: int | None = None) -> dict:
        weekly = cls._weekly_row(index, rank)
        player_id = str(100000 + index)
        return {
            **weekly,
            "english_name": weekly["name"],
            "player_id": player_id,
            "profile_url": (
                "https://results.ittf.link/profile?"
                f"vw_profiles___player_id_raw={player_id}"
            ),
        }

    def test_plans_only_pages_containing_scattered_missing_players(self):
        weekly = [self._weekly_row(index) for index in range(350)]
        missing_indexes = {37, 148, 249}
        existing = [
            self._results_row(index)
            for index in range(350)
            if index not in missing_indexes
        ]

        offsets = plan_missing_results_page_offsets(
            weekly,
            existing,
            page_size=100,
            reported_total=350,
        )

        self.assertEqual(offsets, [0, 100, 200])

    def test_uses_weekly_list_index_instead_of_tied_rank_for_page(self):
        weekly = [self._weekly_row(index) for index in range(201)]
        weekly[99]["rank"] = 100
        weekly[100]["rank"] = 100
        existing = [
            self._results_row(index, rank=weekly[index]["rank"])
            for index in range(201)
            if index != 100
        ]

        offsets = plan_missing_results_page_offsets(
            weekly,
            existing,
            page_size=100,
            reported_total=201,
        )

        self.assertEqual(offsets, [100])

    def test_extracts_all_display_100_page_urls_from_footer(self):
        html = """
        <nav class="fabrikNav"><ul>
          <li><a title="1" href="/ranking">1</a></li>
          <li><a title="2" href="/ranking/list/58?limitstart58=100">2</a></li>
          <li><a title="3" href="/ranking/list/58?limitstart58=200">3</a></li>
          <li><a title="End" href="/ranking/list/58?limitstart58=900">End</a></li>
        </ul></nav>
        """

        urls = extract_results_page_urls(
            html,
            "https://results.ittf.link/ranking",
        )

        self.assertEqual(urls[0], "https://results.ittf.link/ranking")
        self.assertEqual(urls[100], "https://results.ittf.link/ranking/list/58?limitstart58=100")
        self.assertEqual(urls[200], "https://results.ittf.link/ranking/list/58?limitstart58=200")
        self.assertEqual(urls[900], "https://results.ittf.link/ranking/list/58?limitstart58=900")

    def test_clicks_pagination_link_from_fabrik_nav_container(self):
        page = MagicMock()
        page.url = "https://results.ittf.link/ranking/list/58?limitstart58=100"
        links = MagicMock()
        target = MagicMock()
        target.get_attribute.return_value = "/ranking/list/58?limitstart58=200"
        target.is_visible.return_value = True
        links.count.return_value = 1
        links.nth.return_value = target
        page.locator.side_effect = lambda selector: links if selector == ".pagination a[href], .fabrikNav a[href]" else MagicMock()
        page.content.return_value = '<div class="list-footer">Page 3 of 10 Total: 980</div>'

        with patch("scrape_results_rankings.human_sleep"), patch(
            "scrape_results_rankings.move_mouse_to_locator"
        ):
            clicked = click_results_page_offset(
                page,
                offset=200,
                page_size=100,
                delay_cfg=type("Delay", (), {"min_request_sec": 0, "max_request_sec": 0})(),
                timeout_sec=0.1,
                poll_sec=0,
            )

        self.assertTrue(clicked)

    def test_validates_current_page_against_matching_snapshot_offset(self):
        saved = [self._results_row(index) for index in range(900)]
        live_page_nine = [self._results_row(index) for index in range(800, 900)]

        matches, reason = validate_live_page_against_partial(
            live_page_nine,
            saved,
            current_page=9,
            page_size=100,
        )

        self.assertTrue(matches, reason)

    def test_validates_gapped_snapshot_by_rank_instead_of_list_index(self):
        saved = [self._results_row(index) for index in range(235)]
        saved.extend(self._results_row(index) for index in range(300, 338))
        live_page_three = [self._results_row(index) for index in range(200, 300)]

        matches, reason = validate_live_page_against_partial(
            live_page_three,
            saved,
            current_page=3,
            page_size=100,
        )

        self.assertTrue(matches, reason)

    def test_reports_when_current_page_has_no_snapshot_overlap(self):
        saved = [self._results_row(index) for index in range(900)]
        live_page_ten = [self._results_row(index) for index in range(900, 958)]

        matches, reason = validate_live_page_against_partial(
            live_page_ten,
            saved,
            current_page=10,
            page_size=100,
        )

        self.assertIsNone(matches)
        self.assertIn("no overlap", reason)

    def test_clicks_real_pagination_link_for_target_offset(self):
        page = MagicMock()
        page.url = "https://results.ittf.link/ranking"
        links = MagicMock()
        first = MagicMock()
        first.get_attribute.return_value = "/ranking/list/58?limitstart58=800"
        first.is_visible.return_value = True
        second = MagicMock()
        second.get_attribute.return_value = "/ranking/list/58?limitstart58=900"
        second.is_visible.return_value = True
        links.count.return_value = 2
        links.nth.side_effect = [first, second]
        page.locator.return_value = links
        page.content.return_value = '<div class="list-footer">Page 10 of 10 Total: 958</div>'

        with patch("scrape_results_rankings.human_sleep"), patch(
            "scrape_results_rankings.move_mouse_to_locator"
        ) as click:
            clicked = click_results_page_offset(
                page,
                offset=900,
                page_size=100,
                delay_cfg=type("Delay", (), {"min_request_sec": 0, "max_request_sec": 0})(),
                timeout_sec=0.1,
                poll_sec=0,
            )

        self.assertTrue(clicked)
        click.assert_called_once_with(page, second)
        page.goto.assert_not_called()

    def test_retries_page_content_while_navigation_is_in_progress(self):
        page = MagicMock()
        page.url = "https://results.ittf.link/ranking"
        link = MagicMock()
        link.get_attribute.return_value = "/ranking/list/58?limitstart58=900"
        link.is_visible.return_value = True
        links = MagicMock()
        links.count.return_value = 1
        links.nth.return_value = link
        page.locator.return_value = links
        page.content.side_effect = [
            Exception("Page.content: Unable to retrieve content because the page is navigating and changing the content."),
            '<div class="list-footer">Page 10 of 10 Total: 958</div>',
        ]

        with patch("scrape_results_rankings.human_sleep"), patch(
            "scrape_results_rankings.move_mouse_to_locator"
        ), patch("scrape_results_rankings.time.sleep"):
            clicked = click_results_page_offset(
                page,
                offset=900,
                page_size=100,
                delay_cfg=type("Delay", (), {"min_request_sec": 0, "max_request_sec": 0})(),
                timeout_sec=1,
                poll_sec=0,
            )

        self.assertTrue(clicked)
        self.assertEqual(page.content.call_count, 2)

    def test_pagination_click_propagates_http_429_without_retrying(self):
        page = MagicMock()
        page.url = "https://results.ittf.link/ranking"
        link = MagicMock()
        link.get_attribute.return_value = "/ranking/list/58?limitstart58=900"
        link.is_visible.return_value = True
        links = MagicMock()
        links.count.return_value = 1
        links.nth.return_value = link
        page.locator.return_value = links
        response_handler = None

        def register(_event, handler):
            nonlocal response_handler
            response_handler = handler

        page.on.side_effect = register
        response = MagicMock()
        response.status = 429
        response.status_text = "Too Many Requests"
        response.url = "https://results.ittf.link/ranking/list/58?limitstart58=900"
        response.headers = {"retry-after": "420"}

        def click_once(_page, _locator):
            assert response_handler is not None
            response_handler(response)

        with patch("scrape_results_rankings.human_sleep"), patch(
            "scrape_results_rankings.move_mouse_to_locator", side_effect=click_once
        ) as click:
            with self.assertRaises(RiskControlTriggered) as raised:
                click_results_page_offset(
                    page,
                    offset=900,
                    page_size=100,
                    delay_cfg=type("Delay", (), {"min_request_sec": 0, "max_request_sec": 0})(),
                )

        self.assertEqual(raised.exception.status, 429)
        self.assertEqual(raised.exception.retry_after_sec, 420)
        click.assert_called_once_with(page, link)
        page.goto.assert_not_called()

    def test_fetches_each_scattered_target_page_once_and_merges_missing_rows(self):
        weekly = [self._weekly_row(index) for index in range(350)]
        missing_indexes = {37, 148, 249}
        existing = [
            self._results_row(index)
            for index in range(350)
            if index not in missing_indexes
        ]
        fetched: list[int] = []
        progress: list[tuple[int, list[str]]] = []

        def fetch_page(offset: int) -> list[dict]:
            fetched.append(offset)
            end = min(offset + 100, len(weekly))
            return [self._results_row(index) for index in range(offset, end)]

        recovered, page_checkpoints = recover_missing_results_pages(
            weekly,
            existing,
            page_size=100,
            reported_total=350,
            fetch_page=fetch_page,
            on_progress=lambda rows, checkpoints: progress.append(
                (len(rows), sorted(checkpoints))
            ),
        )

        self.assertEqual(fetched, [0, 100, 200])
        self.assertEqual(len(recovered), 350)
        self.assertEqual(sorted(page_checkpoints), ["0", "100", "200"])
        self.assertEqual(progress, [(348, ["0"]), (349, ["0", "100"]), (350, ["0", "100", "200"])])

    def test_searches_adjacent_page_when_tied_rank_shifted_across_boundary(self):
        weekly = [self._weekly_row(index) for index in range(201)]
        weekly[99]["rank"] = 100
        weekly[100]["rank"] = 100
        existing = [
            self._results_row(index, rank=weekly[index]["rank"])
            for index in range(201)
            if index != 100
        ]
        fetched: list[int] = []

        def fetch_page(offset: int) -> list[dict]:
            fetched.append(offset)
            if offset == 100:
                indexes = [99, *range(101, 200)]
            elif offset == 0:
                indexes = [*range(0, 99), 100]
            else:
                indexes = [200]
            return [
                self._results_row(index, rank=weekly[index]["rank"])
                for index in indexes
            ]

        recovered, _page_checkpoints = recover_missing_results_pages(
            weekly,
            existing,
            page_size=100,
            reported_total=201,
            fetch_page=fetch_page,
        )

        self.assertEqual(fetched, [100, 0])
        self.assertEqual(len(recovered), 201)

    def test_skips_checkpointed_primary_page_and_searches_neighbor(self):
        weekly = [self._weekly_row(index) for index in range(201)]
        weekly[99]["rank"] = 100
        weekly[100]["rank"] = 100
        existing = [
            self._results_row(index, rank=weekly[index]["rank"])
            for index in range(201)
            if index != 100
        ]
        fetched: list[int] = []

        def fetch_page(offset: int) -> list[dict]:
            fetched.append(offset)
            indexes = [*range(0, 99), 100] if offset == 0 else [200]
            return [
                self._results_row(index, rank=weekly[index]["rank"])
                for index in indexes
            ]

        recovered, _page_checkpoints = recover_missing_results_pages(
            weekly,
            existing,
            page_size=100,
            reported_total=201,
            fetch_page=fetch_page,
            completed_offsets={100},
        )

        self.assertEqual(fetched, [0])
        self.assertEqual(len(recovered), 201)


class ResultsDisplayInitializationTests(unittest.TestCase):
    def test_waits_for_list_and_change_handler_before_selecting(self):
        page = MagicMock()
        page.evaluate.side_effect = [
            {"ready": False, "list_ready": False, "change_handlers": 0},
            {"ready": False, "list_ready": True, "change_handlers": 0},
            {"ready": True, "list_ready": True, "change_handlers": 1},
        ]
        locator = page.locator.return_value.first
        locator.count.return_value = 1
        locator.is_visible.return_value = True
        locator.input_value.side_effect = ["25", "100"]
        locator.select_option.side_effect = lambda *_: self.assertEqual(page.evaluate.call_count, 3)
        page.content.return_value = ResultsDisplaySizeTests._ranking_html(100)
        self.assertTrue(select_results_display_100(page, timeout_sec=1, poll_sec=0))
        locator.select_option.assert_called_once_with("100")
        page.goto.assert_not_called()

    def test_uninitialized_display_stops_without_selecting(self):
        page = MagicMock()
        page.evaluate.return_value = {"ready": False, "list_ready": False, "change_handlers": 0}
        self.assertFalse(select_results_display_100(page, timeout_sec=0, poll_sec=0))
        page.locator.return_value.first.select_option.assert_not_called()
        page.goto.assert_not_called()

    def test_risk_response_stops_during_initialization_and_removes_listeners(self):
        page = MagicMock()
        listeners = {}
        page.on.side_effect = lambda event, callback: listeners.update({event: callback})
        response = MagicMock(status=429, url="https://results.ittf.link/ranking")
        response.headers = {"retry-after": "3600"}
        response.request.resource_type = "document"
        def snapshot(*_, **_kwargs):
            listeners["response"](response)
            return {"ready": False}
        page.evaluate.side_effect = snapshot
        with self.assertRaises(RiskControlTriggered):
            select_results_display_100(page, timeout_sec=1, poll_sec=0)
        page.locator.return_value.first.select_option.assert_not_called()
        self.assertEqual(page.remove_listener.call_count, 4)


class ResultsCheckpointTests(unittest.TestCase):
    def test_run_preserves_partial_snapshot_when_display_100_cannot_be_verified(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            snapshot = root / "results_women_top1000_partial.json"
            snapshot.write_text('{"category":"women","rankings":[{"rank":1}]}', encoding="utf-8")
            original = snapshot.read_bytes()
            args = Namespace(
                output_dir=str(root), output=None, checkpoint=str(root / "checkpoint.json"),
                category="women", top=1000, force=False, resume=True, weekly_file=str(root / "weekly.json"),
                min_delay=0, max_delay=0, min_player_gap=0, max_player_gap=0,
                cdp_port=9223, cdp_only=True, headless=False, slow_mo=0,
                storage_state=str(root / "storage.json"), ranking_only=True,
            )
            profile = {
                "viewport_choices": [{"width": 1280, "height": 800}], "dpr_choices": [1],
                "user_agent": "test", "sec_ch_ua": "test", "sec_ch_ua_platform": "Windows",
            }
            page = MagicMock()
            with patch("patchright.sync_api.sync_playwright"), patch(
                "scrape_results_rankings.find_completed_results_output", return_value=None
            ), patch("scrape_results_rankings.find_resumable_results_output", return_value=snapshot), patch(
                "scrape_results_rankings.select_browser_profiles", return_value=[profile]
            ), patch("scrape_results_rankings.open_browser_page", return_value=(True, MagicMock(), MagicMock(), page)), patch(
                "scrape_results_rankings.verify_cdp_session_or_prompt"
            ), patch("scrape_results_rankings.select_results_display_100", return_value=False), patch(
                "scrape_results_rankings.navigate_results_page_offset"
            ) as navigate, patch("scrape_results_rankings.close_browser_page"):
                rc = rankings.run(args)

            self.assertEqual(rc, 4)
            self.assertEqual(snapshot.read_bytes(), original)
            navigate.assert_not_called()
            checkpoint = json.loads((root / "checkpoint.json").read_text(encoding="utf-8"))
            self.assertIn("Display # = 100", next(iter(checkpoint["failed"].values()))["reason"])

    def test_risk_checkpoint_records_retry_after_without_resume_cooldown(self):
        meta = add_risk_meta(
            {"output_file": "partial.json"},
            RiskControlTriggered("HTTP 429", status=429, retry_after_sec=300),
        )

        self.assertEqual(meta["http_status"], 429)
        self.assertEqual(meta["retry_after_sec"], 300)
        self.assertNotIn("resume_not_before", meta)

    def test_checkpoint_meta_preserves_page_progress(self):
        meta = build_results_checkpoint_meta(
            Path("partial.json"),
            {
                "rankings": [{"player_id": "111"}],
                "site_total_players": 1,
                "page_size": 100,
                "page_checkpoints": {"400": {"status": "complete", "row_count": 100}},
                "next_page_url": "https://results.ittf.link/ranking?limitstart58=500",
            },
        )

        self.assertEqual(meta["page_size"], 100)
        self.assertEqual(meta["page_checkpoints"]["400"]["status"], "complete")
        self.assertEqual(meta["next_page_url"], "https://results.ittf.link/ranking?limitstart58=500")

    def test_finds_completed_results_output_from_checkpoint(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            snapshot = tmp / "results_women_top1000_20260616T133056.json"
            snapshot.write_text(json.dumps({"rankings": []}), encoding="utf-8")
            checkpoint = CheckpointStore(tmp / "checkpoint.json")
            checkpoint.mark_done(
                "results-ranking|women|top:1000|results_women_top1000_20260616T133056.json",
                meta={"output_file": str(snapshot), "total_players": 952},
            )

            self.assertEqual(find_completed_results_output(checkpoint, "women", 1000), snapshot)

    def test_finds_complete_results_output_after_profile_failure(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            weekly = tmp / "women_singles_top1000_week32.json"
            snapshot = tmp / "results_women_top1000_20260809T162645.json"
            rankings = [
                {
                    "rank": rank,
                    "name": f"Player {rank}",
                    "player_id": str(100000 + rank),
                    "profile_url": (
                        "https://results.ittf.link/index.php/player-profile/list/60?"
                        f"vw_profiles___player_id_raw={100000 + rank}"
                    ),
                }
                for rank in range(1, 3)
            ]
            weekly.write_text(
                json.dumps({"total_players": 2, "rankings": [{"rank": 1}, {"rank": 2}]}),
                encoding="utf-8",
            )
            snapshot.write_text(
                json.dumps(
                    {
                        "category": "women",
                        "total_players": 2,
                        "site_total_players": 2,
                        "rankings": rankings,
                    }
                ),
                encoding="utf-8",
            )
            checkpoint = CheckpointStore(tmp / "checkpoint.json")
            key = f"results-ranking|women|top:1000|{snapshot.name}"
            meta = {"output_file": str(snapshot), "total_players": 2, "site_total_players": 2}
            checkpoint.mark_done(key, meta=meta)
            checkpoint.mark_failed(key, "profile scrape failed for Player 2", meta=meta)

            self.assertEqual(
                find_completed_results_output(checkpoint, "women", 1000, weekly),
                snapshot,
            )

    def test_rejects_resume_snapshot_shorter_than_weekly_ranking(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            weekly = tmp / "women_singles_top1000_week30.json"
            results = tmp / "results_women_top1000.json"
            weekly.write_text(
                json.dumps({"total_players": 958, "rankings": [{"rank": rank} for rank in range(1, 959)]}),
                encoding="utf-8",
            )
            results.write_text(
                json.dumps({"total_players": 825, "rankings": [{"rank": rank} for rank in range(1, 826)]}),
                encoding="utf-8",
            )

            complete, reason = is_results_snapshot_complete(results, weekly, top_n=1000)

        self.assertFalse(complete)
        self.assertIn("825", reason)
        self.assertIn("958", reason)

    def test_rejects_resume_snapshot_shorter_than_current_page_total(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            weekly = tmp / "women_singles_top1000_week30.json"
            results = tmp / "results_women_top1000.json"
            weekly.write_text(
                json.dumps({"total_players": 958, "rankings": [{"rank": rank} for rank in range(1, 959)]}),
                encoding="utf-8",
            )
            results.write_text(
                json.dumps(
                    {
                        "total_players": 958,
                        "site_total_players": 958,
                        "rankings": [{"rank": rank} for rank in range(1, 959)],
                    }
                ),
                encoding="utf-8",
            )

            complete, reason = is_results_snapshot_complete(
                results,
                weekly,
                top_n=1000,
                reported_total=960,
            )

        self.assertFalse(complete)
        self.assertIn("958", reason)
        self.assertIn("960", reason)

    def test_rejects_complete_snapshot_with_player_id_profile_url_mismatch(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            weekly = tmp / "women_singles_top1_week30.json"
            results = tmp / "results_women_top1.json"
            weekly.write_text(
                json.dumps({"total_players": 1, "rankings": [{"rank": 1}]}),
                encoding="utf-8",
            )
            results.write_text(
                json.dumps(
                    {
                        "category": "women",
                        "total_players": 1,
                        "site_total_players": 1,
                        "rankings": [
                            {
                                "rank": 1,
                                "name": "Player One",
                                "player_id": "111",
                                "profile_url": "https://results.ittf.link/profile?vw_profiles___player_id_raw=222",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            complete, reason = is_results_snapshot_complete(results, weekly, top_n=1)

        self.assertFalse(complete)
        self.assertIn("player ID", reason)

    @staticmethod
    def _valid_result_rows(count: int) -> list[dict]:
        return [
            {
                "rank": rank,
                "name": f"Player {rank}",
                "player_id": str(100000 + rank),
                "profile_url": (
                    "https://results.ittf.link/profile?"
                    f"vw_profiles___player_id_raw={100000 + rank}"
                ),
            }
            for rank in range(1, count + 1)
        ]

    def test_usable_accepts_snapshot_covering_weekly_total(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            weekly = tmp / "women_singles_top1000_week30.json"
            results = tmp / "results_women_top1000.json"
            weekly.write_text(
                json.dumps({"total_players": 958, "rankings": [{"rank": rank} for rank in range(1, 959)]}),
                encoding="utf-8",
            )
            results.write_text(
                json.dumps(
                    {
                        "total_players": 958,
                        "site_total_players": 958,
                        "rankings": self._valid_result_rows(958),
                    }
                ),
                encoding="utf-8",
            )

            usable, reason = is_results_snapshot_usable(results, weekly, top_n=1000)

        self.assertTrue(usable, reason)

    def test_usable_rejects_snapshot_with_large_weekly_shortfall(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            weekly = tmp / "women_singles_top1000_week30.json"
            results = tmp / "results_women_top1000.json"
            weekly.write_text(
                json.dumps({"total_players": 958, "rankings": [{"rank": rank} for rank in range(1, 959)]}),
                encoding="utf-8",
            )
            results.write_text(
                json.dumps(
                    {
                        "total_players": 200,
                        "site_total_players": 200,
                        "rankings": self._valid_result_rows(200),
                    }
                ),
                encoding="utf-8",
            )

            usable, reason = is_results_snapshot_usable(results, weekly, top_n=1000)

        self.assertFalse(usable)
        self.assertIn("200", reason)
        self.assertIn("958", reason)

    def test_usable_accepts_small_genuine_weekly_shortfall(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            weekly = tmp / "women_singles_top1000_week28.json"
            results = tmp / "results_women_top1000.json"
            weekly.write_text(
                json.dumps({"total_players": 937, "rankings": [{"rank": rank} for rank in range(1, 938)]}),
                encoding="utf-8",
            )
            results.write_text(
                json.dumps(
                    {
                        "total_players": 936,
                        "site_total_players": 936,
                        "rankings": self._valid_result_rows(936),
                    }
                ),
                encoding="utf-8",
            )

            usable, reason = is_results_snapshot_usable(results, weekly, top_n=1000)

        self.assertTrue(usable, reason)

    def test_usable_rejects_invalid_rows_even_within_tolerance(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            weekly = tmp / "women_singles_top1_week30.json"
            results = tmp / "results_women_top1.json"
            weekly.write_text(
                json.dumps({"total_players": 1, "rankings": [{"rank": 1}]}),
                encoding="utf-8",
            )
            results.write_text(
                json.dumps(
                    {
                        "total_players": 1,
                        "site_total_players": 1,
                        "rankings": [
                            {
                                "rank": 1,
                                "name": "Player One",
                                "player_id": "111",
                                "profile_url": "https://results.ittf.link/profile?vw_profiles___player_id_raw=222",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            usable, reason = is_results_snapshot_usable(results, weekly, top_n=1)

        self.assertFalse(usable)
        self.assertIn("player ID", reason)

    def test_completed_checkpoint_ignores_incomplete_snapshot(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            weekly = tmp / "women_singles_top1000_week30.json"
            snapshot = tmp / "results_women_top1000.json"
            weekly.write_text(
                json.dumps({"total_players": 958, "rankings": [{"rank": rank} for rank in range(1, 959)]}),
                encoding="utf-8",
            )
            snapshot.write_text(
                json.dumps({"total_players": 825, "rankings": [{"rank": rank} for rank in range(1, 826)]}),
                encoding="utf-8",
            )
            checkpoint = CheckpointStore(tmp / "checkpoint.json")
            checkpoint.mark_done(
                "results-ranking|women|top:1000|results_women_top1000.json",
                meta={"output_file": str(snapshot), "total_players": 825},
            )

            selected = find_completed_results_output(
                checkpoint,
                "women",
                1000,
                weekly_file=weekly,
            )

        self.assertIsNone(selected)

    def test_extracts_reported_total_from_pagination_text(self):
        html = """
        <div class="list-footer">
          <span>Page 1 of 10</span>
          <span>Total: 958</span>
        </div>
        """

        self.assertEqual(extract_results_reported_total(html), 958)

    def test_rejects_scrape_that_stops_before_reported_total(self):
        with self.assertRaisesRegex(RuntimeError, "825.*958"):
            validate_scraped_results_count(
                [{"rank": rank} for rank in range(1, 826)],
                top_n=1000,
                reported_total=958,
            )

    def test_output_distinguishes_site_rows_from_database_recovery(self):
        payload = build_output_payload(
            [{"rank": 1}, {"rank": 2}],
            "women",
            "https://results.ittf.link/ranking",
            pages_scraped=1,
            site_total_players=1,
            db_profile_recovered=1,
            page_size=100,
            page_checkpoints={"0": {"status": "complete", "row_count": 2}},
        )

        self.assertEqual(payload["total_players"], 2)
        self.assertEqual(payload["site_total_players"], 1)
        self.assertEqual(payload["db_profile_recovered"], 1)
        self.assertEqual(payload["page_size"], 100)
        self.assertEqual(payload["page_checkpoints"]["0"]["status"], "complete")

    def test_partial_snapshot_requires_unique_ids_matching_profile_urls(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            snapshot = Path(tmpdir) / "results_women_top1000_20260721T112114.json"
            snapshot.write_text(
                json.dumps(
                    {
                        "category": "women",
                        "pages_scraped": 1,
                        "source_reported_total": 958,
                        "rankings": [
                            {
                                "rank": 1,
                                "name": "Player One",
                                "player_id": "111",
                                "profile_url": "https://results.ittf.link/profile?vw_profiles___player_id_raw=222",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            valid, reason = validate_partial_results_snapshot(snapshot, "women", 1000)

        self.assertFalse(valid)
        self.assertIn("player ID", reason)

    def test_partial_snapshot_must_be_a_prefix_starting_at_rank_one(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            snapshot = Path(tmpdir) / "results_women_top1000_20260721T131141.json"
            rows = [
                {
                    "rank": rank,
                    "name": f"Player {rank}",
                    "player_id": str(100000 + rank),
                    "profile_url": f"https://results.ittf.link/profile?vw_profiles___player_id_raw={100000 + rank}",
                }
                for rank in range(801, 959)
            ]
            snapshot.write_text(
                json.dumps(
                    {
                        "category": "women",
                        "pages_scraped": 2,
                        "source_reported_total": 958,
                        "rankings": rows,
                    }
                ),
                encoding="utf-8",
            )

            valid, reason = validate_partial_results_snapshot(snapshot, "women", 1000)

        self.assertFalse(valid)
        self.assertIn("rank 1", reason)

    def test_resumable_snapshot_prefers_greater_verified_coverage_over_recency(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            output_dir = Path(tmpdir)
            older = output_dir / "results_women_top1000_20260720T100000.json"
            newer = output_dir / "results_women_top1000_20260721T100000.json"

            def write_snapshot(path: Path, count: int) -> None:
                rows = [
                    {
                        "rank": rank,
                        "name": f"Player {rank}",
                        "player_id": str(100000 + rank),
                        "profile_url": f"https://results.ittf.link/profile?vw_profiles___player_id_raw={100000 + rank}",
                    }
                    for rank in range(1, count + 1)
                ]
                path.write_text(
                    json.dumps(
                        {
                            "category": "women",
                            "pages_scraped": max(1, count // 100),
                            "source_reported_total": 958,
                            "rankings": rows,
                        }
                    ),
                    encoding="utf-8",
                )

            write_snapshot(older, 900)
            write_snapshot(newer, 825)

            selected = find_resumable_results_output(output_dir, "women", 1000)

        self.assertEqual(selected, older)

    def test_finds_newest_valid_partial_snapshot_without_failed_checkpoint_entry(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            output_dir = Path(tmpdir)
            older = output_dir / "results_women_top1000_20260720T100000.json"
            newer = output_dir / "results_women_top1000_20260721T100000.json"
            row = {
                "rank": 1,
                "name": "Player One",
                "player_id": "111",
                "profile_url": "https://results.ittf.link/profile?vw_profiles___player_id_raw=111",
            }
            for path, pages in ((older, 1), (newer, 2)):
                path.write_text(
                    json.dumps(
                        {
                            "category": "women",
                            "pages_scraped": pages,
                            "source_reported_total": 958,
                            "rankings": [row],
                        }
                    ),
                    encoding="utf-8",
                )

            selected = find_resumable_results_output(output_dir, "women", 1000)

        self.assertEqual(selected, newer)

    def test_builds_resume_url_from_live_pagination_template(self):
        html = """
        <a rel="next" href="/index.php/ranking/list/58?resetfilters=0&amp;limitstart58=25">Next</a>
        """

        url = build_results_resume_url(
            html,
            "https://results.ittf.link/index.php/ranking",
            offset=825,
        )

        self.assertEqual(
            url,
            "https://results.ittf.link/index.php/ranking/list/58?resetfilters=0&limitstart58=825",
        )

    def test_scrape_rejects_unverified_25_row_page(self):
        existing = [
            {
                "rank": rank,
                "name": f"Player {rank}",
                "player_id": str(100000 + rank),
                "profile_url": f"https://results.ittf.link/profile?vw_profiles___player_id_raw={100000 + rank}",
            }
            for rank in range(1, 826)
        ]
        html = """
        <div class="list-footer">Page 34 of 39 Total: 958</div>
        <table id="list_58_com_fabrik_58"><tbody><tr>
          <td></td><td>826</td><td></td><td>1</td>
          <td><a href="/profile?vw_profiles___player_id_raw=200826">Player 826</a></td>
          <td><img title="AAA"></td><td>AAA</td><td>EUROPE</td>
        </tr></tbody></table>
        """
        page = MagicMock()
        page.content.return_value = html

        with tempfile.TemporaryDirectory() as tmpdir:
            output = Path(tmpdir) / "partial.json"
            with self.assertRaisesRegex(ValueError, "Display # = 100"):
                scrape_results_rankings(
                    page,
                    "women",
                    826,
                    type("Delay", (), {"min_request_sec": 0, "max_request_sec": 0})(),
                    output,
                    initial_rankings=existing,
                    initial_pages_scraped=33,
                    initial_reported_total=958,
                )
            self.assertFalse(output.exists())

    def test_scrape_stops_at_reported_total_on_last_page(self):
        existing = [
            {
                "rank": rank,
                "name": f"Player {rank}",
                "player_id": str(100000 + rank),
                "profile_url": f"https://results.ittf.link/profile?vw_profiles___player_id_raw={100000 + rank}",
            }
            for rank in range(1, 901)
        ]
        rows = "".join(
            f"""<tr><td></td><td>{rank}</td><td></td><td>1</td>
            <td><a href=\"/profile?vw_profiles___player_id_raw={100000 + rank}\">Player {rank}</a></td>
            <td><img title=\"AAA\"></td><td>AAA</td><td>EUROPE</td></tr>"""
            for rank in range(901, 959)
        )
        page = MagicMock()
        page.url = "https://results.ittf.link/ranking"
        page.content.return_value = (
            '<div class="list-footer">Page 10 of 10 Total: 958</div>'
            f'<table id="list_58_com_fabrik_58"><tbody>{rows}</tbody></table>'
        )

        with tempfile.TemporaryDirectory() as tmpdir, patch(
            "scrape_results_rankings.click_results_page_offset"
        ) as next_page, patch("scrape_results_rankings.human_sleep"):
            output = Path(tmpdir) / "partial.json"
            result = scrape_results_rankings(
                page,
                "women",
                1000,
                type("Delay", (), {"min_request_sec": 0, "max_request_sec": 0})(),
                output,
                initial_rankings=existing,
                initial_reported_total=958,
                page_size=100,
            )

            payload = json.loads(output.read_text(encoding="utf-8"))

        self.assertEqual(len(result), 958)
        self.assertIn("900", payload["page_checkpoints"])
        next_page.assert_not_called()


class DatabaseProfileCandidateTests(unittest.TestCase):
    def _create_database(self, db_path: Path, players: list[tuple[int, str, str, str]]) -> None:
        connection = sqlite3.connect(db_path)
        connection.executescript(
            """
            CREATE TABLE players (
                player_id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                country_code TEXT NOT NULL
            );
            CREATE TABLE player_profiles (
                player_id TEXT UNIQUE NOT NULL,
                name TEXT NOT NULL,
                english_name TEXT,
                profile_url TEXT
            );
            """
        )
        for player_id, name, country_code, profile_url in players:
            connection.execute(
                "INSERT INTO players VALUES (?, ?, ?)",
                (player_id, name, country_code),
            )
            connection.execute(
                "INSERT INTO player_profiles VALUES (?, ?, ?, ?)",
                (str(player_id), name, name, profile_url),
            )
        connection.commit()
        connection.close()

    def test_finds_candidates_by_normalized_name_and_country_code(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "ittf.db"
            self._create_database(
                db_path,
                [
                    (205829, "YEUNG  Yee Lam", "HKG", "https://results.ittf.link/profile/205829"),
                    (999999, "YEUNG Yee Lam", "USA", "https://results.ittf.link/profile/999999"),
                ],
            )

            candidates = find_db_profile_candidates(
                db_path,
                {"name": "yeung yee lam", "country_code": "HKG"},
            )

        self.assertEqual(
            candidates,
            [
                {
                    "player_id": "205829",
                    "name": "YEUNG Yee Lam",
                    "english_name": "YEUNG Yee Lam",
                    "country_code": "HKG",
                    "profile_url": "https://results.ittf.link/profile/205829",
                }
            ],
        )

    def test_recovers_candidate_only_when_profile_rank_matches_weekly_rank(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "ittf.db"
            self._create_database(
                db_path,
                [(205829, "YEUNG Yee Lam", "HKG", "https://results.ittf.link/profile/205829")],
            )
            weekly_rows = [
                {"rank": 770, "name": "YEUNG Yee Lam", "country_code": "HKG", "points": 3}
            ]

            recovered = recover_missing_players_from_db(
                weekly_rows,
                [],
                db_path,
                profile_loader=lambda candidate: {"current_rank": 770},
            )

        self.assertEqual(
            recovered,
            [
                {
                    "rank": 770,
                    "name": "YEUNG Yee Lam",
                    "english_name": "YEUNG Yee Lam",
                    "points": 3,
                    "country": "HKG",
                    "country_code": "HKG",
                    "player_id": "205829",
                    "profile_url": "https://results.ittf.link/profile/205829",
                    "id_resolution_hint": "db_profile_rank",
                }
            ],
        )

    def test_missing_database_leaves_player_unresolved(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            recovered = recover_missing_players_from_db(
                [{"rank": 770, "name": "YEUNG Yee Lam", "country_code": "HKG", "points": 3}],
                [],
                Path(tmpdir) / "missing.db",
                profile_loader=lambda candidate: {"current_rank": 770},
            )

        self.assertEqual(recovered, [])

    def test_browser_recovery_scrapes_database_profile_with_weekly_context(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            db_path = tmp / "ittf.db"
            weekly_path = tmp / "weekly.json"
            self._create_database(
                db_path,
                [(205829, "YEUNG Yee Lam", "HKG", "https://results.ittf.link/profile/205829")],
            )
            weekly_path.write_text(
                json.dumps(
                    {
                        "rankings": [
                            {"rank": 770, "name": "YEUNG Yee Lam", "country_code": "HKG", "points": 3}
                        ]
                    }
                ),
                encoding="utf-8",
            )
            args = Namespace(
                weekly_file=str(weekly_path),
                db_path=str(db_path),
                aliases=None,
                profile_dir=str(tmp / "profiles"),
                avatar_dir=str(tmp / "avatars"),
                category="women",
            )
            delay = type(
                "Delay",
                (),
                {
                    "min_request_sec": 0,
                    "max_request_sec": 0,
                    "min_player_gap_sec": 0,
                    "max_player_gap_sec": 0,
                },
            )()
            checkpoint = CheckpointStore(tmp / "checkpoint.json")

            with patch(
                "scrape_results_rankings.scrape_player_profile",
                return_value=({"current_rank": 770}, True),
            ) as scrape_profile:
                recovered = recover_missing_profiles_with_browser(
                    object(),
                    [],
                    args,
                    delay,
                    checkpoint,
                )

        self.assertEqual(recovered[0]["player_id"], "205829")
        scraped_player = scrape_profile.call_args.args[2]
        self.assertEqual(scraped_player["rank"], 770)
        self.assertEqual(scraped_player["points"], 3)
        self.assertFalse(scrape_profile.call_args.kwargs["resume"])

    def test_browser_recovery_honors_resume_for_database_candidates(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            db_path = tmp / "ittf.db"
            weekly_path = tmp / "weekly.json"
            self._create_database(
                db_path,
                [(205829, "YEUNG Yee Lam", "HKG", "https://results.ittf.link/profile/205829")],
            )
            weekly_path.write_text(
                json.dumps(
                    {
                        "rankings": [
                            {"rank": 770, "name": "YEUNG Yee Lam", "country_code": "HKG", "points": 3}
                        ]
                    }
                ),
                encoding="utf-8",
            )
            args = Namespace(
                weekly_file=str(weekly_path),
                db_path=str(db_path),
                aliases=None,
                profile_dir=str(tmp / "profiles"),
                avatar_dir=str(tmp / "avatars"),
                category="women",
                resume=True,
            )
            checkpoint = CheckpointStore(tmp / "checkpoint.json")

            with patch(
                "scrape_results_rankings.scrape_player_profile",
                return_value=({"current_rank": 770}, False),
            ) as scrape_profile:
                recover_missing_profiles_with_browser(
                    object(),
                    [],
                    args,
                    type("Delay", (), {})(),
                    checkpoint,
                )

        self.assertTrue(scrape_profile.call_args.kwargs["resume"])

    def test_profile_loader_failure_leaves_player_unresolved(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "ittf.db"
            self._create_database(
                db_path,
                [(205829, "YEUNG Yee Lam", "HKG", "https://results.ittf.link/profile/205829")],
            )

            def fail_profile_load(_candidate):
                raise RuntimeError("profile unavailable")

            recovered = recover_missing_players_from_db(
                [{"rank": 770, "name": "YEUNG Yee Lam", "country_code": "HKG", "points": 3}],
                [],
                db_path,
                profile_loader=fail_profile_load,
            )

        self.assertEqual(recovered, [])

    def test_profile_rank_mismatch_leaves_player_unresolved(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "ittf.db"
            self._create_database(
                db_path,
                [(205829, "YEUNG Yee Lam", "HKG", "https://results.ittf.link/profile/205829")],
            )

            recovered = recover_missing_players_from_db(
                [{"rank": 770, "name": "YEUNG Yee Lam", "country_code": "HKG", "points": 3}],
                [],
                db_path,
                profile_loader=lambda candidate: {"current_rank": 771},
            )

        self.assertEqual(recovered, [])

    def test_profile_rank_disambiguates_same_name_country_candidates(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "ittf.db"
            self._create_database(
                db_path,
                [
                    (111, "SAME Name", "AAA", "https://results.ittf.link/profile/111"),
                    (222, "SAME Name", "AAA", "https://results.ittf.link/profile/222"),
                ],
            )

            recovered = recover_missing_players_from_db(
                [{"rank": 50, "name": "SAME Name", "country_code": "AAA", "points": 10}],
                [],
                db_path,
                profile_loader=lambda candidate: {
                    "current_rank": 50 if candidate["player_id"] == "222" else 60
                },
            )

        self.assertEqual([row["player_id"] for row in recovered], ["222"])

    def test_multiple_profile_rank_matches_remain_ambiguous(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "ittf.db"
            self._create_database(
                db_path,
                [
                    (111, "SAME Name", "AAA", "https://results.ittf.link/profile/111"),
                    (222, "SAME Name", "AAA", "https://results.ittf.link/profile/222"),
                ],
            )

            recovered = recover_missing_players_from_db(
                [{"rank": 50, "name": "SAME Name", "country_code": "AAA", "points": 10}],
                [],
                db_path,
                profile_loader=lambda candidate: {"current_rank": 50},
            )

        self.assertEqual(recovered, [])


class WrDataRankingTests(unittest.TestCase):
    def _sample_wr_html(self) -> str:
        payload = {
            "l": "ws",
            "y": 0,
            "g": "ws",
            "week": 48,
            "per": 100,
            "u": {"prof": "/index.php/profiles/players-profiles?pid="},
            "cn": {
                "CHN": ["China", "/images/stories/flags/CHN.png"],
                "JPN": ["Japan", "/images/stories/flags/JPN.png"],
            },
            "ct": {"1": "Europe", "2": "Asia"},
            "r": [
                [1, 0, "WANG Manyu", "CHN", 9265, 2, 121411, "", 0, 1],
                [2, 0, "HARIMOTO Miwa", "JPN", 6889, 2, 136711, "", 4, 3],
            ],
        }
        return (
            '<div id="wr"><table class="wr-tbl"><tbody></tbody></table></div>'
            f'<script id="wr-data" type="application/json">{json.dumps(payload)}</script>'
        )

    def test_parses_wr_data_rows_and_reported_total(self):
        html = self._sample_wr_html()
        parsed = parse_wr_data_rankings(html, top_n=1000)
        self.assertIsNotNone(parsed)
        rows, reported_total, page_size = parsed
        self.assertEqual(reported_total, 2)
        self.assertEqual(page_size, 100)
        self.assertEqual(extract_results_reported_total(html), 2)
        self.assertEqual(parse_results_ranking_html(html, top_n=1)[0]["player_id"], "121411")
        self.assertEqual(
            rows[0],
            {
                "rank": 1,
                "name": "WANG Manyu",
                "english_name": "WANG Manyu",
                "points": 9265,
                "country": "CHINA",
                "country_code": "CHN",
                "continent": "ASIA",
                "player_id": "121411",
                "profile_url": "https://results.ittf.link/index.php/profiles/players-profiles?pid=121411",
            },
        )
        self.assertEqual(rows[1]["country"], "JAPAN")
        self.assertEqual(rows[1]["player_id"], "136711")

    def test_run_uses_wr_data_directly_without_display_100_or_pagination(self):
        html = self._sample_wr_html()
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            weekly_file = root / "weekly.json"
            weekly_file.write_text(
                json.dumps(
                    {
                        "total_players": 2,
                        "rankings": [
                            {"rank": 1, "name": "WANG Manyu", "country_code": "CHN", "points": 9265},
                            {"rank": 2, "name": "HARIMOTO Miwa", "country_code": "JPN", "points": 6889},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            output_file = root / "results_women_top1000_test.json"
            args = Namespace(
                output_dir=str(root),
                output=str(output_file),
                checkpoint=str(root / "checkpoint.json"),
                category="women",
                top=1000,
                force=False,
                resume=False,
                init_session=False,
                weekly_file=str(weekly_file),
                min_delay=0,
                max_delay=0,
                min_player_gap=0,
                max_player_gap=0,
                cdp_port=9223,
                cdp_only=True,
                headless=False,
                slow_mo=0,
                storage_state=str(root / "storage.json"),
                profile_dir=str(root / "profiles"),
                avatar_dir=str(root / "avatars"),
                db_path=str(root / "ittf.db"),
                aliases=None,
                profile_scope="weekly",
                ranking_only=True,
            )
            profile = {
                "viewport_choices": [{"width": 1280, "height": 800}],
                "dpr_choices": [1],
                "user_agent": "test",
                "sec_ch_ua": "test",
                "sec_ch_ua_platform": "Windows",
            }
            page = MagicMock()
            page.url = rankings.RANKING_URLS["women"]
            page.content.return_value = html
            page.title.return_value = "ITTF Table Tennis World Ranking - Women's Singles"
            page.inner_text.return_value = "WANG Manyu HARIMOTO Miwa"
            with (
                patch("patchright.sync_api.sync_playwright"),
                patch("scrape_results_rankings.select_browser_profiles", return_value=[profile]),
                patch("scrape_results_rankings.open_browser_page", return_value=(True, MagicMock(), MagicMock(), page)),
                patch("scrape_results_rankings.verify_cdp_session_or_prompt"),
                patch("scrape_results_rankings.select_results_display_100") as select_100,
                patch("scrape_results_rankings.navigate_results_page_offset") as navigate,
                patch("scrape_results_rankings.close_browser_page"),
            ):
                rc = rankings.run(args)

            self.assertEqual(rc, 0)
            select_100.assert_not_called()
            navigate.assert_not_called()
            saved = json.loads(output_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["pages_scraped"], 1)
            self.assertEqual(saved["total_players"], 2)
            self.assertEqual(saved["source_reported_total"], 2)
            self.assertEqual([r["player_id"] for r in saved["rankings"]], ["121411", "136711"])


class RankingClickProfileNavigationTests(unittest.TestCase):
    def test_refresh_profiles_uses_ranking_click_opener_when_wr_table_present(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            args = Namespace(
                profile_dir=str(root / "profiles"),
                avatar_dir=str(root / "avatars"),
                category="women",
                resume=False,
            )
            delay_cfg = rankings.DelayConfig(0, 0, 0, 0)
            checkpoint = CheckpointStore(root / "checkpoint.json")
            page = MagicMock()
            players = [
                {
                    "rank": 1,
                    "name": "WANG Manyu",
                    "english_name": "WANG Manyu",
                    "player_id": "121411",
                    "profile_url": "https://results.ittf.link/index.php/profiles/players-profiles?pid=121411",
                }
            ]
            captured = {}

            def fake_scrape(_page, _url, player_info, *_args, **kwargs):
                captured["opener"] = kwargs.get("open_profile_page")
                return {"player_id": player_info["player_id"]}, True

            with (
                patch("scrape_results_rankings.has_wr_ranking_table", return_value=True),
                patch("scrape_results_rankings.scrape_player_profile", side_effect=fake_scrape),
                patch("scrape_results_rankings.open_profile_from_ranking_page", return_value=(MagicMock(), lambda: None)) as open_from_ranking,
            ):
                refreshed = rankings.refresh_profiles(page, players, args, delay_cfg, checkpoint)
                self.assertEqual(refreshed, 1)
                self.assertIsNotNone(captured["opener"])
                captured["opener"]()
                open_from_ranking.assert_called_once_with(page, players[0], delay_cfg)

    def test_open_profile_from_ranking_page_opens_new_tab_without_goto(self):
        page = MagicMock()
        profile_page = MagicMock()
        profile_page.url = "https://results.ittf.link/index.php/profiles/players-profiles?pid=121411"
        profile_page.inner_text.return_value = "WANG Manyu"
        profile_page.title.return_value = "Player Profile"

        expect_cm = MagicMock()
        expect_cm.__enter__.return_value.value = profile_page
        page.context.expect_page.return_value = expect_cm

        link = MagicMock()
        player = {"rank": 1, "name": "WANG Manyu", "player_id": "121411"}

        with (
            patch("scrape_results_rankings.locate_wr_profile_link", return_value=link),
            patch("scrape_results_rankings._click_link_in_new_tab") as click_new_tab,
            patch("scrape_results_rankings.human_sleep"),
        ):
            opened, cleanup = rankings.open_profile_from_ranking_page(
                page, player, rankings.DelayConfig(0, 0, 0, 0),
            )

        self.assertIs(opened, profile_page)
        click_new_tab.assert_called_once_with(page, link)
        page.goto.assert_not_called()
        profile_page.goto.assert_not_called()
        cleanup()
        profile_page.close.assert_called_once()

    def test_open_profile_from_ranking_page_raises_429_and_closes_tab(self):
        page = MagicMock()
        profile_page = MagicMock()
        profile_page.url = "https://results.ittf.link/index.php/profiles/players-profiles?pid=118762"
        profile_page.inner_text.return_value = "Too Many Requests 3500s remaining"
        profile_page.title.return_value = "429"

        listeners = []
        page.context.on.side_effect = lambda event, fn: listeners.append((event, fn))

        expect_cm = MagicMock()
        expect_cm.__enter__.return_value.value = profile_page
        page.context.expect_page.return_value = expect_cm

        def fire_429(_page, _link):
            resp = MagicMock()
            resp.request.resource_type = "document"
            resp.status = 429
            resp.status_text = "Too Many Requests"
            resp.url = "https://results.ittf.link/index.php/profiles/players-profiles?pid=118762"
            resp.headers = {}
            for event, fn in listeners:
                if event == "response":
                    fn(resp)

        with (
            patch("scrape_results_rankings.locate_wr_profile_link", return_value=MagicMock()),
            patch("scrape_results_rankings._click_link_in_new_tab", side_effect=fire_429),
            patch("scrape_results_rankings.human_sleep"),
        ):
            with self.assertRaises(RiskControlTriggered) as raised:
                rankings.open_profile_from_ranking_page(
                    page,
                    {"rank": 16, "name": "TEST", "player_id": "118762"},
                    rankings.DelayConfig(0, 0, 0, 0),
                )

        self.assertEqual(raised.exception.status, 429)
        self.assertEqual(raised.exception.retry_after_sec, 3500.0)
        profile_page.close.assert_called_once()


class SuspensionCooldownAndQuotaTests(unittest.TestCase):
    def test_detects_access_suspended_and_parses_until_utc(self):
        from datetime import datetime, timezone

        body = (
            "Access suspended\n"
            "Your access to this page is suspended until 11 Dec 2026, 10:55 UTC "
            "because of repeated excessive use."
        )
        now = datetime(2026, 11, 27, 10, 55, tzinfo=timezone.utc)
        secs = rankings.parse_suspension_retry_after(body, now=now)
        self.assertEqual(secs, 14 * 86400)

        page = MagicMock()
        page.url = "https://results.ittf.link/index.php/profiles/players-profiles?pid=123120"
        page.inner_text.return_value = body
        page.title.return_value = "Access suspended"
        with self.assertRaises(RiskControlTriggered) as raised:
            rankings.raise_if_results_risk(page)
        self.assertEqual(raised.exception.status, 403)
        self.assertIsNotNone(raised.exception.retry_after_sec)

    def test_run_aborts_before_opening_browser_during_active_cooldown(self):
        from datetime import datetime, timedelta, timezone

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            ck_path = root / "checkpoint.json"
            checkpoint = CheckpointStore(ck_path)
            until = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
            checkpoint.mark_failed(
                "profile|women|player:123120|scrape",
                "risk text detected: access suspended",
                meta={"resume_not_before": until},
            )
            args = Namespace(
                output_dir=str(root),
                output=None,
                checkpoint=str(ck_path),
                category="women",
                top=100,
                force=False,
                resume=True,
                ignore_cooldown=False,
                init_session=False,
                weekly_file=None,
                min_delay=0,
                max_delay=0,
                min_player_gap=0,
                max_player_gap=0,
                cdp_port=9223,
                cdp_only=True,
                headless=False,
                slow_mo=0,
                storage_state=str(root / "storage.json"),
                profile_dir=str(root / "profiles"),
                avatar_dir=str(root / "avatars"),
                db_path=str(root / "ittf.db"),
                aliases=None,
                profile_scope="incremental",
                max_profiles_per_run=8,
                ranking_only=False,
            )
            with patch("scrape_results_rankings.open_browser_page") as open_browser:
                rc = rankings.run(args)

        self.assertEqual(rc, 4)
        open_browser.assert_not_called()

    def test_incremental_scope_selects_db_missing_and_points_changed_in_priority(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "ittf.db"
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE players (player_id INTEGER PRIMARY KEY)")
            conn.execute(
                "CREATE TABLE ranking_snapshots (snapshot_id INTEGER PRIMARY KEY, category TEXT, ranking_date TEXT)"
            )
            conn.execute(
                "CREATE TABLE ranking_entries (snapshot_id INTEGER, player_id INTEGER, points INTEGER)"
            )
            conn.executemany("INSERT INTO players VALUES (?)", [(1,), (2,), (3,), (4,)])
            conn.execute("INSERT INTO ranking_snapshots VALUES (1, 'women_singles', '2026-11-16')")
            conn.executemany(
                "INSERT INTO ranking_entries VALUES (1, ?, ?)",
                [(1, 5000), (2, 4000), (3, 100), (4, 50)],
            )
            conn.commit()
            conn.close()

            rows = [
                {"rank": 1, "country_code": "JPN", "player_id": "1", "points": 5000},   # unchanged -> skip
                {"rank": 2, "country_code": "KOR", "player_id": "2", "points": 4200},   # changed top100 -> keep
                {"rank": 150, "country_code": "CHN", "player_id": "3", "points": 120},  # changed CHN -> keep
                {"rank": 151, "country_code": "GER", "player_id": "4", "points": 80},   # changed non-priority -> skip
                {"rank": 500, "country_code": "USA", "player_id": "5", "points": 10},   # missing in DB -> keep
            ]
            selected = select_profiles_to_refresh(
                rows, "incremental", weekly_top_n=100, db_path=db_path, category="women"
            )
            self.assertEqual([r["player_id"] for r in selected], ["2", "3", "5"])

    def test_refresh_profiles_stops_at_max_profiles_per_run(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            args = Namespace(
                profile_dir=str(root / "profiles"),
                avatar_dir=str(root / "avatars"),
                category="women",
                resume=False,
                max_profiles_per_run=2,
            )
            checkpoint = CheckpointStore(root / "checkpoint.json")
            players = [
                {
                    "rank": i,
                    "name": f"Player {i}",
                    "english_name": f"Player {i}",
                    "player_id": str(1000 + i),
                    "profile_url": f"https://results.ittf.link/index.php/profiles/players-profiles?pid={1000 + i}",
                }
                for i in range(1, 5)
            ]
            with (
                patch("scrape_results_rankings.has_wr_ranking_table", return_value=False),
                patch(
                    "scrape_results_rankings.scrape_player_profile",
                    side_effect=lambda _p, _u, info, *a, **kw: ({"player_id": info["player_id"]}, True),
                ) as scrape_mock,
                patch("scrape_results_rankings.human_sleep"),
            ):
                with self.assertRaises(rankings.ProfileBatchLimitReached) as raised:
                    rankings.refresh_profiles(
                        MagicMock(), players, args, rankings.DelayConfig(0, 0, 0, 0), checkpoint
                    )

            self.assertEqual(scrape_mock.call_count, 2)
            self.assertEqual(raised.exception.refreshed, 2)
            self.assertEqual(raised.exception.remaining, 2)


if __name__ == "__main__":
    unittest.main()
