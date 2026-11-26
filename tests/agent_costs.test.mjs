import { test } from 'node:test';
import assert from 'node:assert/strict';
import { costInWindow } from '../dashboard/src/lib/agent-costs.ts';

const ts = hour => `2026-11-26T${String(hour).padStart(2, '0')}:00:00Z`;
const since = Date.parse(ts(12));
const record = extra => ({ ts: ts(13), live: true, ...extra });

test('live costs subtract the last known cumulative reading before the period', () => {
  const rec = record({ readings: [
    { ts: ts(10), cost: 2 },
    { ts: ts(11), cost: null },
    { ts: ts(12), cost: 4 },
    { ts: ts(13), cost: 7 },
  ] });
  assert.equal(costInWindow(rec, since), 5);
  assert.equal(costInWindow(rec, null), 7);
});

test('unknown prices never contribute a cost or produce NaN', () => {
  for (const rec of [
    record({ cost: null }),
    record({}),
    record({ readings: [{ ts: ts(13), cost: null }] }),
    record({ readings: [{ ts: ts(11), cost: 2 }, { ts: ts(13), cost: null }] }),
  ]) {
    assert.equal(costInWindow(rec, since), 0);
    assert.equal(costInWindow(rec, null), 0);
  }
});

test('completed costs count at the period boundary and exclude earlier completions', () => {
  assert.equal(costInWindow(record({ live: false, ts: ts(11), cost: 7 }), since), 0);
  assert.equal(costInWindow(record({ live: false, ts: ts(12), cost: 7 }), since), 7);
  assert.equal(costInWindow(record({ live: false, ts: ts(11), cost: 7 }), null), 7);
});

test('corrected cumulative costs cannot create negative period totals', () => {
  const rec = record({ readings: [{ ts: ts(11), cost: 7 }, { ts: ts(13), cost: 5 }] });
  assert.equal(costInWindow(rec, since), 0);
});
