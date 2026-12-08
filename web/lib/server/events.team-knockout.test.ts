// @ts-nocheck

const test = require('node:test');
const assert = require('node:assert/strict');

const { getEventDetail, getScheduleMatchDetail } = require('./events.ts');
const {
  buildTeamBracketRounds,
  buildTeamRoundFeeders,
  orderTeamRoundsByFeeders,
} = require('../team-knockout-bracket.ts');

test('Asian Games team byes complete the bracket without creating schedule matches', () => {
  const { db } = require('./db.ts');
  db.exec('BEGIN');
  try {
    for (const [code, byePositions] of [['WT', [1, 4, 5, 8]], ['MT', [1, 8]]]) {
      const eventId = code === 'WT' ? 966661 : 966662;
      db.prepare("INSERT INTO events(event_id,year,name,lifecycle_status,time_zone) VALUES (?,2026,'Team bye fixture','in_progress','Asia/Tokyo')").run(eventId);
      for (let position = 1; position <= 8; position++) {
        const external = `${code}.8FNL.${String(position).padStart(4, '0')}0000`;
        const bye = byePositions.includes(position);
        const a = `A${position}`;
        const b = bye ? 'BYE' : `B${position}`;
        db.prepare(`INSERT INTO current_event_brackets(event_id,sub_event_type_code,external_unit_code,
          stage_code,round_code,round_order,bracket_position,side_a_team_code,side_b_team_code,winner_side,status)
          VALUES (?, ?, ?, 'MAIN_DRAW','R16',40,?,?,?,'A','completed')`).run(eventId, code, external, position, a, b);
        if (!bye) {
          const id = db.prepare(`INSERT INTO current_event_team_ties(event_id,sub_event_type_code,external_match_code,
            stage_code,round_code,status,match_score,winner_side,winner_team_code,scheduled_local_at)
            VALUES (?,?,?,'MAIN_DRAW','R16','completed','3-0','A',?,'2026-09-22T10:00:00')`).run(eventId, code, external, a).lastInsertRowid;
          for (const [side, team] of [[1, a], [2, b]]) {
            db.prepare('INSERT INTO current_event_team_tie_sides(current_team_tie_id,side_no,team_code) VALUES (?,?,?)').run(id, side, team);
          }
        }
      }
      const detail = getEventDetail(eventId, code);
      const round = detail.teamKnockoutView.rounds.find((r) => r.code === 'R16');
      assert.equal(round.ties.length, 8);
      const byes = round.ties.filter((t) => t.teamA.code === 'BYE' || t.teamB.code === 'BYE');
      assert.equal(byes.length, byePositions.length);
      assert.ok(byes.every((t) => t.scheduleMatchId === null && t.winnerCode));
      const teams = new Set(round.ties.flatMap((t) => [t.teamA.code, t.teamB.code]).filter((c) => c !== 'BYE'));
      assert.equal(teams.size, code === 'WT' ? 12 : 14);
      assert.equal(db.prepare('SELECT count(*) n FROM current_event_team_ties WHERE event_id=?').get(eventId).n, 8 - byePositions.length);
    }
  } finally {
    db.exec('ROLLBACK');
  }
});

function normalizeTeamRoundCode(code) {
  const rawCode = code.includes(':') ? code.slice(code.lastIndexOf(':') + 1) : code;
  const aliases = {
    F: 'Final',
    FNL: 'Final',
    'FNL-': 'Final',
    Final: 'Final',
    SF: 'SemiFinal',
    SFNL: 'SemiFinal',
    SemiFinal: 'SemiFinal',
    QF: 'QuarterFinal',
    QFNL: 'QuarterFinal',
    QuarterFinal: 'QuarterFinal',
    '8FNL': 'R16',
    R16: 'R16',
    R32: 'R32',
    R64: 'R64',
    R128: 'R128',
  };
  return aliases[rawCode] ?? rawCode;
}

function teamRoundGroupKey(code) {
  return code.includes(':') ? code.slice(0, code.lastIndexOf(':')) : 'main';
}

