import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

const require = createRequire(new URL('../dashboard/package.json', import.meta.url));
const { build } = require('esbuild');
const { outputFiles } = await build({
  stdin: {
    contents: `export * from './state/polling'; export * from './state/signals';
      export * from './state/data-demand'; export * from './state/references';`,
    resolveDir: fileURLToPath(new URL('../dashboard/src/', import.meta.url)),
    loader: 'ts',
  },
  bundle: true,
  format: 'esm',
  platform: 'node',
  write: false,
});

let moduleId = 0;
const projectedUrl = '/api/v1/ideas?fields=id%2Cstatus%2Cdescription';
const flush = async () => {
  for (let index = 0; index < 40; index++) await Promise.resolve();
};

async function fixture(run) {
  const originalFetch = globalThis.fetch;
  const originalDocument = globalThis.document;
  const requests = [];
  let module;
  globalThis.fetch = (url, options = {}) => new Promise((resolve, reject) => {
    requests.push({ url, options, resolve, reject });
  });
  globalThis.document = {
    hidden: false,
    addEventListener() {},
    removeEventListener() {},
  };
  try {
    const source = outputFiles[0].text + `\n// fixture ${++moduleId}`;
    module = await import(`data:text/javascript;base64,${Buffer.from(source).toString('base64')}`);
    await run(module, requests);
  } finally {
    module?.stopPolling();
    globalThis.fetch = originalFetch;
    globalThis.document = originalDocument;
  }
}

function respond(request, body, status = 200, headers = {}) {
  request.resolve(new Response(status === 304 ? null : JSON.stringify(body), { status, headers }));
}

function ideaRows() {
  return [
    { id: 7, status: 'active', description: 'Complete idea text beyond a preview' },
    { id: 8, status: 'concluded', description: null },
  ];
}

function researchWire(complete = true) {
  return {
    nodes: {
      id: [7],
      description: [complete ? 'authoritative graph text' : 'graph preview'],
      status: ['active'],
      parent_ids: [[]],
    },
    edges: [],
    experiments: { id: [], idea_id: [], description: [] },
    running: { id: [], idea_id: [], description: [] },
    metric_directions: {},
    text_complete: complete,
    text_version: 'generation-1',
  };
}

test('direct Ideas coalesces a projected request; live patches win 200, 304 and later updates', () => fixture(async (module, requests) => {
  module.setResearchDataVisible(false, false, true);
  const first = module.refreshGraphData();
  const shared = module.refreshChartData();
  assert.equal(first, shared);
  assert.equal(requests.length, 1);
  assert.equal(requests[0].url, projectedUrl);
  assert.equal(module.hasResearchDataStarted(), false);

  module.patchIdea({ id: 7, description: 'live during listing', status: 'abandoned' });
  respond(requests[0], ideaRows(), 200, { ETag: 'W/"ideas-1"' });
  await first;
  assert.equal(module.ideasListReady.value, true);
  assert.equal(module.graphData.value, null);
  assert.equal(module.allExperiments.value.length, 0);
  assert.equal(module.allIdeas.value[7].description, 'live during listing');
  assert.equal(module.allIdeas.value[7].status, 'abandoned');
  assert.equal(module.allIdeas.value[8].description, null);

  const next = module.refreshGraphData();
  assert.equal(requests[1].options.headers['If-None-Match'], 'W/"ideas-1"');
  module.patchIdea({ id: 7, description: 'live during 304' });
  respond(requests[1], null, 304);
  await next;
  assert.equal(module.allIdeas.value[7].description, 'live during 304');
  module.patchIdea({ id: 7, description: 'live after 304' });
  assert.equal(module.allIdeas.value[7].description, 'live after 304');
}));

test('an identical unvalidated response preserves model identity; a changed list removes deleted IDs', () => fixture(async (module, requests) => {
  module.setResearchDataVisible(false, false, true);
  const first = module.refreshGraphData();
  respond(requests[0], ideaRows());
  await first;
  const current = module.allIdeas.value;

  const same = module.refreshGraphData();
  respond(requests[1], ideaRows());
  await same;
  assert.equal(module.allIdeas.value, current);

  const changed = module.refreshGraphData();
  respond(requests[2], ideaRows().slice(0, 1));
  await changed;
  assert.equal(module.allIdeas.value[8], undefined);
}));

test('switching to graph demand ignores an older in-flight list and can publish a compact preview', () => fixture(async (module, requests) => {
  module.setResearchDataVisible(false, false, true);
  const listing = module.refreshGraphData();
  module.setResearchDataVisible(true, true, false);
  const graph = module.refreshChartData();
  assert.match(requests[1].url, /view=preview/);
  respond(requests[1], researchWire());
  await graph;
  respond(requests[0], ideaRows());
  await listing;
  assert.equal(module.hasResearchDataStarted(), true);
  assert.equal(module.allIdeas.value[7].description, 'authoritative graph text');
  assert.equal(module.graphData.value.nodes.length, 1);

  const count = requests.length;
  module.setResearchDataVisible(false, false, true);
  await module.refreshGraphData();
  assert.equal(requests.length, count, 'an existing graph must never trigger a second Ideas download');
}));

