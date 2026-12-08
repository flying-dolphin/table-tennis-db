#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Shared WTT import helpers for current-event scripts."""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from infer_event_time_zone import EventTimezoneInput, infer_time_zone as infer_event_time_zone

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "db" / "ittf.db"
DEFAULT_SCHEDULE_DIR = PROJECT_ROOT / "data" / "event_schedule"

SUB_EVENT_MAP = {
    "Men's Teams": "MT",
    "Women's Teams": "WT",
    "Mixed Teams": "XT",
    "Men's Singles": "MS",
    "Women's Singles": "WS",
    "Men's Doubles": "MD",
    "Women's Doubles": "WD",
    "Mixed Doubles": "XD",
}

SUB_EVENT_ZH = {
    "男团": "MT",
    "女团": "WT",
    "混团": "XT",
    "男单": "MS",
    "女单": "WS",
    "男双": "MD",
    "女双": "WD",
    "混双": "XD",
}

STAGE_KEYWORDS = [
    ("种子排位赛", "SEEDING_GROUPS"),
    ("预选赛", "PRELIMINARY"),
    ("附加赛", "CONSOLATION"),
    ("排位赛", "POSITION_DRAW"),
]

ROUND_ZH = {
    "决赛": "F",
    "铜牌赛": "BR",
    "半决赛": "SF",
    "四分之一决赛": "QF",
    "256强赛": "R256",
    "128强赛": "R128",
    "64强赛": "R64",
    "48强赛": "R48",
    "32强赛": "R32",
    "24强赛": "R24",
    "16强赛": "R16",
    "8强赛": "R8",
    "第1轮": "R1",
    "第2轮": "R2",
    "第3轮": "R3",
    "第4轮": "R4",
    "第5轮": "R5",
}

STATUS_MAP = {
    "scheduled": "scheduled",
    "start list": "scheduled",
    "intermediate": "live",
    "live": "live",
    "running": "live",
    "displayed": "completed",
    "official": "completed",
    "completed": "completed",
    "walkover": "walkover",
    "cancelled": "cancelled",
    "canceled": "cancelled",
}


def normalize_external_match_code(value: str | None) -> str:
    return (value or "").replace(" ", "").rstrip("-").strip()


def parse_tie_score(value: str | None) -> tuple[int, int] | None:
    if not value:
        return None
    match = re.search(r"(\d+)\s*-\s*(\d+)", value)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def int_or_none(value: object) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def bool_to_int(value: object) -> int | None:
    if value is None:
        return None
    return 1 if bool(value) else 0


@dataclass(frozen=True)
class RoundInfo:
    stage_code: str
    round_code: str
    group_code: str | None


VALID_PLACEMENT_SPANS = frozenset({1, 3, 7, 15})