function buildBracketGroups(eventId, subEventCode) {
  const detail = getEventDetail(eventId, subEventCode);
  assert.ok(detail?.teamKnockoutView, `expected team knockout view for ${eventId}/${subEventCode}`);

  const groups = new Map();
  for (const round of detail.teamKnockoutView.rounds) {
    const key = teamRoundGroupKey(round.code);
    const current = groups.get(key) ?? [];
    current.push({
      ...round,
      code: normalizeTeamRoundCode(round.code),
    });
    groups.set(key, current);
  }

  return Array.from(groups.entries()).map(([key, rounds]) => ({
    key,
    bracketRounds: buildTeamBracketRounds(orderTeamRoundsByFeeders(rounds.sort((left, right) => left.order - right.order))),
  }));
}

function assertMatchedFeedersOnly(bracketRounds, label) {
  for (let roundIndex = 0; roundIndex < bracketRounds.length - 1; roundIndex += 1) {
    const currentRound = bracketRounds[roundIndex];
    const nextRound = bracketRounds[roundIndex + 1];
    const feedersByNode = buildTeamRoundFeeders(currentRound, nextRound);
    const used = new Set();

    feedersByNode.forEach((feeders, nodeIndex) => {
      const nextNode = nextRound.nodes[nodeIndex];
      feeders.forEach((feeder) => {
        const prevNode = currentRound.nodes[feeder.nodeIndex];
        assert.ok(prevNode, `${label} missing feeder node`);
        assert.equal(
          prevNode.tie.winnerCode,
          feeder.sideNo === 1 ? nextNode.teamA.code : nextNode.teamB.code,
          `${label} feeder winner must match target side`,
        );
        const dedupeKey = `${roundIndex}:${feeder.nodeIndex}`;
        assert.ok(!used.has(dedupeKey), `${label} feeder should not connect to multiple next-round ties`);
        used.add(dedupeKey);
      });
    });
  }
}

test('event 893 main draw keeps valid feeder links', () => {
  for (const subEventCode of ['WT', 'MT']) {
    const groups = buildBracketGroups(893, subEventCode);
    const mainGroup = groups.find((group) => group.key === 'main');
    assert.ok(mainGroup, `expected main group for 893/${subEventCode}`);
    assert.deepEqual(
      mainGroup.bracketRounds.map((round) => round.nodes.length),
      [4, 2, 1],
      `893/${subEventCode} should stay a standard knockout tree`,
    );
    assertMatchedFeedersOnly(mainGroup.bracketRounds, `893/${subEventCode}`);
  }
});

test('event 896 main draw uses real nodes and only matched feeder links', () => {
  for (const subEventCode of ['WT', 'MT']) {
    const groups = buildBracketGroups(896, subEventCode).filter((group) => group.key.startsWith('main'));
    assert.ok(groups.length > 0, `expected main groups for 896/${subEventCode}`);
    for (const group of groups) {
      assertMatchedFeedersOnly(group.bracketRounds, `896/${subEventCode}/${group.key}`);
    }
  }

  const wtGroups = buildBracketGroups(896, 'WT');
  const mainDivisionOne = wtGroups.find((group) => group.key === 'main-division-1');
  assert.ok(mainDivisionOne, 'expected WT main division 1 group');
  assert.deepEqual(
    mainDivisionOne.bracketRounds.map((round) => round.nodes.length),
    [4, 3, 2, 1],
    '896/WT main division 1 should render the special unified Korea branch without placeholder nodes',
  );
  assert.deepEqual(
    mainDivisionOne.bracketRounds[2].nodes.map((node) => `${node.tie.teamA.code}-${node.tie.teamB.code}`),
    ['CHN-HKG', 'KOR/PRK-JPN'],
    '896/WT main division 1 semifinals should display the unified Korea branch',
  );
  const quarterToSemiFeeders = buildTeamRoundFeeders(
    mainDivisionOne.bracketRounds[1],
    mainDivisionOne.bracketRounds[2],
  );
  assert.deepEqual(
    quarterToSemiFeeders[1],
    [{ sideNo: 2, nodeIndex: 2 }],
    '896/WT UKR-JPN quarterfinal should feed the unified Korea semifinal branch',
  );
});

