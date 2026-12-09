#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Shared ITTF points breakdown helpers: counting-rules engine, event matching, and label fallbacks."""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from typing import Any

MAX_COUNTING_EVENTS = 8
MAX_CONTINENTAL_EVENTS = 1
MAX_YOUTH_EVENTS = 4

# ITTF World Ranking restricted continental / regional event codes (max 1 counting event).
CONTINENTAL_EVENT_CODES = frozenset({"CC", "CCUP", "CG", "RE", "MSG"})

# ITTF World Ranking U19 youth event codes (max 4 counting events).
# Note: U21CC is U21 and is NOT subject to the U19 youth-4 cap.
YOUTH_EVENT_CODES = frozenset({"YC", "YSC", "YGS", "WYC", "YOG"})

# Fallback Chinese category names aligned with ITTF actual HTML `ev-*` codes.
CATEGORY_CODE_ZH_FALLBACK: dict[str, str] = {
    "OLY": "奥运会",
    "WTTC": "世锦赛",
    "WC": "世界杯",
    "CF": "年终总决赛",
    "GS": "大满贯",
    "CS": "冠军赛",
    "SCT": "球星挑战赛",
    "CT": "挑战赛",
    "FEE": "支线赛",
    "CC": "洲际锦标赛",
    "CCUP": "洲际杯",
    "CG": "洲际运动会",
    "RE": "地区锦标赛",
    "MSG": "综合性运动会",
    "U21CC": "U21锦标赛",
    "WYC": "世青赛",
    "YOG": "青年奥运会",
    "YGS": "青年大满贯",
    "YSC": "青年球星挑战赛",
    "YC": "青年挑战赛",
}

POSITION_ZH_FALLBACK: dict[str, str] = {
    "W": "冠军",
    "F": "决赛",
    "SF": "半决赛",
    "QF": "四分之一决赛",
    "R16": "16强",
    "R32": "32强",
    "R64": "64强",
    "R128": "128强",
    "G2L": "小组第二",
    "G3L": "小组第三",
    "G4L": "小组第四",
    "GL": "小组赛",
    "GR1": "小组第1名",
    "GR2": "小组第2名",
    "GR3": "小组第3名",
    "GR4": "小组第4名",
    "QR1": "资格赛R1",
    "QR2": "资格赛R2",
    "QR3": "资格赛R3",
    "QR4": "资格赛R4",
    "QER": "资格赛淘汰轮",
    "ZPP": "强制赋零",
}

_SPONSOR_SUFFIX_RE = re.compile(r"\s+(?:presented|powered)\s+by\s+.*$", re.IGNORECASE)
_YEAR_RE = re.compile(r"\b(20\d{2})\b")
_ROMAN_EDITION_RE = re.compile(r"\b(ii|iii|iv)\b", re.IGNORECASE)
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_IGNORED_CANONICAL_TOKENS = frozenset({"table", "tennis", "finals", "the", "of", "and", "in"})


