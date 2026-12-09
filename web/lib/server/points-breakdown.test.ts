// @ts-nocheck

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const originalCwd = process.cwd();
const schema = fs.readFileSync(path.resolve(originalCwd, '../scripts/db/schema.sql'), 'utf8');
const temporaryRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'ittf-points-breakdown-'));
fs.mkdirSync(path.join(temporaryRoot, 'web'));
process.chdir(path.join(temporaryRoot, 'web'));

const { db } = require('./db.ts');
db.exec(schema);
const {
  getPlayerPointsBreakdown,
  isExpiringWithinDays,
} = require('./points-breakdown.ts');

test.after(() => {
  db.close();
  process.chdir(originalCwd);
  fs.rmSync(temporaryRoot, { recursive: true, force: true });
});

test('isExpiringWithinDays detects dates within 30 days of ranking date', () => {
  assert.equal(isExpiringWithinDays('2026-12-14', '2026-12-07', 30), true);
  assert.equal(isExpiringWithinDays('2027-01-06', '2026-12-07', 30), true);
  assert.equal(isExpiringWithinDays('2027-01-07', '2026-12-07', 30), false);
  assert.equal(isExpiringWithinDays('2026-12-06', '2026-12-07', 30), false);
  assert.equal(isExpiringWithinDays(null, '2026-12-07', 30), false);
});

test('getPlayerPointsBreakdown returns counting and non-counting items with summary', () => {
  db.exec('BEGIN');
  try {
    db.prepare(
      `INSERT INTO players (player_id, name, name_zh, slug, country_code)
       VALUES (121411, 'WANG Manyu', '王曼昱', 'wang-manyu', 'CHN')`,
    ).run();

    db.prepare(
      `INSERT INTO events (event_id, year, name, name_zh)
       VALUES (3249, 2026, 'China Smash 2026', '2026年中国大满贯赛'),
              (3112, 2025, 'WTT Finals Hong Kong 2025', '2025年WTT总决赛香港站'),
              (3471, 2026, 'ITTF-ATTU Asian Cup Haikou 2026', '2026年海口亚洲杯')`,
    ).run();

    const snapId = Number(
      db
        .prepare(
          `INSERT INTO ranking_snapshots (category, ranking_week, ranking_date, total_players)
           VALUES ('women_singles', 'Week 50, 2026', '2026-12-07', 1)`,
        )
        .run().lastInsertRowid,
    );

    db.prepare(
      `INSERT INTO ranking_entries (snapshot_id, player_id, rank, points, rank_change)
       VALUES (?, 121411, 1, 3500, 0)`,
    ).run(snapId);

    const insertBd = db.prepare(
      `INSERT INTO points_breakdown
       (snapshot_id, player_id, event_id, event_name, event_name_zh, event_type_code, category_name_zh,
        position, position_zh, points, expires_on, sort_order, is_counting, exclusion_reason)
       VALUES (?, 121411, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`,
    );
    insertBd.run(snapId, 3249, 'China Smash 2026', null, 'GS', '大满贯', 'W', '冠军', 2000, '2027-10-18', 1, 1, null);
    insertBd.run(snapId, 3112, 'WTT Finals Hong Kong 2025', '2025年WTT总决赛香港站', 'CF', '年终总决赛', 'W', '冠军', 1500, '2026-12-14', 2, 1, null);
    insertBd.run(snapId, 3471, 'ITTF-ATTU Asian Cup Haikou 2026', '2026年海口亚洲杯', 'CCUP', '洲际杯', 'F', '决赛', 350, '2027-02-15', 3, 0, 'continental_limit');
    insertBd.run(snapId, null, 'WTT Feeder Berlin 2026', '2026年WTT支线赛柏林站', 'FEE', '支线赛', 'ZPP', '强制赋零', 0, '2027-08-30', 4, 1, null);

    const result = getPlayerPointsBreakdown('wang-manyu');
    assert.ok(result);
    assert.equal(result.player.nameZh, '王曼昱');
    assert.equal(result.snapshot.rank, 1);
    assert.equal(result.snapshot.points, 3500);

    assert.equal(result.summary.countingCount, 3);
    assert.equal(result.summary.countingPoints, 3500);
    assert.equal(result.summary.nonCountingCount, 1);
    assert.equal(result.summary.totalEvents, 4);
    assert.equal(result.summary.expiringSoonCount, 1);
    assert.equal(result.summary.matchesTotal, true);

    // Event name zh falls back to events.name_zh when breakdown event_name_zh is null
    assert.equal(result.counting[0].eventId, 3249);
    assert.equal(result.counting[0].eventNameZh, '2026年中国大满贯赛');
    assert.equal(result.counting[1].isExpiringSoon, true);
    // ZPP placed at end of counting list
    assert.equal(result.counting[2].position, 'ZPP');

    // Non-counting item preserves reason
    assert.equal(result.nonCounting.length, 1);
    assert.equal(result.nonCounting[0].exclusionReason, 'continental_limit');
    assert.equal(result.nonCounting[0].isCounting, false);

    // Missing player returns null
    assert.equal(getPlayerPointsBreakdown('unknown-player'), null);
  } finally {
    db.exec('ROLLBACK');
  }
});