test('event 896 SGP-UKR historical tie detail merges the LIN Ye rubber into a 5-match tie', () => {
  const detail = getScheduleMatchDetail(-2921);
  assert.ok(detail, 'expected merged historical schedule match detail');
  assert.equal(detail.match.matchScore, '2-3');
  assert.equal(detail.rubbers.length, 5);
  assert.deepEqual(
    detail.sides.map((side) => side.teamCode),
    ['SGP', 'UKR'],
    'historical player country normalization should merge CAN into SGP for this tie',
  );
  assert.ok(
    detail.rubbers.some((rubber) => rubber.sides.some((side) => side.players.some((player) => player.name === 'LIN Ye'))),
    'merged tie should include the LIN Ye rubber',
  );
});

test('event 896 WT can display the unified KOR/PRK semifinal branch', () => {
  const groups = buildBracketGroups(896, 'WT');
  const mainDivisionOne = groups.find((group) => group.key === 'main-division-1');
  assert.ok(mainDivisionOne, 'expected WT main division 1 group');
  assert.deepEqual(
    mainDivisionOne.bracketRounds.map((round) => round.nodes.length),
    [4, 3, 2, 1],
    '896/WT main division 1 should collapse the special unified Korea branch into a 2-semifinal display',
  );
  assert.deepEqual(
    mainDivisionOne.bracketRounds[2].nodes.map((node) => `${node.tie.teamA.code}-${node.tie.teamB.code}`),
    ['CHN-HKG', 'KOR/PRK-JPN'],
    '896/WT semifinal display should use a unified KOR/PRK branch',
  );
});

test('event 896 WT uses dual bronze podium without a fake bronze tie', () => {
  const detail = getEventDetail(896, 'WT');
  assert.ok(detail?.teamKnockoutView, 'expected team knockout view');
  assert.equal(detail.teamKnockoutView.bronzeTie, null, '896/WT should not fabricate a bronze medal match');
  assert.equal(detail.teamKnockoutView.podium.thirdPlace?.teamCode, 'KOR/PRK');
  assert.equal(detail.teamKnockoutView.podium.thirdPlaceSecond?.teamCode, 'HKG');
});

test('event 896 WT unified KOR/PRK branch exposes an aggregate schedule detail page', () => {
  const detail = getScheduleMatchDetail('override:896:WT:KOR-PRK-JPN');
  assert.ok(detail, 'expected aggregate schedule match detail');
  assert.equal(detail.match.scheduleMatchId, 'override:896:WT:KOR-PRK-JPN');
  assert.equal(detail.match.matchScore, '0-3');
  assert.equal(detail.sides[0]?.teamCode, 'KOR/PRK');
  assert.equal(detail.sides[1]?.teamCode, 'JPN');
  assert.equal(detail.rubbers.length, 3);
  assert.ok(
    detail.rubbers.some((rubber) => rubber.sides.some((side) => side.players.some((player) => player.countryCode === 'PRK'))),
    'aggregate detail should retain original PRK players from the source ties',
  );
});

test('match detail route supports historical team ties', () => {
  const { getMatchDetail } = require('./events.ts');
  const detail = getMatchDetail('tie:-2921');

  assert.ok(detail, 'expected team tie detail from match route');
  assert.equal(detail.kind, 'tie');
  assert.equal(detail.match.scheduleMatchId, -2921);
  assert.equal(detail.match.matchScore, '2-3');
  assert.equal(detail.rubbers.length, 5);
});

