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
