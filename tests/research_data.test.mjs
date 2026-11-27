import { test } from 'node:test';
import assert from 'node:assert/strict';
import { decodeResearchData } from '../dashboard/src/lib/research-data.ts';

test('compact snapshot restores complete descriptions, metrics, edges and run timing', () => {
  const text = 'Searchable text beyond any preview. '.repeat(100);
  const data = decodeResearchData({
    nodes: { id: [7, 8], description: [text, 'child'], status: ['active', 'concluded'] },
    edges: [[7, 8]],
    experiments: { id: [12], idea_id: [7], description: [text], metrics: [{ accuracy: 0.8, 'eval.hard': 0.2 }], attempt: [2], actual_started_at: ['2026-10-22T00:00:00Z'], runtime_seconds: [60] },
    running: { id: [13], idea_id: [8], _running: [true], metrics: [{ accuracy: 0.9 }] },
    metric_directions: { accuracy: 'maximize' },
  });
  assert.deepEqual(data.graph.edges, [{ from: 7, to: 8 }]);
  assert.equal(data.graph.nodes[0].description, text);
  assert.deepEqual(data.chart.experiments[0], { id: 12, idea_id: 7, description: text, metrics: { accuracy: 0.8, 'eval.hard': 0.2 }, attempt: 2, actual_started_at: '2026-10-22T00:00:00Z', runtime_seconds: 60, idea_description: text, idea_status: 'active' });
  assert.equal(data.chart.running[0]._running, true);
  assert.equal(data.chart.running[0].idea_status, 'concluded');
  assert.deepEqual(data.chart.metric_directions, { accuracy: 'maximize' });
});

test('a new lab with no ideas or experiments decodes without phantom rows', () => {
  const { graph, chart } = decodeResearchData({ nodes: {}, edges: [], experiments: {}, running: {}, metric_directions: {} });
  assert.deepEqual(graph, { nodes: [], edges: [] });
  assert.deepEqual(chart, { experiments: [], running: [], metric_directions: {} });
});

test('complementary text upgrades descriptions exactly while retaining every metric and edge', async () => {
  const { completeResearchText } = await import('../dashboard/src/lib/research-data.ts');
  const snapshot = decodeResearchData({
    nodes: { id: [7], description: ['preview'], status: ['active'] }, edges: [[7, 8]],
    experiments: { id: [12], idea_id: [7], description: ['run preview'], metrics: [{ accuracy: 0.8 }], attempt: [2] },
    running: { id: [13], idea_id: [7], description: ['running preview'], metrics: [{ pct_complete: 42 }] },
    metric_directions: { accuracy: 'maximize' }, text_complete: false, text_version: 'generation-1',
  });
  const text = { text_version: 'generation-1',
    nodes: { id: [7], description: ['full idea searchable tail'] },
    experiments: { id: [12], description: ['full experiment searchable tail'] },
    running: { id: [13], description: ['full running searchable tail'] },
  };
  const complete = completeResearchText(snapshot, text);
  assert.equal(snapshot.textComplete, false);
  assert.equal(complete.textComplete, true);
  assert.equal(complete.graph.nodes[0].description, text.nodes.description[0]);
  assert.equal(complete.chart.experiments[0].idea_description, text.nodes.description[0]);
  assert.equal(complete.chart.running[0].description, text.running.description[0]);
  assert.equal(complete.chart.experiments[0].metrics, snapshot.chart.experiments[0].metrics);
  assert.equal(complete.graph.edges, snapshot.graph.edges);
  assert.equal(completeResearchText(snapshot, { ...text, text_version: 'generation-2' }), null);
  assert.equal(completeResearchText(snapshot, { ...text, experiments: {} }), null);
  assert.equal(completeResearchText(snapshot, { ...text, nodes: { id: [8], description: ['unrelated'] } }), null);
  assert.equal(completeResearchText(snapshot, { ...text, running: { id: [13], description: [] } }), null);
});