test('mixed team world cup with pending bronze does not assign tied 3rd and renders placement groups & completed standings', () => {
  const { db } = require('./db.ts');
  const eventId = 966701;
  db.exec('BEGIN');
  try {
    db.prepare(`
      INSERT INTO events(event_id, year, name, category_code, lifecycle_status, time_zone)
      VALUES (?, 2026, 'ITTF Mixed Team World Cup Test 2026', 'ITTF_MIXED_TEAM_WORLD_CUP', 'in_progress', 'Asia/Shanghai')
    `).run(eventId);

    const insertBracket = db.prepare(`
      INSERT INTO current_event_brackets(
        event_id, sub_event_type_code, draw_code, bracket_code, stage_code, round_code,
        round_order, bracket_position, external_unit_code, side_a_team_code, side_b_team_code,
        match_score, winner_side, status
      ) VALUES (?, 'XT', 'MAIN', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    `);

    insertBracket.run(eventId, 'SFNL', 'MAIN_DRAW', 'SF', 60, 1, 'TTEXTEAM--------------SFNL00010000', 'CHN', 'GER', '8-1', 'A', 'completed');
    insertBracket.run(eventId, 'SFNL', 'MAIN_DRAW', 'SF', 60, 2, 'TTEXTEAM--------------SFNL00020000', 'KOR', 'JPN', '6-8', 'B', 'completed');
    insertBracket.run(eventId, 'FNL-', 'MAIN_DRAW', 'F', 80, 1, 'TTEXTEAM--------------FNL-00010000', 'CHN', 'JPN', null, null, 'scheduled');
    insertBracket.run(eventId, '34--', 'MAIN_DRAW', 'BR', 75, 1, 'TTEXTEAM--------------34--00010000', 'GER', 'KOR', null, null, 'scheduled');
    insertBracket.run(eventId, '58--', 'POSITION_DRAW', 'P5_8', 97, 1, 'TTEXTEAM--------------58--00010000', 'FRA', 'TPE', '8-2', 'A', 'completed');
    insertBracket.run(eventId, '58--', 'POSITION_DRAW', 'P5_8', 97, 2, 'TTEXTEAM--------------58--00020000', 'HKG', 'RUS', '6-8', 'B', 'completed');
    insertBracket.run(eventId, '56--', 'POSITION_DRAW', 'P5_6', 99, 1, 'TTEXTEAM--------------56--00010000', 'FRA', 'RUS', null, null, 'scheduled');
    insertBracket.run(eventId, '78--', 'POSITION_DRAW', 'P7_8', 99, 1, 'TTEXTEAM--------------78--00010000', 'TPE', 'HKG', null, null, 'scheduled');
    insertBracket.run(eventId, '1316', 'POSITION_DRAW', 'P13_16', 97, 1, 'TTEXTEAM--------------131600010000', 'IND', 'POL', '8-7', 'A', 'completed');
    insertBracket.run(eventId, '1316', 'POSITION_DRAW', 'P13_16', 97, 2, 'TTEXTEAM--------------131600020000', 'SWE', 'USA', '8-2', 'A', 'completed');
    insertBracket.run(eventId, '1314', 'POSITION_DRAW', 'P13_14', 99, 1, 'TTEXTEAM--------------131400010000', 'IND', 'SWE', null, null, 'scheduled');
    insertBracket.run(eventId, '1516', 'POSITION_DRAW', 'P15_16', 99, 1, 'TTEXTEAM--------------151600010000', 'POL', 'USA', '3-8', 'B', 'completed');

    const detail = getEventDetail(eventId, 'XT');
    const view = detail.teamKnockoutView;
    assert.ok(view, 'expected teamKnockoutView');
    assert.equal(view.hasBronzeMatch, true);
    assert.ok(view.bronzeTie, 'expected scheduled bronze tie');
    assert.equal(view.bronzeTie.teamA.code, 'GER');
    assert.equal(view.bronzeTie.teamB.code, 'KOR');
    assert.equal(view.podium.thirdPlace, null, 'pending bronze match must not emit tied 3rd');
    assert.equal(view.podium.thirdPlaceSecond, null);

    // Only completed 15-16 decider should appear in finalStandings right now
    assert.deepEqual(
      view.finalStandings.map((s) => [s.rank, s.teamCode]),
      [[15, 'USA'], [16, 'POL']],
    );

    const roundCodes = view.rounds.map((r) => r.code);
    assert.ok(roundCodes.includes('position-5-8:P5_8'));
    assert.ok(roundCodes.includes('position-5-8:P5_6'));
    assert.ok(roundCodes.includes('position-5-8:P7_8'));
    assert.ok(roundCodes.includes('position-13-16:P13_16'));
    assert.ok(roundCodes.includes('position-13-16:P15_16'));

    // Once bronze finishes, 3rd and 4th should be assigned cleanly (no dual bronze)
    db.prepare(`
      UPDATE current_event_brackets
      SET match_score = '5-8', winner_side = 'B', status = 'completed'
      WHERE event_id = ? AND external_unit_code = 'TTEXTEAM--------------34--00010000'
    `).run(eventId);
    const afterBronze = getEventDetail(eventId, 'XT').teamKnockoutView;
    assert.deepEqual(
      afterBronze.finalStandings.map((s) => [s.rank, s.teamCode]),
      [[3, 'KOR'], [4, 'GER'], [15, 'USA'], [16, 'POL']],
    );
    assert.equal(afterBronze.podium.thirdPlace?.teamCode, 'KOR');
    assert.equal(afterBronze.podium.thirdPlaceSecond, null);
  } finally {
    db.exec('ROLLBACK');
  }
});

