from __future__ import annotations

import argparse
import gzip
import json
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import brotli

from wtt_scrape_shared import (
    API_BASE,
    DEFAULT_LIVE_EVENT_DATA_DIR,
    PROJECT_ROOT,
    build_schedule_unit_index,
    extract_team_individual_matches,
    extract_team_match_scores_summary,
    fetch_all_official_results,
    load_local_schedule_payload,
    normalize_match_code,
    parse_score_pair,
)

DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "db" / "ittf.db"
SCHEDULE_LIVE_LOOKBACK = timedelta(hours=4)
SCHEDULE_LIVE_LOOKAHEAD = timedelta(minutes=15)
SCHEDULE_PROBE_LIVE_STATUSES = {"LIVE", "INTERMEDIATE", "RUNNING", "DISPLAYED"}
SCHEDULE_PROBE_FINAL_STATUSES = {"OFFICIAL", "COMPLETED", "FINISHED"}
RECENT_OFFICIAL_LIMIT = 10

CDN_BASE = "https://wtt-web-frontdoor-withoutcache-cqakg0andqf5hchn.a01.azurefd.net"
CDN_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
    "Origin": "https://www.worldtabletennis.com",
    "Referer": "https://www.worldtabletennis.com/",
}


@dataclass(frozen=True)
class JsonFetchResult:
    url: str
    ok: bool
    payload: Any
    error: str | None


@dataclass(frozen=True)
class RecentOfficialResult:
    items: list[dict[str, Any]]
    selected_source: str | None
    sources: dict[str, dict[str, Any]]
    degraded: bool


def decode_response_body(response: Any, body: bytes) -> bytes:
    encoding = ""
    try:
        encoding = response.headers.get("Content-Encoding", "")
    except AttributeError:
        encoding = ""
    if encoding.lower() == "br":
        return brotli.decompress(body)
    if encoding.lower() == "gzip" or body[:2] == b"\x1f\x8b":
        return gzip.decompress(body)
    return body


def utc_cache_bust_token() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def fetch_json_url_result(url: str, retries: int = 2) -> JsonFetchResult:
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers=CDN_HEADERS)
            with urllib.request.urlopen(req, timeout=30) as resp:
                if resp.status == 204:
                    return JsonFetchResult(
                        url=url,
                        ok=False,
                        payload=None,
                        error="HTTP 204 No Content",
                    )
                body = decode_response_body(resp, resp.read())
                if body.startswith(b"\xef\xbb\xbf"):
                    body = body[3:]
                return JsonFetchResult(
                    url=url,
                    ok=True,
                    payload=json.loads(body.decode("utf-8")),
                    error=None,
                )
        except urllib.error.HTTPError as exc:
            error = f"{type(exc).__name__}: {exc}"
            if exc.code == 404 or attempt >= retries:
                return JsonFetchResult(url=url, ok=False, payload=None, error=error)
            time.sleep(0.5 * attempt)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            if attempt >= retries:
                return JsonFetchResult(url=url, ok=False, payload=None, error=error)
            time.sleep(0.5 * attempt)
    return JsonFetchResult(
        url=url,
        ok=False,
        payload=None,
        error="No fetch attempts were made",
    )


def fetch_cdn_json_result(path: str, retries: int = 2) -> JsonFetchResult:
    return fetch_json_url_result(f"{CDN_BASE}{path}", retries=retries)


def fetch_cdn_json(path: str, retries: int = 2) -> Any:
    result = fetch_cdn_json_result(path, retries=retries)
    return result.payload if result.ok else None


def fetch_live_events_index() -> list[dict[str, Any]]:
    payload = fetch_cdn_json(
        "/websitestaticapifiles/general/wtt_live_results_event_id.json"
    )
    if isinstance(payload, list):
        return payload
    return []


def extract_live_match_entry_code(entry: Any) -> str:
    if not isinstance(entry, dict):
        return ""
    return normalize_match_code(
        entry.get("documentCode")
        or entry.get("DocumentCode")
        or entry.get("d")
    )


