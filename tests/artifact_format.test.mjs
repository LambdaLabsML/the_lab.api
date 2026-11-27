import { test } from 'node:test';
import assert from 'node:assert/strict';
import { formatArtifactTime } from '../dashboard/src/lib/artifact-format.ts';
import { ArtifactListingCache } from '../dashboard/src/lib/artifact-listing-cache.ts';

test('artifact timestamps preserve the dashboard format and handle missing values', () => {
  for (const iso of ['2026-01-01T00:00:00Z', '2026-11-27T13:45:00+00:00', '2024-02-29T23:59:00Z']) {
    const date = new Date(iso);
    const expected = `${date.toLocaleDateString([], { month: 'short', day: 'numeric' })} ${date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false })}`;
    assert.equal(formatArtifactTime(iso), expected);
  }
  assert.equal(formatArtifactTime(null), '');
  assert.equal(formatArtifactTime(''), '');
  assert.equal(formatArtifactTime('not-a-timestamp'), 'Invalid Date Invalid Date');
});

test('intent prefetch is shared with the first Artifacts open and stays cached', async () => {
  const requests = [];
  const cache = new ArtifactListingCache(() => new Promise(resolve => requests.push(resolve)));
  assert.equal(requests.length, 0);
  const intent = cache.loadPath('');
  await cache.loadPath('');
  assert.equal(requests.length, 1, 'opening shares the pending prefetch');
  const refresh = cache.loadPath('', true);
  requests[1]({ entries: [{ name: 'new folder', kind: 'dir' }] });
  await refresh;
  requests[0]({ entries: [] });
  await intent;
  await cache.loadPath('');
  assert.equal(requests.length, 2);
  assert.equal(cache.listings.value[''][0].name, 'new folder');
});