def parse_placement_range(raw: str | None) -> tuple[int, int] | None:
    """Parse WTT placement/bronze round tokens into (low, high) rank bounds.

    Examples:
      - '34--' / '34' / 'BR' / 'Bronze' / '3rd & 4th Place' -> (3, 4)
      - '58--' / 'P5_8' / 'POSITIONS 5 To 8' / '5-8 Pos'    -> (5, 8)
      - '56--' / '5TH & 6TH PLACE'                          -> (5, 6)
      - '912-' / 'POSITIONS 9 To 12'                        -> (9, 12)
      - '1516' / '15TH & 16TH PLACE'                        -> (15, 16)
    """
    text = (raw or "").strip()
    if not text:
        return None
    upper = text.upper()

    if upper in {"BR", "BRONZE", "BRONZE MEDAL", "BRONZE MATCH"}:
        return (3, 4)

    canonical = re.fullmatch(r"P(\d{1,2})_(\d{1,2})", upper)
    if canonical:
        low, high = int(canonical.group(1)), int(canonical.group(2))
        if (low, high) == (3, 4) or (low >= 5 and low < high and (high - low) in VALID_PLACEMENT_SPANS):
            return (low, high)
        return None

    compact = upper.rstrip("-")
    if compact.isdigit() and len(compact) in {2, 3, 4}:
        if len(compact) == 2:
            low, high = int(compact[0]), int(compact[1])
        elif len(compact) == 3:
            low, high = int(compact[0]), int(compact[1:])
        else:
            low, high = int(compact[:2]), int(compact[2:])
        if (low, high) == (3, 4) or (low >= 5 and low < high and (high - low) in VALID_PLACEMENT_SPANS):
            return (low, high)
        return None

    if re.search(r"\bBRONZE\b", upper):
        return (3, 4)

    text_patterns = (
        r"\bPOSITIONS?\s+(\d{1,2})\s*(?:TO|-|–|&)\s*(\d{1,2})\b",
        r"\bPOS\.?\s*(\d{1,2})\s*(?:TO|-|–|&)\s*(\d{1,2})\b",
        r"\b(\d{1,2})\s*(?:TO|-|–)\s*(\d{1,2})\s*POS\.?\b",
        r"\b(\d{1,2})(?:ST|ND|RD|TH)\s*(?:&|AND|-|–|TO|/)\s*(\d{1,2})(?:ST|ND|RD|TH)\s*(?:PLACE|POS(?:ITION)?)?\b",
        r"\b(\d{1,2})\s*(?:&|-|–)\s*(\d{1,2})\s*PLACE\b",
    )
    for pattern in text_patterns:
        match = re.search(pattern, upper)
        if not match:
            continue
        low, high = int(match.group(1)), int(match.group(2))
        if (low, high) == (3, 4) or (low >= 5 and low < high and (high - low) in VALID_PLACEMENT_SPANS):
            return (low, high)

    return None


def extract_wtt_phase_from_match_code(match_code: str | None) -> str | None:
    code = normalize_external_match_code(match_code).upper()
    match = re.search(r"([A-Z0-9-]{4})\d{8}$", code)
    return match.group(1) if match else None


def normalize_round(raw_round: str | None) -> RoundInfo:
    raw = (raw_round or "").strip().upper()
    if raw.startswith("GP") and len(raw) >= 4 and raw[2:4].isdigit():
        group_no = int(raw[2:4])
        if 1 <= group_no <= 16:
            return RoundInfo("PRELIMINARY", f"G{group_no}", raw[:4])

    # Qualifying rounds arrive as RND1 / RND2 / RND3 ... — all map to the
    # PRELIMINARY stage, one round each.
    qualifying = re.match(r"RND(\d+)$", raw)
    if qualifying:
        return RoundInfo("PRELIMINARY", f"R{int(qualifying.group(1))}", None)

    direct = {
        "R128-": "R128",
        "R128": "R128",
        "R64-": "R64",
        "R64": "R64",
        "R32-": "R32",
        "R32": "R32",
        "R16-": "R16",
        "R16": "R16",
        "8FNL": "R16",
        "QFNL": "QF",
        "SFNL": "SF",
        "FNL-": "F",
        "FNL": "F",
        "BR": "BR",
        "34--": "BR",
        "34": "BR",
    }
    if raw in direct:
        return RoundInfo("MAIN_DRAW", direct[raw], None)

    placement = parse_placement_range(raw)
    if placement is not None:
        low, high = placement
        if (low, high) == (3, 4):
            return RoundInfo("MAIN_DRAW", "BR", None)
        return RoundInfo("POSITION_DRAW", f"P{low}_{high}", None)

    return RoundInfo("UNKNOWN", "UNKNOWN", None)


def normalize_status(raw_status: str | None) -> str:
    key = (raw_status or "").strip().lower()
    return STATUS_MAP.get(key, "scheduled")


def parse_local_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


def infer_time_zone(event: dict) -> str | None:
    existing = (event.get("time_zone") or "").strip()
    if existing:
        return existing

    return infer_event_time_zone(EventTimezoneInput(
        event_id=event.get("event_id", 0),
        name=event.get("name") or "",
        calendar_location=None,
        event_location=event.get("location"),
    )).time_zone