def fetch_live_match_ids(event_id: int) -> list[dict[str, Any]]:
    running_result = fetch_cdn_json_result(
        f"/websitestaticapifiles/running-events/{event_id}/{event_id}_livematchids.json"
        f"?q={utc_cache_bust_token()}&EventId={event_id}"
    )
    if running_result.ok and isinstance(running_result.payload, list):
        return running_result.payload

    legacy_payload = fetch_cdn_json(
        f"/websitestaticapifiles/{event_id}/{event_id}_livematchids.json?EventId={event_id}"
    )
    if isinstance(legacy_payload, list):
        return legacy_payload
    return []


def fetch_take_10_official(event_id: int) -> list[dict[str, Any]]:
    payload = fetch_cdn_json(
        f"/websitestaticapifiles/{event_id}/{event_id}_take_10_official_results.json"
    )
    if isinstance(payload, list):
        return payload
    return []


def fetch_recent_official(
    event_id: int,
    *,
    existing_official_codes: set[str] | None = None,
) -> RecentOfficialResult:
    take_10 = fetch_cdn_json_result(
        f"/websitestaticapifiles/{event_id}/{event_id}_take_10_official_results.json"
    )
    take_10_valid = take_10.ok and isinstance(take_10.payload, list)
    take_10_error = take_10.error
    if take_10.ok and not isinstance(take_10.payload, list):
        take_10_error = (
            "expected list payload, "
            f"got {type(take_10.payload).__name__}"
        )

    sources: dict[str, dict[str, Any]] = {
        "take_10": {
            "url": take_10.url,
            "ok": take_10_valid,
            "count": len(take_10.payload) if take_10_valid else 0,
            "error": take_10_error,
        }
    }
    if take_10_valid:
        return RecentOfficialResult(
            items=take_10.payload,
            selected_source="take_10",
            sources=sources,
            degraded=False,
        )

    minimal = fetch_cdn_json_result(
        f"/websitecacheddata/{event_id}/officialresult/officialresult_minimal.json"
        f"?q={utc_cache_bust_token()}"
    )
    minimal_valid = minimal.ok and isinstance(minimal.payload, list)
    minimal_error = minimal.error
    if minimal.ok and not isinstance(minimal.payload, list):
        minimal_error = (
            "expected list payload, "
            f"got {type(minimal.payload).__name__}"
        )

    minimal_items: list[dict[str, Any]] = []
    if minimal_valid:
        seen_minimal_codes: set[str] = set()
        candidate_codes: list[str] = []
        for entry in minimal.payload:
            if not isinstance(entry, dict):
                continue
            code = normalize_match_code(entry.get("documentCode") or entry.get("d"))
            if not code or code in seen_minimal_codes:
                continue
            seen_minimal_codes.add(code)
            if existing_official_codes is not None and code in existing_official_codes:
                continue
            candidate_codes.append(code)
            if len(candidate_codes) >= RECENT_OFFICIAL_LIMIT:
                break

        failed_count = 0
        for code in candidate_codes:
            card = fetch_matchdata_card(event_id, code)
            if isinstance(card, dict):
                minimal_items.append(card)
            else:
                failed_count += 1

        minimal_complete = failed_count == 0
        if not minimal_complete:
            minimal_error = (
                f"failed to fetch {failed_count}/{len(candidate_codes)} matchdata card(s)"
            )
        sources["officialresult_minimal"] = {
            "url": minimal.url,
            "ok": minimal_complete,
            "total": len(minimal.payload),
            "candidate_count": len(candidate_codes),
            "count": len(minimal_items),
            "failed_count": failed_count,
            "error": minimal_error,
        }
        if minimal_complete:
            return RecentOfficialResult(
                items=minimal_items,
                selected_source="officialresult_minimal",
                sources=sources,
                degraded=False,
            )
    else:
        sources["officialresult_minimal"] = {
            "url": minimal.url,
            "ok": False,
            "total": 0,
            "candidate_count": 0,
            "count": 0,
            "failed_count": 0,
            "error": minimal_error,
        }

    fallback_meta, fallback_items = fetch_all_official_results(event_id)
    fallback_valid = bool(fallback_meta.get("ok")) and isinstance(fallback_items, list)
    fallback_error = fallback_meta.get("error")
    if fallback_meta.get("ok") and not isinstance(fallback_items, list):
        fallback_error = (
            "expected list payload, "
            f"got {type(fallback_items).__name__}"
        )
    elif not fallback_valid and not fallback_error:
        fallback_error = "full official results unavailable"

    sources["full_official_fallback"] = {
        "url": fallback_meta.get("url"),
        "ok": fallback_valid,
        "count": len(fallback_items) if isinstance(fallback_items, list) else 0,
        "error": fallback_error,
        "pages": fallback_meta.get("pages", 0),
    }
    if fallback_valid:
        return RecentOfficialResult(
            items=fallback_items,
            selected_source="full_official_fallback",
            sources=sources,
            degraded=False,
        )
    return RecentOfficialResult(
        items=minimal_items,
        selected_source="officialresult_minimal" if minimal_items else None,
        sources=sources,
        degraded=True,
    )


