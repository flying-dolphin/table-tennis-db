#!/usr/bin/env python3
"""
Scrape played matches from ITTF event pages.

New event-stats URLs (e.g. /index.php/event-stats?tid=3257) expose
the complete match data in #hp-es-mdata. Read that JSON directly and
verify its count against the event's Matches played total. The site
excludes walkovers and matches not played to the end from this data.

Input URLs look like:
https://results.ittf.link/index.php/event-matches/list/68?resetfilters=1&abc=460&vw_matches___tournament_id_raw[value][]=460

For each URL this script:
- selects Display # = 100
- reads bottom pagination info: Page X of Y Total: Z
- scrapes every page with the same row parser used by scrape_matches_from_player.py
- verifies scraped count against the page Total
- writes one JSON file named from the event field and abc event id
"""

from __future__ import annotations

import argparse
import json
import logging
import random
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from lib.anti_bot import DelayConfig, RiskControlTriggered, detect_risk, human_sleep
from lib.browser_runtime import close_browser_page, open_browser_page
from lib.browser_session import ensure_logged_in
from lib.capture import sanitize_filename, save_json
from lib.checkpoint import CheckpointStore, utc_now_iso
from lib.navigation_runtime import verify_cdp_session_or_prompt
from lib.page_ops import click_next_page_if_any, guarded_goto
from scrape_events import get_pagination_info
from scrape_matches_from_player import parse_detail_matches_from_dom, select_browser_profiles


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("event_matches_scraper")


BASE_URL = "https://results.ittf.link"
DEFAULT_URLS_FILE = "data/event_matches_url_list.txt"
DEFAULT_OUTPUT_DIR = "data/event_matches/orig"
DEFAULT_PROBLEMATIC_OUTPUT_DIR = "data/event_matches/problematic"
DEFAULT_DB_PATH = "data/db/ittf.db"
DEFAULT_CHECKPOINT = "data/event_matches/checkpoint_event_matches.json"
BATCH_LIMIT_EXIT_CODE = 10
GOOGLE_ANALYTICS_URL = re.compile(
    r"^https?://(?:[a-z0-9-]+\.)*google-analytics\.com(?::\d+)?/",
    re.IGNORECASE,
)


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


def raise_if_event_risk(page: Any) -> None:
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


def record_risk_cooldown(
    checkpoint: CheckpointStore,
    event_id: str,
    url: str,
    exc: RiskControlTriggered,
) -> None:
    meta: dict[str, Any] = {"url": url}
    if exc.status is not None:
        meta["http_status"] = exc.status
    retry_after = exc.retry_after_sec
    if retry_after is None and exc.status == 429:
        retry_after = 3600.0
    if retry_after is not None:
        retry_after = max(0.0, float(retry_after))
        meta["retry_after_sec"] = retry_after
        meta["resume_not_before"] = (
            datetime.now(timezone.utc) + timedelta(seconds=retry_after)
        ).isoformat()
    checkpoint.mark_failed(f"event-matches|event:{event_id}", str(exc), meta=meta)