def to_local_and_utc(raw_value: str | None, tz_name: str | None) -> tuple[str | None, str | None]:
    dt = parse_local_datetime(raw_value)
    if dt is None:
        return None, None

    if dt.tzinfo is None:
        local_iso = dt.isoformat(timespec="seconds")
        if not tz_name:
            return local_iso, None
        try:
            local_dt = dt.replace(tzinfo=ZoneInfo(tz_name))
        except ZoneInfoNotFoundError:
            return local_iso, None
    else:
        local_dt = dt
        local_iso = local_dt.isoformat(timespec="seconds")

    utc_iso = local_dt.astimezone(timezone.utc).isoformat(timespec="seconds")
    return local_iso, utc_iso


def text_value(items: list[dict] | None) -> str | None:
    for item in items or []:
        if item.get("Language") == "ENG" and item.get("Value"):
            return item["Value"]
    for item in items or []:
        if item.get("Value"):
            return item["Value"]
    return None


def parse_match_number(value: str | None) -> int | None:
    raw = (value or "").strip()
    if not raw:
        return None
    match = re.search(r"\b(?:Match|M)\s*(\d+)\b", raw, re.IGNORECASE)
    return int(match.group(1)) if match else None


def format_session_label(match_number: int | None, scheduled_local_at: str | None) -> str | None:
    if match_number is None:
        return None
    if not scheduled_local_at:
        return f"Match {match_number}"

    parsed = parse_local_datetime(scheduled_local_at)
    if parsed is None:
        return f"Match {match_number}"

    day = str(parsed.day)
    return f"Match {match_number} | {day} {parsed.strftime('%b, %H:%M')}"


def canonical_session_label(
    *candidates: str | None,
    scheduled_local_at: str | None = None,
) -> str | None:
    for candidate in candidates:
        match_number = parse_match_number(candidate)
        if match_number is not None:
            return format_session_label(match_number, scheduled_local_at) or candidate
    for candidate in candidates:
        raw = (candidate or "").strip()
        if raw:
            return raw
    return None


def rubber_session_label(base_session_label: str | None, rubber_order: int) -> str:
    base = (base_session_label or "").strip() or "Match TBD"
    return f"{base} / Rubber {rubber_order}"


def normalize_table_label(value: str | None) -> str | None:
    raw = (value or "").strip()
    if not raw:
        return None
    match = re.search(r"\b(?:Table|T)\s*0*(\d+)\b", raw, re.IGNORECASE)
    if match:
        return f"T{int(match.group(1)):02d}"
    return raw.upper()


def competitor_name(competitor: dict) -> str:
    desc = competitor.get("Description") or {}
    team_name = (desc.get("TeamName") or "").strip()
    if team_name:
        return team_name
    given = (desc.get("GivenName") or "").strip()
    family = (desc.get("FamilyName") or "").strip()
    name = " ".join(part for part in (family, given) if part)
    return name or (competitor.get("Code") or competitor.get("Organization") or "TBD")


def athlete_name(athlete: dict) -> str:
    desc = athlete.get("Description") or {}
    given = (desc.get("GivenName") or "").strip()
    family = (desc.get("FamilyName") or "").strip()
    return " ".join(part for part in (family, given) if part) or (athlete.get("Code") or "Unknown")


def load_units(path: Path) -> list[dict]:
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    units: list[dict] = []
    if isinstance(data, list):
        for entry in data:
            competition = entry.get("Competition") or {}
            units.extend(competition.get("Unit") or [])
    elif isinstance(data, dict):
        competition = data.get("Competition") or {}
        units.extend(competition.get("Unit") or [])
    return [u for u in units if isinstance(u, dict)]


def unit_status_priority(unit: dict, official_result_codes: set[str]) -> int:
    base_priority = {
        "completed": 40,
        "walkover": 40,
        "live": 30,
        "scheduled": 20,
        "cancelled": 10,
    }.get(normalize_status(unit.get("ScheduleStatus")), 0)
    code = normalize_external_match_code(unit.get("Code"))
    if code and code in official_result_codes:
        base_priority += 1
    return base_priority