def full_document_code(value: str | None) -> str:
    normalized = normalize_match_code(value)
    return normalized + ("-" * max(0, 42 - len(normalized)))


def has_incomplete_team_rubbers(card: dict[str, Any]) -> bool:
    team_parent = card.get("teamParentData") or card.get("TeamParentData")
    if not isinstance(team_parent, dict):
        return False
    extended_info = team_parent.get("extended_info") or team_parent.get("ExtendedInfo")
    if not isinstance(extended_info, dict):
        return False
    raw_matches = extended_info.get("matches") or extended_info.get("Matches")
    if not isinstance(raw_matches, list) or not raw_matches:
        return False
    return len(extract_team_individual_matches(card)) < len(raw_matches)


def fetch_cms_match_card_details(event_id: int, match_code: str) -> dict[str, Any] | None:
    doc_code = full_document_code(match_code)
    result = fetch_json_url_result(
        f"{API_BASE}/GetMatchCardDetails/{event_id}/{doc_code}",
        retries=1,
    )
    if result.ok and isinstance(result.payload, dict):
        return result.payload
    return None


def fetch_matchdata_card(event_id: int, match_code: str) -> dict[str, Any] | None:
    doc_code = full_document_code(match_code)
    path = f"/matchdata/{event_id}/{doc_code}.json?q={utc_cache_bust_token()}"
    payload = fetch_cdn_json(path)
    if not isinstance(payload, dict):
        return None
    if has_incomplete_team_rubbers(payload):
        cms_card = fetch_cms_match_card_details(event_id, match_code)
        if isinstance(cms_card, dict) and len(extract_team_individual_matches(cms_card)) > len(
            extract_team_individual_matches(payload)
        ):
            return cms_card
    return payload


def sub_event_code_from_name(name: str | None) -> str | None:
    mapping = {
        "Men's Singles": "MS",
        "Women's Singles": "WS",
        "Men's Doubles": "MD",
        "Women's Doubles": "WD",
        "Mixed Doubles": "XD",
        "Men's Teams": "MT",
        "Men's Team": "MT",
        "Women's Teams": "WT",
        "Women's Team": "WT",
        "Mixed Teams": "XT",
        "Mixed Team": "XT",
        "Men Singles": "MS",
        "Women Singles": "WS",
        "Men Doubles": "MD",
        "Women Doubles": "WD",
        "Mixed Doubles": "XD",
    }
    if not name:
        return None
    return mapping.get(name.strip())


def round_code_from_description(desc: str | None) -> str | None:
    if not desc:
        return None
    raw = desc.strip()
    if re.search(r"Preliminary Round", raw, re.IGNORECASE):
        return "RND1"
    if re.search(r"Quarterfinal", raw, re.IGNORECASE):
        return "QFNL"
    if re.search(r"Semifinal", raw, re.IGNORECASE):
        return "SFNL"
    if re.search(r"\bFinal\b", raw, re.IGNORECASE) and "Quarterfinal" not in raw and "Semifinal" not in raw:
        return "FNL"
    m = re.search(r"Round of\s+(\d+)", raw, re.IGNORECASE)
    if m:
        size = int(m.group(1))
        if size == 16:
            return "8FNL"
        if size == 32:
            return "R32-"
        if size == 64:
            return "R64-"
        if size == 128:
            return "R128"
    m = re.search(r"Group\s+(\d+)", raw, re.IGNORECASE)
    if m:
        return f"GP{int(m.group(1)):02d}"
    return None


