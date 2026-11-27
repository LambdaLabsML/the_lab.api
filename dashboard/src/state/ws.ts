// ------------------------------------------------------------
// Event-stream connection manager.
//
// One event stream, two transports:
//   1. WebSocket /api/v1/ws          — preferred, server-push
//   2. long-poll GET /api/v1/events  — fallback when WS can't connect
//      (proxy strips upgrades, restrictive network); same events,
//      same seq/ts envelope, shared downstream handling.
//
// Events carry the changed entity (P2.1), so this layer PATCHES the
// data signals via the reducers in polling.ts and only falls back to
// full refetches when a payload is missing or a gap is detected. The
// polling intervals remain as slow reconciliation.
//
// Usage:
//   startWs()   — call once on app mount (idempotent)
//   stopWs()    — call on unmount (rarely needed)
//   wsConnected — signal, true while the EVENT STREAM is healthy
//                 (either transport)
//   transportMode — "ws" | "poll" | "down" for status displays
// ------------------------------------------------------------

import { signal } from "@preact/signals";
import {
  refreshChartData,
  refreshGraphData,
  refreshBacklogData,
  patchExperiment,
  removeExperiment,
  patchIdea,
  patchProgress,
  _setStreamHealthProbe,
} from "./polling";
import type { Experiment, IdeaNode } from "../lib/types";

// ---------------------------------------------------------------------------
// Public signals
// ---------------------------------------------------------------------------

/** True while the event stream is healthy — over EITHER transport. */
export const wsConnected = signal<boolean>(false);

/** True when auth failed (WS close 1008 / HTTP 401) — prevents reconnect. */
export const wsAuthFailed = signal<boolean>(false);

/** Epoch ms of the last stream event received (for connection stats). */
export const wsLastMessageAt = signal<number | null>(null);

/** Which transport is currently delivering events. */
export const transportMode = signal<"ws" | "poll" | "down">("down");

/** True while a replay burst of stale events is streaming in (reconnect
 *  after sleep / fresh page load). The UI shows "catching up…" and live
 *  patching is suspended until the burst settles and one resnapshot runs. */
export const wsCatchingUp = signal<boolean>(false);

// ---------------------------------------------------------------------------
// Auth token helper
// ---------------------------------------------------------------------------

/** Remove credentials saved by older dashboards. WS auth now uses an
 * HttpOnly cookie refreshed through same-origin, authenticated HTTP. */
export function getWsToken(): string {
  try { localStorage.removeItem("the-lab:wsToken"); } catch { /* storage disabled */ }
  return "";
}

let sessionRefresh: Promise<void> | null = null;
export function prepareWsSession(): Promise<void> {
  getWsToken();
  if (!sessionRefresh) {
    sessionRefresh = fetch("/api/v1/ws-session", {
      method: "POST", credentials: "same-origin", cache: "no-store",
    }).then((response) => {
      if (!response.ok) throw new Error(`WS session ${response.status}`);
    }).finally(() => { sessionRefresh = null; });
  }
  return sessionRefresh;
}

// ---------------------------------------------------------------------------
// Raw event subscription — lets the live agent-activity view consume the full
// event stream (experiment_*, message_received, note_added, agent_api_call, …)
// in addition to the signal patching below.
// ---------------------------------------------------------------------------

/** Minimal shape of a server-sent stream event. */
interface WsEvent {
  type: string;
  seq?: number;
  [key: string]: unknown;
}

type WsSubscriber = (event: WsEvent) => void;
/** subscriber -> wants stale REPLAY events too (see STALE_EVENT_MS). */
const _subscribers = new Map<WsSubscriber, boolean>();

/** Subscribe to raw stream events. Returns an unsubscribe fn.
 *
 *  By default only LIVE events are delivered: a fresh page load replays the
 *  retained event ring, and
 *  subscribers that refetch on an event (queue_changed -> GET /queue,
 *  agent_changed -> GET /agents, message_received -> GET /messages, ...)
 *  would otherwise fire one request per replayed event. Pass
 *  `{ replay: true }` only for consumers that rebuild history from the
 *  stream itself (the activity feed). */
export function subscribeWsEvents(
  fn: WsSubscriber,
  opts?: { replay?: boolean },
): () => void {
  _subscribers.set(fn, !!opts?.replay);
  return () => { _subscribers.delete(fn); };
}