def load_event_urls(urls_file: Path | None, urls: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []

    def add(raw: str) -> None:
        value = raw.strip()
        if not value or value.startswith("#"):
            return
        if value.startswith("/"):
            value = BASE_URL.rstrip("/") + value
        if value in seen:
            return
        seen.add(value)
        out.append(value)

    if urls:
        if urls_file is not None and urls_file.exists():
            raise ValueError("--url and --urls-file are mutually exclusive; use one or the other, not both")
        for url in urls:
            add(url)
    elif urls_file is not None:
        if not urls_file.exists():
            raise FileNotFoundError(f"urls file not found: {urls_file}")
        for line in urls_file.read_text(encoding="utf-8").splitlines():
            add(line)

    return out


def event_id_from_url(url: str) -> str:
    query = parse_qs(urlparse(url).query)
    values = query.get("tid") or query.get("abc") or []
    if values and values[0].strip():
        return values[0].strip()

    match = re.search(r"[?&]abc=(\d+)", url)
    if match:
        return match.group(1)
    raise ValueError(f"Cannot parse tid/abc event id from url: {url}")


def event_name_from_match(match: dict[str, Any]) -> str:
    explicit = str(match.get("event") or match.get("event_name") or "").strip()
    if explicit:
        return explicit

    raw_row_text = str(match.get("raw_row_text") or "")
    parts = [part.strip() for part in raw_row_text.split("|")]
    if len(parts) > 1 and parts[1]:
        return parts[1]
    return ""


def get_event_title_from_page(page: Any) -> str:
    selectors = [
        "#hp-es-title",
        ".notranslate .span-class",
        "span.span-class",
    ]
    for selector in selectors:
        loc = page.locator(selector).first
        try:
            if loc.count() == 0 or not loc.is_visible():
                continue
            text = " ".join((loc.inner_text() or "").split()).strip()
            if text:
                return text
        except Exception:
            continue
    return ""


def parse_event_stats_data(data: dict[str, Any], event_name: str) -> list[dict[str, Any]]:
    """Map the site's match JSON to event_match.v1 without swapping sides.

    The popup displays the winner first, but the JSON's ra/rx and game
    scores are relative to a/x. Use the JSON order for all output fields.
    """
    if not isinstance(data, dict) or not isinstance(data.get("m"), dict) or not isinstance(data.get("n"), dict):
        raise ValueError("Event stats must contain match (m) and player name (n) maps")
    names = data["n"]
    matches = []
    for match_id, raw in data["m"].items():
        try:
            def side(key: str) -> list[str]:
                entries = raw[key]
                if not isinstance(entries, list) or not entries:
                    raise ValueError(f"Missing participants on side {key}")
                players = []
                for player_id, association in entries:
                    name = str(names.get(str(player_id)) or "").strip()
                    if not name or not association:
                        raise ValueError(f"Missing player name/association: {player_id}")
                    players.append(f"{name} ({association})")
                return players

            side_a, side_b = side("a"), side("x")
            score_a, score_b = raw["ra"], raw["rx"]
            if any(type(score) is not int or score < 0 for score in (score_a, score_b)):
                raise ValueError("Invalid match score")
            if raw["w"] not in ("A", "X"):
                raise ValueError("Unknown winner side")
            if score_a == score_b or (score_a > score_b) != (raw["w"] == "A"):
                raise ValueError("Winner does not agree with match score")
            games = raw["g"]
            if not isinstance(games, list) or not games:
                raise ValueError("Missing game scores")
            for a, b in games:
                if any(type(score) is not int or score < 0 for score in (a, b)):
                    raise ValueError("Invalid game score")
            if (sum(a > b for a, b in games), sum(b > a for a, b in games)) != (score_a, score_b):
                raise ValueError("Game scores do not agree with match score")
            sub_event = raw["e"]
            round_text = raw["r"]
            match_score = f"{score_a}-{score_b}"
            winner = " / ".join(side_a if raw["w"] == "A" else side_b)
            games_display = [f"{a}:{b}" for a, b in games]
            # Preserve the legacy column layout for consumers of raw_row_text.
            raw_columns = ["", event_name, side_a[0], side_a[1] if len(side_a) > 1 else "",
                           side_b[0], side_b[1] if len(side_b) > 1 else "",
                           sub_event, "", round_text, match_score, ", ".join(games_display), winner]
            matches.append({
                "source_row_id": str(match_id),
                "event": event_name,
                "sub_event": sub_event,
                "stage": "",
                "round": round_text,
                "match_score": match_score,
                "games": [{"player": a, "opponent": b} for a, b in games],
                "games_display": games_display,
                "winner": winner,
                "all_players_in_row": side_a + side_b,
                "side_a": side_a,
                "side_b": side_b,
                "result_for_player": "unknown",
                "perspective": "unknown",
                "raw_row_text": " | ".join(raw_columns),
            })
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"Invalid event stats match {match_id}: {exc}") from exc
    return matches


def scrape_event_stats_page(page: Any, url: str, event_id: str, output_dir: Path) -> dict[str, Any]:
    try:
        page.locator("#hp-es-mdata").wait_for(state="attached", timeout=20000)
    except Exception:
        raise_if_event_risk(page)
        raise
    raise_if_event_risk(page)
    event_name = get_event_title_from_page(page)
    if not event_name:
        raise RuntimeError(f"Cannot determine event title, event_id={event_id}, url={page.url}")
    data = json.loads(page.locator("#hp-es-mdata").first.text_content() or "")
    matches = parse_event_stats_data(data, event_name)
    total_text = page.locator("button[data-hp-es-apop]").first.inner_text().strip()
    normalized_total = re.sub(r"[,\s\u00a0]", "", total_text)
    if not normalized_total.isdigit():
        raise RuntimeError(f"Cannot read Matches played total: {total_text!r}")
    total_records = int(normalized_total)
    payload = {
        "schema_version": "event_match.v1",
        "scraped_at": utc_now_iso(),
        "source_url": url,
        "final_url": page.url,
        "event_id": event_id,
        "event": event_name,
        "page_total_records": total_records,
        "matches": matches,
    }
    if len(matches) != total_records:
        error = f"Record count mismatch for event_id={event_id}: actual={len(matches)} page_total={total_records}"
        payload.update(validation_error=error, actual_records=len(matches))
        save_json(Path(DEFAULT_PROBLEMATIC_OUTPUT_DIR) / output_filename(event_name, event_id), payload)
        raise RuntimeError(error)
    output_file = output_dir / output_filename(event_name, event_id)
    save_json(output_file, payload)
    payload["output_file"] = str(output_file)
    logger.info("Record count verified for %s: %s matches", event_id, len(matches))
    logger.info("Saved event matches: %s", output_file)
    return payload