def build_sides_from_competitors(card: dict[str, Any]) -> list[dict[str, Any]]:
    competitors = card.get("competitiors") or card.get("competitors") or []
    sides: list[dict[str, Any]] = []
    for competitor in competitors[:2]:
        if not isinstance(competitor, dict):
            continue
        name = (
            competitor.get("competitiorName")
            or competitor.get("competitorName")
            or ""
        )
        org = (
            competitor.get("competitiorOrg")
            or competitor.get("competitorOrg")
            or ""
        )
        sides.append(
            {
                "competitor_code": competitor.get("competitiorCode") or competitor.get("competitorCode"),
                "organization": org,
                "display_name": name,
                "players": [],
            }
        )
    return sides


def normalize_cdn_match(
    card: dict[str, Any],
    source_status: str,
    schedule_unit_index: dict[str, dict],
) -> dict[str, Any]:
    code = normalize_match_code(card.get("documentCode"))
    schedule_unit = schedule_unit_index.get(code) if schedule_unit_index else None

    score = (
        extract_team_match_scores_summary(card)
        or card.get("resultOverallScores")
        or card.get("overallScores")
        or None
    )
    games_raw = card.get("resultsGameScores") or card.get("gameScores") or ""
    games = [g.strip() for g in games_raw.split(",") if g.strip()] if isinstance(games_raw, str) else (games_raw if isinstance(games_raw, list) else [])

    sides = build_sides_from_competitors(card)

    winner_side = None
    parsed = parse_score_pair(score)
    if parsed and len(sides) >= 2:
        if parsed[0] > parsed[1]:
            winner_side = "A"
        elif parsed[1] > parsed[0]:
            winner_side = "B"

    sub_event_name = card.get("subEventName")
    sub_event = sub_event_code_from_name(sub_event_name) or (schedule_unit.get("SubEvent") if schedule_unit else None)

    table_no = card.get("tableName") or card.get("tableNumber") or (schedule_unit.get("Location") if schedule_unit else None)

    scheduled_start = None
    match_dt = card.get("matchDateTime") or {}
    if isinstance(match_dt, dict):
        scheduled_start = match_dt.get("startDateUTC") or match_dt.get("startDateLocal")

    session_label = None
    if schedule_unit:
        from wtt_scrape_shared import text_value
        session_label = text_value(schedule_unit.get("ItemName")) or text_value(schedule_unit.get("ItemDescription"))
    if not session_label:
        session_label = card.get("subEventDescription")

    round_code = schedule_unit.get("Round") if schedule_unit else None
    if not round_code:
        round_code = round_code_from_description(card.get("subEventDescription"))

    return {
        "match_code": code,
        "source_status": source_status,
        "sub_event": sub_event,
        "sub_event_name": sub_event_name,
        "round": round_code,
        "scheduled_start": scheduled_start,
        "table_no": table_no,
        "session_label": session_label,
        "score": score,
        "games": games,
        "winner_side": winner_side,
        "sides": sides,
        "individual_matches": extract_team_individual_matches(card),
        "raw_match_card": card,
    }


def merge_normalized_matches(
    live_matches: list[dict[str, Any]],
    official_matches: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    matches_by_code = {
        match.get("match_code"): match
        for match in live_matches
        if match.get("match_code")
    }
    matches_by_code.update(
        {
            match.get("match_code"): match
            for match in official_matches
            if match.get("match_code")
        }
    )
    matches = list(matches_by_code.values())
    matches.sort(
        key=lambda m: (
            m.get("source_status") or "",
            m.get("table_no") or "",
            m.get("match_code") or "",
        )
    )
    return matches


def load_event_time_zone(db_path: Path | None, event_id: int) -> str | None:
    if db_path is None or not db_path.exists():
        return None
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(db_path))
        row = conn.execute("SELECT time_zone FROM events WHERE event_id = ?", (event_id,)).fetchone()
    except sqlite3.Error:
        return None
    finally:
        if conn is not None:
            conn.close()
    return (row[0] or "").strip() if row and row[0] else None


