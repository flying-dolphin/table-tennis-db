#!/usr/bin/env python3
"""Scrape ITTF rankings from results.ittf.link and optionally refresh profiles."""

from __future__ import annotations

import argparse
import html
import json
import logging
import random
import re
import sqlite3
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from bs4 import BeautifulSoup

from lib.anti_bot import DelayConfig, RiskControlTriggered, detect_risk, human_sleep, move_mouse_to_locator
from lib.browser_runtime import close_browser_page, open_browser_page
from lib.browser_session import ensure_logged_in
from lib.capture import sanitize_filename, save_json
from lib.checkpoint import CheckpointStore, utc_now_iso
from lib.name_normalizer import normalize_player_name
from lib.navigation_runtime import verify_cdp_session_or_prompt
from lib.page_ops import _retry_after_seconds
from lib.profile_coverage import database_latest_ranking_points, database_player_ids

from db.config import DB_PATH
from scrape_events import select_browser_profiles
from scrape_profiles import scrape_player_profile, validate_scraped_profile
from merge_ranking_ids import (
    load_player_name_aliases,
    merge_rankings_with_results_ids,
    normalize_key_name_variants,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("ittf_results_rankings")

BASE_URL = "https://results.ittf.link"
RANKING_URLS = {
    "women": f"{BASE_URL}/index.php/ittf-rankings/ittf-ranking-women-singles",
    "men": f"{BASE_URL}/index.php/ittf-rankings/ittf-ranking-men-singles",
}
RESULTS_PAGINATION_LINK_SELECTOR = ".pagination a[href], .fabrikNav a[href]"
GOOGLE_ANALYTICS_URL = re.compile(
    r"^https?://(?:[a-z0-9-]+\.)*google-analytics\.com(?::\d+)?/", re.IGNORECASE,
)


def log_results_resource_failure(request: Any) -> None:
    if GOOGLE_ANALYTICS_URL.match(request.url):
        return
    logger.warning(
        "Results page resource failed: type=%s url=%s error=%s",
        request.resource_type, request.url, request.failure,
    )

# Profile refresh scoping: how many ranked players get a profile scrape per run.
PROFILE_SCOPE_INCREMENTAL = "incremental"
PROFILE_SCOPE_WEEKLY = "weekly"
PROFILE_SCOPE_MONTHLY = "monthly"
PROFILE_SCOPE_CHOICES = (PROFILE_SCOPE_INCREMENTAL, PROFILE_SCOPE_WEEKLY, PROFILE_SCOPE_MONTHLY)
WEEKLY_PROFILE_TOP_N = 100
WEEKLY_PROFILE_COUNTRY_CODES = frozenset({"CHN"})
BATCH_LIMIT_EXIT_CODE = 10


class ProfileBatchLimitReached(RuntimeError):
    """Raised when --max-profiles-per-run is reached with unscraped targets remaining."""

    def __init__(self, refreshed: int, remaining: int) -> None:
        super().__init__(
            f"profile batch limit reached: scraped {refreshed}, remaining {remaining}"
        )
        self.refreshed = refreshed
        self.remaining = remaining


def normalize_space(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def parse_int(value: str | int | None, default: int = 0) -> int:
    if isinstance(value, int):
        return value
    cleaned = re.sub(r"[^\d+-]", "", str(value or ""))
    if cleaned in {"", "+", "-"}:
        return default
    try:
        return int(cleaned)
    except ValueError:
        return default


def absolutize_results_url(href: str | None) -> str | None:
    if not href:
        return None
    decoded = html.unescape(href.strip()).replace("\\/", "/")
    return urllib.parse.urljoin(BASE_URL + "/", decoded)


def extract_player_id_from_href(href: str | None) -> str | None:
    if not href:
        return None
    decoded = html.unescape(href)
    match = re.search(r"(?:vw_profiles___)?player_id_raw=(\d+)", decoded)
    if match:
        return match.group(1)
    match = re.search(r"[?&]pid=(\d+)(?:[&#]|$)", decoded)
    return match.group(1) if match else None


def _parse_dom_rows(soup: BeautifulSoup, top_n: int) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    table = soup.select_one("table#list_58_com_fabrik_58") or soup.select_one("table")
    if table is None:
        return rows

    for tr in table.select("tbody tr"):
        cells = tr.select("td")
        if len(cells) < 8:
            continue
        rank = parse_int(cells[1].get_text(" ", strip=True), default=-1)
        if rank <= 0:
            continue

        name_link = cells[4].select_one("a")
        href = name_link.get("href") if name_link else ""
        profile_url = absolutize_results_url(href)
        name = normalize_player_name(cells[4].get_text(" ", strip=True))
        flag = cells[5].select_one("img")
        country_code = normalize_space(flag.get("title") if flag else "")

        rows.append(
            {
                "rank": rank,
                "name": name,
                "english_name": name,
                "points": parse_int(cells[3].get_text(" ", strip=True)),
                "country": normalize_space(cells[6].get_text(" ", strip=True)),
                "country_code": country_code,
                "continent": normalize_space(cells[7].get_text(" ", strip=True)),
                "player_id": extract_player_id_from_href(href),
                "profile_url": profile_url,
            }
        )
        if len(rows) >= top_n:
            break
    return rows


def _extract_json_field(block: str, field: str) -> str:
    match = re.search(rf'"{re.escape(field)}"\s*:\s*"((?:\\.|[^"\\])*)"', block, re.DOTALL)
    if not match:
        return ""
    return html.unescape(match.group(1).replace("\\/", "/").replace('\\"', '"'))


def _extract_json_int(block: str, field: str) -> int:
    match = re.search(rf'"{re.escape(field)}"\s*:\s*(-?\d+)', block)
    return int(match.group(1)) if match else 0


def _parse_embedded_fabrik_rows(page_html: str, top_n: int) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    blocks = re.findall(r'\{"data":\{.*?\}\s*(?=,\s*"cursor"|\}\s*,\s*\{"data"|\]\])', page_html, re.DOTALL)
    if not blocks:
        blocks = re.findall(r'\{"data":\{.*?\}\}', page_html, re.DOTALL)

    for block in blocks:
        if "fab_rank_ws___Name" not in block:
            continue
        rank = _extract_json_int(block, "fab_rank_ws___Position_raw") or _extract_json_int(block, "fab_rank_ws___Num")
        if rank <= 0:
            continue

        name_html = _extract_json_field(block, "fab_rank_ws___Name")
        name_soup = BeautifulSoup(name_html, "html.parser")
        link = name_soup.select_one("a")
        href = link.get("href") if link else ""
        raw_name = _extract_json_field(block, "fab_rank_ws___Name_raw") or name_soup.get_text(" ", strip=True)
        flag_html = _extract_json_field(block, "fab_rank_ws___Flag")
        flag_soup = BeautifulSoup(flag_html, "html.parser")
        flag = flag_soup.select_one("img")
        country_code = _extract_json_field(block, "fab_rank_ws___Country_raw") or normalize_space(flag.get("title") if flag else "")
        player_id = extract_player_id_from_href(href) or str(_extract_json_int(block, "fab_rank_ws___PID_raw") or "")

        name = normalize_player_name(normalize_space(raw_name))
        rows.append(
            {
                "rank": rank,
                "name": name,
                "english_name": name,
                "points": _extract_json_int(block, "fab_rank_ws___Points_raw") or parse_int(_extract_json_field(block, "fab_rank_ws___Points")),
                "country": _extract_json_field(block, "fab_rank_ws___Country"),
                "country_code": country_code,
                "continent": _extract_json_field(block, "fab_rank_ws___ITTF_raw") or _extract_json_field(block, "fab_rank_ws___ITTF"),
                "player_id": player_id or None,
                "profile_url": absolutize_results_url(href),
            }
        )
        if len(rows) >= top_n:
            break
    return rows


def _extract_wr_data_payload(page_html: str) -> dict[str, Any] | None:
    if not isinstance(page_html, str) or "wr-data" not in page_html:
        return None
    soup = BeautifulSoup(page_html, "html.parser")
    script = soup.select_one("script#wr-data")
    if script is None:
        return None
    raw_text = (script.string or script.get_text() or "").strip()
    if not raw_text:
        return None
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("r"), list):
        return None
    return payload


def parse_wr_data_rankings(
    page_html: str,
    top_n: int,
) -> tuple[list[dict[str, Any]], int, int] | None:
    """Parse full ranking list from the redesigned <script id="wr-data"> JSON."""
    payload = _extract_wr_data_payload(page_html)
    if payload is None:
        return None

    raw_rows = payload["r"]
    reported_total = len(raw_rows)
    page_size = parse_int(payload.get("per"), default=100) or 100
    countries = payload.get("cn") if isinstance(payload.get("cn"), dict) else {}
    continents = payload.get("ct") if isinstance(payload.get("ct"), dict) else {}
    urls = payload.get("u") if isinstance(payload.get("u"), dict) else {}
    prof_prefix = str(urls.get("prof") or "/index.php/profiles/players-profiles?pid=")

    rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for entry in raw_rows:
        if not isinstance(entry, (list, tuple)) or len(entry) < 7:
            continue
        rank = parse_int(entry[0], default=-1)
        if rank <= 0:
            continue

        name = normalize_player_name(normalize_space(str(entry[2] or "")))
        country_code = normalize_space(str(entry[3] or "")).upper()
        country_info = countries.get(country_code)
        country_name = (
            country_info[0]
            if isinstance(country_info, list) and country_info
            else country_code
        )
        country = normalize_space(str(country_name or country_code)).upper()
        points = parse_int(entry[4])
        continent = normalize_space(str(continents.get(str(entry[5]), ""))).upper()
        player_id_int = parse_int(entry[6], default=0)
        player_id = str(player_id_int) if player_id_int > 0 else None
        if player_id and player_id in seen_ids:
            continue
        if player_id:
            seen_ids.add(player_id)
        profile_url = absolutize_results_url(f"{prof_prefix}{player_id}") if player_id else None

        rows.append(
            {
                "rank": rank,
                "name": name,
                "english_name": name,
                "points": points,
                "country": country,
                "country_code": country_code,
                "continent": continent,
                "player_id": player_id,
                "profile_url": profile_url,
            }
        )
        if len(rows) >= top_n:
            break
    return rows, reported_total, page_size


def parse_results_ranking_html(page_html: str, top_n: int) -> list[dict[str, Any]]:
    wr_parsed = parse_wr_data_rankings(page_html, top_n)
    if wr_parsed is not None:
        return wr_parsed[0][:top_n]
    soup = BeautifulSoup(page_html, "html.parser")
    rows = _parse_dom_rows(soup, top_n)
    if rows:
        return rows[:top_n]
    return _parse_embedded_fabrik_rows(page_html, top_n)[:top_n]


def extract_results_reported_total(page_html: str) -> int | None:
    wr_payload = _extract_wr_data_payload(page_html)
    if wr_payload is not None:
        return len(wr_payload["r"]) or None
    soup = BeautifulSoup(page_html, "html.parser")
    pagination_text = " ".join(
        node.get_text(" ", strip=True)
        for node in soup.select(".list-footer, .pagination, .fabrikNav")
    )
    text = pagination_text or soup.get_text(" ", strip=True)
    match = re.search(r"\bTotal\s*:?\s*([\d,]+)\b", text, re.IGNORECASE)
    if not match:
        return None
    return parse_int(match.group(1), default=0) or None


def extract_results_pagination_info(page_html: str) -> tuple[int, int, int] | None:
    soup = BeautifulSoup(page_html, "html.parser")
    pagination_text = " ".join(
        node.get_text(" ", strip=True)
        for node in soup.select(".list-footer, .pagination, .fabrikNav")
    )
    match = re.search(
        r"\bPage\s+(\d+)\s+of\s+(\d+)\s+Total\s*:?\s*([\d,]+)\b",
        pagination_text,
        re.IGNORECASE,
    )
    if not match:
        return None
    return (
        parse_int(match.group(1)),
        parse_int(match.group(2)),
        parse_int(match.group(3)),
    )


def extract_results_pagination_offsets(page_html: str) -> list[int]:
    soup = BeautifulSoup(page_html, "html.parser")
    offsets: set[int] = set()
    for link in soup.select(RESULTS_PAGINATION_LINK_SELECTOR):
        href = html.unescape(str(link.get("href") or ""))
        for key, value in urllib.parse.parse_qsl(urllib.parse.urlsplit(href).query):
            if re.fullmatch(r"limitstart\d+", key):
                offsets.add(parse_int(value))
                break
    return sorted(offsets)


def parse_suspension_retry_after(
    body_text: str,
    *,
    now: datetime | None = None,
) -> float | None:
    """Parse 'until 11 Dec 2026, 10:55 UTC' suspension timestamps into seconds."""
    if not body_text:
        return None
    match = re.search(
        r"\buntil\s+(\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}),?\s+(\d{1,2}:\d{2})\s+UTC\b",
        body_text,
        re.IGNORECASE,
    )
    if not match:
        return None
    date_part = f"{match.group(1)} {match.group(2)}"
    until_dt: datetime | None = None
    for fmt in ("%d %b %Y %H:%M", "%d %B %Y %H:%M"):
        try:
            until_dt = datetime.strptime(date_part, fmt).replace(tzinfo=timezone.utc)
            break
        except ValueError:
            continue
    if until_dt is None:
        return None
    now_utc = now or datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    return max(0.0, (until_dt - now_utc).total_seconds())


def raise_if_results_risk(page: Any) -> None:
    risk = detect_risk(page)
    if not risk:
        return
    risk_lower = risk.lower()
    is_rate_limit = "too many requests" in risk_lower
    is_suspended = any(
        marker in risk_lower
        for marker in ("access suspended", "excessive use", "suspended until")
    )
    retry_after: float | None = None
    status: int | None = None
    if is_rate_limit:
        status = 429
        try:
            body_text = page.inner_text("body")
            countdown = re.search(r"\b(\d+)\s*s\s+remaining\b", body_text, re.IGNORECASE)
            retry_after = float(countdown.group(1)) if countdown else 3600.0
        except Exception:
            retry_after = 3600.0
    elif is_suspended:
        status = 403
        try:
            body_text = page.inner_text("body")
            parsed = parse_suspension_retry_after(body_text)
            retry_after = parsed if parsed is not None else 86400.0
        except Exception:
            retry_after = 86400.0
    raise RiskControlTriggered(
        risk,
        status=status,
        retry_after_sec=retry_after,
    )


def validate_live_page_against_partial(
    live_rows: list[dict[str, Any]],
    saved_rows: list[dict[str, Any]],
    *,
    current_page: int,
    page_size: int,
) -> tuple[bool | None, str]:
    """Compare a live results page with the corresponding saved row slice."""
    if current_page <= 0 or page_size <= 0:
        return False, "invalid pagination state"
    offset = (current_page - 1) * page_size
    saved_by_rank = {
        parse_int(row.get("rank")): row
        for row in saved_rows
        if isinstance(row, dict) and parse_int(row.get("rank")) > 0
    }
    live_by_rank = {
        parse_int(row.get("rank")): row
        for row in live_rows
        if isinstance(row, dict) and parse_int(row.get("rank")) > 0
    }
    overlapping_ranks = sorted(
        rank
        for rank in live_by_rank.keys() & saved_by_rank.keys()
        if offset < rank <= offset + page_size
    )
    if not overlapping_ranks:
        return None, f"current page offset {offset} has no overlap with {len(saved_rows)} saved rows"

    for rank in overlapping_ranks:
        saved = saved_by_rank[rank]
        live = live_by_rank[rank]
        saved_id = str(saved.get("player_id") or "")
        live_id = str(live.get("player_id") or "")
        if not saved_id or saved_id != live_id:
            return False, (
                f"player mismatch at rank {rank}: "
                f"saved={saved_id or '?'} live={live_id or '?'}"
            )
    return True, f"validated {len(overlapping_ranks)} overlapping rows at offset {offset}"


RESULTS_DISPLAY_READY_JS = """() => {
    const form = document.getElementById('listform_58_com_fabrik_58');
    const select = form && form.querySelector('select#limit58');
    const fabrik = window.Fabrik;
    const block = fabrik && ((fabrik.blocks || {}).list_58_com_fabrik_58 ||
        (typeof fabrik.getBlock === 'function' && fabrik.getBlock('list_58_com_fabrik_58')));
    let handlers = 0;
    if (select && typeof document.id === 'function') {
        const el = document.id(select);
        const events = typeof el.retrieve === 'function' && el.retrieve('events');
        handlers += (events && events.change && events.change.keys || []).filter(
            fn => typeof fn === 'function').length;
    }
    if (select && window.jQuery && typeof jQuery._data === 'function') {
        const events = jQuery._data(select, 'events');
        handlers += (events && events.change || []).length;
    }
    return {ready: !!(select && block && handlers), list_ready: !!block,
        change_handlers: handlers, select_found: !!select,
        selected: select ? select.value : null, document_state: document.readyState,
        requirejs_available: typeof window.requirejs === 'function'};
}"""


def wait_for_results_display_ready(
    page: Any, *, timeout_sec: float, poll_sec: float, check_risk: Callable[[], None],
) -> bool:
    deadline = time.monotonic() + max(0.0, timeout_sec)
    state: dict[str, Any] = {}
    while True:
        check_risk()
        try:
            # Patchright defaults to an isolated world, which cannot see Fabrik/MooTools.
            state = page.evaluate(RESULTS_DISPLAY_READY_JS, isolated_context=False)
        except Exception as exc:
            state = {"inspection_error": str(exc)}
        check_risk()
        if state.get("ready") is True:
            logger.info("Results Display # initialization ready: %s", state)
            return True
        if time.monotonic() >= deadline:
            logger.warning("Results Display # initialization timed out; url=%s state=%s", page.url, state)
            return False
        page.wait_for_timeout(max(1.0, poll_sec * 1000))


def select_results_display_100(
    page: Any, *, timeout_sec: float = 20.0, poll_sec: float = 0.25,
) -> bool:
    phase = "initialization"
    requests = 0
    responses = 0
    risk_response = None

    def on_request(request: Any) -> None:
        nonlocal requests
        if request.resource_type in {"document", "xhr", "fetch", "script"}:
            requests += 1
            logger.info("Results Display # request: phase=%s method=%s type=%s url=%s",
                        phase, request.method, request.resource_type, request.url)

    def on_response(response: Any) -> None:
        nonlocal responses, risk_response
        if response.request.resource_type in {"document", "xhr", "fetch", "script"}:
            responses += 1
            logger.info("Results Display # response: phase=%s status=%s url=%s",
                        phase, response.status, response.url)
            if response.status in {403, 429, 503} and risk_response is None:
                risk_response = response

    def on_failed(request: Any) -> None:
        if GOOGLE_ANALYTICS_URL.match(request.url):
            return
        logger.warning("Results Display # request failed: phase=%s url=%s error=%s",
                       phase, request.url, request.failure)

    def on_error(error: Any) -> None:
        logger.warning("Results Display # script error: phase=%s error=%s", phase, error)

    def check_risk() -> None:
        if risk_response is not None:
            status = risk_response.status
            raise RiskControlTriggered(
                f"HTTP {status} during Display # {phase}: {risk_response.url}", status=status,
                retry_after_sec=_retry_after_seconds(risk_response.headers.get("retry-after"), 0)
                if status in {429, 503} else None,
            )
        raise_if_results_risk(page)

    listeners = [("request", on_request), ("response", on_response),
                 ("requestfailed", on_failed), ("pageerror", on_error)]
    for event, callback in listeners:
        page.on(event, callback)
    try:
        if not wait_for_results_display_ready(
            page, timeout_sec=timeout_sec, poll_sec=poll_sec, check_risk=check_risk,
        ):
            return False
        phase = "selection/verification"
        return _select_results_display_100(
            page, timeout_sec=timeout_sec, poll_sec=poll_sec, check_risk=check_risk,
        )
    finally:
        for event, callback in listeners:
            page.remove_listener(event, callback)
        logger.info("Results Display # observation ended: phase=%s requests=%d responses=%d",
                    phase, requests, responses)


def _select_results_display_100(
    page: Any,
    *,
    timeout_sec: float = 20.0,
    poll_sec: float = 0.25,
    check_risk: Callable[[], None],
) -> bool:
    selectors = [
        "select#limit58",
        ".limit select[id^='limit']",
        "select[id^='limit']",
        ".limit select.inputbox.form-select",
    ]
    locator = None
    selected_by = ""
    for selector in selectors:
        candidate = page.locator(selector).first
        try:
            if candidate.count() == 0 or not candidate.is_visible():
                continue
            locator = candidate
            selected_by = selector
            break
        except Exception as exc:
            logger.warning("Failed to inspect Display # selector %s: %s", selector, exc)

    if locator is None:
        logger.warning("Results ranking Display # select element not found; url=%s", page.url)
        return False

    try:
        current_value = (locator.input_value() or "").strip()
        try:
            initial_html = page.content()
            initial_diagnostics = describe_results_page_html(initial_html, top_n=100)
        except Exception as exc:
            initial_diagnostics = {"capture_error": str(exc)}
        logger.info(
            "Results Display # before selection: url=%s selected=%s diagnostics=%s",
            page.url,
            current_value,
            initial_diagnostics,
        )
        if current_value != "100":
            check_risk()
            locator.select_option("100")
            logger.info("Selected results ranking Display # = 100 via selector: %s", selected_by)
        else:
            logger.info("Results ranking Display # already 100 via selector: %s", selected_by)
    except RiskControlTriggered:
        raise
    except Exception as exc:
        logger.warning("Failed to select results ranking Display # = 100; url=%s error=%s", page.url, exc)
        return False

    deadline = time.monotonic() + max(0.0, timeout_sec)
    last_selected_value = "?"
    last_page_html = ""
    last_error = ""
    while True:
        check_risk()
        try:
            selected_value = (locator.input_value() or "").strip()
            last_selected_value = selected_value
            page_html = page.content()
            check_risk()
            last_page_html = page_html
            pagination = extract_results_pagination_info(page_html)
            rows = parse_results_ranking_html(page_html, 100)
            if pagination is not None:
                current_page, total_pages, total_records = pagination
                expected_rows = min(100, max(0, total_records - ((current_page - 1) * 100)))
                expected_pages = max(1, (total_records + 99) // 100)
                pagination_offsets = extract_results_pagination_offsets(page_html)
                if (
                    selected_value == "100"
                    and total_pages == expected_pages
                    and len(rows) == expected_rows
                    and all(offset % 100 == 0 for offset in pagination_offsets)
                ):
                    logger.info(
                        "Verified results ranking Display # = 100: rows=%d pages=%d total=%d",
                        len(rows),
                        total_pages,
                        total_records,
                    )
                    return True
        except RiskControlTriggered:
            raise
        except Exception as exc:
            last_error = str(exc)
            logger.debug("Waiting for results ranking Display # = 100: %s", exc)

        if time.monotonic() >= deadline:
            break
        page.wait_for_timeout(max(1.0, poll_sec * 1000))

    logger.warning(
        "Display # = 100 verification failed; url=%s selected=%s diagnostics=%s last_error=%s",
        page.url,
        last_selected_value,
        describe_results_page_html(last_page_html, top_n=100) if last_page_html else None,
        last_error or None,
    )
    return False


def require_results_display_100(page: Any) -> None:
    if not select_results_display_100(page):
        raise RuntimeError("Display # = 100 could not be verified; results ranking stopped before pagination")


def log_existing_results_tabs(context: Any, active_page: Any, category: str) -> None:
    ranking_path = urllib.parse.urlsplit(RANKING_URLS[category]).path
    for tab in context.pages:
        if tab is active_page:
            continue
        try:
            tab_url = str(tab.url)
            parsed_tab_url = urllib.parse.urlsplit(tab_url)
            if parsed_tab_url.netloc != urllib.parse.urlsplit(BASE_URL).netloc or not parsed_tab_url.path.startswith(ranking_path):
                continue
            html_snapshot = tab.content()
            selector = tab.locator("select#limit58").first
            selected = (selector.input_value(timeout=1000) or "").strip() if selector.count() else "?"
            logger.info(
                "Existing CDP ranking tab: url=%s selected=%s diagnostics=%s",
                tab_url,
                selected,
                describe_results_page_html(html_snapshot, top_n=100),
            )
        except Exception as exc:
            logger.info("Existing CDP ranking tab could not be inspected: %s", exc)


def describe_results_page_html(page_html: str, *, top_n: int) -> dict[str, Any]:
    """Summarize page states that distinguish an incomplete response from parse loss."""
    soup = BeautifulSoup(page_html, "html.parser")
    table = soup.select_one("table#list_58_com_fabrik_58") or soup.select_one("table")
    dom_rows = table.select("tbody tr") if table is not None else []
    parsed_rows = _parse_dom_rows(soup, top_n)
    pagination = extract_results_pagination_info(page_html)
    footer_text = " ".join(
        node.get_text(" ", strip=True)
        for node in soup.select(".list-footer, .pagination, .fabrikNav")
    )
    return {
        "html_length": len(page_html),
        "pagination": pagination,
        "footer": footer_text,
        "dom_tr_count": len(dom_rows),
        "dom_valid_rows": len(parsed_rows),
        "first_rank": parsed_rows[0]["rank"] if parsed_rows else None,
        "last_rank": parsed_rows[-1]["rank"] if parsed_rows else None,
        "pagination_offsets": extract_results_pagination_offsets(page_html),
        "embedded_rows": len(_parse_embedded_fabrik_rows(page_html, top_n)),
    }


def wait_for_results_page_html(
    page: Any,
    *,
    expected_page: int,
    page_size: int,
    reported_total: int,
    timeout_sec: float = 20.0,
    poll_sec: float = 0.25,
    stable_samples: int = 2,
) -> str | None:
    """Return a stable HTML snapshot whose real DOM table is complete."""
    if expected_page <= 0 or page_size <= 0 or reported_total <= 0:
        return None

    offset = (expected_page - 1) * page_size
    expected_rows = min(page_size, max(0, reported_total - offset))
    if expected_rows <= 0:
        return None

    deadline = time.monotonic() + max(0.0, timeout_sec)
    previous_signature: tuple[int, int, int, int] | None = None
    consecutive_stable = 0
    last_page_html = ""
    while True:
        raise_if_results_risk(page)
        try:
            page_html = page.content()
            last_page_html = page_html
            soup = BeautifulSoup(page_html, "html.parser")
            table = soup.select_one("table#list_58_com_fabrik_58") or soup.select_one("table")
            dom_rows = table.select("tbody tr") if table is not None else []
            rows = _parse_dom_rows(soup, expected_rows)
            pagination = extract_results_pagination_info(page_html)
            pagination_offsets = extract_results_pagination_offsets(page_html)
            if (
                pagination is not None
                and pagination[0] == expected_page
                and pagination[1] == (reported_total + page_size - 1) // page_size
                and pagination[2] == reported_total
                and len(rows) == expected_rows
                and len(dom_rows) >= expected_rows
                and all(link_offset % page_size == 0 for link_offset in pagination_offsets)
            ):
                signature = (
                    pagination[0],
                    len(dom_rows),
                    parse_int(rows[0].get("rank")) if rows else 0,
                    parse_int(rows[-1].get("rank")) if rows else 0,
                )
                if signature == previous_signature:
                    consecutive_stable += 1
                else:
                    previous_signature = signature
                    consecutive_stable = 1
                if consecutive_stable >= max(1, stable_samples):
                    return page_html
            else:
                previous_signature = None
                consecutive_stable = 0
        except RiskControlTriggered:
            raise
        except Exception as exc:
            logger.debug("Waiting for complete results page %s: %s", expected_page, exc)

        if time.monotonic() >= deadline:
            break
        time.sleep(max(0.0, poll_sec))
    if last_page_html:
        logger.warning(
            "Results page %s remained incomplete; diagnostics=%s",
            expected_page,
            describe_results_page_html(last_page_html, top_n=expected_rows),
        )
    return None


def wait_for_results_page_ready(
    page: Any,
    *,
    expected_page: int,
    page_size: int,
    reported_total: int,
    timeout_sec: float = 20.0,
    poll_sec: float = 0.25,
    stable_samples: int = 2,
) -> bool:
    """Wait until the active page contains a complete, stable result set."""
    return (
        wait_for_results_page_html(
            page,
            expected_page=expected_page,
            page_size=page_size,
            reported_total=reported_total,
            timeout_sec=timeout_sec,
            poll_sec=poll_sec,
            stable_samples=stable_samples,
        )
        is not None
    )


def validate_scraped_results_count(
    rankings: list[dict[str, Any]],
    top_n: int,
    reported_total: int | None,
) -> None:
    if reported_total is None:
        return
    expected = min(top_n, reported_total)
    if len(rankings) < expected:
        raise RuntimeError(
            f"results ranking scrape incomplete: parsed {len(rankings)} rows, "
            f"page reported {reported_total} (expected {expected})"
        )


def validate_results_rows(rankings: list[Any], *, require_order: bool = True) -> tuple[bool, str]:
    seen_ids: set[str] = set()
    previous_rank = 0
    for index, row in enumerate(rankings, start=1):
        if not isinstance(row, dict):
            return False, f"row {index} is invalid"
        rank = parse_int(row.get("rank"))
        player_id = str(row.get("player_id") or "")
        profile_url = str(row.get("profile_url") or "")
        if rank <= 0 or (require_order and rank < previous_rank):
            return False, f"ranks are not ordered at row {index}"
        if not row.get("name") or not player_id or not profile_url:
            return False, f"row {index} lacks required fields"
        if player_id in seen_ids:
            return False, f"has duplicate player ID {player_id}"
        if extract_player_id_from_href(profile_url) != player_id:
            return False, f"player ID/profile URL mismatch at row {index}"
        seen_ids.add(player_id)
        previous_rank = rank
    return True, f"validated {len(rankings)} rows"


def is_results_snapshot_complete(
    snapshot_path: Path | str,
    weekly_path: Path | str,
    top_n: int,
    reported_total: int | None = None,
) -> tuple[bool, str]:
    try:
        snapshot = json.loads(Path(snapshot_path).read_text(encoding="utf-8"))
        weekly = json.loads(Path(weekly_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return False, f"snapshot validation failed: {exc}"

    rankings = snapshot.get("rankings")
    weekly_rankings = weekly.get("rankings")
    if not isinstance(rankings, list) or not isinstance(weekly_rankings, list):
        return False, "snapshot validation failed: rankings must be lists"

    weekly_total = parse_int(weekly.get("total_players"), default=len(weekly_rankings))
    expected = min(top_n, weekly_total or len(weekly_rankings))
    if reported_total is not None:
        expected = max(expected, min(top_n, reported_total))
    site_total = parse_int(snapshot.get("site_total_players"), default=len(rankings))
    if site_total < expected:
        return False, f"results snapshot incomplete: site rows {site_total}, expected {expected} from weekly/page total"
    if len(rankings) < site_total:
        return False, f"results snapshot invalid: contains {len(rankings)} rows but metadata reports {site_total} site rows"
    rows_valid, rows_reason = validate_results_rows(rankings, require_order=False)
    if not rows_valid:
        return False, f"results snapshot invalid: {rows_reason}"
    return True, f"results snapshot complete: site rows {site_total}, expected {expected}"


def is_results_snapshot_usable(
    snapshot_path: Path | str,
    weekly_path: Path | str,
    top_n: int,
    reported_total: int | None = None,
    tolerance: int | None = None,
) -> tuple[bool, str]:
    strict_ok, strict_reason = is_results_snapshot_complete(
        snapshot_path, weekly_path, top_n, reported_total
    )
    if strict_ok:
        return True, strict_reason
    if tolerance is None:
        tolerance = max(5, round(top_n * 0.02))
    try:
        snapshot = json.loads(Path(snapshot_path).read_text(encoding="utf-8"))
        weekly = json.loads(Path(weekly_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False, strict_reason
    rankings = snapshot.get("rankings")
    weekly_rankings = weekly.get("rankings")
    if not isinstance(rankings, list) or not isinstance(weekly_rankings, list):
        return False, strict_reason
    rows_valid, rows_reason = validate_results_rows(rankings, require_order=False)
    if not rows_valid:
        return False, strict_reason
    weekly_total = parse_int(weekly.get("total_players"), default=len(weekly_rankings))
    snapshot_total = parse_int(snapshot.get("site_total_players"), default=len(rankings))
    if len(rankings) < snapshot_total:
        return False, strict_reason
    shortfall = max(0, min(top_n, weekly_total or len(weekly_rankings)) - snapshot_total)
    if shortfall <= tolerance:
        return True, (
            f"results snapshot usable: site rows {snapshot_total}, "
            f"weekly expected {weekly_total}, shortfall {shortfall} within tolerance {tolerance}"
        )
    return False, strict_reason


def find_db_profile_candidates(db_path: Path | str, weekly: dict[str, Any]) -> list[dict[str, Any]]:
    country_code = str(weekly.get("country_code") or weekly.get("country") or "").upper()
    weekly_names = normalize_key_name_variants(str(weekly.get("english_name") or weekly.get("name") or ""))
    if not country_code or not weekly_names:
        return []

    path = Path(db_path).resolve()
    connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        rows = connection.execute(
            """
            SELECT
                p.player_id,
                p.name AS player_name,
                pp.name AS profile_name,
                pp.english_name,
                p.country_code,
                pp.profile_url
            FROM players AS p
            JOIN player_profiles AS pp
              ON CAST(pp.player_id AS INTEGER) = p.player_id
            WHERE UPPER(p.country_code) = ?
              AND pp.profile_url IS NOT NULL
              AND TRIM(pp.profile_url) <> ''
            ORDER BY p.player_id
            """,
            (country_code,),
        ).fetchall()
    finally:
        connection.close()

    candidates: list[dict[str, Any]] = []
    for row in rows:
        candidate_names = {
            str(row["player_name"] or ""),
            str(row["profile_name"] or ""),
            str(row["english_name"] or ""),
        }
        if not any(normalize_key_name_variants(name) & weekly_names for name in candidate_names if name):
            continue
        english_name = normalize_player_name(
            normalize_space(str(row["english_name"] or row["profile_name"] or row["player_name"] or ""))
        )
        candidates.append(
            {
                "player_id": str(row["player_id"]),
                "name": english_name,
                "english_name": english_name,
                "country_code": str(row["country_code"] or "").upper(),
                "profile_url": str(row["profile_url"]),
            }
        )
    return candidates


def recover_missing_players_from_db(
    weekly_rows: list[dict[str, Any]],
    results_rows: list[dict[str, Any]],
    db_path: Path | str,
    profile_loader: Callable[[dict[str, Any]], dict[str, Any] | None],
    aliases: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    if not Path(db_path).is_file():
        logger.warning("Database fallback skipped; database not found: %s", db_path)
        return []

    merged_rows, _unresolved = merge_rankings_with_results_ids(weekly_rows, results_rows, aliases=aliases)
    used_player_ids = {
        str(row["player_id"])
        for row in merged_rows
        if row.get("player_id")
    }
    profile_cache: dict[str, dict[str, Any] | None] = {}
    recovered: list[dict[str, Any]] = []

    for weekly, merged in zip(weekly_rows, merged_rows):
        if merged.get("player_id"):
            continue

        verified: list[dict[str, Any]] = []
        try:
            db_candidates = find_db_profile_candidates(db_path, weekly)
        except sqlite3.Error as exc:
            logger.warning("Database fallback query failed: %s", exc)
            return recovered
        for candidate in db_candidates:
            player_id = str(candidate.get("player_id") or "")
            if not player_id or player_id in used_player_ids:
                continue
            profile_input = {
                **candidate,
                "rank": weekly.get("rank"),
                "points": weekly.get("points"),
                "change": weekly.get("change", weekly.get("rank_change")),
                "country": weekly.get("country") or weekly.get("country_code"),
            }
            if player_id not in profile_cache:
                try:
                    profile_cache[player_id] = profile_loader(profile_input)
                except Exception as exc:
                    logger.warning(
                        "Database fallback profile load failed for %s (%s): %s",
                        profile_input.get("name"),
                        player_id,
                        exc,
                    )
                    profile_cache[player_id] = None
            profile = profile_cache[player_id]
            if profile is None:
                continue
            if parse_int(profile.get("current_rank")) == parse_int(weekly.get("rank")):
                verified.append(candidate)

        if len(verified) != 1:
            continue

        candidate = verified[0]
        player_id = str(candidate["player_id"])
        used_player_ids.add(player_id)
        name = str(weekly.get("english_name") or weekly.get("name") or candidate.get("english_name") or "")
        country_code = str(weekly.get("country_code") or weekly.get("country") or "").upper()
        recovered.append(
            {
                "rank": parse_int(weekly.get("rank")),
                "name": name,
                "english_name": name,
                "points": parse_int(weekly.get("points")),
                "country": weekly.get("country") or country_code,
                "country_code": country_code,
                "player_id": player_id,
                "profile_url": candidate.get("profile_url"),
                "id_resolution_hint": "db_profile_rank",
            }
        )

    return recovered


def recover_missing_profiles_with_browser(
    page: Any,
    results_rows: list[dict[str, Any]],
    args: argparse.Namespace,
    delay_cfg: DelayConfig,
    checkpoint: CheckpointStore,
) -> list[dict[str, Any]]:
    weekly_file = getattr(args, "weekly_file", None)
    db_path = getattr(args, "db_path", None)
    if not weekly_file or not db_path:
        return []

    weekly_path = Path(weekly_file)
    if not weekly_path.is_file():
        logger.warning("Database fallback skipped; weekly ranking file not found: %s", weekly_path)
        return []
    try:
        weekly_payload = json.loads(weekly_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Database fallback skipped; weekly ranking file is unreadable: %s", exc)
        return []
    weekly_rows = weekly_payload.get("rankings") or []
    if not isinstance(weekly_rows, list):
        logger.warning("Database fallback skipped; weekly rankings is not a list: %s", weekly_path)
        return []

    aliases = load_player_name_aliases(getattr(args, "aliases", None))
    profile_orig_dir = Path(args.profile_dir) / "orig"
    profile_orig_dir.mkdir(parents=True, exist_ok=True)
    avatar_dir = Path(args.avatar_dir)
    avatar_dir.mkdir(parents=True, exist_ok=True)

    def load_profile(candidate: dict[str, Any]) -> dict[str, Any] | None:
        profile_data, _scraped_now = scrape_player_profile(
            page,
            str(candidate["profile_url"]),
            candidate,
            delay_cfg,
            profile_orig_dir,
            avatar_dir,
            checkpoint=checkpoint,
            category=args.category,
            resume=bool(getattr(args, "resume", False)),
        )
        return profile_data

    recovered = recover_missing_players_from_db(
        weekly_rows,
        results_rows,
        db_path,
        profile_loader=load_profile,
        aliases=aliases,
    )
    logger.info("Database/profile-rank fallback recovered %d players", len(recovered))
    return recovered


def build_output_payload(
    rankings: list[dict[str, Any]],
    category: str,
    source_url: str,
    pages_scraped: int,
    site_total_players: int | None = None,
    db_profile_recovered: int = 0,
    source_reported_total: int | None = None,
    next_page_url: str | None = None,
    page_size: int | None = None,
    page_checkpoints: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "category": category,
        "source": "results.ittf.link",
        "source_url": source_url,
        "scraped_at": utc_now_iso(),
        "pages_scraped": pages_scraped,
        "total_players": len(rankings),
        "site_total_players": len(rankings) if site_total_players is None else site_total_players,
        "db_profile_recovered": db_profile_recovered,
        "source_reported_total": source_reported_total,
        "next_page_url": next_page_url,
        "page_size": page_size,
        "page_checkpoints": page_checkpoints or {},
        "rankings": rankings,
    }


def build_results_checkpoint_meta(output_file: Path | str, payload: dict[str, Any]) -> dict[str, Any]:
    rankings = payload.get("rankings") or []
    return {
        "output_file": str(output_file),
        "total_players": len(rankings),
        "site_total_players": parse_int(payload.get("site_total_players"), default=len(rankings)),
        "pages_scraped": parse_int(payload.get("pages_scraped")),
        "page_size": parse_int(payload.get("page_size")) or None,
        "page_checkpoints": dict(payload.get("page_checkpoints") or {}),
        "next_page_url": payload.get("next_page_url"),
    }


def add_risk_meta(
    meta: dict[str, Any],
    exc: RiskControlTriggered,
) -> dict[str, Any]:
    """Record risk response details in a failed checkpoint."""
    result = dict(meta)
    if exc.status is not None:
        result["http_status"] = exc.status
    if exc.retry_after_sec is not None:
        result["retry_after_sec"] = max(0.0, float(exc.retry_after_sec))
    return result


def find_active_cooldown(
    checkpoint: CheckpointStore,
    *,
    now: datetime | None = None,
) -> tuple[datetime, str, str] | None:
    """Return the latest active (resume_not_before, key, reason) from failed checkpoints."""
    now_utc = now or datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)

    latest: tuple[datetime, str, str] | None = None
    for key, value in (checkpoint.data.get("failed") or {}).items():
        if not isinstance(value, dict):
            continue
        meta = value.get("meta")
        if not isinstance(meta, dict):
            continue
        until_dt: datetime | None = None
        raw_until = meta.get("resume_not_before")
        if raw_until:
            try:
                until_dt = datetime.fromisoformat(str(raw_until))
            except ValueError:
                until_dt = None
        elif meta.get("retry_after_sec") is not None and value.get("at"):
            try:
                failed_at = datetime.fromisoformat(str(value["at"]))
                retry_sec = max(0.0, float(meta["retry_after_sec"]))
                if retry_sec > 0:
                    until_dt = failed_at + timedelta(seconds=retry_sec)
            except (TypeError, ValueError):
                until_dt = None
        if until_dt is None:
            continue
        if until_dt.tzinfo is None:
            until_dt = until_dt.replace(tzinfo=timezone.utc)
        if until_dt <= now_utc:
            continue
        if latest is None or until_dt > latest[0]:
            latest = (until_dt, str(key), str(value.get("reason") or ""))
    return latest


def build_results_resume_url(page_html: str, source_url: str, offset: int) -> str | None:
    soup = BeautifulSoup(page_html, "html.parser")
    links = soup.select("a[rel='next'][href], a[title='End'][href], .pagination a[href], .fabrikNav a[href]")
    candidates = [
        urllib.parse.urljoin(source_url, html.unescape(str(link.get("href") or "")))
        for link in links
    ]
    candidates.append(source_url)
    for href in candidates:
        parsed = urllib.parse.urlsplit(href)
        query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        limit_keys = [key for key, _value in query if re.fullmatch(r"limitstart\d+", key)]
        if not limit_keys:
            continue
        limit_key = limit_keys[0]
        updated_query = [(key, str(offset) if key == limit_key else value) for key, value in query]
        return urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(updated_query), parsed.fragment)
        )
    return None


def extract_results_page_urls(page_html: str, source_url: str) -> dict[int, str]:
    soup = BeautifulSoup(page_html, "html.parser")
    urls: dict[int, str] = {0: source_url}
    for link in soup.select(RESULTS_PAGINATION_LINK_SELECTOR):
        href = urllib.parse.urljoin(source_url, html.unescape(str(link.get("href") or "")))
        parsed = urllib.parse.urlsplit(href)
        for key, value in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True):
            if not re.fullmatch(r"limitstart\d+", key):
                continue
            offset = parse_int(value, default=-1)
            if offset >= 0:
                urls[offset] = href
            break
    return urls


def extract_results_page_offset(url: str) -> int:
    for key, value in urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query, keep_blank_values=True):
        if re.fullmatch(r"limitstart\d+", key):
            return max(0, parse_int(value))
    return 0


def click_results_page_offset(
    page: Any,
    *,
    offset: int,
    page_size: int,
    delay_cfg: DelayConfig,
    timeout_sec: float = 20.0,
    poll_sec: float = 0.25,
) -> bool:
    links = page.locator(RESULTS_PAGINATION_LINK_SELECTOR)
    target = None
    for index in range(links.count()):
        candidate = links.nth(index)
        try:
            href = urllib.parse.urljoin(page.url, html.unescape(candidate.get_attribute("href") or ""))
            if extract_results_page_offset(href) != offset or not candidate.is_visible():
                continue
            target = candidate
            break
        except Exception:
            continue
    if target is None:
        return False

    risk_response: Any = None
    target_response_status: int | None = None
    target_response_url = ""

    def observe_response(response: Any) -> None:
        nonlocal risk_response, target_response_status, target_response_url
        try:
            status = int(response.status)
            response_offset = extract_results_page_offset(str(response.url))
        except (TypeError, ValueError):
            return
        if response_offset == offset:
            target_response_status = status
            target_response_url = str(response.url)
            if status in {403, 429, 503}:
                risk_response = response

    page.on("response", observe_response)
    try:
        human_sleep(delay_cfg.min_request_sec, delay_cfg.max_request_sec, f"before clicking results offset {offset}")
        target.scroll_into_view_if_needed()
        move_mouse_to_locator(page, target)
        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass
    finally:
        try:
            page.remove_listener("response", observe_response)
        except Exception:
            pass

    if target_response_status is not None:
        logger.info(
            "Results offset %d response: status=%s url=%s",
            offset,
            target_response_status,
            target_response_url,
        )

    if risk_response is not None:
        status = int(risk_response.status)
        headers = getattr(risk_response, "headers", {}) or {}
        retry_after = _retry_after_seconds(headers.get("retry-after"), 0)
        reason = getattr(risk_response, "status_text", "") or ""
        raise RiskControlTriggered(
            f"HTTP {status}{f' {reason}' if reason else ''} after clicking results offset {offset}",
            status=status,
            retry_after_sec=retry_after if status in {429, 503} else None,
        )

    expected_page = (offset // page_size) + 1
    deadline = time.monotonic() + max(0.0, timeout_sec)
    last_page_html = ""
    while True:
        raise_if_results_risk(page)
        try:
            page_html = page.content()
            last_page_html = page_html
        except Exception as exc:
            logger.debug("Waiting for results page navigation to settle: %s", exc)
            if time.monotonic() >= deadline:
                break
            time.sleep(max(0.0, poll_sec))
            continue
        pagination = extract_results_pagination_info(page_html)
        if pagination is not None and pagination[0] == expected_page:
            logger.info("Clicked results pagination offset %d; active page=%d", offset, expected_page)
            return True
        if time.monotonic() >= deadline:
            break
        time.sleep(max(0.0, poll_sec))
    logger.warning(
        "Results offset %d did not become active; url=%s diagnostics=%s",
        offset,
        page.url,
        describe_results_page_html(last_page_html, top_n=page_size) if last_page_html else None,
    )
    raise RuntimeError(
        f"results pagination click did not reach offset {offset} (expected page {expected_page})"
    )


def navigate_results_page_offset(
    page: Any,
    *,
    offset: int,
    page_size: int,
    reported_total: int,
    delay_cfg: DelayConfig,
) -> None:
    """Reach a ranking page through visible pagination controls only."""
    if page_size <= 0 or reported_total <= 0 or offset < 0 or offset >= reported_total or offset % page_size:
        raise ValueError(f"invalid results page offset {offset} for page size {page_size}")
    raise_if_results_risk(page)
    pagination = extract_results_pagination_info(page.content())
    if pagination is None:
        raise RuntimeError("Cannot navigate results pagination: current page metadata is unavailable")
    current_offset = (pagination[0] - 1) * page_size
    if current_offset == offset:
        return

    max_hops = max(1, (reported_total + page_size - 1) // page_size)
    for _ in range(max_hops):
        next_offset = current_offset + (page_size if offset > current_offset else -page_size)
        if click_results_page_offset(page, offset=offset, page_size=page_size, delay_cfg=delay_cfg):
            reached_offset = offset
        elif click_results_page_offset(page, offset=next_offset, page_size=page_size, delay_cfg=delay_cfg):
            reached_offset = next_offset
        else:
            raise RuntimeError(
                f"No visible pagination control toward offset {offset} from offset {current_offset}"
            )
        ready_html = wait_for_results_page_html(
            page,
            expected_page=(reached_offset // page_size) + 1,
            page_size=page_size,
            reported_total=reported_total,
        )
        if ready_html is None:
            raise RuntimeError(f"Results page offset {reached_offset} remained incomplete after pagination click")
        current_offset = reached_offset
        if current_offset == offset:
            return
    raise RuntimeError(f"Cannot reach results offset {offset} through pagination controls")


def plan_missing_results_page_offsets(
    weekly_rows: list[dict[str, Any]],
    results_rows: list[dict[str, Any]],
    *,
    page_size: int,
    reported_total: int,
    aliases: list[dict[str, Any]] | None = None,
) -> list[int]:
    if page_size <= 0 or reported_total <= 0:
        return []
    merged_rows, _unresolved = merge_rankings_with_results_ids(
        weekly_rows,
        results_rows,
        aliases=aliases,
    )
    row_limit = min(len(weekly_rows), reported_total)
    offsets = {
        (index // page_size) * page_size
        for index, row in enumerate(merged_rows[:row_limit])
        if not row.get("player_id")
    }
    return sorted(offset for offset in offsets if offset < reported_total)


def get_completed_results_offsets(
    page_checkpoints: dict[str, dict[str, Any]],
    *,
    page_size: int,
    reported_total: int,
) -> set[int]:
    """Return only checkpoints whose metadata proves the full page was parsed."""
    completed: set[int] = set()
    if page_size <= 0 or reported_total <= 0:
        return completed

    for raw_offset, checkpoint in page_checkpoints.items():
        if not isinstance(checkpoint, dict) or checkpoint.get("status") != "complete":
            continue
        offset = parse_int(raw_offset, default=-1)
        if offset < 0 or offset >= reported_total or offset % page_size != 0:
            continue
        expected_rows = min(page_size, reported_total - offset)
        if (
            parse_int(checkpoint.get("row_count"), default=-1) == expected_rows
            and parse_int(checkpoint.get("parsed_count"), default=-1) == expected_rows
            and parse_int(checkpoint.get("first_rank"), default=-1) == offset + 1
            and parse_int(checkpoint.get("last_rank"), default=-1) == offset + expected_rows
        ):
            completed.add(offset)
    return completed


def recover_missing_results_pages(
    weekly_rows: list[dict[str, Any]],
    results_rows: list[dict[str, Any]],
    *,
    page_size: int,
    reported_total: int,
    fetch_page: Callable[[int], list[dict[str, Any]]],
    aliases: list[dict[str, Any]] | None = None,
    on_progress: Callable[[list[dict[str, Any]], dict[str, dict[str, Any]]], None] | None = None,
    completed_offsets: set[int] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    recovered_by_id = {
        str(row.get("player_id")): dict(row)
        for row in results_rows
        if row.get("player_id")
    }
    page_checkpoints: dict[str, dict[str, Any]] = {}
    fetched_offsets: set[int] = set(completed_offsets or set())

    def fetch_and_merge(offset: int) -> None:
        page_rows = fetch_page(offset)
        expected_rows = min(page_size, max(0, reported_total - offset))
        if len(page_rows) != expected_rows:
            raise RuntimeError(
                f"results page offset {offset} incomplete: parsed {len(page_rows)} rows, "
                f"expected {expected_rows}"
            )
        rows_valid, rows_reason = validate_results_rows(page_rows)
        if not rows_valid:
            raise RuntimeError(f"results page offset {offset} invalid: {rows_reason}")
        for row in page_rows:
            recovered_by_id[str(row["player_id"])] = row
        fetched_offsets.add(offset)
        page_checkpoints[str(offset)] = {
            "status": "complete",
            "row_count": len(page_rows),
            "parsed_count": len(page_rows),
            "first_rank": parse_int(page_rows[0].get("rank")) if page_rows else None,
            "last_rank": parse_int(page_rows[-1].get("rank")) if page_rows else None,
        }
        if on_progress is not None:
            on_progress(current_rows(), dict(page_checkpoints))

    def current_rows() -> list[dict[str, Any]]:
        return sorted(
            recovered_by_id.values(),
            key=lambda row: (parse_int(row.get("rank")), str(row.get("name") or "")),
        )

    primary_offsets = plan_missing_results_page_offsets(
        weekly_rows,
        current_rows(),
        page_size=page_size,
        reported_total=reported_total,
        aliases=aliases,
    )
    for offset in primary_offsets:
        if offset not in fetched_offsets:
            fetch_and_merge(offset)

    remaining_offsets = plan_missing_results_page_offsets(
        weekly_rows,
        current_rows(),
        page_size=page_size,
        reported_total=reported_total,
        aliases=aliases,
    )
    adjacent_offsets: list[int] = []
    for offset in remaining_offsets:
        for neighbor in (offset - page_size, offset + page_size):
            if 0 <= neighbor < reported_total and neighbor not in fetched_offsets and neighbor not in adjacent_offsets:
                adjacent_offsets.append(neighbor)

    for offset in adjacent_offsets:
        fetch_and_merge(offset)
        if not plan_missing_results_page_offsets(
            weekly_rows,
            current_rows(),
            page_size=page_size,
            reported_total=reported_total,
            aliases=aliases,
        ):
            break

    return current_rows(), page_checkpoints


def validate_partial_results_snapshot(
    snapshot_path: Path | str,
    category: str,
    top_n: int,
) -> tuple[bool, str]:
    path = Path(snapshot_path)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return False, f"partial snapshot unreadable: {exc}"

    if payload.get("category") != category:
        return False, "partial snapshot category mismatch"
    rankings = payload.get("rankings")
    if not isinstance(rankings, list) or not rankings:
        return False, "partial snapshot has no ranking rows"
    reported_total = parse_int(payload.get("source_reported_total"))
    if reported_total <= len(rankings) or len(rankings) >= top_n:
        return False, "snapshot is not an incomplete ranking prefix"
    if parse_int(payload.get("pages_scraped")) <= 0:
        return False, "partial snapshot has no completed pages"
    if parse_int(rankings[0].get("rank")) != 1:
        return False, "partial snapshot is not a ranking prefix starting at rank 1"

    rows_valid, rows_reason = validate_results_rows(rankings)
    if not rows_valid:
        return False, f"partial snapshot {rows_reason}"
    return True, f"valid partial snapshot with {len(rankings)} rows"


def find_resumable_results_output(output_dir: Path | str, category: str, top_n: int) -> Path | None:
    directory = Path(output_dir)
    candidates: list[tuple[int, str, Path]] = []
    for path in directory.glob(f"results_{category}_top{top_n}_*.json"):
        valid, reason = validate_partial_results_snapshot(path, category, top_n)
        if valid:
            try:
                row_count = len(json.loads(path.read_text(encoding="utf-8")).get("rankings") or [])
            except (OSError, json.JSONDecodeError):
                continue
            candidates.append((row_count, path.name, path))
        else:
            logger.debug("Ignoring non-resumable results snapshot %s: %s", path, reason)
    if not candidates:
        return None
    candidates.sort(reverse=True)
    return candidates[0][2]


def find_completed_results_output(
    checkpoint: CheckpointStore,
    category: str,
    top_n: int,
    weekly_file: Path | str | None = None,
) -> Path | None:
    prefix = f"results-ranking|{category}|top:{top_n}|"
    candidates: list[tuple[str, Path, str]] = []
    checkpoint_sections = ["completed"]
    if weekly_file is not None:
        checkpoint_sections.append("failed")

    for section in checkpoint_sections:
        for key, value in checkpoint.data.get(section, {}).items():
            if not key.startswith(prefix):
                continue
            if isinstance(value, str):
                continue
            if not isinstance(value, dict):
                continue
            output_file = value.get("meta", {}).get("output_file")
            if not output_file:
                continue
            path = Path(output_file)
            if path.exists():
                if weekly_file is not None:
                    complete, reason = is_results_snapshot_complete(path, weekly_file, top_n)
                    if not complete:
                        logger.warning("Ignoring %s results checkpoint: %s (%s)", section, path, reason)
                        continue
                candidates.append((str(value.get("at", "")), path, section))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    _, path, section = candidates[0]
    if section == "failed":
        logger.info("Reusing complete results ranking snapshot from failed downstream run: %s", path)
    return path


def load_results_rankings_snapshot(path: Path, category: str, top_n: int) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    rankings = data.get("rankings", [])
    if not isinstance(rankings, list):
        raise ValueError(f"results snapshot has invalid rankings list: {path}")
    if data.get("category") and data.get("category") != category:
        raise ValueError(f"results snapshot category mismatch: {path}")
    return rankings[:top_n]


def reset_fresh_results_to_first_page(
    page: Any,
    *,
    delay_cfg: DelayConfig,
    page_size: int,
) -> None:
    """Ensure a fresh scrape starts at rank 1, even with a reused CDP tab."""
    page_html = page.content()
    pagination = extract_results_pagination_info(page_html)
    first_rows = parse_results_ranking_html(page_html, 1)
    if pagination is not None and pagination[0] == 1 and first_rows and parse_int(first_rows[0].get("rank")) == 1:
        return
    if pagination is None or pagination[2] <= 0 or page_size <= 0:
        raise RuntimeError("Cannot verify results ranking starts at page 1")

    logger.info("Fresh results ranking starts at page %d; resetting to page 1", pagination[0])
    navigate_results_page_offset(
        page,
        offset=0,
        page_size=page_size,
        reported_total=pagination[2],
        delay_cfg=delay_cfg,
    )

    first_html = wait_for_results_page_html(
        page,
        expected_page=1,
        page_size=page_size,
        reported_total=pagination[2],
    )
    first_page_rows = parse_results_ranking_html(first_html, 1) if first_html else []
    if not first_page_rows or parse_int(first_page_rows[0].get("rank")) != 1:
        raise RuntimeError("Results ranking page 1 remained incomplete after reset")


def scrape_results_rankings(
    page: Any,
    category: str,
    top_n: int,
    delay_cfg: DelayConfig,
    output_file: Path,
    *,
    initial_rankings: list[dict[str, Any]] | None = None,
    initial_pages_scraped: int = 0,
    initial_reported_total: int | None = None,
    page_size: int | None = None,
    initial_page_checkpoints: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    if page_size != 100:
        raise ValueError("Results ranking requires a verified Display # = 100 before scraping")
    rankings: list[dict[str, Any]] = list(initial_rankings or [])
    source_url = RANKING_URLS[category]
    pages_scraped = initial_pages_scraped
    seen_player_ids: set[str] = {
        str(row.get("player_id")) for row in rankings if row.get("player_id")
    }
    reported_total = initial_reported_total
    page_checkpoints = dict(initial_page_checkpoints or {})

    if not rankings:
        reset_fresh_results_to_first_page(
            page,
            delay_cfg=delay_cfg,
            page_size=page_size or 100,
        )

    while len(rankings) < top_n:
        raise_if_results_risk(page)

        page_html = page.content()
        page_reported_total = extract_results_reported_total(page_html)
        if reported_total is None:
            reported_total = page_reported_total
        elif page_reported_total is not None and page_reported_total != reported_total:
            raise RuntimeError(
                f"results ranking total changed during scrape: {reported_total} -> {page_reported_total}"
            )

        pagination = extract_results_pagination_info(page_html)
        effective_page_size = page_size or 100
        if page_size is not None and pagination is not None and reported_total is not None:
            expected_page = pagination[0]
            ready_page_html = wait_for_results_page_html(
                page,
                expected_page=expected_page,
                page_size=effective_page_size,
                reported_total=reported_total,
            )
            if ready_page_html is None:
                raise RuntimeError(f"results page {expected_page} is incomplete after pagination click")
            page_html = ready_page_html

        page_rows = parse_results_ranking_html(page_html, top_n - len(rankings))
        pages_scraped += 1
        if not page_rows:
            break
        if not rankings and parse_int(page_rows[0].get("rank")) != 1:
            raise RuntimeError("Fresh results ranking does not start at rank 1")

        for row in page_rows:
            player_id = str(row.get("player_id") or "")
            if player_id and player_id in seen_player_ids:
                continue
            if player_id:
                seen_player_ids.add(player_id)
            rankings.append(row)
            if len(rankings) >= top_n:
                break

        effective_page_size = page_size or len(page_rows)
        pagination = extract_results_pagination_info(page_html)
        page_offset = (
            (pagination[0] - 1) * effective_page_size
            if pagination is not None
            else extract_results_page_offset(str(page.url))
        )
        page_checkpoints[str(page_offset)] = {
            "status": "complete",
            "row_count": len(page_rows),
            "parsed_count": len(page_rows),
            "first_rank": parse_int(page_rows[0].get("rank")) if page_rows else None,
            "last_rank": parse_int(page_rows[-1].get("rank")) if page_rows else None,
        }

        expected_total = min(top_n, reported_total) if reported_total is not None else top_n
        reached_expected_total = len(rankings) >= expected_total
        next_page_url = None if reached_expected_total else build_results_resume_url(
            page_html,
            page.url,
            page_offset + len(page_rows),
        )
        save_json(
            output_file,
            build_output_payload(
                rankings,
                category,
                source_url,
                pages_scraped,
                source_reported_total=reported_total,
                next_page_url=next_page_url,
                page_size=effective_page_size,
                page_checkpoints=page_checkpoints,
            ),
        )
        if reached_expected_total:
            break
        navigate_results_page_offset(
            page,
            offset=page_offset + effective_page_size,
            page_size=effective_page_size,
            reported_total=int(reported_total or top_n),
            delay_cfg=delay_cfg,
        )

    validate_scraped_results_count(rankings, top_n, reported_total)
    return rankings[:top_n]


def select_profiles_to_refresh(
    rankings: list[dict[str, Any]],
    scope: str | None,
    weekly_top_n: int = WEEKLY_PROFILE_TOP_N,
    db_path: Path | str | None = None,
    category: str = "women",
) -> list[dict[str, Any]]:
    """Pick which ranked players get a profile scrape this run.

    - ``incremental``: players missing from DB, plus top N / CHN players whose points changed vs latest DB snapshot.
    - ``weekly``: top N (default 100) plus every Chinese (CHN) player and players missing from DB.
    - ``monthly``: every player still present in the ranking snapshot.
    """
    scope = (scope or PROFILE_SCOPE_WEEKLY).lower()
    if scope == PROFILE_SCOPE_MONTHLY:
        return list(rankings)

    selected: list[dict[str, Any]] = []
    existing_player_ids = database_player_ids(db_path) if db_path else set()
    latest_points = (
        database_latest_ranking_points(db_path, category=category)
        if (scope == PROFILE_SCOPE_INCREMENTAL and db_path)
        else {}
    )
    for row in rankings:
        rank = parse_int(row.get("rank"))
        country_code = str(row.get("country_code") or "").strip().upper()
        player_id = parse_int(row.get("player_id"), default=-1)
        is_missing_in_db = db_path is not None and player_id not in existing_player_ids
        is_priority_group = rank <= weekly_top_n or country_code in WEEKLY_PROFILE_COUNTRY_CODES

        if scope == PROFILE_SCOPE_INCREMENTAL:
            if is_missing_in_db:
                selected.append(row)
                continue
            if not is_priority_group:
                continue
            if not latest_points:
                selected.append(row)
                continue
            prev_points = latest_points.get(player_id)
            if prev_points is None or parse_int(row.get("points")) != prev_points:
                selected.append(row)
            continue

        if is_priority_group or is_missing_in_db:
            selected.append(row)
    return selected


def has_wr_ranking_table(page: Any) -> bool:
    try:
        if page.locator("table.wr-tbl").count() > 0:
            return True
        if page.locator("#wr").count() > 0:
            page.locator("table.wr-tbl tbody tr").first.wait_for(timeout=5000)
            return page.locator("table.wr-tbl").count() > 0
        return False
    except Exception:
        return False


def _find_visible_wr_profile_link(page: Any, player_id: str) -> Any | None:
    target_id = str(player_id or "").strip()
    if not target_id:
        return None
    for selector in (
        f"table.wr-tbl tbody a.wr-pl[href*='pid={target_id}']",
        f"table.wr-tbl tbody a[href*='pid={target_id}']",
    ):
        links = page.locator(selector)
        try:
            count = links.count()
        except Exception:
            continue
        for idx in range(count):
            candidate = links.nth(idx)
            try:
                href = candidate.get_attribute("href")
                if extract_player_id_from_href(href) != target_id:
                    continue
                if candidate.is_visible():
                    return candidate
            except Exception:
                continue
    return None


def _clear_wr_filters(page: Any) -> None:
    try:
        clear_btn = page.locator("#wr button.wr-clear").first
        if clear_btn.count() > 0 and clear_btn.is_visible():
            clear_btn.click()
            page.wait_for_timeout(150)
            return
    except Exception:
        pass
    try:
        search_input = page.locator("#wr input#wr-q").first
        if search_input.count() > 0 and search_input.is_visible():
            if (search_input.input_value() or "").strip():
                search_input.fill("")
                page.wait_for_timeout(150)
    except Exception:
        pass


def _get_active_wr_client_page(page: Any) -> int | None:
    try:
        active = page.locator("#wr .wr-pg button.wr-pgb.is-on").first
        if active.count() > 0:
            val = parse_int(active.get_attribute("data-wr-p"), default=0)
            if val > 0:
                return val
    except Exception:
        pass
    return None


def _navigate_wr_client_page(page: Any, target_page: int) -> bool:
    """Navigate the redesigned client-side #wr pager (zero server requests)."""
    if target_page <= 0:
        return False
    if _get_active_wr_client_page(page) == target_page:
        return True

    for _ in range(5):
        exact = page.locator(f"#wr .wr-pg button.wr-pgb[data-wr-p='{target_page}']:not([disabled])").first
        try:
            if exact.count() > 0 and exact.is_visible():
                exact.scroll_into_view_if_needed()
                exact.click()
                page.wait_for_timeout(150)
                if _get_active_wr_client_page(page) == target_page:
                    return True
                continue
        except Exception:
            pass

        buttons = page.locator("#wr .wr-pg button.wr-pgb.wr-pgb--n[data-wr-p]:not([disabled])")
        try:
            count = buttons.count()
        except Exception:
            return False
        current = _get_active_wr_client_page(page) or 1
        step_candidate = None
        step_page = None
        for idx in range(count):
            btn = buttons.nth(idx)
            try:
                if not btn.is_visible():
                    continue
                btn_page = parse_int(btn.get_attribute("data-wr-p"), default=0)
                if btn_page <= 0 or btn_page == current:
                    continue
                if target_page > current and btn_page < target_page:
                    if step_page is None or btn_page > step_page:
                        step_page = btn_page
                        step_candidate = btn
                elif target_page < current and btn_page > target_page:
                    if step_page is None or btn_page < step_page:
                        step_page = btn_page
                        step_candidate = btn
            except Exception:
                continue
        if step_candidate is None:
            return False
        try:
            step_candidate.scroll_into_view_if_needed()
            step_candidate.click()
            page.wait_for_timeout(150)
        except Exception:
            return False
    return _get_active_wr_client_page(page) == target_page


def locate_wr_profile_link(
    page: Any,
    player: dict[str, Any],
    *,
    page_size: int = 100,
) -> Any:
    """Locate a player's visible profile link on the client-side #wr ranking table."""
    player_id = str(player.get("player_id") or "").strip()
    if not player_id:
        raise RuntimeError("Cannot locate ranking profile link without player_id")

    link = _find_visible_wr_profile_link(page, player_id)
    if link is not None:
        return link

    rank = parse_int(player.get("rank"), default=0)
    if rank > 0 and page_size > 0:
        _clear_wr_filters(page)
        target_page = ((rank - 1) // page_size) + 1
        _navigate_wr_client_page(page, target_page)
        link = _find_visible_wr_profile_link(page, player_id)
        if link is not None:
            return link

    search_input = page.locator("#wr input#wr-q").first
    raw_name = normalize_space(str(player.get("english_name") or player.get("name") or ""))
    queries: list[str] = []
    if raw_name:
        queries.append(raw_name)
        first_token = raw_name.split(" ", 1)[0]
        if first_token and first_token != raw_name:
            queries.append(first_token)
    for query in queries:
        try:
            if search_input.count() == 0 or not search_input.is_visible():
                break
            _clear_wr_filters(page)
            search_input.fill(query)
            page.wait_for_timeout(200)
            link = _find_visible_wr_profile_link(page, player_id)
            if link is not None:
                return link
        except Exception:
            continue

    raise RuntimeError(
        f"Could not locate profile link on ranking table for {player.get('name')} ({player_id})"
    )


def _click_link_in_new_tab(page: Any, link: Any) -> None:
    modifier = "Meta" if sys.platform == "darwin" else "Control"
    try:
        link.scroll_into_view_if_needed()
    except Exception:
        pass
    try:
        box = link.bounding_box()
    except Exception:
        box = None

    if not box:
        link.click(modifiers=[modifier])
        return

    target_x = box["x"] + random.uniform(box["width"] * 0.25, box["width"] * 0.75)
    target_y = box["y"] + random.uniform(box["height"] * 0.25, box["height"] * 0.75)
    steps = random.randint(14, 28)
    for step in range(1, steps + 1):
        t = step / steps
        jitter_x = random.uniform(-1.5, 1.5)
        jitter_y = random.uniform(-1.5, 1.5)
        page.mouse.move(target_x * t + jitter_x, target_y * t + jitter_y)
        time.sleep(random.uniform(0.006, 0.02))

    page.keyboard.down(modifier)
    try:
        page.mouse.click(target_x, target_y)
    finally:
        page.keyboard.up(modifier)


def open_profile_from_ranking_page(
    page: Any,
    player: dict[str, Any],
    delay_cfg: DelayConfig,
    *,
    page_size: int = 100,
) -> tuple[Any, Callable[[], None]]:
    """Open a player's profile in a new tab by clicking their link on the ranking page."""
    player_id = str(player.get("player_id") or "").strip()
    player_name = str(player.get("name") or player_id)
    link = locate_wr_profile_link(page, player, page_size=page_size)
    human_sleep(
        delay_cfg.min_request_sec,
        delay_cfg.max_request_sec,
        f"click profile link: {player_name}",
    )

    context = page.context
    risk_response: Any = None

    def on_response(response: Any) -> None:
        nonlocal risk_response
        try:
            if getattr(response.request, "resource_type", None) != "document":
                return
            status = int(response.status)
            if status in {403, 429, 503} and risk_response is None:
                url = str(response.url)
                if extract_player_id_from_href(url) == player_id or url.startswith(BASE_URL):
                    risk_response = response
        except Exception:
            return

    context.on("response", on_response)
    profile_page: Any = None
    closed = False

    def cleanup() -> None:
        nonlocal closed
        if closed or profile_page is None:
            return
        closed = True
        try:
            profile_page.close()
        except Exception:
            pass

    try:
        with context.expect_page(timeout=20000) as new_page_info:
            _click_link_in_new_tab(page, link)
        profile_page = new_page_info.value
        try:
            profile_page.route(GOOGLE_ANALYTICS_URL, lambda route: route.abort())
        except Exception:
            pass
        try:
            profile_page.bring_to_front()
        except Exception:
            pass
        try:
            profile_page.wait_for_url(
                lambda u: bool(u) and not str(u).startswith("about:blank"),
                timeout=45000,
            )
        except Exception:
            pass
        try:
            profile_page.wait_for_load_state("domcontentloaded", timeout=45000)
        except Exception:
            pass
        try:
            profile_page.wait_for_load_state("networkidle", timeout=12000)
        except Exception:
            pass
    except Exception:
        cleanup()
        raise
    finally:
        try:
            context.remove_listener("response", on_response)
        except Exception:
            pass

    if risk_response is not None:
        status = int(risk_response.status)
        headers = getattr(risk_response, "headers", {}) or {}
        retry_after_header = headers.get("retry-after")
        retry_after = _retry_after_seconds(retry_after_header, 0) if status in {429, 503} else None
        if status == 429 and not retry_after_header:
            try:
                body_text = profile_page.inner_text("body")
                countdown = re.search(r"\b(\d+)\s*s\s+remaining\b", body_text, re.IGNORECASE)
                if countdown:
                    retry_after = float(countdown.group(1))
            except Exception:
                pass
        reason_text = getattr(risk_response, "status_text", "") or ""
        url = str(getattr(risk_response, "url", "") or player.get("profile_url") or "")
        cleanup()
        raise RiskControlTriggered(
            f"HTTP {status}{f' {reason_text}' if reason_text else ''} while opening {url}",
            status=status,
            retry_after_sec=retry_after,
        )

    try:
        raise_if_results_risk(profile_page)
    except Exception:
        cleanup()
        raise

    return profile_page, cleanup


def _is_profile_cached_and_valid(
    player: dict[str, Any],
    profile_orig_dir: Path,
    checkpoint: CheckpointStore,
    category: str,
) -> bool:
    player_id = player.get("player_id")
    if not player_id:
        return False
    ck_scrape = f"profile|{category}|player:{player_id}|scrape"
    if not checkpoint.is_done(ck_scrape):
        return False
    safe_name = sanitize_filename(player.get("english_name", player.get("name", player_id)))
    orig_path = profile_orig_dir / f"player_{player_id}_{safe_name}.json"
    if not orig_path.exists():
        return False
    try:
        profile_data = json.loads(orig_path.read_text(encoding="utf-8"))
        validate_scraped_profile(profile_data, player_id)
        return True
    except Exception:
        return False


def refresh_profiles(
    page: Any,
    rankings: list[dict[str, Any]],
    args: argparse.Namespace,
    delay_cfg: DelayConfig,
    checkpoint: CheckpointStore,
) -> int:
    profile_dir = Path(args.profile_dir)
    profile_orig_dir = profile_dir / "orig"
    profile_orig_dir.mkdir(parents=True, exist_ok=True)
    avatar_dir = Path(args.avatar_dir)
    avatar_dir.mkdir(parents=True, exist_ok=True)
    resume = bool(getattr(args, "resume", False))
    max_profiles = int(getattr(args, "max_profiles_per_run", 0) or 0)

    use_ranking_clicks = has_wr_ranking_table(page)
    if use_ranking_clicks:
        logger.info("Profile refresh navigation: clicking links from #wr ranking table (new tab)")
    else:
        logger.info("Profile refresh navigation: direct goto fallback (#wr ranking table not present)")

    refreshed = 0
    for idx, player in enumerate(rankings, 1):
        if not player.get("profile_url") or not player.get("player_id"):
            continue
        if max_profiles > 0 and refreshed >= max_profiles:
            if resume and _is_profile_cached_and_valid(player, profile_orig_dir, checkpoint, args.category):
                continue
            remaining = sum(
                1
                for item in rankings[idx - 1 :]
                if item.get("profile_url")
                and item.get("player_id")
                and not (
                    resume
                    and _is_profile_cached_and_valid(item, profile_orig_dir, checkpoint, args.category)
                )
            )
            raise ProfileBatchLimitReached(refreshed=refreshed, remaining=remaining)
        logger.info("[%d/%d] Refresh profile: %s (%s)", idx, len(rankings), player.get("name"), player.get("player_id"))
        opener = (
            (lambda target=player: open_profile_from_ranking_page(page, target, delay_cfg))
            if use_ranking_clicks
            else None
        )
        profile_data, scraped_now = scrape_player_profile(
            page,
            str(player["profile_url"]),
            player,
            delay_cfg,
            profile_orig_dir,
            avatar_dir,
            checkpoint=checkpoint,
            category=args.category,
            resume=resume,
            open_profile_page=opener,
        )
        if profile_data is None:
            raise RuntimeError(f"profile scrape failed for {player.get('name')} ({player.get('player_id')})")
        if scraped_now:
            refreshed += 1
            if idx < len(rankings) and not (max_profiles > 0 and refreshed >= max_profiles):
                human_sleep(delay_cfg.min_player_gap_sec, delay_cfg.max_player_gap_sec, "between profile refreshes")
    return refreshed


def run(args: argparse.Namespace) -> int:
    try:
        from patchright.sync_api import sync_playwright
    except ImportError:
        logger.error("patchright is required. Install with: pip install patchright && python -m patchright install chromium")
        return 2

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    fresh_output_file = Path(args.output) if args.output else output_dir / f"results_{args.category}_top{args.top}_{datetime.now().strftime('%Y%m%dT%H%M%S')}.json"
    output_file = fresh_output_file
    checkpoint = CheckpointStore(Path(args.checkpoint))
    if args.force:
        checkpoint.reset()
    elif not getattr(args, "ignore_cooldown", False):
        cooldown = find_active_cooldown(checkpoint)
        if cooldown is not None:
            until_dt, cd_key, cd_reason = cooldown
            remaining_sec = max(0, int((until_dt - datetime.now(timezone.utc)).total_seconds()))
            logger.error(
                "Cooldown active until %s UTC (%ds remaining) from %s (%s). "
                "Aborting without sending requests (pass --ignore-cooldown to override).",
                until_dt.strftime("%Y-%m-%d %H:%M:%S"),
                remaining_sec,
                cd_key,
                cd_reason,
            )
            return 4
    resume_output = None
    partial_resume_output = None
    if getattr(args, "resume", False) and not args.force:
        resume_output = find_completed_results_output(
            checkpoint,
            args.category,
            args.top,
            weekly_file=getattr(args, "weekly_file", None),
        )
        if resume_output is not None:
            output_file = resume_output
            logger.info("Resuming from completed results ranking snapshot: %s", resume_output)
            if args.ranking_only:
                return 0
        else:
            partial_resume_output = find_resumable_results_output(
                output_dir,
                args.category,
                args.top,
            )
            if partial_resume_output is not None:
                output_file = partial_resume_output
                logger.info("Resuming incomplete results ranking snapshot: %s", partial_resume_output)

    checkpoint_key = f"results-ranking|{args.category}|top:{args.top}|{output_file.name}"

    delay_cfg = DelayConfig(
        min_request_sec=args.min_delay,
        max_request_sec=args.max_delay,
        min_player_gap_sec=args.min_player_gap,
        max_player_gap_sec=args.max_player_gap,
    )

    with sync_playwright() as p:
        profile = random.choice(select_browser_profiles())
        viewport = random.choice(profile["viewport_choices"])
        dpr = random.choice(profile["dpr_choices"])
        context_kwargs: dict[str, Any] = {
            "viewport": viewport,
            "locale": "en-US",
            "timezone_id": "Asia/Shanghai",
            "user_agent": profile["user_agent"],
            "device_scale_factor": dpr,
            "color_scheme": "light",
            "extra_http_headers": {
                "Accept-Language": "en-US,en;q=0.9",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
                "sec-ch-ua": profile["sec_ch_ua"],
                "sec-ch-ua-mobile": "?0",
                "sec-ch-ua-platform": profile["sec_ch_ua_platform"],
            },
        }
        storage_state = Path(args.storage_state)
        if storage_state.exists():
            context_kwargs["storage_state"] = str(storage_state)

        via_cdp, browser, context, page = open_browser_page(
            p,
            use_cdp=True,
            cdp_port=args.cdp_port,
            cdp_only=bool(args.cdp_only),
            launch_kwargs={"headless": args.headless, "slow_mo": args.slow_mo},
            context_kwargs=context_kwargs,
            log_prefix="results-rankings",
        )

        # Block analytics for this scraper page, including subsequent profile navigations.
        page.route(GOOGLE_ANALYTICS_URL, lambda route: route.abort())

        # Capture initialization errors even before the Display selection observer starts.
        page.on("pageerror", lambda error: logger.warning("Results page script error: %s", error))
        page.on("requestfailed", log_results_resource_failure)

        try:
            target_url = RANKING_URLS[args.category]
            if via_cdp:
                log_existing_results_tabs(context, page, args.category)
                verify_cdp_session_or_prompt(page, target_url, delay_cfg)
            else:
                ensure_logged_in(page, target_url, delay_cfg, storage_state, args.init_session)
                if args.init_session:
                    close_browser_page(via_cdp, browser, page)
                    return 0

            if resume_output is not None and getattr(args, "weekly_file", None):
                live_reported_total = extract_results_reported_total(page.content())
                complete, reason = is_results_snapshot_complete(
                    resume_output,
                    args.weekly_file,
                    args.top,
                    reported_total=live_reported_total,
                )
                if not complete:
                    logger.warning("Completed results snapshot is stale; scraping ranking list again: %s", reason)
                    resume_output = None
                    output_file = fresh_output_file
                    checkpoint_key = f"results-ranking|{args.category}|top:{args.top}|{output_file.name}"

            if resume_output is not None:
                rankings = load_results_rankings_snapshot(resume_output, args.category, args.top)
            else:
                try:
                    page.locator("table.wr-tbl, table#list_58_com_fabrik_58, table").first.wait_for(timeout=25000)
                except Exception:
                    logger.warning("ranking table did not appear before timeout")

                initial_page_html = page.content()
                wr_parsed = parse_wr_data_rankings(initial_page_html, args.top)
                partial_payload: dict[str, Any] | None = None
                targeted_rankings: list[dict[str, Any]] | None = None
                if wr_parsed is not None:
                    raise_if_results_risk(page)
                    wr_rankings, reported_total, wr_page_size = wr_parsed
                    rows_valid, rows_reason = validate_results_rows(wr_rankings)
                    if not rows_valid:
                        raise RuntimeError(f"results wr-data invalid: {rows_reason}")
                    validate_scraped_results_count(wr_rankings, args.top, reported_total)
                    page_checkpoints = {
                        "0": {
                            "status": "complete",
                            "row_count": len(wr_rankings),
                            "parsed_count": len(wr_rankings),
                            "first_rank": parse_int(wr_rankings[0].get("rank")) if wr_rankings else None,
                            "last_rank": parse_int(wr_rankings[-1].get("rank")) if wr_rankings else None,
                        }
                    }
                    save_json(
                        output_file,
                        build_output_payload(
                            wr_rankings,
                            args.category,
                            target_url,
                            pages_scraped=1,
                            source_reported_total=reported_total,
                            next_page_url=None,
                            page_size=wr_page_size,
                            page_checkpoints=page_checkpoints,
                        ),
                    )
                    logger.info(
                        "Parsed %d/%d results ranking rows from embedded #wr-data JSON (skipping Display # pagination)",
                        len(wr_rankings),
                        reported_total,
                    )
                    targeted_rankings = wr_rankings
                else:
                    try:
                        page_title = page.title()
                    except Exception:
                        page_title = "?"
                    html_len = len(initial_page_html) if isinstance(initial_page_html, str) else -1
                    logger.info(
                        "No embedded #wr-data found; falling back to legacy Display # flow (title=%r html_len=%d)",
                        page_title,
                        html_len,
                    )
                    require_results_display_100(page)

                if targeted_rankings is None and partial_resume_output is not None:
                    partial_payload = json.loads(partial_resume_output.read_text(encoding="utf-8"))
                    live_html = page.content()
                    live_total = extract_results_reported_total(live_html)
                    live_pagination = extract_results_pagination_info(live_html)
                    if live_total is None or live_pagination is None:
                        raise RuntimeError("Cannot verify Display # = 100 before partial results resume")
                    ready_html = wait_for_results_page_html(
                        page,
                        expected_page=live_pagination[0],
                        page_size=100,
                        reported_total=live_total,
                    )
                    if ready_html is None:
                        raise RuntimeError("Display # = 100 page became incomplete before partial results resume")
                    live_html = ready_html
                    live_page_rows = parse_results_ranking_html(live_html, args.top)
                    live_page_size = 100
                    saved_total = parse_int(partial_payload.get("source_reported_total"))
                    saved_rows = partial_payload.get("rankings") or []
                    live_pagination = extract_results_pagination_info(live_html)
                    snapshot_matches: bool | None = False
                    validation_reason = "invalid live pagination"
                    if live_page_size > 0 and live_pagination is not None:
                        snapshot_matches, validation_reason = validate_live_page_against_partial(
                            live_page_rows,
                            list(saved_rows),
                            current_page=live_pagination[0],
                            page_size=live_page_size,
                        )

                    if snapshot_matches is None and saved_rows:
                        anchor_offset = ((len(saved_rows) - 1) // live_page_size) * live_page_size
                        current_offset = (live_pagination[0] - 1) * live_page_size
                        if current_offset != anchor_offset:
                            logger.info(
                                "Current results page has no saved overlap; clicking validation anchor offset %d",
                                anchor_offset,
                            )
                            navigate_results_page_offset(
                                page,
                                offset=anchor_offset,
                                page_size=live_page_size,
                                reported_total=int(live_total or saved_total),
                                delay_cfg=delay_cfg,
                            )
                            live_html = page.content()
                            live_total = extract_results_reported_total(live_html)
                            live_page_rows = parse_results_ranking_html(live_html, args.top)
                            live_pagination = extract_results_pagination_info(live_html)
                        if live_pagination is None:
                            snapshot_matches = False
                            validation_reason = "validation anchor lacks pagination metadata"
                        else:
                            snapshot_matches, validation_reason = validate_live_page_against_partial(
                                live_page_rows,
                                list(saved_rows),
                                current_page=live_pagination[0],
                                page_size=live_page_size,
                            )

                    if live_total != saved_total or snapshot_matches is not True or live_page_size <= 0:
                        logger.warning(
                            "Ignoring partial results snapshot because the live ranking changed: "
                            "saved_total=%s live_total=%s page_validation=%s page_size=%s",
                            saved_total,
                            live_total,
                            validation_reason,
                            live_page_size,
                        )
                        partial_resume_output = None
                        partial_payload = None
                        output_file = fresh_output_file
                        checkpoint_key = f"results-ranking|{args.category}|top:{args.top}|{output_file.name}"
                        if live_page_size <= 0 or live_total is None or live_pagination is None:
                            raise RuntimeError(
                                "Cannot reset results ranking to offset 0: live pagination is unavailable"
                            )
                        if live_pagination[0] != 1:
                            logger.info(
                                "Resetting results ranking to offset 0 via pagination control from page %s",
                                live_pagination[0],
                            )
                            navigate_results_page_offset(
                                page,
                                offset=0,
                                page_size=live_page_size,
                                reported_total=int(live_total),
                                delay_cfg=delay_cfg,
                            )
                            reset_html = wait_for_results_page_html(
                                page,
                                expected_page=1,
                                page_size=live_page_size,
                                reported_total=int(live_total),
                            )
                            if reset_html is None:
                                raise RuntimeError(
                                    "Results ranking offset 0 remained incomplete after pagination reset"
                                )
                            live_html = reset_html
                            live_total = extract_results_reported_total(live_html)
                            live_pagination = extract_results_pagination_info(live_html)
                            require_results_display_100(page)
                    else:
                        logger.info("Validated partial results snapshot: %s", validation_reason)
                        weekly_path = Path(str(getattr(args, "weekly_file", "") or ""))
                        if weekly_path.is_file():
                            weekly_payload = json.loads(weekly_path.read_text(encoding="utf-8"))
                            weekly_rows = weekly_payload.get("rankings") or []
                            if not isinstance(weekly_rows, list):
                                raise RuntimeError(f"weekly rankings is not a list: {weekly_path}")
                            aliases = load_player_name_aliases(getattr(args, "aliases", None))
                            planned_offsets = plan_missing_results_page_offsets(
                                weekly_rows,
                                list(saved_rows),
                                page_size=live_page_size,
                                reported_total=int(live_total or 0),
                                aliases=aliases,
                            )
                            logger.info(
                                "Targeted results resume: existing=%d missing_pages=%s page_size=%d",
                                len(saved_rows),
                                planned_offsets,
                                live_page_size,
                            )
                            existing_page_checkpoints = dict(partial_payload.get("page_checkpoints") or {})
                            completed_offsets = get_completed_results_offsets(
                                existing_page_checkpoints,
                                page_size=live_page_size,
                                reported_total=int(live_total or 0),
                            )

                            def fetch_target_page(offset: int) -> list[dict[str, Any]]:
                                if offset == 0:
                                    target_html = live_html
                                else:
                                    logger.info("Fetching targeted results page offset %d via pagination controls", offset)
                                    expected_page = (offset // live_page_size) + 1
                                    current_page_html = ""
                                    current_pagination = None
                                    try:
                                        current_page_html = page.content()
                                        current_pagination = extract_results_pagination_info(current_page_html)
                                    except Exception:
                                        pass
                                    if current_pagination is not None and current_pagination[0] == expected_page:
                                        logger.info(
                                            "Targeted results offset %d is already the active page; reusing current page",
                                            offset,
                                        )
                                    else:
                                        navigate_results_page_offset(
                                            page,
                                            offset=offset,
                                            page_size=live_page_size,
                                            reported_total=int(live_total),
                                            delay_cfg=delay_cfg,
                                        )
                                    target_html = wait_for_results_page_html(
                                        page,
                                        expected_page=expected_page,
                                        page_size=live_page_size,
                                        reported_total=int(live_total or 0),
                                    )
                                    if target_html is None:
                                        raise RuntimeError(
                                            f"targeted results page {expected_page} remained incomplete after pagination click"
                                        )
                                target_total = extract_results_reported_total(target_html)
                                if target_total != live_total:
                                    raise RuntimeError(
                                        f"results total changed while fetching offset {offset}: "
                                        f"{live_total} -> {target_total}"
                                    )
                                return parse_results_ranking_html(target_html, live_page_size)

                            def save_targeted_progress(
                                rows: list[dict[str, Any]],
                                new_page_checkpoints: dict[str, dict[str, Any]],
                            ) -> None:
                                combined_checkpoints = {
                                    **existing_page_checkpoints,
                                    **new_page_checkpoints,
                                }
                                save_json(
                                    output_file,
                                    build_output_payload(
                                        rows,
                                        args.category,
                                        target_url,
                                        parse_int(partial_payload.get("pages_scraped"))
                                        + len(new_page_checkpoints),
                                        site_total_players=len(rows),
                                        source_reported_total=live_total,
                                        page_size=live_page_size,
                                        page_checkpoints=combined_checkpoints,
                                    ),
                                )

                            targeted_rankings, new_page_checkpoints = recover_missing_results_pages(
                                weekly_rows,
                                list(saved_rows),
                                page_size=live_page_size,
                                reported_total=int(live_total or 0),
                                fetch_page=fetch_target_page,
                                aliases=aliases,
                                on_progress=save_targeted_progress,
                                completed_offsets=completed_offsets,
                            )
                            save_targeted_progress(targeted_rankings, new_page_checkpoints)
                            validate_scraped_results_count(
                                targeted_rankings,
                                args.top,
                                live_total,
                            )
                        else:
                            resume_offset = (len(saved_rows) // live_page_size) * live_page_size
                            logger.info(
                                "Continuing results ranking at page offset %d via pagination controls",
                                resume_offset,
                            )
                            navigate_results_page_offset(
                                page,
                                offset=resume_offset,
                                page_size=live_page_size,
                                reported_total=int(live_total),
                                delay_cfg=delay_cfg,
                            )

                if targeted_rankings is not None:
                    rankings = targeted_rankings
                elif partial_payload is not None:
                    rankings = scrape_results_rankings(
                        page,
                        args.category,
                        args.top,
                        delay_cfg,
                        output_file,
                        initial_rankings=list(partial_payload.get("rankings") or []),
                        initial_pages_scraped=parse_int(partial_payload.get("pages_scraped")),
                        initial_reported_total=parse_int(partial_payload.get("source_reported_total")) or None,
                        page_size=parse_int(partial_payload.get("page_size")) or None,
                        initial_page_checkpoints=dict(partial_payload.get("page_checkpoints") or {}),
                    )
                else:
                    fresh_page_size = 100
                    rankings = scrape_results_rankings(
                        page,
                        args.category,
                        args.top,
                        delay_cfg,
                        output_file,
                        page_size=fresh_page_size or None,
                    )
            if not rankings:
                logger.error("Parsed 0 results ranking rows")
                close_browser_page(via_cdp, browser, page)
                return 5

            if resume_output is None:
                weekly_file = getattr(args, "weekly_file", None)
                if weekly_file:
                    usable, reason = is_results_snapshot_usable(
                        output_file, weekly_file, args.top
                    )
                    if not usable:
                        raise RuntimeError(
                            f"refusing to mark results ranking snapshot done: {reason}"
                        )
                completed_payload = json.loads(output_file.read_text(encoding="utf-8"))
                checkpoint.mark_done(
                    checkpoint_key,
                    meta=build_results_checkpoint_meta(output_file, completed_payload),
                )
                logger.info("Saved results ranking snapshot: %s", output_file)

            if not args.ranking_only:
                scope = getattr(args, "profile_scope", None) or PROFILE_SCOPE_INCREMENTAL
                profile_targets = select_profiles_to_refresh(
                    rankings,
                    scope,
                    db_path=args.db_path,
                    category=args.category,
                )
                logger.info(
                    "Profile refresh scope=%s: selected %d/%d ranked players (max_per_run=%s)",
                    scope,
                    len(profile_targets),
                    len(rankings),
                    int(getattr(args, "max_profiles_per_run", 0) or 0) or "unlimited",
                )
                refreshed = refresh_profiles(page, profile_targets, args, delay_cfg, checkpoint)
                logger.info("Profile refresh complete: %d scraped now", refreshed)
                recovered = recover_missing_profiles_with_browser(
                    page,
                    rankings,
                    args,
                    delay_cfg,
                    checkpoint,
                )
                if recovered:
                    existing_payload = json.loads(output_file.read_text(encoding="utf-8"))
                    site_total_players = int(existing_payload.get("site_total_players") or len(rankings))
                    rankings.extend(recovered)
                    save_json(
                        output_file,
                        build_output_payload(
                            rankings,
                            args.category,
                            str(existing_payload.get("source_url") or target_url),
                            int(existing_payload.get("pages_scraped") or 0),
                            site_total_players=site_total_players,
                            db_profile_recovered=len(rankings) - site_total_players,
                            source_reported_total=parse_int(existing_payload.get("source_reported_total")) or None,
                            page_size=parse_int(existing_payload.get("page_size")) or None,
                            page_checkpoints=dict(existing_payload.get("page_checkpoints") or {}),
                        ),
                    )
                    augmented_payload = json.loads(output_file.read_text(encoding="utf-8"))
                    checkpoint.mark_done(
                        checkpoint_key,
                        meta={
                            **build_results_checkpoint_meta(output_file, augmented_payload),
                            "db_profile_recovered": len(rankings) - site_total_players,
                        },
                    )
                    logger.info("Saved augmented results ranking snapshot: %s", output_file)
        except ProfileBatchLimitReached as exc:
            logger.info(
                "Profile batch limit reached: scraped %d this run, %d remaining. "
                "Progress saved in checkpoint; re-run with --resume after waiting.",
                exc.refreshed,
                exc.remaining,
            )
            close_browser_page(via_cdp, browser, page)
            return BATCH_LIMIT_EXIT_CODE
        except RiskControlTriggered as exc:
            try:
                raise_if_results_risk(page)
            except RiskControlTriggered as page_risk:
                if page_risk.status == 429:
                    exc.status = 429
                    exc.retry_after_sec = max(
                        exc.retry_after_sec or 0.0,
                        page_risk.retry_after_sec or 0.0,
                    )
            logger.error("Risk control triggered: %s", exc)
            if output_file.exists():
                try:
                    failed_payload = json.loads(output_file.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    failed_payload = {}
                checkpoint.mark_failed(
                    checkpoint_key,
                    str(exc),
                    meta=add_risk_meta(
                        build_results_checkpoint_meta(output_file, failed_payload),
                        exc,
                    ),
                )
            close_browser_page(via_cdp, browser, page)
            return 4
        except Exception as exc:
            logger.error("Results ranking scrape failed: %s", exc)
            if output_file.exists():
                try:
                    failed_payload = json.loads(output_file.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    failed_payload = {}
                checkpoint.mark_failed(
                    checkpoint_key,
                    str(exc),
                    meta=build_results_checkpoint_meta(output_file, failed_payload),
                )
            close_browser_page(via_cdp, browser, page)
            return 4

        close_browser_page(via_cdp, browser, page)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Scrape results.ittf.link ranking with player IDs")
    parser.add_argument("--category", choices=sorted(RANKING_URLS.keys()), default="women")
    parser.add_argument("--top", type=int, default=1000)
    parser.add_argument("--output-dir", default="data/rankings/id_snapshots")
    parser.add_argument("--output", default=None)
    parser.add_argument("--checkpoint", default="data/rankings/checkpoint_results_rankings.json")
    parser.add_argument("--storage-state", default="data/session/ittf_results_storage_state.json")
    parser.add_argument("--profile-dir", default="data/player_profiles")
    parser.add_argument("--avatar-dir", default="data/player_avatars")
    parser.add_argument("--weekly-file", default=None, help="Official weekly ranking JSON used for DB/profile fallback")
    parser.add_argument("--db-path", default=DB_PATH, help="SQLite database used for missing-player fallback")
    parser.add_argument("--aliases", default="scripts/data/player_name_aliases.json", help="Manual player name alias JSON")
    parser.add_argument("--ranking-only", action="store_true", help="Only scrape ranking snapshot; skip profile refresh")
    parser.add_argument(
        "--profile-scope",
        choices=PROFILE_SCOPE_CHOICES,
        default=PROFILE_SCOPE_INCREMENTAL,
        help="Which ranked players get a profile scrape: incremental=DB missing + points-changed in top100/CHN (default), weekly=top100+CHN+DB missing, monthly=all ranked",
    )
    parser.add_argument(
        "--max-profiles-per-run",
        type=int,
        default=8,
        help="Maximum live profile scrapes per run before pausing cleanly (0=unlimited, default: 8)",
    )
    parser.add_argument(
        "--ignore-cooldown",
        action="store_true",
        help="Bypass checkpoint resume_not_before cooldown check",
    )
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--resume", action="store_true", help="Reuse a completed results ranking snapshot from checkpoint and continue profiles")
    parser.add_argument("--init-session", action="store_true")
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--slow-mo", type=int, default=100)
    parser.add_argument("--cdp-port", type=int, default=9222)
    parser.add_argument("--cdp-only", action="store_true")
    parser.add_argument("--min-delay", type=float, default=5.0)
    parser.add_argument("--max-delay", type=float, default=10.0)
    parser.add_argument("--min-player-gap", type=float, default=25.0)
    parser.add_argument("--max-player-gap", type=float, default=45.0)
    return parser


def main() -> None:
    parser = build_parser()
    rc = run(parser.parse_args())
    sys.exit(rc)


if __name__ == "__main__":
    main()