test('bronze-format event without synced bronze tie still suppresses tied 3rd, while WTTC keeps tied 3rd', () => {
  const { db } = require('./db.ts');
  db.exec('BEGIN');
  try {
    for (const [eventId, categoryCode, name, expectDualThird] of [
      [966702, 'ITTF_MIXED_TEAM_WORLD_CUP', 'ITTF Mixed Team World Cup Pending Sync', false],
      [966703, 'ITTF_WTTC', 'ITTF World Team Championships Test', true],
    ]) {
      db.prepare(`
        INSERT INTO events(event_id, year, name, category_code, lifecycle_status, time_zone)
        VALUES (?, 2026, ?, ?, 'in_progress', 'Asia/Shanghai')
      `).run(eventId, name, categoryCode);

      const insertBracket = db.prepare(`
        INSERT INTO current_event_brackets(
          event_id, sub_event_type_code, draw_code, bracket_code, stage_code, round_code,
          round_order, bracket_position, external_unit_code, side_a_team_code, side_b_team_code,
          match_score, winner_side, status
        ) VALUES (?, 'XT', 'MAIN', ?, 'MAIN_DRAW', ?, ?, ?, ?, ?, ?, ?, ?, ?)
      `);
      insertBracket.run(eventId, 'SFNL', 'SF', 60, 1, 'TTEXTEAM--------------SFNL00010000', 'CHN', 'GER', '8-1', 'A', 'completed');
      insertBracket.run(eventId, 'SFNL', 'SF', 60, 2, 'TTEXTEAM--------------SFNL00020000', 'KOR', 'JPN', '6-8', 'B', 'completed');
      insertBracket.run(eventId, 'FNL-', 'F', 80, 1, 'TTEXTEAM--------------FNL-00010000', 'CHN', 'JPN', null, null, 'scheduled');

      const view = getEventDetail(eventId, 'XT').teamKnockoutView;
      assert.equal(view.hasBronzeMatch, !expectDualThird);
      if (expectDualThird) {
        assert.deepEqual(view.finalStandings.map((s) => [s.rank, s.teamCode]), [[3, 'GER'], [3, 'KOR']]);
        assert.equal(view.podium.thirdPlace?.teamCode, 'GER');
        assert.equal(view.podium.thirdPlaceSecond?.teamCode, 'KOR');
      } else {
        assert.deepEqual(view.finalStandings, []);
        assert.equal(view.podium.thirdPlace, null);
        assert.equal(view.podium.thirdPlaceSecond, null);
      }
    }
  } finally {
    db.exec('ROLLBACK');
  }
});

test('legacy UNKNOWN round_code ties still resolve bronze and placement rounds from external_match_code', () => {
  const { db } = require('./db.ts');
  const eventId = 966704;
  db.exec('BEGIN');
  try {
    db.prepare(`
      INSERT INTO events(event_id, year, name, category_code, lifecycle_status, time_zone)
      VALUES (?, 2026, 'Legacy Unknown Round Fallback Test', 'ITTF_MIXED_TEAM_WORLD_CUP', 'in_progress', 'Asia/Shanghai')
    `).run(eventId);

    for (const [code, teamA, teamB] of [
      ['TTEXTEAM--------------34--00010000', 'GER', 'KOR'],
      ['TTEXTEAM--------------58--00010000', 'FRA', 'TPE'],
    ]) {
      const id = db.prepare(`
        INSERT INTO current_event_team_ties(
          event_id, sub_event_type_code, stage_code, round_code, external_match_code, status
        ) VALUES (?, 'XT', 'UNKNOWN', 'UNKNOWN', ?, 'scheduled')
      `).run(eventId, code).lastInsertRowid;
      db.prepare('INSERT INTO current_event_team_tie_sides(current_team_tie_id, side_no, team_code) VALUES (?, 1, ?)').run(id, teamA);
      db.prepare('INSERT INTO current_event_team_tie_sides(current_team_tie_id, side_no, team_code) VALUES (?, 2, ?)').run(id, teamB);
    }

    const view = getEventDetail(eventId, 'XT').teamKnockoutView;
    assert.ok(view?.bronzeTie, '34-- should resolve to bronzeTie even when stored as UNKNOWN');
    assert.equal(view.bronzeTie.teamA.code, 'GER');
    assert.ok(view.rounds.some((r) => r.code === 'position-5-8:P5_8'), '58-- should resolve to position-5-8:P5_8');
  } finally {
    db.exec('ROLLBACK');
  }
});

