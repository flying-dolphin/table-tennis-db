import { db } from '@/lib/server/db';
import { filterAvatarFile } from '@/lib/server/avatarManifest';

export type ExclusionReason = 'over_limit_8' | 'continental_limit' | 'youth_limit' | 'other';

export type PointsBreakdownItem = {
  breakdownId: number;
  eventId: number | null;
  eventName: string;
  eventNameZh: string | null;
  eventTypeCode: string | null;
  categoryNameZh: string | null;
  position: string | null;
  positionZh: string | null;
  points: number;
  expiresOn: string | null;
  sortOrder: number;
  isCounting: boolean;
  exclusionReason: ExclusionReason | null;
  isExpiringSoon: boolean;
};

export type PlayerPointsBreakdownResult = {
  player: {
    playerId: number;
    slug: string;
    name: string;
    nameZh: string | null;
    countryCode: string;
    avatarFile: string | null;
  };
  snapshot: {
    snapshotId: number;
    category: string;
    rankingWeek: string;
    rankingDate: string;
    rank: number;
    points: number;
  } | null;
  summary: {
    countingCount: number;
    countingPoints: number;
    nonCountingCount: number;
    totalEvents: number;
    expiringSoonCount: number;
    matchesTotal: boolean;
  };
  counting: PointsBreakdownItem[];
  nonCounting: PointsBreakdownItem[];
};

const EXPIRING_SOON_DAYS = 30;

const CATEGORY_ZH_FALLBACK: Record<string, string> = {
  OLY: '奥运会',
  WTTC: '世锦赛',
  WC: '世界杯',
  CF: '年终总决赛',
  GS: '大满贯',
  CS: '冠军赛',
  SCT: '球星挑战赛',
  CT: '挑战赛',
  FEE: '支线赛',
  CC: '洲际锦标赛',
  CCUP: '洲际杯',
  CG: '洲际运动会',
  RE: '地区锦标赛',
  MSG: '综合性运动会',
  U21CC: 'U21锦标赛',
  WYC: '世青赛',
  YOG: '青年奥运会',
  YGS: '青年大满贯',
  YSC: '青年球星挑战赛',
  YC: '青年挑战赛',
};

function parseIsoDateUtcMs(value: string | null): number | null {
  if (!value) return null;
  const match = value.trim().match(/^(\d{4})-(\d{2})-(\d{2})$/);
  if (!match) return null;
  return Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3]));
}

export function isExpiringWithinDays(
  expiresOn: string | null,
  referenceDate: string | null,
  days = EXPIRING_SOON_DAYS,
): boolean {
  const expMs = parseIsoDateUtcMs(expiresOn);
  const refMs = parseIsoDateUtcMs(referenceDate);
  if (expMs === null || refMs === null) return false;
  const diffDays = Math.floor((expMs - refMs) / 86_400_000);
  return diffDays >= 0 && diffDays <= days;
}

function normalizeExclusionReason(raw: string | null): ExclusionReason | null {
  if (
    raw === 'over_limit_8' ||
    raw === 'continental_limit' ||
    raw === 'youth_limit' ||
    raw === 'other'
  ) {
    return raw;
  }
  return raw ? 'other' : null;
}