def parse_schedule_start_utc(value: str | None, event_time_zone: str | None) -> datetime | None:
    if not value:
        return None
    raw = value.strip()
    if not raw:
        return None
    tz: ZoneInfo | None = None
    if event_time_zone:
        try:
            tz = ZoneInfo(event_time_zone)
        except ZoneInfoNotFoundError:
            tz = None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        if tz is None:
            return None
        parsed = parsed.replace(tzinfo=tz)
    return parsed.astimezone(timezone.utc)


def select_schedule_live_candidates(
    schedule_unit_index: dict[str, dict],
    *,
    excluded_codes: set[str],
    now_utc: datetime,
    event_time_zone: str | None,
) -> list[str]:
    if not schedule_unit_index:
        return []
    window_start = now_utc - SCHEDULE_LIVE_LOOKBACK
    window_end = now_utc + SCHEDULE_LIVE_LOOKAHEAD
    candidates: list[tuple[str, str]] = []
    for code, unit in schedule_unit_index.items():
        if not code or code in excluded_codes:
            continue
        sched_status = (unit.get("ScheduleStatus") or "").strip().lower()
        if sched_status in {"official", "finished", "completed", "cancelled", "canceled"}:
            continue
        if sched_status in {"running", "live", "intermediate", "in progress"}:
            candidates.append((unit.get("StartDate") or "", code))
            continue
        start_utc = parse_schedule_start_utc(unit.get("StartDate"), event_time_zone)
        if start_utc is not None and window_start <= start_utc <= window_end:
            candidates.append((unit.get("StartDate") or "", code))
    candidates.sort()
    return [code for _, code in candidates]


def load_existing_official_codes(db_path: Path | None, event_id: int) -> set[str] | None:
    if db_path is None or not db_path.exists():
        return None
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(db_path))
        codes: set[str] = set()
        tie_rows = conn.execute(
            """
            SELECT t.external_match_code
            FROM current_event_team_ties t
            WHERE t.event_id = ?
              AND t.status IN ('completed', 'walkover')
              AND LOWER(COALESCE(t.source_status, '')) IN ('official', 'completed')
              AND t.match_score IS NOT NULL
              AND (
                t.status = 'walkover'
                OR EXISTS (
                  SELECT 1
                  FROM current_event_matches m
                  WHERE m.current_team_tie_id = t.current_team_tie_id
                )
              )
            """,
            (event_id,),
        ).fetchall()
        for (raw_code,) in tie_rows:
            code = normalize_match_code(raw_code)
            if code:
                codes.add(code)

        match_rows = conn.execute(
            """
            SELECT m.external_match_code
            FROM current_event_matches m
            WHERE m.event_id = ?
              AND m.current_team_tie_id IS NULL
              AND m.status IN ('completed', 'walkover')
              AND LOWER(COALESCE(m.source_status, '')) IN ('official', 'completed')
              AND m.match_score IS NOT NULL
            """,
            (event_id,),
        ).fetchall()
        for (raw_code,) in match_rows:
            code = normalize_match_code(raw_code)
            if code:
                codes.add(code)
    except sqlite3.Error:
        return None
    finally:
        if conn is not None:
            conn.close()
    return codes


