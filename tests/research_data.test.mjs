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