// ---------------------------------------------------------------------------
// Event → state reducers
// ---------------------------------------------------------------------------

/** Trailing debounce for the coarse refetches events trigger. The pollers'
 *  in-flight guard only merges CONCURRENT calls, so a burst of N lifecycle
 *  events used to cost up to N sequential 1.1 MB /graph downloads (and N
 *  /backlog calls, which take ~20 s server-side on a big lab). */
function debounced(fn: () => unknown, ms: number): () => void {
  let t: ReturnType<typeof setTimeout> | null = null;
  return () => {
    if (t !== null) return;
    t = setTimeout(() => { t = null; void fn(); }, ms);
  };
}
const graphSoon = debounced(refreshGraphData, 1_500);
const backlogSoon = debounced(refreshBacklogData, 5_000);

/**
 * Apply one event to the data signals. Prefers patching with the entity
 * payload the event carries; falls back to the coarse refresh when the
 * payload is missing (older server) so behaviour degrades gracefully.
 */
function applyEvent(event: WsEvent): void {
  switch (event.type) {
    case "experiment_queued":
    case "experiment_started":
    case "experiment_finished":
    case "experiment_cancelled":
    case "experiment_reloaded": {
      const row = event.experiment as Partial<Experiment> | undefined;
      if (!row || !patchExperiment(row)) refreshChartData();
      // Lifecycle changes flip computed graph flags (has_running/last_finish)
      // that the payload can't carry — the graph fetch is the cheap one.
      if (event.type !== "experiment_queued") graphSoon();
      break;
    }
    case "experiment_deleted": {
      const key = (event.label as string) ?? String(event.experiment_id ?? "");
      if (key) removeExperiment(key);
      graphSoon();
      break;
    }
    case "experiment_progress_updated": {
      const prog = event.progress as Record<string, unknown> | null | undefined;
      if (prog && typeof event.label === "string") {
        patchProgress(event.label, prog);
      }
      break;
    }
    case "idea_changed": {
      const idea = event.idea as (Partial<IdeaNode> & { id: number }) | undefined;
      if (!idea || !patchIdea(idea)) graphSoon();
      backlogSoon();
      break;
    }
    // note_added: /graph nodes carry no note-derived field, so the old
    // refreshGraphData() here re-downloaded 1.1 MB for nothing. Views that
    // show notes (detail panel) subscribe to note_added themselves.
    case "lab_reloaded":
      // Whole store re-read from disk: resnapshot everything.
      refreshChartData();
      refreshGraphData();
      refreshBacklogData();
      break;
    // queue_changed / message_received / agent_changed: consumed by the
    // views that own that data via subscribeWsEvents (queue view, messages
    // view, agent-activity store).
  }
}

// ---------------------------------------------------------------------------
// Shared event pump (both transports feed this)
// ---------------------------------------------------------------------------

/** Sequence number of the last received event. Sent as ?since= on reconnect
 *  so the server can replay any events we missed while disconnected. The
 *  server journal (P4) keeps seq monotonic across restarts. */
let lastSeq = 0;
// A known zero cursor is a valid resume point on a newly created lab.
let hasStreamCursor = false;

/** Events older than this are REPLAY (reconnect-after-sleep, fresh-load ring
 *  replay, journal catch-up), not live truth. Applying them as live patches
 *  makes experiments flicker through long-dead states — a phone waking after
 *  hours replays hundreds of lifecycle events, each fighting the fresh
 *  snapshot fetch. Stale events still reach subscribeWsEvents (the activity
 *  feed rebuilds from them, with correct ages via their server ts); they are
 *  just never applied to the data signals. One resnapshot at burst end
 *  brings the signals to current truth in a single repaint. */
const STALE_EVENT_MS = 90_000;
let staleBurstTimer: ReturnType<typeof setTimeout> | null = null;

function noteStaleReplay(): void {
  wsCatchingUp.value = true;
  if (staleBurstTimer !== null) clearTimeout(staleBurstTimer);
  // Debounced: each stale event pushes the deadline out, so however long the
  // burst is (mobile timer throttling included), we resnapshot exactly once.
  staleBurstTimer = setTimeout(() => {
    staleBurstTimer = null;
    wsCatchingUp.value = false;
    // Skip the resnapshot when one already started after the newest replayed
    // event (fresh load / reconnect: onopen's catchUp covers it). Saves a
    // second 4.8 MB /chart-data + 1.1 MB /graph fetch on every page load.
    if (newestStaleTsMs > lastCatchUpAt) catchUp();
    newestStaleTsMs = 0;
  }, 500);
}

