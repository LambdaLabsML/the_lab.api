import { test } from 'node:test';
import assert from 'node:assert/strict';
import { parseLabRef, labRefPath } from '../dashboard/src/lib/message-refs.ts';

test('typed references distinguish messages, threads, ideas and experiments', () => {
  assert.deepEqual(parseLabRef('msg/27149'), { kind: 'message', id: 27149 });
  assert.deepEqual(parseLabRef('msg/6463/27149'), { kind: 'message', id: 27149, thread: 6463 });
  assert.deepEqual(parseLabRef('thread/6463'), { kind: 'thread', id: 6463 });
  assert.deepEqual(parseLabRef('idea/6463'), { kind: 'idea', id: 6463 });
  assert.deepEqual(parseLabRef('exp/6463.2'), { kind: 'experiment', id: '6463.2' });
  assert.equal(labRefPath(parseLabRef('msg/6463/27149')), '/messages/threads/6463/messages/27149');
});

test('bare numbers, dotted IDs and malformed or unsafe handles remain plain text', () => {
  for (const text of ['27149', '#27149', '6463.27149', 'msg/0', 'msg/6463/0', 'msg/1/2/3', 'javascript:alert(1)', 'msg/42?evil=yes']) {
    assert.equal(parseLabRef(text), null, text);
  }
});
