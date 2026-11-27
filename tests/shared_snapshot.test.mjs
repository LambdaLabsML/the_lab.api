import { test } from 'node:test';
import assert from 'node:assert/strict';
import { SharedSnapshot } from '../dashboard/src/lib/shared-snapshot.ts';

function deferred() {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

test('overview and queue share a concurrent read, but subsequent visits revalidate', async () => {
  const responses = [deferred(), deferred()];
  let calls = 0;
  const cache = new SharedSnapshot(() => responses[calls++].promise);
  const seen = [];
  const unsubscribe = cache.subscribe(value => seen.push(value));
  const overview = cache.load();
  const queue = cache.load();
  assert.equal(overview, queue);
  assert.equal(calls, 1);
  responses[0].resolve({ queued: 3 });
  await overview;
  assert.deepEqual(cache.current(), { queued: 3 });
  const revisit = cache.load();
  assert.equal(calls, 2);
  assert.deepEqual(cache.current(), { queued: 3 });
  unsubscribe();
  responses[1].resolve({ queued: 4 });
  await revisit;
  assert.deepEqual(cache.current(), { queued: 4 });
  assert.deepEqual(seen, [{ queued: 3 }]);
});

test('a forced post-mutation read cannot be overwritten by an older in-flight read', async () => {
  for (const oldRejects of [false, true]) {
    const old = deferred(), fresh = deferred();
    let calls = 0;
    const cache = new SharedSnapshot(() => (++calls === 1 ? old : fresh).promise);
    const seen = [];
    cache.subscribe(value => seen.push(value));
    const beforeMutation = cache.load();
    const afterMutation = cache.load(true);
    assert.equal(cache.load(), afterMutation);
    fresh.resolve({ paused: true });
    await afterMutation;
    if (oldRejects) old.reject(new Error('obsolete error'));
    else old.resolve({ paused: false });
    assert.equal(await beforeMutation, null);
    assert.deepEqual(cache.current(), { paused: true });
    assert.deepEqual(seen, [{ paused: true }]);
  }
});

test('superseded completion does not clear the new pending request', async () => {
  const old = deferred(), fresh = deferred();
  let calls = 0;
  const cache = new SharedSnapshot(() => (++calls === 1 ? old : fresh).promise);
  const beforeMutation = cache.load();
  const afterMutation = cache.load(true);
  old.resolve('old');
  await beforeMutation;
  assert.equal(cache.load(), afterMutation);
  assert.equal(calls, 2);
  assert.equal(cache.current(), null);
  fresh.resolve('fresh');
  await afterMutation;
  assert.equal(cache.current(), 'fresh');
});

test('a mutation invalidates a completed snapshot for newly mounted readers', async () => {
  const fresh = deferred();
  let calls = 0;
  const cache = new SharedSnapshot(() => ++calls === 1 ? Promise.resolve('before mutation') : fresh.promise);
  await cache.load();
  assert.equal(cache.current(), 'before mutation');
  const update = cache.load(true);
  assert.equal(cache.current(), null);
  const seen = [];
  cache.subscribe(value => seen.push(value));
  assert.deepEqual(seen, []);
  fresh.resolve('after mutation');
  await update;
  assert.deepEqual(seen, ['after mutation']);
});

test('new views reuse only recent snapshots; failed reads can be retried', async () => {
  const originalNow = Date.now;
  let now = 1000, reject = false, calls = 0;
  Date.now = () => now;
  try {
    const cache = new SharedSnapshot(async () => { calls++; if (reject) throw new Error('offline'); return 'snapshot'; }, 30_000);
    await cache.load();
    now += 30_000;
    assert.equal(cache.current(), 'snapshot');
    now++;
    assert.equal(cache.current(), null);
    const seen = [];
    cache.subscribe(value => seen.push(value));
    assert.deepEqual(seen, []);
    reject = true;
    await assert.rejects(cache.load(), /offline/);
    reject = false;
    await cache.load();
    assert.equal(calls, 3);
    assert.equal(cache.current(), 'snapshot');
    assert.deepEqual(seen, ['snapshot']);
  } finally { Date.now = originalNow; }
});