test('completed placement ties derive winnerCode from winner_side/status even when winner_team_code or sides are missing, while live ties wait', () => {
  const { db } = require('./db.ts');
  const eventId = 966705;
  db.exec('BEGIN');
  try {
    db.prepare(`
      INSERT INTO events(event_id, year, name, category_code, lifecycle_status, time_zone)
      VALUES (?, 2026, 'Placement Winner Derivation Test', 'ITTF_MIXED_TEAM_WORLD_CUP', 'in_progress', 'Asia/Shanghai')
    `).run(eventId);

    const insertBracket = db.prepare(`
      INSERT INTO current_event_brackets(
        event_id, sub_event_type_code, draw_code, bracket_code, stage_code, round_code,
        round_order, bracket_position, external_unit_code, side_a_team_code, side_b_team_code,
        match_score, winner_side, status
      ) VALUES (?, 'XT', 'MAIN', ?, 'POSITION_DRAW', ?, 99, 1, ?, ?, ?, NULL, NULL, 'scheduled')
    `);
    insertBracket.run(eventId, '1112', 'P11_12', 'TTEXTEAM--------------111200010000', 'GBR', 'ROU');
    insertBracket.run(eventId, '1314', 'P13_14', 'TTEXTEAM--------------131400010000', 'IND', 'SWE');
    insertBracket.run(eventId, '910-', 'P9_10', 'TTEXTEAM--------------910-00010000', 'SVK', 'CRO');

    // 11-12: completed with winner_side='B' but winner_team_code=NULL and NULL sides
    const tie1112 = db.prepare(`
      INSERT INTO current_event_team_ties(
        event_id, sub_event_type_code, stage_code, round_code, external_match_code,
        status, match_score, winner_side, winner_team_code
      ) VALUES (?, 'XT', 'POSITION_DRAW', 'P11_12', 'TTEXTEAM--------------111200010000',
        'completed', '5-8', 'B', NULL)
    `).run(eventId).lastInsertRowid;
    db.prepare('INSERT INTO current_event_team_tie_sides(current_team_tie_id, side_no, team_code) VALUES (?, 1, NULL), (?, 2, NULL)').run(tie1112, tie1112);

    // 13-14: completed with no sides rows at all, no winner_side, only status='completed' + match_score='8-4'
    db.prepare(`
      INSERT INTO current_event_team_ties(
        event_id, sub_event_type_code, stage_code, round_code, external_match_code,
        status, match_score, winner_side, winner_team_code
      ) VALUES (?, 'XT', 'POSITION_DRAW', 'P13_14', 'TTEXTEAM--------------131400010000',
        'completed', '8-4', NULL, NULL)
    `).run(eventId);

    // 9-10: still live (no winner yet) -> must NOT enter finalStandings prematurely
    const tie910 = db.prepare(`
      INSERT INTO current_event_team_ties(
        event_id, sub_event_type_code, stage_code, round_code, external_match_code,
        status, match_score, winner_side, winner_team_code
      ) VALUES (?, 'XT', 'POSITION_DRAW', 'P9_10', 'TTEXTEAM--------------910-00010000',
        'live', '6-4', NULL, NULL)
    `).run(eventId).lastInsertRowid;
    db.prepare(`INSERT INTO current_event_team_tie_sides(current_team_tie_id, side_no, team_code) VALUES (?, 1, 'SVK'), (?, 2, 'CRO')`).run(tie910, tie910);

    const view = getEventDetail(eventId, 'XT').teamKnockoutView;
    assert.deepEqual(
      view.finalStandings.map((s) => [s.rank, s.teamCode]),
      [[11, 'ROU'], [12, 'GBR'], [13, 'IND'], [14, 'SWE']],
    );
  } finally {
    db.exec('ROLLBACK');
  }
});