def output_filename(event_name: str, event_id: str) -> str:
    base = sanitize_filename((event_name or "event").replace(" ", "_"))
    return f"{base}_{event_id}.json"


def collect_existing_event_ids(output_dir: Path) -> set[str]:
    event_ids: set[str] = set()
    if not output_dir.exists():
        return event_ids

    for path in output_dir.glob("*.json"):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Skip unreadable existing output %s: %s", path, exc)
            continue

        event_id = str(payload.get("event_id") or "").strip()
        if event_id:
            event_ids.add(event_id)
            continue

        match = re.search(r"_(\d+)\.json$", path.name)
        if match:
            event_ids.add(match.group(1))
    return event_ids


def load_filtering_only_event_ids(db_path: Path) -> set[str]:
    if not db_path.exists():
        logger.warning("DB not found at %s, skipping filtering_only check", db_path)
        return set()
    conn = sqlite3.connect(str(db_path))
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT e.event_id
            FROM events e
            JOIN event_categories c ON c.id = e.event_category_id
            WHERE c.filtering_only = 1
            """
        )
        return {str(row[0]).strip() for row in cursor.fetchall() if row and row[0] is not None}
    finally:
        conn.close()


def select_display_100(page: Any) -> bool:
    return select_display_value(page, "100")


def select_display_value(page: Any, value: str) -> bool:
    selectors = [
        ".limit select[id^='limit']",
        "select[id^='limit']",
        ".limit select.inputbox.form-select",
        "select.inputbox.form-select",
    ]
    for selector in selectors:
        loc = page.locator(selector).first
        try:
            if loc.count() == 0 or not loc.is_visible():
                continue
            current_value = (loc.input_value() or "").strip()
            if current_value == value:
                logger.info("Display # already %s via selector: %s", value, selector)
                time.sleep(random.uniform(1.0, 2.0))
                return True

            loc.select_option(value)
            logger.info("Selected Display # = %s via selector: %s", value, selector)
            page.wait_for_load_state("domcontentloaded", timeout=30000)
            try:
                page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:
                pass
            time.sleep(random.uniform(1.0, 2.0))
            return True
        except Exception as exc:
            logger.warning("Failed to select Display # = %s via %s: %s", value, selector, exc)
    return False


def page_has_no_records_message(page: Any) -> bool:
    risk = detect_risk(page)
    if risk:
        raise RiskControlTriggered(risk)

    try:
        empty = page.locator(".emptyDataMessage").first
        if empty.count() > 0 and empty.is_visible():
            text = " ".join((empty.inner_text() or "").split()).strip().lower()
            return text == "no records"
    except Exception:
        return False
    return False


def diagnose_current_page(page: Any) -> str:
    try:
        row_count = page.locator("table tbody tr").count()
    except Exception:
        row_count = -1

    empty_text = ""
    try:
        empty = page.locator(".emptyDataMessage").first
        if empty.count() > 0 and empty.is_visible():
            empty_text = " ".join((empty.inner_text() or "").split()).strip()
    except Exception:
        empty_text = ""

    pagination = get_pagination_or_total_info(page)
    return f"rows={row_count} emptyDataMessage={empty_text!r} pagination={pagination} url={page.url}"


def wait_for_pagination_info(page: Any, timeout_sec: float = 20.0) -> tuple[int, int, int]:
    deadline = time.time() + timeout_sec
    last_info: tuple[int | None, int | None, int | None] = (None, None, None)
    while time.time() < deadline:
        last_info = get_pagination_info(page)
        current_page, total_pages, total_records = last_info
        if current_page is not None and total_pages is not None and total_records is not None:
            return current_page, total_pages, total_records
        time.sleep(0.4)
    raise RuntimeError(f"Cannot read pagination info, last={last_info}, url={page.url}")


def get_total_only_info(page: Any) -> tuple[int, int, int] | None:
    selectors = [
        ".limit.row p",
        ".limit p",
        ".pagination-info",
    ]
    for selector in selectors:
        try:
            elements = page.locator(selector).all()
            for el in elements:
                if not el.is_visible():
                    continue
                text = " ".join((el.inner_text() or "").split()).strip()
                if re.search(r"\bPage\s+\d+\s+of\s+\d+\s+Total:", text, re.IGNORECASE):
                    continue
                match = re.fullmatch(r"Total:\s*(\d+)", text, re.IGNORECASE)
                if match:
                    return 1, 1, int(match.group(1))
        except Exception:
            continue
    return None


def get_pagination_or_total_info(page: Any) -> tuple[int | None, int | None, int | None]:
    current_page, total_pages, total_records = get_pagination_info(page)
    if current_page is not None and total_pages is not None and total_records is not None:
        return current_page, total_pages, total_records
    total_only = get_total_only_info(page)
    if total_only:
        return total_only
    return None, None, None


def wait_for_pagination_or_total_info(page: Any, timeout_sec: float = 20.0) -> tuple[int, int, int]:
    deadline = time.time() + timeout_sec
    last_info: tuple[int | None, int | None, int | None] = (None, None, None)
    while time.time() < deadline:
        risk = detect_risk(page)
        if risk:
            raise RiskControlTriggered(risk)
        last_info = get_pagination_or_total_info(page)
        current_page, total_pages, total_records = last_info
        if current_page is not None and total_pages is not None and total_records is not None:
            return current_page, total_pages, total_records
        time.sleep(0.4)
    raise RuntimeError(f"Cannot read pagination/total info, last={last_info}, url={page.url}")


def ensure_display_100_with_retry(page: Any) -> None:
    if not select_display_100(page):
        raise RuntimeError("Display # select element not found")

    logger.info("Display # = 100 selected. Current page diagnostics: %s", diagnose_current_page(page))

    logger.warning("Display # = 100 selected; page validity will be checked by parsed records.")


def retry_display_100_once(page: Any, reason: str) -> None:
    logger.warning("%s. Retrying with Display # 50 -> 100. Diagnostics: %s", reason, diagnose_current_page(page))
    if not select_display_value(page, "50"):
        raise RuntimeError("Display # select element not found while retrying value 50")
    time.sleep(2.0)
    if not select_display_100(page):
        raise RuntimeError("Display # select element not found while retrying value 100")


def reload_and_retry_display_100(page: Any, reason: str) -> None:
    logger.warning("%s. Reloading page and retrying Display # 50 -> 100. Diagnostics: %s", reason, diagnose_current_page(page))
    page.reload(wait_until="domcontentloaded", timeout=45000)
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass
    time.sleep(random.uniform(1.0, 2.0))

    if not select_display_value(page, "50"):
        raise RuntimeError("Display # select element not found after reload while retrying value 50")
    time.sleep(2.0)
    if not select_display_100(page):
        raise RuntimeError("Display # select element not found after reload while retrying value 100")


def read_initial_page_info(page: Any, event_id: str) -> tuple[int, int, int]:
    try:
        return wait_for_pagination_or_total_info(page, timeout_sec=8.0)
    except RiskControlTriggered:
        raise
    except RuntimeError:
        logger.warning(
            "Event %s: initial pagination/total info not ready before Display # decision. Diagnostics: %s",
            event_id,
            diagnose_current_page(page),
        )
        raise


def expected_records_for_page(expected_page: int, total_pages: int, total_records: int, page_size: int = 100) -> int:
    if total_pages <= 1:
        return max(0, total_records)
    if expected_page < total_pages:
        return page_size
    last_page_expected = total_records - page_size * (total_pages - 1)
    return max(0, last_page_expected)


def parse_page_matches_with_retry(
    page: Any,
    event_id: str,
    expected_page: int,
    total_pages: int,
    total_records: int,
) -> list[dict[str, Any]]:
    expected_count = expected_records_for_page(expected_page, total_pages, total_records)
    for attempt in range(1, 4):
        parse_diagnostics: dict[str, int] = {}
        page_matches = parse_detail_matches_from_dom(page, player_name="", diagnostics=parse_diagnostics)
        parsed_count = len(page_matches)
        if expected_count > 0 and parsed_count < expected_count:
            logger.warning(
                "Event %s page %s/%s parsed fewer rows than expected: parsed=%s expected=%s diagnostics=%s page=%s",
                event_id,
                expected_page,
                total_pages,
                parsed_count,
                expected_count,
                parse_diagnostics,
                diagnose_current_page(page),
            )
        if page_matches:
            return page_matches

        if page_has_no_records_message(page):
            reason = f"Event {event_id} page {expected_page}: No records message detected"
        else:
            reason = f"Event {event_id} page {expected_page}: parsed 0 valid records"

        if attempt == 1:
            retry_display_100_once(page, reason)
            continue
        if attempt == 2:
            reload_and_retry_display_100(page, reason)
            continue

        raise RuntimeError(f"{reason} after retry and reload. Diagnostics: {diagnose_current_page(page)}")

    raise RuntimeError(f"Event {event_id} page {expected_page}: failed to parse valid records")


def wait_for_pagination_info_after_retry(page: Any, event_id: str) -> tuple[int, int, int]:
    for attempt in range(1, 4):
        try:
            return wait_for_pagination_or_total_info(page)
        except RiskControlTriggered:
            raise
        except RuntimeError as exc:
            reason = f"Event {event_id}: cannot read pagination/total info"
            if attempt == 1:
                retry_display_100_once(page, reason)
                continue
            if attempt == 2:
                reload_and_retry_display_100(page, reason)
                continue
            raise RuntimeError(f"{exc}. Diagnostics: {diagnose_current_page(page)}") from exc

    raise RuntimeError(f"Event {event_id}: failed to read pagination/total info")


def click_start_page_if_needed(page: Any, current_page: int, expected_page: int = 1) -> bool:
    if current_page == expected_page:
        return True

    selectors = [
        "li.page-item:not(.disabled) a[title='Start']",
        "li.page-item:not(.disabled) a[rel='first']",
        "a[title='Start']",
        "a[rel='first']",
        ".pagination a:has-text('Start')",
    ]
    for selector in selectors:
        loc = page.locator(selector).first
        try:
            if loc.count() == 0 or not loc.is_visible():
                continue

            logger.info("Current page is %s, expected %s. Clicking Start.", current_page, expected_page)
            loc.click()

            try:
                page.wait_for_load_state("networkidle", timeout=12000)
            except Exception:
                pass
            time.sleep(random.uniform(1.0, 2.0))
            new_page, _, _ = wait_for_pagination_info_after_retry(page, event_id="unknown")
            return new_page == expected_page
        except RiskControlTriggered:
            raise
        except Exception as exc:
            logger.warning("Failed to jump Start via %s: %s", selector, exc)
            continue
    return False


def scrape_event_url(
    page: Any,
    url: str,
    output_dir: Path,
    delay_cfg: DelayConfig,
    max_pages: int,
) -> dict[str, Any]:
    event_id = event_id_from_url(url)
    guarded_goto(
        page,
        url,
        delay_cfg,
        f"open event matches {event_id}",
        retries=0,
        sleep_first=True,
        retry_risk_responses=False,
    )
    raise_if_event_risk(page)

    if "/event-stats" in urlparse(page.url).path or page.locator("#hp-es-mdata").count() > 0:
        return scrape_event_stats_page(page, url, event_id, output_dir)

    try:
        first_page, total_pages, total_records = read_initial_page_info(page, event_id)
    except RiskControlTriggered:
        raise
    except RuntimeError:
        ensure_display_100_with_retry(page)
        first_page, total_pages, total_records = wait_for_pagination_info_after_retry(page, event_id)
    else:
        if total_records >= 50:
            ensure_display_100_with_retry(page)
            first_page, total_pages, total_records = wait_for_pagination_info_after_retry(page, event_id)
        else:
            logger.info(
                "Event %s total=%s < 50, keep current Display # without selecting 100",
                event_id,
                total_records,
            )

    if first_page != 1:
        if not click_start_page_if_needed(page, first_page, expected_page=1):
            raise RuntimeError(f"Expected to start on page 1 after clicking Start, actual={first_page}, url={page.url}")
        first_page, total_pages, total_records = wait_for_pagination_info_after_retry(page, event_id)
        if first_page != 1:
            raise RuntimeError(f"Expected to start on page 1 after clicking Start, actual={first_page}, url={page.url}")
    if total_pages > max_pages:
        raise RuntimeError(f"Refusing to scrape {total_pages} pages because --max-pages={max_pages}")

    matches: list[dict[str, Any]] = []
    last_non_empty_page = 0
    event_name = get_event_title_from_page(page)
    if not event_name:
        raise RuntimeError(f"Cannot determine event title from page, event_id={event_id}, url={page.url}")
    canonical_event = event_name
    stop_reason = ""

    for expected_page in range(1, total_pages + 1):
        current_page, current_total_pages, current_total_records = wait_for_pagination_info_after_retry(page, event_id)
        if current_page > total_pages:
            stop_reason = (
                f"current page {current_page} exceeded first-page total_pages {total_pages}"
            )
            logger.warning("Stop event_id=%s: %s url=%s", event_id, stop_reason, page.url)
            break
        if current_page != expected_page:
            raise RuntimeError(
                f"Page index mismatch before scrape: expected={expected_page}, "
                f"actual={current_page}, url={page.url}"
            )
        if current_total_pages != total_pages or current_total_records != total_records:
            logger.warning(
                "Pagination totals changed on %s page %s: initial pages=%s total=%s, current pages=%s total=%s",
                url,
                expected_page,
                total_pages,
                total_records,
                current_total_pages,
                current_total_records,
            )

        page_matches = parse_page_matches_with_retry(
            page,
            event_id,
            expected_page,
            total_pages,
            total_records,
        )
        if page_matches:
            last_non_empty_page = expected_page
            for item in page_matches:
                item_event = event_name_from_match(item)
                if item_event:
                    item.setdefault("event", item_event)
                if canonical_event and item_event != canonical_event:
                    stop_reason = (
                        f"event mismatch on page {expected_page}: "
                        f"expected={canonical_event!r} actual={item_event!r}"
                    )
                    logger.warning("Stop event_id=%s: %s url=%s", event_id, stop_reason, page.url)
                    break
                matches.append(item)
        logger.info(
            "Event %s page %s/%s: parsed %s matches (running=%s)",
            event_id,
            expected_page,
            total_pages,
            len(page_matches),
            len(matches),
        )

        if stop_reason:
            break
        if expected_page >= total_pages:
            break
        if not click_next_page_if_any(page):
            raise RuntimeError(f"Next page link not found before page {expected_page + 1}, url={page.url}")
        try:
            page.wait_for_load_state("networkidle", timeout=10000)
        except Exception:
            pass
        time.sleep(random.uniform(1.0, 2.0))

    payload = {
        "schema_version": "event_match.v1",
        "scraped_at": utc_now_iso(),
        "source_url": url,
        "final_url": page.url,
        "event_id": event_id,
        "event": event_name,
        "page_total_records": total_records,
        "matches": matches,
    }

    if len(matches) != total_records:
        validation_error = (
            f"Record count mismatch for event_id={event_id}: "
            f"actual={len(matches)} page_total={total_records} "
            f"last_non_empty_page={last_non_empty_page} stop_reason={stop_reason or ''}"
        )
        payload["validation_error"] = validation_error
        payload["actual_records"] = len(matches)
        payload["last_non_empty_page"] = last_non_empty_page
        payload["stop_reason"] = stop_reason or ""
        problematic_output_dir = Path(DEFAULT_PROBLEMATIC_OUTPUT_DIR)
        problematic_output_file = problematic_output_dir / output_filename(event_name, event_id)
        save_json(problematic_output_file, payload)
        payload["problematic_output_file"] = str(problematic_output_file)
        logger.error(
            "Record count mismatch: url=%s actual=%s page_total=%s last_non_empty_page=%s stop_reason=%s",
            url,
            len(matches),
            total_records,
            last_non_empty_page,
            stop_reason or "",
        )
        logger.error("Saved problematic event matches: %s", problematic_output_file)
        raise RuntimeError(validation_error)

    output_file = output_dir / output_filename(event_name, event_id)
    save_json(output_file, payload)
    payload["output_file"] = str(output_file)

    if stop_reason:
        logger.warning(
            "Saved event_id=%s after early stop because scraped count matches page total: %s",
            event_id,
            stop_reason,
        )
    logger.info("Record count verified for %s: %s matches", event_id, len(matches))
    logger.info("Saved event matches: %s", output_file)
    return payload


def run(args: argparse.Namespace) -> int:
    urls_file: Path | None = None
    if args.urls_file:
        urls_file = Path(args.urls_file)
    elif not args.url:
        urls_file = Path(DEFAULT_URLS_FILE)
    urls = load_event_urls(urls_file, args.url)
    if not urls:
        logger.error("No event URLs provided")
        return 2

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    problematic_output_dir = Path(DEFAULT_PROBLEMATIC_OUTPUT_DIR)
    existing_event_ids = collect_existing_event_ids(output_dir) | collect_existing_event_ids(problematic_output_dir)
    if existing_event_ids and not args.force:
        logger.info(
            "Loaded %s existing event ids from %s and %s",
            len(existing_event_ids),
            output_dir,
            problematic_output_dir,
        )

    db_path = Path(args.db_path)
    filtering_only_event_ids = load_filtering_only_event_ids(db_path) if args.filter else set()
    if filtering_only_event_ids:
        logger.info("Loaded %s filtering_only event ids from %s", len(filtering_only_event_ids), db_path)

    selected_urls = urls[: args.limit] if args.limit and args.limit > 0 else urls
    pending_urls: list[tuple[str, str]] = []
    for idx, url in enumerate(selected_urls, start=1):
        event_id = event_id_from_url(url)
        if (not args.force) and event_id in existing_event_ids:
            logger.info(
                "[%s/%s] Skip existing event_id=%s (use --force to rescrape): %s",
                idx,
                len(selected_urls),
                event_id,
                url,
            )
            continue
        if args.filter and event_id in filtering_only_event_ids:
            logger.info(
                "[%s/%s] Skip filtering_only event_id=%s: %s",
                idx,
                len(selected_urls),
                event_id,
                url,
            )
            continue
        pending_urls.append((event_id, url))

    if not pending_urls and not args.init_session:
        logger.info("No pending event URLs to scrape (all skipped). Exiting without opening browser.")
        return 0

    checkpoint_path = Path(getattr(args, "checkpoint", None) or DEFAULT_CHECKPOINT)
    checkpoint = CheckpointStore(checkpoint_path)
    if (not args.init_session) and (not getattr(args, "ignore_cooldown", False)):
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
            return 3

    storage_state = Path(args.storage_state)
    delay_cfg = DelayConfig(
        min_request_sec=args.min_delay,
        max_request_sec=args.max_delay,
        min_player_gap_sec=args.min_event_gap,
        max_player_gap_sec=args.max_event_gap,
    )

    try:
        from patchright.sync_api import sync_playwright
    except ImportError:
        logger.error("patchright is required. Install with: pip install patchright && python -m patchright install chromium")
        return 2

    saved = 0
    failed = 0
    batch_count = 0
    batch_num = 1
    consecutive_errors = 0
    max_events_per_run = int(getattr(args, "max_events_per_run", 8) or 0)
    batch_wait_min = float(getattr(args, "batch_wait_minutes", 10.0) or 0.0)
    max_consecutive_errors = int(getattr(args, "max_consecutive_errors", 2) or 0)

    with sync_playwright() as p:
        profile = random.choice(select_browser_profiles())
        chosen_viewport = random.choice(profile["viewport_choices"])
        chosen_dpr = random.choice(profile["dpr_choices"])
        context_kwargs: dict[str, Any] = {
            "viewport": chosen_viewport,
            "locale": "en-US",
            "timezone_id": "Asia/Shanghai",
            "user_agent": profile["user_agent"],
            "device_scale_factor": chosen_dpr,
            "color_scheme": "light",
            "extra_http_headers": {
                "Accept-Language": "en-US,en;q=0.9",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
                "sec-ch-ua": profile["sec_ch_ua"],
                "sec-ch-ua-mobile": "?0",
                "sec-ch-ua-platform": profile["sec_ch_ua_platform"],
            },
        }
        if storage_state.exists():
            context_kwargs["storage_state"] = str(storage_state)

        via_cdp, browser, _, page = open_browser_page(
            p,
            use_cdp=True,
            cdp_port=args.cdp_port,
            cdp_only=bool(getattr(args, "cdp_only", False)),
            launch_kwargs={"headless": args.headless, "slow_mo": args.slow_mo},
            context_kwargs=context_kwargs,
            log_prefix="event-matches",
        )
        try:
            page.route(GOOGLE_ANALYTICS_URL, lambda route: route.abort())
        except Exception:
            pass

        try:
            if via_cdp:
                verify_cdp_session_or_prompt(page, BASE_URL, delay_cfg)
            else:
                ensure_logged_in(page, BASE_URL, delay_cfg, storage_state, args.init_session)
                if args.init_session:
                    logger.info("Session initialized. Exiting due to --init-session.")
                    return 0

            for idx, (event_id, url) in enumerate(pending_urls, start=1):
                logger.info("[%s/%s] Scraping event matches URL: %s", idx, len(pending_urls), url)
                try:
                    scrape_event_url(
                        page=page,
                        url=url,
                        output_dir=output_dir,
                        delay_cfg=delay_cfg,
                        max_pages=args.max_pages,
                    )
                    existing_event_ids.add(event_id)
                    saved += 1
                    batch_count += 1
                    consecutive_errors = 0
                except RiskControlTriggered as exc:
                    try:
                        raise_if_event_risk(page)
                    except RiskControlTriggered as page_risk:
                        if page_risk.status is not None and exc.status is None:
                            exc.status = page_risk.status
                        if page_risk.retry_after_sec is not None:
                            exc.retry_after_sec = max(
                                exc.retry_after_sec or 0.0,
                                page_risk.retry_after_sec,
                            )
                    record_risk_cooldown(checkpoint, event_id, url, exc)
                    logger.error("Risk control triggered: %s", exc)
                    logger.error("Stop immediately to protect account/session.")
                    return 3
                except Exception as exc:
                    try:
                        raise_if_event_risk(page)
                    except RiskControlTriggered as risk_exc:
                        record_risk_cooldown(checkpoint, event_id, url, risk_exc)
                        logger.error("Risk control triggered after error: %s", risk_exc)
                        logger.error("Stop immediately to protect account/session.")
                        return 3
                    failed += 1
                    consecutive_errors += 1
                    logger.error("Failed URL %s: %s", url, exc)
                    if args.stop_on_error:
                        return 4
                    if max_consecutive_errors > 0 and consecutive_errors >= max_consecutive_errors:
                        logger.error(
                            "Stopping after %d consecutive errors to avoid repeated hits on a potential block/layout change.",
                            consecutive_errors,
                        )
                        return 4

                if idx < len(pending_urls):
                    if max_events_per_run > 0 and batch_count >= max_events_per_run:
                        remaining = len(pending_urls) - idx
                        if batch_wait_min <= 0:
                            logger.info(
                                "Reached --max-events-per-run=%d (saved=%d, remaining=%d). Pausing cleanly.",
                                max_events_per_run,
                                saved,
                                remaining,
                            )
                            return BATCH_LIMIT_EXIT_CODE
                        wait_sec = batch_wait_min * 60.0
                        resume_at = (datetime.now() + timedelta(seconds=wait_sec)).strftime("%Y-%m-%d %H:%M:%S")
                        logger.info(
                            "第 %d 批赛事抓取完成（已抓 %d 场，剩余 %d 场），原地休眠 %.1f 分钟，预计 %s 自动续跑下一批...",
                            batch_num,
                            batch_count,
                            remaining,
                            batch_wait_min,
                            resume_at,
                        )
                        time.sleep(wait_sec)
                        batch_count = 0
                        batch_num += 1
                    else:
                        human_sleep(args.min_event_gap, args.max_event_gap, "gap between event URLs")
        finally:
            close_browser_page(via_cdp, browser, page)

    logger.info("Completed. saved=%s failed=%s", saved, failed)
    return 4 if failed and saved == 0 else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Scrape ITTF event-stats or legacy event match-list URLs")
    parser.add_argument("--urls-file", default=None, help="Text file with one event match URL per line")
    parser.add_argument("--url", action="append", default=[], help="Event match URL. Can be repeated.")
    parser.add_argument("--output-dir", default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--checkpoint", default=DEFAULT_CHECKPOINT, help="Checkpoint file used to persist risk cooldown state")
    parser.add_argument("--storage-state", default="data/session/ittf_storage_state.json")
    parser.add_argument("--cdp-port", type=int, default=9222, help="CDP port of an existing Chrome to reuse")
    parser.add_argument("--cdp-only", action="store_true", help="Require connecting to an existing CDP Chrome; do not launch a new browser")
    parser.add_argument("--init-session", action="store_true", help="Open browser for manual login and save storage-state")
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--slow-mo", type=int, default=100)
    parser.add_argument("--min-delay", type=float, default=5.0)
    parser.add_argument("--max-delay", type=float, default=10.0)
    parser.add_argument("--min-event-gap", type=float, default=25.0)
    parser.add_argument("--max-event-gap", type=float, default=45.0)
    parser.add_argument("--max-events-per-run", type=int, default=8, help="Events per batch before resting/pausing (0=unlimited, default: 8)")
    parser.add_argument("--batch-wait-minutes", type=float, default=10.0, help="Minutes to sleep in place between batches (0=exit with code 10, default: 10.0)")
    parser.add_argument("--max-consecutive-errors", type=int, default=2, help="Abort after N consecutive event scrape failures (0=unlimited, default: 2)")
    parser.add_argument("--ignore-cooldown", action="store_true", help="Bypass checkpoint resume_not_before cooldown check")
    parser.add_argument("--max-pages", type=int, default=500)
    parser.add_argument("--limit", type=int, default=0, help="Only scrape the first N URLs after loading")
    parser.add_argument("--stop-on-error", action="store_true")
    parser.add_argument("--db-path", default=DEFAULT_DB_PATH, help="SQLite database path for filtering_only check")
    parser.add_argument("--filter", action="store_true", help="Skip filtering_only events when scraping")
    parser.add_argument("--force", action="store_true", help="Rescrape even if output for event_id already exists")
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    try:
        rc = run(args)
    except KeyboardInterrupt:
        logger.warning("Interrupted by user")
        rc = 130
    except Exception as exc:
        logger.exception("Fatal error: %s", exc)
        rc = 1
    sys.exit(rc)


if __name__ == "__main__":
    main()