def unit_completeness(unit: dict) -> int:
    starts = ((unit.get("StartList") or {}).get("Start") or [])
    athletes = 0
    team_codes = 0
    for start in starts[:2]:
        competitor = start.get("Competitor") or {}
        if competitor.get("Organization"):
            team_codes += 1
        athletes += len((((competitor.get("Composition") or {}).get("Athlete")) or []))

    return (
        (100 if unit.get("Result") else 0)
        + athletes * 5
        + team_codes * 3
        + (2 if unit.get("Location") else 0)
        + (1 if text_value(unit.get("ItemName")) or text_value(unit.get("ItemDescription")) else 0)
    )


def pick_preferred_unit(left: dict, right: dict, official_result_codes: set[str]) -> dict:
    status_diff = unit_status_priority(left, official_result_codes) - unit_status_priority(right, official_result_codes)
    if status_diff != 0:
        return left if status_diff > 0 else right
    completeness_diff = unit_completeness(left) - unit_completeness(right)
    if completeness_diff != 0:
        return left if completeness_diff > 0 else right
    left_updated = left.get("ActualEndDate") or left.get("ActualStartDate") or left.get("UpdatedAt") or left.get("StartDate") or ""
    right_updated = right.get("ActualEndDate") or right.get("ActualStartDate") or right.get("UpdatedAt") or right.get("StartDate") or ""
    if left_updated != right_updated:
        return left if left_updated > right_updated else right
    return left


def dedupe_units(units: list[dict], official_result_codes: set[str]) -> list[dict]:
    deduped: dict[str, dict] = {}
    ordered_no_code: list[dict] = []
    for unit in units:
        code = normalize_external_match_code(unit.get("Code"))
        if not code:
            ordered_no_code.append(unit)
            continue
        current = deduped.get(code)
        deduped[code] = unit if current is None else pick_preferred_unit(current, unit, official_result_codes)
    result = list(deduped.values()) + ordered_no_code
    result.sort(key=lambda u: (u.get("StartDate") or "", u.get("Code") or ""))
    return result


def get_event(cursor: sqlite3.Cursor, event_id: int) -> dict | None:
    row = cursor.execute(
        """
        SELECT event_id, year, name, location, start_date, end_date, time_zone, lifecycle_status
        FROM events
        WHERE event_id = ?
        """,
        (event_id,),
    ).fetchone()
    if not row:
        return None
    return {
        "event_id": row[0],
        "year": row[1],
        "name": row[2],
        "location": row[3],
        "start_date": row[4],
        "end_date": row[5],
        "time_zone": row[6],
        "lifecycle_status": row[7],
    }


DATE_RE = re.compile(r"^(\d{1,2})\s*月\s*(\d{1,2})\s*日$")


def parse_local_date(raw: str, base_year: int, prev_date) -> datetime.date:
    m = DATE_RE.match(raw.strip())
    if not m:
        raise ValueError(f"日期格式无法解析: {raw!r}")
    month = int(m.group(1))
    day = int(m.group(2))
    candidate = datetime(base_year, month, day).date()
    if prev_date is not None and candidate < prev_date:
        candidate = datetime(base_year + 1, month, day).date()
    return candidate


def parse_time_window(times: list[str] | None) -> tuple[str | None, str | None]:
    if not times:
        return None, None
    start = times[0].strip() if len(times) >= 1 else None
    end = times[1].strip() if len(times) >= 2 else None
    return start or None, end or None


def parse_event_segment(segment: str) -> list[dict]:
    s = segment.strip()
    if not s:
        return []

    sub_part, _, rest = s.partition(" ")
    if not rest:
        sub_part, rest = s, ""

    sub_event_codes: list[str] = []
    for token in sub_part.split("/"):
        token = token.strip()
        if token in SUB_EVENT_ZH:
            sub_event_codes.append(SUB_EVENT_ZH[token])
    if not sub_event_codes:
        return []

    stage_code: str | None = None
    rest_stripped = rest.strip()
    for kw, code in STAGE_KEYWORDS:
        if kw in rest_stripped:
            stage_code = code
            rest_stripped = rest_stripped.replace(kw, " ").strip()
            break

    round_tokens = [t.strip() for t in re.split(r"\s*[+＋]\s*", rest_stripped) if t.strip()]
    round_codes: list[str] = []
    for tok in round_tokens:
        if tok in ROUND_ZH:
            round_codes.append(ROUND_ZH[tok])

    if stage_code is None:
        if round_codes and all(rc in ("R1", "R2", "R3", "R4", "R5") for rc in round_codes):
            stage_code = "MAIN_STAGE1"
        else:
            stage_code = "MAIN_DRAW"

    if not round_codes:
        round_codes = ["UNKNOWN"]

    out = []
    for sub_code in sub_event_codes:
        for round_code in round_codes:
            out.append({"sub_event_code": sub_code, "stage_code": stage_code, "round_code": round_code})
    return out