def scrape_event_matches(
    event_id: int,
    *,
    include_official: bool = False,
    schedule_payload: Any = None,
    event_time_zone: str | None = None,
    now_utc: datetime | None = None,
    existing_official_codes: set[str] | None = None,
) -> tuple[list[dict[str, Any]], RecentOfficialResult, int]:
    schedule_unit_index = build_schedule_unit_index(schedule_payload) if schedule_payload else {}

    live_matches: list[dict[str, Any]] = []
    seen_codes: set[str] = set()

    live_ids = fetch_live_match_ids(event_id)
    for entry in live_ids:
        code = extract_live_match_entry_code(entry)
        if not code or code in seen_codes:
            continue

        card = fetch_matchdata_card(event_id, code)
        if card is None:
            continue

        status = (card.get("resultStatus") or "").strip().upper() or "LIVE"

        normalized = normalize_cdn_match(card, status, schedule_unit_index)
        if normalized["match_code"]:
            seen_codes.add(normalized["match_code"])
            live_matches.append(normalized)

    official_matches: list[dict[str, Any]] = []
    seen_official_codes: set[str] = set()
    if include_official:
        if existing_official_codes is not None:
            official_result = fetch_recent_official(
                event_id,
                existing_official_codes=existing_official_codes,
            )
        else:
            official_result = fetch_recent_official(event_id)
        for item in official_result.items:
            if not isinstance(item, dict):
                continue
            match_card = item.get("match_card") if isinstance(item.get("match_card"), dict) else {}
            payload = match_card or item
            outer_document_code = item.get("documentCode")
            has_outer_document_code = (
                isinstance(outer_document_code, str) and bool(outer_document_code.strip())
            )
            code = normalize_match_code(
                outer_document_code if has_outer_document_code else match_card.get("documentCode")
            )
            if not code or code in seen_official_codes:
                continue
            if match_card and has_outer_document_code:
                payload = dict(payload)
                payload["documentCode"] = outer_document_code

            status = (payload.get("resultStatus") or item.get("fullResults") or "OFFICIAL").strip().upper()
            normalized = normalize_cdn_match(payload, status, schedule_unit_index)
            if schedule_unit_index:
                unit = schedule_unit_index.get(normalized.get("match_code"))
                if unit:
                    if not normalized.get("sub_event"):
                        normalized["sub_event"] = unit.get("SubEvent")
                    if not normalized.get("round"):
                        normalized["round"] = unit.get("Round")

            if normalized.get("match_code"):
                seen_official_codes.add(normalized["match_code"])
                official_matches.append(normalized)
    else:
        official_result = RecentOfficialResult([], None, {}, False)

    # Fallback for ITTF/mixed-team events where {event_id}_livematchids.json is empty
    # even while per-match static matchdata cards are live on the CDN.
    schedule_candidates = select_schedule_live_candidates(
        schedule_unit_index,
        excluded_codes=seen_codes | seen_official_codes | (existing_official_codes or set()),
        now_utc=now_utc or datetime.now(timezone.utc),
        event_time_zone=event_time_zone,
    )
    for code in schedule_candidates:
        card = fetch_matchdata_card(event_id, code)
        if card is None:
            continue
        status = (card.get("resultStatus") or "").strip().upper()
        if status not in SCHEDULE_PROBE_LIVE_STATUSES and status not in SCHEDULE_PROBE_FINAL_STATUSES:
            continue
        normalized = normalize_cdn_match(card, status, schedule_unit_index)
        norm_code = normalized.get("match_code")
        if not norm_code:
            continue
        if status in SCHEDULE_PROBE_FINAL_STATUSES:
            if norm_code not in seen_official_codes:
                seen_official_codes.add(norm_code)
                official_matches.append(normalized)
        else:
            if norm_code not in seen_codes:
                seen_codes.add(norm_code)
                live_matches.append(normalized)

    return (
        merge_normalized_matches(live_matches, official_matches),
        official_result,
        len(live_matches),
    )