def _strip_accents(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def normalize_event_name(name: str | None) -> str:
    """Normalize an event name for sponsor-stripped, punctuation-insensitive matching."""
    if not name:
        return ""
    text = (
        str(name)
        .replace("’", "'")
        .replace("‘", "'")
        .replace("`", "'")
        .replace("–", "-")
        .replace("—", "-")
        .strip()
    )
    text = _SPONSOR_SUFFIX_RE.sub("", text)
    text = re.sub(r"[,\s]+$", "", text)
    text = re.sub(r"\s+", " ", text).strip().lower()
    return text


def _canonical_signature(name: str | None) -> tuple[str | None, bool, bool, str | None, frozenset[str]] | None:
    """Build a strict token signature for safe fallback matching (e.g. reordered/abbreviated titles)."""
    norm = _strip_accents(normalize_event_name(name))
    if not norm:
        return None
    years = _YEAR_RE.findall(norm)
    year = years[-1] if years else None
    editions = [m.lower() for m in _ROMAN_EDITION_RE.findall(norm)]
    edition = editions[-1] if editions else None
    tokens = set(_TOKEN_RE.findall(norm))
    is_youth = bool(tokens & {"youth", "junior", "u19", "u21", "cadet"})
    is_team = bool(tokens & {"team", "teams", "mixed"})
    core = frozenset(t for t in tokens if t not in _IGNORED_CANONICAL_TOKENS)
    if len(core) < 3:
        return None
    return (year, is_youth, is_team, edition, core)


def resolve_category_name_zh(event_type_code: str | None, existing_zh: str | None = None) -> str | None:
    if existing_zh and str(existing_zh).strip():
        return str(existing_zh).strip()
    code = (event_type_code or "").strip().upper()
    return CATEGORY_CODE_ZH_FALLBACK.get(code)


def resolve_position_zh(position: str | None, existing_zh: str | None = None) -> str | None:
    if existing_zh and str(existing_zh).strip():
        return str(existing_zh).strip()
    pos = (position or "").strip()
    if not pos:
        return None
    if "-" in pos:
        prefix, suffix = pos.split("-", 1)
        zh_prefix = POSITION_ZH_FALLBACK.get(prefix.upper())
        if zh_prefix:
            return f"{zh_prefix}-{suffix}"
        ordinal_match = re.fullmatch(r"(\d+)(?:st|nd|rd|th)", prefix, re.IGNORECASE)
        if ordinal_match:
            return f"第{ordinal_match.group(1)}名-{suffix}"
        return None
    zh = POSITION_ZH_FALLBACK.get(pos.upper())
    if zh:
        return zh
    ordinal_match = re.fullmatch(r"(\d+)(?:st|nd|rd|th)", pos, re.IGNORECASE)
    if ordinal_match:
        return f"第{ordinal_match.group(1)}名"
    return None


def _is_global_multisport(event_name: str, event_type_code: str) -> bool:
    """Global multi-sport events (e.g., FISU World University Games) are not continental-capped."""
    if event_type_code != "MSG":
        return False
    lowered = (event_name or "").lower()
    return "fisu" in lowered or "world university" in lowered or "universiade" in lowered


def _is_continental_restricted(event_name: str, event_type_code: str) -> bool:
    code = (event_type_code or "").strip().upper()
    if code not in CONTINENTAL_EVENT_CODES:
        return False
    return not _is_global_multisport(event_name, code)


def _is_youth_restricted(event_type_code: str) -> bool:
    return (event_type_code or "").strip().upper() in YOUTH_EVENT_CODES


def _is_zpp(position: str | None) -> bool:
    return (position or "").strip().upper() == "ZPP"


def classify_counting_breakdowns(
    items: list[dict[str, Any]],
    total_points: int | None = None,
) -> tuple[list[tuple[int, str | None]], bool]:
    """Classify each breakdown row as counting (1) or non-counting (0) with an optional exclusion_reason.

    Prefers explicit scraped `is_counting` booleans when present on all rows and consistent
    with `total_points`; otherwise applies the ITTF World Ranking counting rules:
      - ZPP (Zero-Point Penalty) always occupies a counting slot (0 pts).
      - Max 1 continental/regional restricted event (CC, CCUP, CG, RE, regional MSG).
      - Max 4 U19 youth events (YC, YSC, YGS, WYC, YOG; excludes U21CC).
      - Max 8 counting events in total, greedily selected by highest points.

    Returns:
      (classifications, matches_total)
      where classifications[i] = (is_counting_int, exclusion_reason_or_None).
    """
    n = len(items)
    if n == 0:
        return [], (total_points is None or total_points == 0)

    def _get_points(item: dict[str, Any]) -> int:
        try:
            return int(item.get("points") or 0)
        except (TypeError, ValueError):
            return 0

    def _get_code(item: dict[str, Any]) -> str:
        return str(item.get("event_type_code") or item.get("category") or "").strip().upper()

    def _get_event(item: dict[str, Any]) -> str:
        return str(item.get("event_name") or item.get("event") or "").strip()

    def _get_pos(item: dict[str, Any]) -> str:
        return str(item.get("position") or "").strip()

    # 1. Check if explicit DOM-scraped `is_counting` is available on every item and reconciles.
    explicit_flags = [item.get("is_counting") for item in items]
    if all(isinstance(flag, bool) for flag in explicit_flags):
        explicit_sum = sum(_get_points(items[i]) for i in range(n) if explicit_flags[i])
        if total_points is None or explicit_sum == total_points:
            # Infer helpful exclusion reasons for non-counting items.
            cont_counted = sum(
                1 for i in range(n)
                if explicit_flags[i] and _is_continental_restricted(_get_event(items[i]), _get_code(items[i]))
            )
            youth_counted = sum(
                1 for i in range(n)
                if explicit_flags[i] and _is_youth_restricted(_get_code(items[i]))
            )
            total_counted = sum(1 for f in explicit_flags if f)
            results: list[tuple[int, str | None]] = []
            for i in range(n):
                if explicit_flags[i]:
                    results.append((1, None))
                else:
                    code = _get_code(items[i])
                    ev = _get_event(items[i])
                    if _is_continental_restricted(ev, code) and cont_counted >= MAX_CONTINENTAL_EVENTS:
                        reason = "continental_limit"
                    elif _is_youth_restricted(code) and youth_counted >= MAX_YOUTH_EVENTS:
                        reason = "youth_limit"
                    elif total_counted >= MAX_COUNTING_EVENTS:
                        reason = "over_limit_8"
                    else:
                        reason = "other"
                    results.append((0, reason))
            return results, True

    # 2. Rules-based computation.
    zpp_indices = [i for i in range(n) if _is_zpp(_get_pos(items[i]))]
    other_indices = [i for i in range(n) if i not in set(zpp_indices)]
    other_indices.sort(key=lambda idx: (-_get_points(items[idx]), idx))

    classifications: list[tuple[int, str | None]] = [(0, "over_limit_8")] * n

    slots_left = MAX_COUNTING_EVENTS
    for idx in zpp_indices:
        if slots_left > 0:
            classifications[idx] = (1, None)
            slots_left -= 1
        else:
            classifications[idx] = (0, "over_limit_8")

    cont_used = 0
    youth_used = 0
    for idx in other_indices:
        ev = _get_event(items[idx])
        code = _get_code(items[idx])
        is_cont = _is_continental_restricted(ev, code)
        is_youth = _is_youth_restricted(code)

        if is_cont and cont_used >= MAX_CONTINENTAL_EVENTS:
            classifications[idx] = (0, "continental_limit")
            continue
        if is_youth and youth_used >= MAX_YOUTH_EVENTS:
            classifications[idx] = (0, "youth_limit")
            continue
        if slots_left <= 0:
            classifications[idx] = (0, "over_limit_8")
            continue

        classifications[idx] = (1, None)
        slots_left -= 1
        if is_cont:
            cont_used += 1
        if is_youth:
            youth_used += 1

    calc_sum = sum(_get_points(items[i]) for i in range(n) if classifications[i][0] == 1)
    matches = total_points is None or calc_sum == total_points
    return classifications, matches


class EventMatcher:
    """Resolve `event_id` and `event_name_zh` for points_breakdown rows using DB tables + optional dict."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        dict_event_map: dict[str, str] | None = None,
    ) -> None:
        self.valid_event_ids: dict[int, str | None] = {}
        self._ev_exact: dict[str, tuple[int, str | None]] = {}
        self._ev_norm: dict[str, tuple[int, str | None]] = {}
        self._ev_sig: dict[tuple[str | None, bool, bool, str | None, frozenset[str]], list[tuple[int, str | None]]] = {}
        self._cal_norm: dict[str, tuple[int | None, str | None]] = {}
        self._dict_norm: dict[str, str] = {}

        if dict_event_map:
            for orig, zh in dict_event_map.items():
                if not orig or not zh:
                    continue
                self._dict_norm[orig.strip().lower()] = zh
                n = normalize_event_name(orig)
                if n:
                    self._dict_norm.setdefault(n, zh)

        cur = conn.cursor()
        for event_id, name, name_zh in cur.execute(
            "SELECT event_id, name, name_zh FROM events"
        ).fetchall():
            eid = int(event_id)
            zh = name_zh.strip() if isinstance(name_zh, str) and name_zh.strip() else None
            self.valid_event_ids[eid] = zh
            if not name:
                continue
            exact = name.strip().lower()
            self._ev_exact.setdefault(exact, (eid, zh))
            norm = normalize_event_name(name)
            if norm:
                self._ev_norm.setdefault(norm, (eid, zh))
                norm_ascii = _strip_accents(norm)
                if norm_ascii != norm:
                    self._ev_norm.setdefault(norm_ascii, (eid, zh))
            sig = _canonical_signature(name)
            if sig is not None:
                self._ev_sig.setdefault(sig, []).append((eid, zh))

        try:
            for name, name_zh, event_id in cur.execute(
                "SELECT name, name_zh, event_id FROM events_calendar"
            ).fetchall():
                if not name:
                    continue
                eid = int(event_id) if event_id is not None and int(event_id) in self.valid_event_ids else None
                zh = name_zh.strip() if isinstance(name_zh, str) and name_zh.strip() else None
                norm = normalize_event_name(name)
                if norm and norm not in self._cal_norm:
                    self._cal_norm[norm] = (eid, zh)
                norm_ascii = _strip_accents(norm)
                if norm_ascii and norm_ascii not in self._cal_norm:
                    self._cal_norm[norm_ascii] = (eid, zh)
        except sqlite3.OperationalError:
            pass

    def resolve(
        self,
        event_name: str,
        existing_event_id: int | str | None = None,
        existing_event_name_zh: str | None = None,
    ) -> tuple[int | None, str | None]:
        """Return (event_id, event_name_zh) preferring valid explicit event_id and existing zh."""
        zh = existing_event_name_zh.strip() if isinstance(existing_event_name_zh, str) and existing_event_name_zh.strip() else None

        # 1. Explicit event_id if valid in events table.
        if existing_event_id is not None and str(existing_event_id).strip().isdigit():
            eid = int(str(existing_event_id).strip())
            if eid in self.valid_event_ids:
                return eid, zh or self.valid_event_ids[eid]

        if not event_name:
            return None, zh

        exact = event_name.strip().lower()
        norm = normalize_event_name(event_name)
        norm_ascii = _strip_accents(norm)

        # 2. Exact match in events.
        if exact in self._ev_exact:
            eid, ev_zh = self._ev_exact[exact]
            return eid, zh or ev_zh

        # 3. Normalized match in events (strips sponsor suffix / curly quotes / dashes / accents).
        for key in (norm, norm_ascii):
            if key in self._ev_norm:
                eid, ev_zh = self._ev_norm[key]
                return eid, zh or ev_zh

        # 4. Strict canonical signature match in events (only when unambiguous).
        sig = _canonical_signature(event_name)
        if sig is not None:
            candidates = self._ev_sig.get(sig)
            if candidates and len(candidates) == 1:
                eid, ev_zh = candidates[0]
                return eid, zh or ev_zh

        # 5. Match in events_calendar (may carry event_id and/or name_zh).
        for key in (norm, norm_ascii):
            if key in self._cal_norm:
                eid, cal_zh = self._cal_norm[key]
                return eid, zh or cal_zh

        # 6. Fallback to dictionary event translations.
        if not zh:
            for key in (exact, norm, norm_ascii):
                if key in self._dict_norm:
                    zh = self._dict_norm[key]
                    break

        return None, zh
