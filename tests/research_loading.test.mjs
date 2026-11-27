import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

const require = createRequire(new URL('../dashboard/package.json', import.meta.url));
const { build } = require('esbuild');
const { outputFiles } = await build({
  stdin: { contents: `export * from './state/polling'; export * from './state/api'; export * from './state/signals'; export * from './state/data-demand';`,
    resolveDir: fileURLToPath(new URL('../dashboard/src/', import.meta.url)), loader: 'ts' },
  bundle: true, format: 'esm', platform: 'node', write: false,
});
const flush = async () => { for (let i = 0; i < 40; i++) await Promise.resolve(); };
let moduleId = 0;
async function fixture(run) {
  const original = globalThis.fetch;
  const requests = [];
  globalThis.fetch = (url, options = {}) => new Promise((resolve, reject) => requests.push({ url, options, resolve, reject }));
  try {
    const module = await import(`data:text/javascript;base64,${Buffer.from(outputFiles[0].text + `\n// fixture ${++moduleId}`).toString('base64')}`);
    await run(module, requests);
  } finally { globalThis.fetch = original; }
}
const wire = (complete = false) => ({
  nodes: { id: [7], description: [complete ? 'exact idea tail' : 'idea preview'], status: ['active'], parent_ids: [[]] }, edges: [],
  experiments: { id: [12], label: ['7.1'], idea_id: [7], description: [complete ? 'exact experiment tail' : 'exp preview'], status: ['completed'], metrics: [{ accuracy: 0.8 }] },
  running: { id: [13], label: ['7.2'], idea_id: [7], description: [complete ? 'exact running tail' : 'run preview'], status: ['running'], metrics: [{ accuracy: 0.5, pct_complete: 20 }] },
  metric_directions: { accuracy: 'maximize' }, text_complete: complete, text_version: 'store-1',
});
const companion = () => ({ text_version: 'store-1', nodes: { id: [7], description: ['exact idea tail'] },
  experiments: { id: [12], description: ['exact experiment tail'] }, running: { id: [13], description: ['exact running tail'] } });
function respond(request, body, status = 200, headers = {}) {
  request.resolve(new Response(status === 304 || status === 409 ? null : JSON.stringify(body), { status, headers }));
}
const previewHeaders = { ETag: 'W/"preview-1"', 'X-The-Lab-Full-ETag': 'W/"full-1"' };

test('cold Overview publishes populated graph before text; live changes win upgrade and next poll uses full 304', () => fixture(async (module, requests) => {
  module.setResearchDataVisible(true, true);
  const first = module.refreshChartData();
  assert.equal(requests[0].url, '/api/v1/dashboard/research-data?view=preview&preview_format=display-v1');
  module.patchIdea({ id: 7, description: 'live idea during preview' });
  module.patchExperiment({ id: 12, label: '7.1', idea_id: 7, status: 'completed', description: 'live experiment during preview', metrics: { accuracy: 0.91 } });
  respond(requests[0], wire(), 200, previewHeaders);
  await flush();
  assert.equal(module.graphData.value.nodes.length, 1);
  assert.equal(module.graphData.value.nodes[0].description, 'live idea during preview');
  assert.equal(module.allExperiments.value.find(row => row.id === 12).description, 'live experiment during preview');
  assert.equal(module.allExperiments.value.length, 2);
  assert.equal(module.researchTextReady.value, false);
  assert.equal(requests[1].url, '/api/v1/dashboard/research-data?view=text&text_format=suffix-v1&version=store-1');
  // The idea update occurred before preview publication; only this run's
  // second update occurs during hydration. Both phases must survive the join.
  module.patchExperiment({ id: 12, label: '7.1', status: 'completed', description: 'newer live experiment', metrics: { accuracy: 0.95 } });
  module.patchProgress('7.2', { accuracy: 0.9, pct_complete: 70 });
  respond(requests[1], companion());
  await first;
  assert.equal(module.researchTextReady.value, true);
  assert.equal(module.graphData.value.nodes[0].description, 'live idea during preview');
  assert.equal(module.allExperiments.value.find(row => row.id === 12).description, 'newer live experiment');
  assert.equal(module.allExperiments.value.find(row => row.id === 12).metrics.accuracy, 0.95);
  assert.equal(module.allExperiments.value.find(row => row.id === 13).metrics.accuracy, 0.9);
  assert.equal(module.runningProgress.value['7.2'], 70);
  const next = module.refreshChartData();
  assert.equal(requests[2].url, '/api/v1/dashboard/research-data');
  assert.equal(requests[2].options.headers['If-None-Match'], 'W/"full-1"');
  respond(requests[2], null, 304);
  await next;
  assert.equal(module.graphData.value.nodes[0].description, 'live idea during preview');
  assert.equal(requests.length, 3);
}));

test('direct Database starts with one full request and keeps conditional cache', () => fixture(async (module, requests) => {
  module.setResearchDataVisible(true, false);
  const first = module.refreshChartData();
  assert.equal(requests[0].url, '/api/v1/dashboard/research-data');
  respond(requests[0], wire(true), 200, { ETag: 'W/"full-2"' });
  await first;
  assert.equal(module.researchTextReady.value, true);
  assert.equal(module.graphData.value.nodes[0].description, 'exact idea tail');
  assert.equal(requests.length, 1);
}));

test('changed companion generation falls back to authoritative full snapshot', () => fixture(async (module, requests) => {
  module.setResearchDataVisible(true, true);
  const first = module.refreshChartData();
  respond(requests[0], wire(), 200, previewHeaders);
  await flush();
  respond(requests[1], null, 409);
  await flush();
  assert.equal(module.researchTextReady.value, false);
  assert.equal(requests[2].url, '/api/v1/dashboard/research-data');
  const changed = wire(true); changed.nodes.description = ['current authoritative idea'];
  respond(requests[2], changed, 200, { ETag: 'W/"full-3"' });
  await first;
  assert.equal(module.graphData.value.nodes[0].description, 'current authoritative idea');
  assert.equal(module.researchTextReady.value, true);
}));

test('failed text keeps the populated graph and retries full without a second preview', () => fixture(async (module, requests) => {
  module.setResearchDataVisible(true, true);
  const first = module.refreshChartData();
  respond(requests[0], wire(), 200, previewHeaders);
  await flush();
  requests[1].reject(new Error('offline'));
  await first;
  assert.equal(module.graphData.value.nodes.length, 1);
  assert.equal(module.researchTextReady.value, false);
  const retry = module.refreshChartData();
  assert.equal(requests[2].url, '/api/v1/dashboard/research-data');
  respond(requests[2], wire(true));
  await retry;
  assert.equal(module.researchTextReady.value, true);
}));

test('live deletes during text transfer stay deleted and reload requests reconcile after transfer', () => fixture(async (module, requests) => {
  module.setResearchDataVisible(true, true);
  const first = module.refreshChartData();
  respond(requests[0], wire(), 200, previewHeaders);
  await flush();
  module.removeExperiment('7.1');
  void module.refreshGraphData();
  respond(requests[1], companion());
  await first;
  assert.equal(module.allExperiments.value.some(row => row.label === '7.1'), false);
  assert.equal(requests.length, 3);
  assert.equal(requests[2].url, '/api/v1/dashboard/research-data');
  respond(requests[2], null, 304);
  await flush();
  assert.equal(requests.length, 3);
}));

test('an already exact short preview needs no companion and seeds the full ETag', () => fixture(async (module, requests) => {
  module.setResearchDataVisible(true, true);
  const first = module.refreshChartData();
  respond(requests[0], wire(true), 200, previewHeaders);
  await first;
  assert.equal(module.researchTextReady.value, true);
  assert.equal(requests.length, 1);
  const next = module.refreshChartData();
  assert.equal(requests[1].url, '/api/v1/dashboard/research-data');
  assert.equal(requests[1].options.headers['If-None-Match'], 'W/"full-1"');
  respond(requests[1], null, 304);
  await next;
  assert.equal(requests.length, 2);
}));

test('suffix companion restores exact text before marking the graph searchable', () => fixture(async (module, requests) => {
  module.setResearchDataVisible(true, true);
  const first = module.refreshChartData();
  respond(requests[0], wire(), 200, previewHeaders);
  await flush();
  assert.equal(module.researchTextReady.value, false);
  const suffix = companion(); suffix.text_format = 'suffix-v1';
  suffix.nodes.description = [[0, suffix.nodes.description[0]]];
  suffix.experiments.description = [[0, suffix.experiments.description[0]]];
  suffix.running.description = [[0, suffix.running.description[0]]];
  respond(requests[1], suffix);
  await first;
  assert.equal(module.researchTextReady.value, true);
  assert.equal(module.graphData.value.nodes[0].description, 'exact idea tail');
  assert.equal(module.allExperiments.value.find(row => row.id === 12).description, 'exact experiment tail');
}));

test('display preview hydrates omitted experiment text with the matching prefix contract', () => fixture(async (module, requests) => {
  module.setResearchDataVisible(true, true);
  const first = module.refreshChartData();
  const display = wire();
  display.preview_format = 'display-v1';
  delete display.experiments.metrics; delete display.running.metrics;
  display.metric_columns = { experiments: { accuracy: [[0], [0.8]] }, running: { accuracy: [[0], [0.5]], pct_complete: [[0], [20]] } };
  display.experiments.description = ['']; display.running.description = [''];
  respond(requests[0], display, 200, previewHeaders);
  await flush();
  assert.equal(module.allExperiments.value.find(row => row.id === 12).metrics.accuracy, 0.8);
  assert.equal(module.graphData.value.nodes[0].description, 'idea preview');
  assert.equal(requests[1].url, '/api/v1/dashboard/research-data?view=text&text_format=suffix-v1&preview_format=display-v1&version=store-1');
  const text = companion(); text.text_format = 'suffix-v1';
  for (const key of ['nodes', 'experiments', 'running']) text[key].description = [[0, text[key].description[0]]];
  respond(requests[1], text);
  await first;
  assert.equal(module.allExperiments.value.find(row => row.id === 12).description, 'exact experiment tail');
  assert.equal(module.allExperiments.value.find(row => row.id === 12).metrics.accuracy, 0.8);
  assert.equal(module.researchTextReady.value, true);
}));

test('API requests experiment-only hydration for exact focused idea text and seeds the full conditional cache', () => fixture(async (module, requests) => {
  const pending = module.getResearchData(true);
  respond(requests[0], wire(), 200, previewHeaders);
  const snapshot = await pending;
  const known = { textVersion: 'store-1', descriptions: new Map([[7, 'already downloaded exact idea']]) };
  const hydration = module.getResearchText(snapshot, undefined, known);
  assert.ok(requests[1].url.includes('&nodes=known'));
  const text = companion(); text.nodes = {}; text.nodes_omitted = true;
  respond(requests[1], text);
  const result = await hydration;
  assert.equal(result.graph.nodes[0].description, 'already downloaded exact idea');
  assert.equal(result.chart.experiments[0].idea_description, 'already downloaded exact idea');
  assert.equal(result.chart.experiments[0].description, 'exact experiment tail');
  const next = module.getResearchData();
  assert.equal(requests[2].options.headers['If-None-Match'], 'W/"full-1"');
  respond(requests[2], null, 304);
  assert.equal(await next, result);
}));