def load_player_ids(cursor: sqlite3.Cursor, if_ids: set[int]) -> dict[int, int]:
    if not if_ids:
        return {}
    placeholders = ",".join("?" for _ in if_ids)
    rows = cursor.execute(
        f"SELECT player_id FROM players WHERE player_id IN ({placeholders})",
        tuple(sorted(if_ids)),
    ).fetchall()
    return {int(row[0]): int(row[0]) for row in rows}


def _roster_name_variants(player_name: str) -> list[str]:
    normalized = " ".join(player_name.strip().upper().split())
    if not normalized:
        return []
    variants = [normalized]
    parts = normalized.split(" ")
    if len(parts) >= 2:
        for candidate in (
            " ".join([parts[-1], *parts[:-1]]),
            " ".join([*parts[1:], parts[0]]),
        ):
            if candidate not in variants:
                variants.append(candidate)
    return variants


def load_event_roster_player_ids(
    cursor: sqlite3.Cursor, event_id: int
) -> dict[tuple[str, str], int]:
    """Map ``(TEAM_CODE, PLAYER_NAME)`` to player_id for an event's team rosters.

    The nominated rosters in ``current_event_team_tie_side_players`` already
    carry player ids resolved from the source's ``if_id`` (never name matching).
    Team-tie rubber sources (completed/live results) identify the individual who
    played each rubber by *name only*; resolving that name against the rosters
    keyed by ``(team_code, name)`` scopes the lookup to one national team, so a
    name picks the already-id'd roster member rather than risking a global
    same-name collision.

    Aggregating across the whole event (not a single tie) matters: a player's
    nomination may be missing from one tie's roster but present in another, and
    ``(team_code, name)`` is unambiguous within one event's delegation.
    """
    rows = cursor.execute(
        """
        SELECT s.team_code, p.player_name, p.player_id
        FROM current_event_team_tie_side_players p
        JOIN current_event_team_tie_sides s
          ON s.current_team_tie_side_id = p.current_team_tie_side_id
        JOIN current_event_team_ties t
          ON t.current_team_tie_id = s.current_team_tie_id
        WHERE t.event_id = ?
          AND p.player_id IS NOT NULL
        """,
        (event_id,),
    ).fetchall()
    roster: dict[tuple[str, str], int] = {}
    ambiguous: set[tuple[str, str]] = set()
    for team_code, player_name, player_id in rows:
        if not team_code or not player_name:
            continue
        team = str(team_code).strip().upper()
        pid = int(player_id)
        for idx, variant in enumerate(_roster_name_variants(str(player_name))):
            key = (team, variant)
            if idx == 0:
                roster[key] = pid
                ambiguous.discard(key)
            elif key not in ambiguous:
                existing = roster.get(key)
                if existing is None:
                    roster[key] = pid
                elif existing != pid:
                    roster.pop(key, None)
                    ambiguous.add(key)
    return roster


def resolve_roster_player_id(
    roster: dict[tuple[str, str], int],
    team_code: str | None,
    player_name: str | None,
) -> int | None:
    """Look up a single rubber player's id within a tie roster (see above)."""
    if not roster or not team_code or not player_name:
        return None
    team = team_code.strip().upper()
    for variant in _roster_name_variants(player_name):
        matched = roster.get((team, variant))
        if matched is not None:
            return matched
    return None
