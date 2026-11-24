import { db } from '@/lib/server/db';
import { filterAvatarFile } from '@/lib/server/avatarManifest';

function getBeijingCurrentYear(now: Date = new Date()): number {
  const parts = new Intl.DateTimeFormat('en-US', {
    timeZone: 'Asia/Shanghai',
    year: 'numeric',
  }).formatToParts(now);
  const yearPart = parts.find((part) => part.type === 'year')?.value;
  const parsed = yearPart ? Number(yearPart) : NaN;
  return Number.isFinite(parsed) ? parsed : now.getFullYear();
}

export function resolveHomeCalendarYears(
  availableYears: number[],
  requestedYear?: number,
  currentYear: number = getBeijingCurrentYear(),
): number[] {
  if (requestedYear !== undefined) {
    return [requestedYear];
  }

  const targetYears = [currentYear, currentYear + 1].filter((item) => availableYears.includes(item));
  if (targetYears.length > 0) {
    return targetYears;
  }

  if (availableYears.length > 0) {
    return [availableYears[0]];
  }

  return [currentYear];
}

export function getHomeCalendar(year?: number, currentYear?: number) {
  const availableYearRows = db
    .prepare('SELECT DISTINCT year FROM events_calendar ORDER BY year DESC')
    .all() as Array<{ year: number }>;
  const availableYears = availableYearRows.map((item) => item.year);
  const resolvedYears = resolveHomeCalendarYears(availableYears, year, currentYear);
  const placeholders = resolvedYears.map(() => '?').join(', ');

  const events = db
    .prepare(
      `
        SELECT
          ec.calendar_id AS calendarId,
          ec.year,
          ec.name,
          ec.name_zh AS nameZh,
          ec.date_range AS dateRange,
          ec.date_range_zh AS dateRangeZh,
          ec.start_date AS startDate,
          ec.end_date AS endDate,
          ec.location,
          ec.location_zh AS locationZh,
          ec.status,
          ec.href,
          ec.event_id AS eventId,
          cat.category_id AS categoryCode,
          cat.category_name_zh AS categoryNameZh,
          cat.sort_order AS sortOrder
        FROM events_calendar ec
        LEFT JOIN event_categories cat ON cat.id = ec.event_category_id
        WHERE ec.year IN (${placeholders})
          AND (cat.filtering_only IS NULL OR cat.filtering_only = 0)
          AND cat.sort_order BETWEEN 1 AND 14
          AND (
            cat.category_id NOT LIKE 'CONTINENTAL%'
            OR ec.name LIKE '%Asian%'
            OR ec.name_zh LIKE '%亚洲%'
          )
        ORDER BY ec.year ASC, COALESCE(ec.start_date, ''), ec.date_range, ec.name
      `,
    )
    .all(...resolvedYears);

  return {
    year: resolvedYears[0],
    years: resolvedYears,
    availableYears,
    events,
  };
}

export function getHomeRankings(limit = 10, category = 'women_singles') {
  const snapshot = db
    .prepare(
      `
        SELECT snapshot_id AS snapshotId, ranking_week AS rankingWeek, ranking_date AS rankingDate
        FROM ranking_snapshots
        WHERE category = ?
        ORDER BY ranking_date DESC, snapshot_id DESC
        LIMIT 1
      `,
    )
    .get(category) as
    | {
        snapshotId: number;
        rankingWeek: string;
        rankingDate: string;
      }
    | undefined;

  if (!snapshot) {
    return {
      category,
      snapshot: null,
      players: [],
    };
  }

  const players = db
    .prepare(
      `
        SELECT
          re.rank,
          re.points,
          re.rank_change AS rankChange,
          p.player_id AS playerId,
          p.slug,
          p.name,
          p.name_zh AS nameZh,
          p.country,
          p.country_code AS countryCode,
          REPLACE(REPLACE(p.avatar_file, 'data\\player_avatars\\', ''), 'data/player_avatars/', '') AS avatarFile,
          p.avatar_url AS avatarUrl
        FROM ranking_entries re
        JOIN players p ON p.player_id = re.player_id
        WHERE re.snapshot_id = ?
        ORDER BY re.rank
        LIMIT ?
      `,
    )
    .all(snapshot.snapshotId, limit) as Array<{ avatarFile: string | null; [key: string]: unknown }>;

  return {
    category,
    snapshot,
    players: players.map((player) => ({
      ...player,
      avatarFile: filterAvatarFile(player.avatarFile),
    })),
  };
}