function handleRawEvent(event: WsEvent): void {
  wsLastMessageAt.value = Date.now();
  if (typeof event.seq === "number" && event.seq >= 0) hasStreamCursor = true;
  if (typeof event.seq === "number" && event.seq > lastSeq) {
    lastSeq = event.seq;
  }
  const tsMs = typeof event.ts === "number" ? event.ts * 1000 : null;
  const stale = tsMs !== null && Date.now() - tsMs > STALE_EVENT_MS;
  if (stale) {
    if (tsMs! > newestStaleTsMs) newestStaleTsMs = tsMs!;
    noteStaleReplay();
  } else {
    applyEvent(event);
  }
  // Fan out the raw event to subscribers (never let one throw break the
  // stream or the other subscribers). Stale replay only reaches opt-ins.
  for (const [sub, wantsReplay] of _subscribers) {
    if (stale && !wantsReplay) continue;
    try { sub(event); } catch { /* ignore subscriber error */ }
  }
}

/** Newest server ts (ms) among stale events of the current replay burst, and
 *  when the last full resnapshot was STARTED (client clock). A burst whose
 *  events all predate the last snapshot needs no second resnapshot — the
 *  common case: onopen already called catchUp() and every replayed event is
 *  >STALE_EVENT_MS old by definition. */
let newestStaleTsMs = 0;
let lastCatchUpAt = 0;

function catchUp(): void {
  // Fill any gap accumulated while the stream was down.
  lastCatchUpAt = Date.now();
  refreshChartData();
  refreshGraphData();
  refreshBacklogData();
}

// ---------------------------------------------------------------------------
// Transport 1: WebSocket
// ---------------------------------------------------------------------------

let socket: WebSocket | null = null;
let reconnectTimer: ReturnType<typeof setTimeout> | null = null;
let started = false;

/** Consecutive failed WS connection attempts — 3 triggers the long-poll
 *  fallback. Reset on any successful open. */
let wsFailureStreak = 0;
const WS_FAILURES_BEFORE_FALLBACK = 3;

/** Backoff delay in ms. Doubles on each failure, caps at BACKOFF_MAX. */
let backoffMs = 1_000;
const BACKOFF_MAX = 30_000;

function buildUrl(): string {
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const params = new URLSearchParams();
  if (lastSeq > 0) params.set("since", String(lastSeq));
  const qs = params.toString();
  return `${proto}//${location.host}/api/v1/ws${qs ? "?" + qs : ""}`;
}

function scheduleReconnect(): void {
  if (!started) return;
  if (wsAuthFailed.value) return; // permanent failure, don't retry
  if (wsFailureStreak >= WS_FAILURES_BEFORE_FALLBACK) {
    startLongPoll();
    return;
  }
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    connect();
  }, backoffMs);
  // Exponential backoff with cap
  backoffMs = Math.min(backoffMs * 2, BACKOFF_MAX);
}

async function connect(): Promise<void> {
  if (socket && (socket.readyState === WebSocket.OPEN || socket.readyState === WebSocket.CONNECTING)) {
    return; // already connected or connecting
  }

  let opened = false;
  try {
    await prepareWsSession();
    if (!started) return;
    if (socket && (socket.readyState === WebSocket.OPEN || socket.readyState === WebSocket.CONNECTING)) return;
    socket = new WebSocket(buildUrl());
  } catch {
    wsFailureStreak++;
    scheduleReconnect();
    return;
  }

  socket.onopen = () => {
    opened = true;
    wsFailureStreak = 0;
    backoffMs = 1_000;
    stopLongPoll(); // WS wins; the fallback loop can stop
    wsConnected.value = true;
    transportMode.value = "ws";
    catchUp();
  };

  socket.onmessage = (ev: MessageEvent) => {
    let event: WsEvent;
    try {
      event = JSON.parse(ev.data as string) as WsEvent;
    } catch {
      return; // ignore malformed frames
    }
    handleRawEvent(event);
  };

  socket.onclose = (ev: CloseEvent) => {
    socket = null;
    if (transportMode.value === "ws") {
      wsConnected.value = false;
      transportMode.value = "down";
    }

    if (ev.code === 1008) {
      // Policy violation — auth failed; surface to user and stop retrying
      wsAuthFailed.value = true;
      return;
    }
    if (!opened) wsFailureStreak++;
    scheduleReconnect();
  };

  socket.onerror = () => {
    // onerror is always followed by onclose, which handles reconnect
  };
}