test('suffix companion reuses Unicode code points and preserves exact nullable and empty descriptions', async () => {
  const { completeResearchText } = await import('../dashboard/src/lib/research-data.ts');
  const prefix = '😀é漢e\u0301'.repeat(32); // 160 Unicode points, 192 UTF-16 units
  const data = {
    nodes: { id: [7], description: [prefix], status: ['active'] }, edges: [],
    experiments: { id: [12, 13, 14], idea_id: [7, 7, 7], description: ['password="[REDACTED]"', '', ''] },
    running: {}, metric_directions: {}, text_complete: false, text_version: 'unicode-1',
  };
  const preview = decodeResearchData(data);
  const text = { text_version: 'unicode-1', text_format: 'suffix-v1',
    nodes: { id: [7], description: [[160, ' searchable tail 😀']] },
    experiments: { id: [12, 13, 14], description: [[21, ' tail'], [0, ''], null] }, running: {} };
  const restored = completeResearchText(preview, text);
  assert.equal(restored.graph.nodes[0].description, prefix + ' searchable tail 😀');
  assert.equal(restored.chart.experiments[0].description, 'password="[REDACTED]" tail');
  assert.equal(restored.chart.experiments[1].description, '');
  assert.equal(restored.chart.experiments[2].description, null);
  assert.equal(restored.chart.experiments[2].idea_description, prefix + ' searchable tail 😀');
  for (const invalid of [[161, 'bad'], [-1, 'bad'], [1.5, 'bad'], [1, null], [1], undefined]) {
    assert.equal(completeResearchText(preview, { ...text, nodes: { id: [7], description: [invalid] } }), null);
  }
  assert.equal(completeResearchText(preview, { ...text, text_format: 'unknown-future-version' }), null);
});

test('display preview restores sparse metric columns exactly, including boolean, zero and prototype-shaped keys', () => {
  const metricColumns = JSON.parse('{"score":[[0,2],[0,0.12345678901234568]],"enabled":[[1],[false]],"__proto__":[[0],[7]],"nested.loss":[[2],[-2.5]]}');
  const result = decodeResearchData({
    nodes: { id: [7], description: ['same visible title'], status: ['active'] }, edges: [],
    experiments: { id: [1, 2, 3], idea_id: [7, 7, 7], description: ['', '', ''] },
    running: { id: [4], idea_id: [7] }, metric_directions: {},
    metric_columns: { experiments: metricColumns, running: {} }, preview_format: 'display-v1', text_complete: false,
  });
  assert.deepEqual(result.chart.experiments.map(row => row.metrics), [JSON.parse('{"score":0,"__proto__":7}'), { enabled: false }, { score: 0.12345678901234568, 'nested.loss': -2.5 }]);
  assert.deepEqual(result.chart.running[0].metrics, {});
  assert.equal(result.previewFormat, 'display-v1');
  assert.equal(result.chart.experiments[0].idea_description, 'same visible title');
  const data = { nodes: {}, edges: [], experiments: { id: [1] }, running: {}, metric_directions: {} };
  for (const values of [[[0, 0], [1, 2]], [[-1], [1]], [[2], [1]], [[0], []]]) {
    assert.throws(() => decodeResearchData({ ...data, metric_columns: { experiments: { score: values }, running: {} } }));
  }
});

test('matching complete focused idea text restores omitted nodes without trusting live model mutations', async () => {
  const { canReuseKnownIdeaText, completeResearchText } = await import('../dashboard/src/lib/research-data.ts');
  const snapshot = decodeResearchData({ nodes: { id: [7, 8], description: ['preview', ''], status: ['active', 'active'] }, edges: [[7, 8]],
    experiments: { id: [12], idea_id: [7], description: [''], metrics: [{ score: 0.9 }] }, running: {}, metric_directions: {}, text_complete: false, text_version: 'same-store' });
  const known = { textVersion: 'same-store', descriptions: new Map([[7, 'exact published idea 😀'], [8, '']]) };
  const companion = { nodes: {}, nodes_omitted: true, experiments: { id: [12], description: [[0, 'exact experiment']] }, running: {}, text_format: 'suffix-v1', text_version: 'same-store' };
  assert.equal(canReuseKnownIdeaText(snapshot, known), true);
  const result = completeResearchText(snapshot, companion, known);
  assert.equal(result.graph.nodes[0].description, 'exact published idea 😀');
  assert.equal(result.graph.nodes[1].description, '');
  assert.equal(result.chart.experiments[0].idea_description, 'exact published idea 😀');
  assert.equal(result.chart.experiments[0].description, 'exact experiment');
  assert.equal(snapshot.graph.nodes[0].description, 'preview');
  for (const invalid of [undefined, { ...known, textVersion: 'other-store' }, { ...known, descriptions: new Map([[7, 'only one']]) }, { ...known, descriptions: new Map([...known.descriptions, [9, 'extra']]) }, { ...known, descriptions: new Map([[7, 'text'], [9, 'wrong ID']]) }]) {
    assert.equal(canReuseKnownIdeaText(snapshot, invalid), false);
    assert.equal(completeResearchText(snapshot, companion, invalid), null);
  }
  const legacy = { ...companion, nodes_omitted: undefined, nodes: { id: [7, 8], description: [[0, 'legacy full idea'], [0, '']] } };
  assert.equal(completeResearchText(snapshot, legacy, known).graph.nodes[0].description, 'legacy full idea');
});
