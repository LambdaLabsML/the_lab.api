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

test('a complete query uses a shorter trailing delay', t => {
  t.mock.timers.enable({ apis: ['setTimeout', 'Date'] });
  const refresh = new SearchRefresh();
  let requests = 0;
  refresh.schedule(() => requests++, true, 'experiment');
  t.mock.timers.tick(149);
  assert.equal(requests, 0);
  t.mock.timers.tick(1);
  assert.equal(requests, 1);
  assert.equal(refresh.isPending, false);
});

for (const gap of [80, 200]) test(`continuous typing at ${gap}ms sends one final request`, t => {
  t.mock.timers.enable({ apis: ['setTimeout', 'Date'] });
  const refresh = new SearchRefresh();
  const sent = [];
  const value = 'experiment checkpoint';
  for (let length = 1; length <= value.length; length++) {
    const query = value.slice(0, length);
    refresh.schedule(() => sent.push(query), true, query);
    t.mock.timers.tick(gap);
  }
  assert.deepEqual(sent, []);
  t.mock.timers.tick(500);
  assert.deepEqual(sent, [value]);
});

test('choosing All while Mine is starting cancels unused server work', t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const refresh = new SearchRefresh();
  const sent = [];
  refresh.schedule(() => sent.push('mine'), false, '', 120);
  assert.equal(refresh.isPending, true);
  t.mock.timers.tick(80);
  refresh.schedule(() => sent.push('all'), false);
  t.mock.timers.tick(1000);
  assert.deepEqual(sent, ['all']);
});
