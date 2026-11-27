import { test } from 'node:test';
import assert from 'node:assert/strict';
import { SearchRefresh } from '../dashboard/src/lib/search-refresh.ts';

test('typing sends only the final request and Enter flushes it once', t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const refresh = new SearchRefresh();
  const sent = [];
  refresh.schedule(() => sent.push('a'), true);
  t.mock.timers.tick(100);
  refresh.schedule(() => sent.push('ab'), true);
  t.mock.timers.tick(100);
  assert.deepEqual(sent, []);
  refresh.flush();
  refresh.flush();
  t.mock.timers.tick(1000);
  assert.deepEqual(sent, ['ab']);
});

test('paste and navigation replace pending typing with one immediate request', t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const refresh = new SearchRefresh();
  const sent = [];
  refresh.schedule(() => sent.push('typing'), true);
  refresh.schedule(() => sent.push('paste'), false);
  refresh.flush();
  t.mock.timers.tick(1000);
  assert.deepEqual(sent, ['paste']);
  refresh.schedule(() => sent.push('navigation'), false);
  refresh.schedule(() => sent.push('unmounted'), true);
  refresh.cancel();
  t.mock.timers.tick(1000);
  assert.deepEqual(sent, ['paste', 'navigation']);
});

test('typing eventually refreshes once without an explicit commit', t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const refresh = new SearchRefresh();
  let requests = 0;
  refresh.schedule(() => requests++, true);
  t.mock.timers.tick(249);
  assert.equal(requests, 0);
  t.mock.timers.tick(1);
  refresh.flush();
  t.mock.timers.tick(1000);
  assert.equal(requests, 1);
});
