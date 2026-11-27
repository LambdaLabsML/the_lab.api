import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

const require = createRequire(new URL('../dashboard/package.json', import.meta.url));
const { build } = require('esbuild');
const { outputFiles } = await build({
  entryPoints: [fileURLToPath(new URL('../dashboard/src/state/ws.ts', import.meta.url))],
  bundle: true, format: 'esm', platform: 'node', write: false,
  plugins: [{ name: 'polling-fixture', setup(builder) {
    builder.onResolve({ filter: /^\.\/polling$/ }, () => ({ path: 'polling', namespace: 'fixture' }));
    builder.onLoad({ filter: /.*/, namespace: 'fixture' }, () => ({ contents: `
      export const refreshChartData = async () => {};
      export const refreshGraphData = async () => {};
      export const refreshBacklogData = async () => {};
      export const patchExperiment = () => true;
      export const removeExperiment = () => {};
      export const patchIdea = () => true;
      export const patchProgress = () => {};
      export const _setStreamHealthProbe = () => {};
    ` }));
  } }],
});

const flush = async () => { for (let i = 0; i < 30; i++) await Promise.resolve(); };

for (const initialSeq of [0, 900]) {
  test(`fresh HTTP fallback bootstraps recent history once, then resumes cursor ${initialSeq}`, async () => {
    const names = ['fetch', 'document', 'location', 'localStorage', 'WebSocket', 'setTimeout', 'clearTimeout', 'setInterval', 'clearInterval'];
    const previous = new Map(names.map(name => [name, Object.getOwnPropertyDescriptor(globalThis, name)]));
    const sockets = [], requests = [], timers = new Map();
    let timerId = 0;
    class Socket {
      static CONNECTING = 0;
      static OPEN = 1;
      readyState = 0;
      constructor(url) { this.url = url; sockets.push(this); }
      close() { this.readyState = 3; }
    }
    Object.assign(globalThis, {
      document: { hidden: false, addEventListener() {}, removeEventListener() {} },
      location: { protocol: 'https:', host: 'lab.example' },
      localStorage: { removeItem() {} }, WebSocket: Socket,
      setTimeout(fn, ms) { const id = ++timerId; timers.set(id, { fn, ms }); return id; },
      clearTimeout(id) { timers.delete(id); }, setInterval() { return ++timerId; }, clearInterval() {},
      fetch(url, options = {}) {
        if (url === '/api/v1/ws-session') return Promise.resolve({ ok: true });
        return new Promise((resolve, reject) => {
          requests.push({ url, resolve });
          options.signal?.addEventListener('abort', () => reject(new Error('aborted')), { once: true });
        });
      },
    });
    let stream;
    try {
      const code = outputFiles[0].text + `\n// isolated cursor ${initialSeq}`;
      stream = await import(`data:text/javascript;base64,${Buffer.from(code).toString('base64')}`);
      const replay = [], live = [];
      stream.subscribeWsEvents(event => replay.push(event), { replay: true });
      stream.subscribeWsEvents(event => live.push(event));
      async function failUntilFallback() {
        const previousRequests = requests.length;
        for (let i = 0; i < 3; i++) {
          await flush();
          const socket = sockets.at(-1);
          socket.readyState = 3;
          socket.onclose({ code: 1006 });
          await flush();
          if (requests.length > previousRequests) break;
          if (i < 2) {
            const entry = [...timers].find(([, timer]) => timer.ms >= 1000);
            assert.ok(entry, 'failed socket schedules a reconnect');
            timers.delete(entry[0]); entry[1].fn();
          }
        }
        await flush();
      }
      stream.startWs();
      await failUntilFallback();
      assert.equal(requests[0].url, '/api/v1/events?recent=true&timeout=0');
      const historical = { type: 'message_received', seq: initialSeq, ts: Date.now() / 1000 - 120 };
      requests[0].resolve({ ok: true, json: async () => ({ events: initialSeq ? [historical] : [], seq: initialSeq }) });
      await flush();
      assert.equal(requests[1].url, `/api/v1/events?since=${initialSeq}&timeout=25`);
      assert.deepEqual(replay, initialSeq ? [historical] : []);
      assert.deepEqual(live, []);
      stream.stopWs();
      await flush();
      stream.startWs();
      await failUntilFallback();
      assert.equal(requests[2].url, `/api/v1/events?since=${initialSeq}&timeout=25`, 'a known cursor survives a transport restart, including zero');
    } finally {
      stream?.stopWs();
      await flush();
      for (const [name, descriptor] of previous) {
        if (descriptor) Object.defineProperty(globalThis, name, descriptor);
        else delete globalThis[name];
      }
    }
  });
}