def write_outputs(
    event_dir: Path,
    event_id: int,
    matches: list[dict[str, Any]],
    *,
    official_result: RecentOfficialResult,
    live_matches_count: int,
    schedule_cache_used: bool,
    with_debug_files: bool,
) -> dict[str, Any]:
    event_dir.mkdir(parents=True, exist_ok=True)

    summary = {
        "event_id": event_id,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "sources": {
            "cdn_live_matches": {
                "url": f"{CDN_BASE}/websitestaticapifiles/general/wtt_live_results_event_id.json",
                "ok": True,
                "count": live_matches_count,
            }
        },
        "matches": len(matches),
        "detail_rich_matches": sum(
            1 for m in matches if m.get("score") and m.get("games")
        ),
        "schedule_cache_used": schedule_cache_used,
    }
    normalized_payload = {"summary": summary, "matches": matches}
    normalized_path = event_dir / "GetLiveResult.json"
    normalized_path.write_text(
        json.dumps(normalized_payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
        newline="",
    )

    script_summary = {
        "event_id": event_id,
        "files": [
            {
                "kind": "live_results_normalized",
                "file": normalized_path.name,
                "size": normalized_path.stat().st_size,
                "count": len(matches),
            }
        ],
        "errors": [],
        "warnings": (
            ["Official results are unavailable; retained live matches only."]
            if official_result.degraded
            else []
        ),
        "degraded": official_result.degraded,
        "selected_official_source": official_result.selected_source,
        "official_sources": official_result.sources,
        "fetched_at": summary["fetched_at"],
    }

    if with_debug_files:
        raw_path = event_dir / "GetLiveResult_cdn_raw.json"
        raw_path.write_text(
            json.dumps(
                {
                    "event_id": event_id,
                    "fetched_at": summary["fetched_at"],
                    "matches": matches,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
            newline="",
        )
        script_summary["files"].append(
            {
                "kind": "live_results_cdn_raw",
                "file": raw_path.name,
                "size": raw_path.stat().st_size,
                "count": len(matches),
            }
        )

    (event_dir / "_scrape_summary_live.json").write_text(
        json.dumps(script_summary, ensure_ascii=False, indent=2),
        encoding="utf-8",
        newline="",
    )
    return script_summary


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Scrape WTT live matches via CDN JSON (no browser needed)."
    )
    ap.add_argument("--event-id", type=int, required=True)
    ap.add_argument(
        "--live-event-data-root",
        default=str(DEFAULT_LIVE_EVENT_DATA_DIR),
    )
    ap.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH, help="SQLite DB path for event time zone lookup.")
    ap.add_argument("--include-official", action="store_true", help="Also fetch recently completed matches from take_10.")
    ap.add_argument("--with-debug-files", action="store_true")
    ap.add_argument("--timeout-ms", type=int, default=30000)
    ap.add_argument("--verbose", action="store_true")

    ap.add_argument("--use-cdp", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--cdp-port", type=int, default=9222, help=argparse.SUPPRESS)
    ap.add_argument("--headless", action="store_true", help=argparse.SUPPRESS)

    args = ap.parse_args()

    event_dir = Path(args.live_event_data_root) / str(args.event_id)
    print(f"Scrape WTT live matches {args.event_id} -> {event_dir}")

    schedule_payload = load_local_schedule_payload(event_dir)
    schedule_cache_used = bool(schedule_payload)
    resolved_db_path = args.db_path.resolve()
    event_time_zone = load_event_time_zone(resolved_db_path, args.event_id)
    existing_official_codes = load_existing_official_codes(resolved_db_path, args.event_id)

    matches, official_result, live_matches_count = scrape_event_matches(
        args.event_id,
        include_official=bool(args.include_official),
        schedule_payload=schedule_payload,
        event_time_zone=event_time_zone,
        existing_official_codes=existing_official_codes,
    )

    summary = write_outputs(
        event_dir,
        args.event_id,
        matches,
        official_result=official_result,
        live_matches_count=live_matches_count,
        schedule_cache_used=schedule_cache_used,
        with_debug_files=bool(args.with_debug_files),
    )

    official_source_note = ""
    if args.include_official:
        official_source_note = f", official_source={summary['selected_official_source'] or 'none'}"
    print(
        f"  [cdn_live_matches] ✓ {len(matches)} matches "
        f"({sum(1 for m in matches if m.get('score') and m.get('games'))} with scores + games"
        f"{official_source_note})"
    )
    if summary.get("degraded") or summary.get("warnings"):
        for warning in summary.get("warnings") or []:
            print(f"  [cdn_live_matches] WARNING: {warning}")
        for source_name, meta in (summary.get("official_sources") or {}).items():
            if not isinstance(meta, dict) or meta.get("ok"):
                continue
            print(
                f"  [cdn_live_matches] WARNING source={source_name} "
                f"error={meta.get('error') or 'unavailable'}"
            )
    print()
    print(f"Done: {len(summary['files'])} file(s), {len(summary['errors'])} error(s)")
    return 0 if not summary["errors"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