// ---------------------------------------------------------------------------
// Transport 2: long-poll GET /api/v1/events
// ---------------------------------------------------------------------------

let pollAbort: AbortController | null = null;
let pollActive = false;
let upgradeTimer: ReturnType<typeof setInterval> | null = null;
/** How often the fallback re-tries a WS upgrade while long-polling. */
const UPGRADE_RETRY_MS = 60_000;

function startLongPoll(): void {
  if (pollActive || !started) return;
  pollActive = true;
  transportMode.value = "poll";
  pollAbort = new AbortController();
  void longPollLoop(pollAbort.signal);
  // Keep trying to upgrade back to WS in the background.
  upgradeTimer = setInterval(() => {
    if (started && !wsAuthFailed.value) connect();
  }, UPGRADE_RETRY_MS);
}

function stopLongPoll(): void {
  if (!pollActive) return;
  pollActive = false;
  pollAbort?.abort();
  pollAbort = null;
  if (upgradeTimer !== null) {
    clearInterval(upgradeTimer);
    upgradeTimer = null;
  }
}

async function longPollLoop(abort: AbortSignal): Promise<void> {
  let errorStreak = 0;
  catchUp();
  wsConnected.value = true;
  while (pollActive && started && !abort.aborted) {
    try {
      const resp = await fetch(
        hasStreamCursor
          ? `/api/v1/events?since=${lastSeq}&timeout=25`
          : "/api/v1/events?recent=true&timeout=0",
        { signal: abort, headers: { "X-The-Lab-Source": "dashboard" } },
      );
      if (resp.status === 401 || resp.status === 403) {
        wsAuthFailed.value = true;
        wsConnected.value = false;
        transportMode.value = "down";
        stopLongPoll();
        return;
      }
      if (!resp.ok) throw new Error(`events ${resp.status}`);
      const data = await resp.json() as { events?: WsEvent[]; seq?: number };
      for (const ev of data.events ?? []) handleRawEvent(ev);
      if (typeof data.seq === "number" && data.seq >= 0) {
        hasStreamCursor = true;
        if (data.seq > lastSeq) lastSeq = data.seq;
      }
      errorStreak = 0;
      wsConnected.value = true;
      if (transportMode.value !== "ws") transportMode.value = "poll";
    } catch {
      if (abort.aborted) return;
      errorStreak++;
      if (errorStreak >= 2 && transportMode.value === "poll") {
        wsConnected.value = false;
        transportMode.value = "down";
      }
      await new Promise((r) => setTimeout(r, Math.min(5_000 * errorStreak, 30_000)));
    }
  }
}

// ---------------------------------------------------------------------------
// Public API
// ---------------------------------------------------------------------------

function onVisibilityWake(): void {
  if (document.hidden || !started || wsAuthFailed.value) return;
  // Mobile browsers kill background sockets without a clean close event —
  // on wake, don't sit out a 30s backoff: reconnect NOW.
  const wsAlive = socket !== null && socket.readyState === WebSocket.OPEN;
  if (wsAlive || pollActive) return;
  if (reconnectTimer !== null) {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }
  backoffMs = 1_000;
  connect();
}

/** Start the event-stream connection manager. Safe to call multiple times. */
export function startWs(): void {
  if (started) return;
  started = true;
  // Let the pollers read stream health without an import cycle.
  _setStreamHealthProbe(() => wsConnected.value);
  document.addEventListener("visibilitychange", onVisibilityWake);
  connect();
}

/** Stop the event stream and cancel any pending reconnect. */
export function stopWs(): void {
  started = false;
  document.removeEventListener("visibilitychange", onVisibilityWake);
  if (staleBurstTimer !== null) {
    clearTimeout(staleBurstTimer);
    staleBurstTimer = null;
    wsCatchingUp.value = false;
  }
  if (reconnectTimer !== null) {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }
  stopLongPoll();
  if (socket) {
    socket.onclose = null; // prevent reconnect from close handler
    socket.close();
    socket = null;
  }
  wsConnected.value = false;
  transportMode.value = "down";
}
