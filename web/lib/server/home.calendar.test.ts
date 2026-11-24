// @ts-nocheck

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const originalCwd = process.cwd();
const schema = fs.readFileSync(path.resolve(originalCwd, '../scripts/db/schema.sql'), 'utf8');
const temporaryRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'ittf-home-calendar-'));
fs.mkdirSync(path.join(temporaryRoot, 'web'));
process.chdir(path.join(temporaryRoot, 'web'));

const { db } = require('./db.ts');
db.exec(schema);
const { getHomeCalendar, resolveHomeCalendarYears } = require('./home.ts');

test.after(() => {
  db.close();
  process.chdir(originalCwd);
  fs.rmSync(temporaryRoot, { recursive: true, force: true });
});

test('resolveHomeCalendarYears selects current and next year with graceful fallbacks', () => {
  assert.deepEqual(resolveHomeCalendarYears([2027, 2026], undefined, 2026), [2026, 2027]);
  assert.deepEqual(resolveHomeCalendarYears([2028, 2027, 2026, 2025], undefined, 2026), [2026, 2027]);
  assert.deepEqual(resolveHomeCalendarYears([2026], undefined, 2026), [2026]);
  assert.deepEqual(resolveHomeCalendarYears([2027], undefined, 2026), [2027]);
  assert.deepEqual(resolveHomeCalendarYears([2025, 2024], undefined, 2026), [2025]);
  assert.deepEqual(resolveHomeCalendarYears([], undefined, 2026), [2026]);
  assert.deepEqual(resolveHomeCalendarYears([2027, 2026], 2027, 2026), [2027]);
});

test('getHomeCalendar returns current and next year events ordered chronologically by default', () => {
  db.exec('BEGIN');
  try {
    const categoryInfo = db
      .prepare(
        `
          INSERT INTO event_categories (category_id, category_name, category_name_zh, sort_order, filtering_only)
          VALUES ('WTT_GRAND_SMASH', 'WTT Grand Smash', 'WTT 大满贯', 2, 0)
        `,
      )
      .run();
    const categoryId = Number(categoryInfo.lastInsertRowid);

    const insertCalendar = db.prepare(`
      INSERT INTO events_calendar (year, name, name_zh, event_category_id, date_range, start_date, end_date)
      VALUES (?, ?, ?, ?, ?, ?, ?)
    `);
    insertCalendar.run(2025, 'Past Smash 2025', '2025 大满贯', categoryId, '1-5 Mar', '2025-03-01', '2025-03-05');
    insertCalendar.run(2026, 'Late Smash 2026', '2026 晚大满贯', categoryId, '10-15 Nov', '2026-11-10', '2026-11-15');
    insertCalendar.run(2026, 'Early Smash 2026', '2026 早大满贯', categoryId, '5-10 Feb', '2026-02-05', '2026-02-10');
    insertCalendar.run(2027, 'Next Smash 2027', '2027 大满贯', categoryId, '20-25 Jan', '2027-01-20', '2027-01-25');
    insertCalendar.run(2028, 'Future Smash 2028', '2028 大满贯', categoryId, '1-6 Apr', '2028-04-01', '2028-04-06');

    const defaultResult = getHomeCalendar(undefined, 2026);
    assert.equal(defaultResult.year, 2026);
    assert.deepEqual(defaultResult.years, [2026, 2027]);
    assert.deepEqual(defaultResult.availableYears, [2028, 2027, 2026, 2025]);
    assert.deepEqual(
      defaultResult.events.map((event) => `${event.year}:${event.name}`),
      ['2026:Early Smash 2026', '2026:Late Smash 2026', '2027:Next Smash 2027'],
    );

    const singleYearResult = getHomeCalendar(2027, 2026);
    assert.equal(singleYearResult.year, 2027);
    assert.deepEqual(singleYearResult.years, [2027]);
    assert.deepEqual(
      singleYearResult.events.map((event) => `${event.year}:${event.name}`),
      ['2027:Next Smash 2027'],
    );

    const fallbackResult = getHomeCalendar(undefined, 2030);
    assert.equal(fallbackResult.year, 2028);
    assert.deepEqual(fallbackResult.years, [2028]);
    assert.deepEqual(
      fallbackResult.events.map((event) => `${event.year}:${event.name}`),
      ['2028:Future Smash 2028'],
    );
  } finally {
    db.exec('ROLLBACK');
  }
});
