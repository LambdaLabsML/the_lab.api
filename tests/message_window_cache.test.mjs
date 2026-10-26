import { test } from 'node:test';
import assert from 'node:assert/strict';
import { MessageWindowCache } from '../dashboard/src/lib/message-window-cache.ts';

test('recently revisited conversations survive eviction of older views', () => {
  const cache = new MessageWindowCache(2);
  cache.set('alice/all/1', { messages: [1] });
  cache.set('alice/me/1', { messages: [2] });
  assert.deepEqual(cache.get('alice/all/1'), { messages: [1] });
  cache.set('alice/all/3', { messages: [3] });
  assert.equal(cache.get('alice/me/1'), undefined);
  assert.equal(cache.get('bob/all/1'), undefined);
  assert.deepEqual(cache.get('alice/all/1'), { messages: [1] });
});

test('large conversations cannot grow the memory cache beyond its budget', () => {
  const cache = new MessageWindowCache(8, 40);
  cache.set('one', '1234567890');
  cache.set('two', 'abcdefghij');
  assert.equal(cache.get('one'), undefined);
  assert.equal(cache.get('two'), 'abcdefghij');
  cache.set('two', 'x'.repeat(100));
  assert.equal(cache.get('two'), undefined);
  cache.set('three', 'ok');
  assert.equal(cache.get('three'), 'ok');
});