export function getPlayerPointsBreakdown(
  slug: string,
  options?: { snapshotId?: number; category?: string },
): PlayerPointsBreakdownResult | null {
  const category = options?.category ?? 'women_singles';

  const player = db
    .prepare(
      `
        SELECT
          player_id AS playerId,
          slug,
          name,
          name_zh AS nameZh,
          country_code AS countryCode,
          REPLACE(REPLACE(avatar_file, 'data\\player_avatars\\', ''), 'data/player_avatars/', '') AS avatarFile
        FROM players
        WHERE slug = ?
        LIMIT 1
      `,
    )
    .get(slug) as
    | {
        playerId: number;
        slug: string;
        name: string;
        nameZh: string | null;
        countryCode: string;
        avatarFile: string | null;
      }
    | undefined;

  if (!player) {
    return null;
  }

  let snapshot:
    | {
        snapshotId: number;
        category: string;
        rankingWeek: string;
        rankingDate: string;
        rank: number;
        points: number;
      }
    | undefined;

  if (options?.snapshotId !== undefined && Number.isInteger(options.snapshotId)) {
    snapshot = db
      .prepare(
        `
          SELECT
            rs.snapshot_id AS snapshotId,
            rs.category,
            rs.ranking_week AS rankingWeek,
            rs.ranking_date AS rankingDate,
            re.rank,
            re.points
          FROM ranking_snapshots rs
          JOIN ranking_entries re
            ON re.snapshot_id = rs.snapshot_id
           AND re.player_id = ?
          WHERE rs.snapshot_id = ?
          LIMIT 1
        `,
      )
      .get(player.playerId, options.snapshotId) as typeof snapshot;
  } else {
    snapshot = db
      .prepare(
        `
          SELECT
            rs.snapshot_id AS snapshotId,
            rs.category,
            rs.ranking_week AS rankingWeek,
            rs.ranking_date AS rankingDate,
            re.rank,
            re.points
          FROM ranking_snapshots rs
          JOIN ranking_entries re
            ON re.snapshot_id = rs.snapshot_id
           AND re.player_id = ?
          WHERE rs.category = ?
          ORDER BY rs.ranking_date DESC, rs.snapshot_id DESC
          LIMIT 1
        `,
      )
      .get(player.playerId, category) as typeof snapshot;
  }

  const normalizedPlayer = {
    ...player,
    avatarFile: filterAvatarFile(player.avatarFile),
  };

  if (!snapshot) {
    return {
      player: normalizedPlayer,
      snapshot: null,
      summary: {
        countingCount: 0,
        countingPoints: 0,
        nonCountingCount: 0,
        totalEvents: 0,
        expiringSoonCount: 0,
        matchesTotal: true,
      },
      counting: [],
      nonCounting: [],
    };
  }

  const rawRows = db
    .prepare(
      `
        SELECT
          pb.breakdown_id AS breakdownId,
          pb.event_id AS eventId,
          pb.event_name AS eventName,
          COALESCE(NULLIF(TRIM(pb.event_name_zh), ''), e.name_zh) AS eventNameZh,
          pb.event_type_code AS eventTypeCode,
          pb.category_name_zh AS categoryNameZh,
          pb.position,
          pb.position_zh AS positionZh,
          pb.points,
          pb.expires_on AS expiresOn,
          pb.sort_order AS sortOrder,
          pb.is_counting AS isCounting,
          pb.exclusion_reason AS exclusionReason
        FROM points_breakdown pb
        LEFT JOIN events e ON e.event_id = pb.event_id
        WHERE pb.snapshot_id = ? AND pb.player_id = ?
        ORDER BY pb.sort_order ASC, pb.points DESC, pb.breakdown_id ASC
      `,
    )
    .all(snapshot.snapshotId, player.playerId) as Array<{
      breakdownId: number;
      eventId: number | null;
      eventName: string;
      eventNameZh: string | null;
      eventTypeCode: string | null;
      categoryNameZh: string | null;
      position: string | null;
      positionZh: string | null;
      points: number;
      expiresOn: string | null;
      sortOrder: number;
      isCounting: number;
      exclusionReason: string | null;
    }>;

  const items: PointsBreakdownItem[] = rawRows.map((row) => {
    const code = row.eventTypeCode?.trim().toUpperCase() ?? null;
    const isCounting = Number(row.isCounting) === 1;
    return {
      breakdownId: row.breakdownId,
      eventId: row.eventId ?? null,
      eventName: row.eventName,
      eventNameZh: row.eventNameZh?.trim() || null,
      eventTypeCode: code,
      categoryNameZh: row.categoryNameZh?.trim() || (code ? CATEGORY_ZH_FALLBACK[code] ?? null : null),
      position: row.position?.trim() || null,
      positionZh: row.positionZh?.trim() || null,
      points: Number(row.points) || 0,
      expiresOn: row.expiresOn?.trim() || null,
      sortOrder: Number(row.sortOrder) || 0,
      isCounting,
      exclusionReason: isCounting ? null : normalizeExclusionReason(row.exclusionReason),
      isExpiringSoon: isExpiringWithinDays(row.expiresOn, snapshot.rankingDate),
    };
  });

  const counting = items
    .filter((item) => item.isCounting)
    .sort((a, b) => {
      const aZpp = (a.position ?? '').toUpperCase() === 'ZPP' ? 1 : 0;
      const bZpp = (b.position ?? '').toUpperCase() === 'ZPP' ? 1 : 0;
      if (aZpp !== bZpp) return aZpp - bZpp;
      if (b.points !== a.points) return b.points - a.points;
      return a.sortOrder - b.sortOrder;
    });

  const nonCounting = items
    .filter((item) => !item.isCounting)
    .sort((a, b) => {
      if (b.points !== a.points) return b.points - a.points;
      return a.sortOrder - b.sortOrder;
    });

  const countingPoints = counting.reduce((acc, item) => acc + item.points, 0);
  const expiringSoonCount = counting.filter((item) => item.isExpiringSoon).length;

  return {
    player: normalizedPlayer,
    snapshot,
    summary: {
      countingCount: counting.length,
      countingPoints,
      nonCountingCount: nonCounting.length,
      totalEvents: items.length,
      expiringSoonCount,
      matchesTotal: countingPoints === snapshot.points,
    },
    counting,
    nonCounting,
  };
}