test('exact listing descriptions stay readable while an on-demand preview hydrates', () => fixture(async (module, requests) => {
  module.setResearchDataVisible(false, false, true);
  const listing = module.refreshGraphData();
  respond(requests[0], ideaRows(), 200, { 'X-The-Lab-Text-Version': 'generation-1' });
  await listing;
  module.setResearchDataVisible(true, true, false);
  const graph = module.refreshChartData();
  respond(requests[1], researchWire(false));
  await flush();
  assert.equal(module.researchTextReady.value, false);
  assert.equal(module.allIdeas.value[7].description, ideaRows()[0].description);
  assert.equal(module.allIdeas.value[8], undefined, 'the authoritative graph removes deleted IDs');
  assert.equal(module.graphData.value.nodes[0].description, 'graph preview');
  assert(!requests[2].url.includes('nodes=known'), 'different original graph IDs require full text');

  respond(requests[2], {
    text_version: 'generation-1',
    nodes: { id: [7], description: ['authoritative graph text'] },
    experiments: { id: [], description: [] },
    running: { id: [], description: [] },
  });
  await graph;
  assert.equal(module.allIdeas.value[7].description, 'authoritative graph text');
  assert.equal(module.researchTextReady.value, true);
}));

test('raw exact text can hydrate omitted nodes while a newer live description wins publication', () => fixture(async (module, requests) => {
  module.setResearchDataVisible(false, false, true);
  const listing = module.refreshGraphData();
  respond(requests[0], ideaRows().slice(0, 1), 200, {
    ETag: 'W/"ideas-1"',
    'X-The-Lab-Text-Version': 'generation-1',
  });
  await listing;
  module.setResearchDataVisible(true, true, false);
  const graph = module.refreshChartData();
  module.patchIdea({ id: 7, description: 'newer live text after graph request began' });
  respond(requests[1], researchWire(false));
  await flush();
  assert(requests[2].url.includes('nodes=known'));
  respond(requests[2], {
    text_version: 'generation-1',
    text_format: 'suffix-v1',
    nodes_omitted: true,
    nodes: {},
    experiments: { id: [], description: [] },
    running: { id: [], description: [] },
  });
  await graph;
  assert.equal(module.researchTextReady.value, true);
  assert.equal(module.allIdeas.value[7].description, 'newer live text after graph request began');
  assert.equal(module.graphData.value.nodes[0].description, 'newer live text after graph request began');
}));

test('a validated 304 can rebind unchanged raw descriptions to the current store generation', () => fixture(async (module, requests) => {
  module.setResearchDataVisible(false, false, true);
  const listing = module.refreshGraphData();
  respond(requests[0], ideaRows().slice(0, 1), 200, {
    ETag: 'W/"ideas-1"',
    'X-The-Lab-Text-Version': 'generation-1',
  });
  await listing;
  const revalidation = module.refreshGraphData();
  respond(requests[1], null, 304, { 'X-The-Lab-Text-Version': 'generation-2' });
  await revalidation;
  module.setResearchDataVisible(true, true, false);
  const graph = module.refreshChartData();
  respond(requests[2], { ...researchWire(false), text_version: 'generation-2' });
  await flush();
  assert(requests[3].url.includes('nodes=known'));
  respond(requests[3], {
    text_version: 'generation-2',
    text_format: 'suffix-v1',
    nodes_omitted: true,
    nodes: {},
    experiments: { id: [], description: [] },
    running: { id: [], description: [] },
  });
  await graph;
  assert.equal(module.allIdeas.value[7].description, ideaRows()[0].description);
}));

test('late reference labels cannot overwrite the exact list, live edits, or reinsert deleted ideas', () => fixture(async (module, requests) => {
  module.setResearchDataVisible(false, false, true);
  module.startPolling();
  const reference = requests.find(request => request.url === '/api/v1/reference-index');
  const listing = requests.find(request => request.url === projectedUrl);
  assert(reference && listing);
  for (const request of requests) {
    if (request.url === '/api/v1/backlog') respond(request, {});
    if (request.url === '/api/v1/agents/costs') respond(request, {});
  }
  respond(listing, ideaRows().slice(0, 1));
  await flush();
  module.patchIdea({ id: 7, description: 'edited title has a different prefix' });
  respond(reference, {
    nodes: [
      { id: 7, status: 'active', description: 'old prefix' },
      { id: 8, status: 'active', description: 'deleted idea' },
    ],
    labels: ['7.1'],
  });
  await flush();
  assert.equal(module.allIdeas.value[7].description, 'edited title has a different prefix');
  assert.equal(module.allIdeas.value[8], undefined);
  assert(module.knownExperimentLabels.value.has('7.1'));
}));

test('live edits received before a reference-only response also retain ownership', () => fixture(async (module, requests) => {
  module.setResearchDataVisible(false, false, false);
  module.startPolling();
  const reference = requests.find(request => request.url === '/api/v1/reference-index');
  module.patchIdea({ id: 7, description: 'new live prefix' });
  respond(reference, {
    nodes: [{ id: 7, description: 'old prefix', status: 'active' }],
    labels: ['7.1'],
  });
  await flush();
  assert.equal(module.allIdeas.value[7].description, 'new live prefix');
}));

test('a failed initial list remains incomplete and can retry without requesting graph metrics', () => fixture(async (module, requests) => {
  module.setResearchDataVisible(false, false, true);
  const first = module.refreshGraphData();
  requests[0].reject(Error('offline'));
  await first;
  assert.equal(module.ideasListReady.value, false);
  assert.equal(module.ideasListError.value, true);

  const retry = module.refreshGraphData();
  respond(requests[1], []);
  await retry;
  assert.equal(module.ideasListReady.value, true);
  assert.equal(module.ideasListError.value, false);
  assert.equal(module.graphData.value, null);
  assert.deepEqual(module.allIdeas.value, {});
}));
