#!/usr/bin/env python3
"""Infer an event IANA time zone from existing calendar data.

The WTT/ITTF calendar stores location as an ISO-3 country code in many rows.
That is enough for countries with one practical time zone, but not for places
like USA or Australia. For multi-zone countries this script only succeeds when
the event name contains a known city.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path
import sqlite3
import sys
import unicodedata
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    import config

    DEFAULT_DB_PATH = Path(config.DB_PATH)
except ImportError:
    DEFAULT_DB_PATH = Path(__file__).parent.parent.parent / "data" / "db" / "ittf.db"


CITY_TIME_ZONES = {
    "aichi": "Asia/Tokyo",
    "asuncion": "America/Asuncion",
    "bangkok": "Asia/Bangkok",
    "beijing": "Asia/Shanghai",
    "benghazi": "Africa/Tripoli",
    "berlin": "Europe/Berlin",
    "buenos aires": "America/Argentina/Buenos_Aires",
    "busan": "Asia/Seoul",
    "cappadocia": "Europe/Istanbul",
    "chengdu": "Asia/Shanghai",
    "chennai": "Asia/Kolkata",
    "chongqing": "Asia/Shanghai",
    "christchurch": "Pacific/Auckland",
    "doha": "Asia/Qatar",
    "dusseldorf": "Europe/Berlin",
    "gold coast": "Australia/Brisbane",
    "haikou": "Asia/Shanghai",
    "havirov": "Europe/Prague",
    "hong kong": "Asia/Hong_Kong",
    "incheon": "Asia/Seoul",
    "lignano": "Europe/Rome",
    "lille": "Europe/Paris",
    "linz": "Europe/Vienna",
    "london": "Europe/London",
    "macao": "Asia/Macau",
    "macau": "Asia/Macau",
    "malmo": "Europe/Stockholm",
    "manama": "Asia/Bahrain",
    "montpellier": "Europe/Paris",
    "montreux": "Europe/Zurich",
    "muscat": "Asia/Muscat",
    "nagoya": "Asia/Tokyo",
    "ontario california": "America/Los_Angeles",
    "otocec": "Europe/Ljubljana",
    "san francisco": "America/Los_Angeles",
    "singapore": "Asia/Singapore",
    "stockholm": "Europe/Stockholm",
    "taipei": "Asia/Taipei",
    "tashkent": "Asia/Tashkent",
    "tunis": "Africa/Tunis",
    "vadodara": "Asia/Kolkata",
    "varazdin": "Europe/Zagreb",
    "vila real": "Europe/Lisbon",
    "wladyslawowo": "Europe/Warsaw",
    "yokohama": "Asia/Tokyo",
}


# Legacy event names/locations that do not contain a mapped city or ISO-3 code.
LOCATION_TIME_ZONES = {
    "united states smash": "America/Los_Angeles",
    "united kingdom": "Europe/London",
    "england": "Europe/London",
    "qatar": "Asia/Qatar",
    "china smash": "Asia/Shanghai",
    "japan": "Asia/Tokyo",
}


SINGLE_COUNTRY_TIME_ZONES = {
    "ARG": "America/Argentina/Buenos_Aires",
    "AUT": "Europe/Vienna",
    "BEL": "Europe/Brussels",
    "BIH": "Europe/Sarajevo",
    "BRN": "Asia/Bahrain",
    "BUL": "Europe/Sofia",
    "CHN": "Asia/Shanghai",
    "COL": "America/Bogota",
    "CRO": "Europe/Zagreb",
    "CZE": "Europe/Prague",
    "DOM": "America/Santo_Domingo",
    "EGY": "Africa/Cairo",
    "ENG": "Europe/London",
    "FRA": "Europe/Paris",
    "GEO": "Asia/Tbilisi",
    "GER": "Europe/Berlin",
    "GUI": "Africa/Conakry",
    "HKG": "Asia/Hong_Kong",
    "HUN": "Europe/Budapest",
    "IND": "Asia/Kolkata",
    "ITA": "Europe/Rome",
    "JOR": "Asia/Amman",
    "JPN": "Asia/Tokyo",
    "KOR": "Asia/Seoul",
    "LAO": "Asia/Vientiane",
    "LBA": "Africa/Tripoli",
    "MAC": "Asia/Macau",
    "MNE": "Europe/Podgorica",
    "NZL": "Pacific/Auckland",
    "OMA": "Asia/Muscat",
    "PAR": "America/Asuncion",
    "PHI": "Asia/Manila",
    "POL": "Europe/Warsaw",
    "POR": "Europe/Lisbon",
    "QAT": "Asia/Qatar",
    "SEN": "Africa/Dakar",
    "SGP": "Asia/Singapore",
    "SLO": "Europe/Ljubljana",
    "SUD": "Africa/Khartoum",
    "SUI": "Europe/Zurich",
    "SVK": "Europe/Bratislava",
    "SWE": "Europe/Stockholm",
    "THA": "Asia/Bangkok",
    "TPE": "Asia/Taipei",
    "TUN": "Africa/Tunis",
    "TUR": "Europe/Istanbul",
    "UAE": "Asia/Dubai",
    "UZB": "Asia/Tashkent",
    "VEN": "America/Caracas",
}


MULTI_ZONE_COUNTRIES = {
    "AUS",
    "BRA",
    "CAN",
    "CHL",
    "COD",
    "IDN",
    "KAZ",
    "MEX",
    "RUS",
    "USA",
}


@dataclass(frozen=True)
class EventTimezoneInput:
    event_id: int
    name: str
    calendar_location: str | None
    event_location: str | None


@dataclass(frozen=True)
class TimezoneInference:
    time_zone: str | None
    source: str | None
    reason: str


def normalize_lookup_text(value: str | None) -> str:
    if not value:
        return ""
    ascii_text = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    cleaned = "".join(ch.lower() if ch.isalnum() else " " for ch in ascii_text)
    return " ".join(cleaned.split())


def contains_phrase(text: str, phrase: str) -> bool:
    padded_text = f" {text} "
    padded_phrase = f" {normalize_lookup_text(phrase)} "
    return padded_phrase in padded_text


def validate_time_zone(time_zone: str) -> str:
    try:
        ZoneInfo(time_zone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"invalid IANA time zone in mapping: {time_zone}") from exc
    return time_zone


def infer_time_zone(event: EventTimezoneInput) -> TimezoneInference:
    search_text = normalize_lookup_text(
        " ".join(part for part in [event.name, event.event_location, event.calendar_location] if part)
    )
    for city, time_zone in sorted(CITY_TIME_ZONES.items(), key=lambda item: len(item[0]), reverse=True):
        if contains_phrase(search_text, city):
            return TimezoneInference(validate_time_zone(time_zone), "city", f"matched city {city!r}")

    for phrase, time_zone in LOCATION_TIME_ZONES.items():
        if contains_phrase(search_text, phrase):
            return TimezoneInference(validate_time_zone(time_zone), "location", f"matched location {phrase!r}")

    country_code = normalize_lookup_text(event.event_location or event.calendar_location).upper()
    if country_code in SINGLE_COUNTRY_TIME_ZONES:
        time_zone = SINGLE_COUNTRY_TIME_ZONES[country_code]
        return TimezoneInference(validate_time_zone(time_zone), "country", f"matched country {country_code}")

    if country_code in MULTI_ZONE_COUNTRIES:
        return TimezoneInference(
            None,
            None,
            f"multi-zone country {country_code}; add a city mapping or pass --time-zone manually",
        )

    location_label = event.event_location or event.calendar_location or "<empty>"
    return TimezoneInference(None, None, f"no mapping for location {location_label!r}")


def load_event(conn: sqlite3.Connection, event_id: int) -> EventTimezoneInput | None:
    row = conn.execute(
        """
        SELECT
            COALESCE(e.name, ec.name) AS name,
            ec.location AS calendar_location,
            e.location AS event_location
        FROM events_calendar ec
        LEFT JOIN events e ON e.event_id = ec.event_id
        WHERE ec.event_id = ?
        LIMIT 1
        """,
        (event_id,),
    ).fetchone()
    if row is None:
        row = conn.execute(
            """
        SELECT e.name, NULL AS calendar_location, e.location AS event_location
        FROM events e
        WHERE e.event_id = ?
        LIMIT 1
            """,
            (event_id,),
        ).fetchone()
    if row is None:
        return None
    return EventTimezoneInput(
        event_id=event_id,
        name=row[0] or "",
        calendar_location=row[1],
        event_location=row[2],
    )


def apply_time_zone(conn: sqlite3.Connection, event_id: int, time_zone: str) -> int:
    cursor = conn.execute(
        """
        UPDATE events
        SET time_zone = ?
        WHERE event_id = ? AND lifecycle_status != 'completed'
        """,
        (time_zone, event_id),
    )
    return cursor.rowcount


def main() -> int:
    parser = argparse.ArgumentParser(description="Infer an event IANA time zone from calendar/event metadata.")
    parser.add_argument("--event-id", type=int, required=True)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--apply", action="store_true", help="write the inferred time zone to events.time_zone")
    parser.add_argument("--explain", action="store_true", help="print the match source and reason")
    args = parser.parse_args()

    if not args.db.exists():
        print(f"Database not found: {args.db}", file=sys.stderr)
        return 1

    conn = sqlite3.connect(args.db)
    try:
        event = load_event(conn, args.event_id)
        if event is None:
            print(f"event_id {args.event_id} not found in events_calendar or events", file=sys.stderr)
            return 1

        result = infer_time_zone(event)
        if result.time_zone is None:
            print(f"Could not infer time zone for event_id {args.event_id}: {result.reason}", file=sys.stderr)
            return 2

        if args.apply:
            changed = apply_time_zone(conn, args.event_id, result.time_zone)
            if changed == 0:
                conn.rollback()
                print(
                    f"Could not update events.time_zone for event_id {args.event_id}; "
                    "the events row may be missing or completed.",
                    file=sys.stderr,
                )
                return 1
            conn.commit()

        if args.explain:
            print(f"{result.time_zone}\t{result.source}\t{result.reason}")
        else:
            print(result.time_zone)
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
