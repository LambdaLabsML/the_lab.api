// ------------------------------------------------------------
// Live agent-activity store.
//
// Turns the raw WS event stream (experiment_*, message_received,
// note_added, idea_changed, agent_api_call, …) plus the periodic
// /agents poll into two reactive views:
//
//   activityFeed  — a global, newest-first ring buffer of normalized
//                   events (drives the grouped activity feed).
//   agentStates   — per-agent current action + recent trail + role/idea/
//                   listening/live flags (drives the agent tree).
//
// Attribution: message/api_call events name their actor directly
// (from_agent / agent_id); experiment/note/idea events are attributed to
// whichever live agent currently has that idea checked out.
// ------------------------------------------------------------

import { claimHoverPreview, releaseHoverPreview } from "../lib/hooks/use-hover-preview";
import { signal } from "@preact/signals";
import { subscribeWsEvents, wsConnected } from "./ws";
import { listAgents } from "./api";
import type { AgentEntry } from "../lib/types";
import { registerAgents } from "../lib/colors";

export interface ActivityEvent {
  key: string;            // stable unique id (for keyed rendering)
  ts: number;             // epoch ms
  agentId: string | null; // attributed actor (null = system / unattributed)
  kind: string;           // running | done | failed | queued | message | note | idea | api | cancelled
  glyph: string;          // ▶ ✓ ✗ ◽ ↔ ✎ ◆ ⟳
  text: string;           // one-line description
  tone?: string;          // ui tone: good | bad | warn | accent | neutral
  ideaId?: number;
  expLabel?: string;      // experiment label for exp-* events (drives currentExp)
  msgTo?: string;         // message recipient ("all" or agent id) — styled as a pill
  msgBody?: string;       // message excerpt without the routing
  msgId?: number;         // inbox id (drives hover preview + click-to-focus)
}

/** Hover preview of a message, shown as an overlay in the main area. */
export interface MessagePreview {
  id: number | null;
  from: string | null;
  to: string;
  body: string;          // best available text (excerpt until the fetch lands)
  ts: number;
  full: boolean;         // body is the complete message text
}

/** Currently hover-previewed message (null = hidden). */
export const messagePreview = signal<MessagePreview | null>(null);

/** Viewport rect of the row that opened the preview — the card renders to its
 *  right, vertically centered, clamped to the screen. */
export const previewAnchor = signal<{ top: number; bottom: number; right: number } | null>(null);

function setAnchor(el?: Element | null): void {
  if (!el) { previewAnchor.value = null; return; }
  const r = el.getBoundingClientRect();
  previewAnchor.value = { top: r.top, bottom: r.bottom, right: r.right };
}

/** Message id the Messages tool should scroll to + expand (consumed there). */
export const focusMessageId = signal<number | null>(null);

// Full message texts by id, fetched lazily on hover (WS events carry only an
// 80-char excerpt).
const _fullMsgCache: Record<number, { from: string | null; to: string; text: string; ts: number }> = {};

/** Show the preview for a message event; fetches the full text lazily. */
export function showMessagePreview(ev: ActivityEvent, anchorEl?: Element | null): void {
  setAnchor(anchorEl);
  const id = ev.msgId ?? null;
  const base: MessagePreview = {
    id,
    from: ev.agentId,
    to: ev.msgTo ?? "?",
    body: ev.msgBody ?? "",
    ts: ev.ts,
    full: false,
  };
  const cached = id != null ? _fullMsgCache[id] : undefined;
  messagePreview.value = cached
    ? { id, from: cached.from, to: base.to, body: cached.text, ts: cached.ts || ev.ts, full: true }
    : base;
  if (id != null && !cached) {
    import("./api").then(({ listMessages }) => listMessages(100)).then((msgs) => {
      for (const m of msgs) {
        _fullMsgCache[m.id] = {
          from: m.from_agent ?? m.from_role ?? null,
          to: m.to === "all" ? "all" : m.to.replace(/^agent:|^role:/, ""),
          text: m.text,
          ts: Date.parse(m.created_at) || 0,
        };
      }
      const hit = _fullMsgCache[id];
      // Only update if this message is still the one being hovered.
      if (hit && messagePreview.value?.id === id) {
        messagePreview.value = {
          id, from: hit.from, to: hit.to || base.to, body: hit.text,
          ts: hit.ts || base.ts, full: true,
        };
      }
    }).catch(() => { /* keep the excerpt */ });
  }
}

/** Show the preview for a message referenced by id (e.g. "msg 5510" in a
 *  message text); fetches it. Unknown ids say so instead of showing a card. */
export function showMessagePreviewById(id: number, anchorEl?: Element | null): void {
  setAnchor(anchorEl);
  const cached = _fullMsgCache[id];
  messagePreview.value = cached
    ? { id, from: cached.from, to: cached.to, body: cached.text, ts: cached.ts, full: true }
    : { id, from: null, to: "…", body: "", ts: 0, full: false };
  if (cached) return;
  import("./api").then(({ getMessage }) => getMessage(id)).then((m) => {
    const hit = _fullMsgCache[id] = {
      from: m.from_agent ?? m.from_role ?? null,
      to: m.to === "all" ? "all" : m.to.replace(/^agent:|^role:/, ""),
      text: m.text,
      ts: Date.parse(m.created_at) || 0,
    };
    // Only update if this message is still the one being hovered.
    if (messagePreview.value?.id === id) {
      messagePreview.value = { id, from: hit.from, to: hit.to, body: hit.text, ts: hit.ts, full: true };
    }
  }).catch(() => {
    if (messagePreview.value?.id === id) {
      messagePreview.value = { id, from: null, to: "—", body: `No message #${id} (or not visible).`, ts: 0, full: true };
    }
  });
}

export function hideMessagePreview(): void {
  messagePreview.value = null;
  previewAnchor.value = null;
}

export interface ApiCall {
  method: string;
  path: string;    // /api/v1 prefix stripped
  status?: number;
  ts: number;
  durationMs?: number;   // server-side handler time
  respBytes?: number;    // response body size (≈ tokens × 4)
  respKeys?: string[];   // top-level keys of the JSON result
}

/** Hover preview of a lab call (the sidebar's ⟳ rows). */
export interface CallPreview {
  agentId: string;
  call: ApiCall;
}

/** Currently hover-previewed lab call (null = hidden). */
export const callPreview = signal<CallPreview | null>(null);

export function showCallPreview(agentId: string, call: ApiCall, anchorEl?: Element | null): void {
  setAnchor(anchorEl);
  callPreview.value = { agentId, call };
}
export function hideCallPreview(): void {
  callPreview.value = null;
  previewAnchor.value = null;
}

/** Hover preview of a RUNNING experiment: live counters + log tail. */
export interface RunPreview {
  label: string;
  ideaId: number;
  pct?: number;
  progress?: Record<string, unknown> | null;
  heartbeat?: Record<string, unknown> | null;
  logTail?: string | null;
  loaded: boolean;
}

export const runPreview = signal<RunPreview | null>(null);
const runPreviewOwner = {};

export function showRunPreview(
  exp: { label: string; ideaId: number; pct?: number },
  anchorEl?: Element | null,
): void {
  if (!claimHoverPreview(runPreviewOwner, hideRunPreview)) return;
  setAnchor(anchorEl);
  runPreview.value = { ...exp, loaded: false };
  const label = exp.label;
  import("./api").then(({ getExperimentProgress, getExperimentLog }) =>
    Promise.all([
      getExperimentProgress(label).catch(() => null),
      getExperimentLog(label, 12).catch(() => null),
    ]),
  ).then(([prog, log]) => {
    // Only update if this run is still the one being hovered.
    if (runPreview.value?.label !== label) return;
    runPreview.value = {
      ...runPreview.value,
      progress: (prog?.progress as Record<string, unknown>) ?? null,
      heartbeat: (prog?.heartbeat as Record<string, unknown>) ?? null,
      logTail: log?.log ?? null,
      loaded: true,
    };
  }).catch(() => { /* keep the shell */ });
}

export function hideRunPreview(): void {
  releaseHoverPreview(runPreviewOwner);
  runPreview.value = null;
  previewAnchor.value = null;
}

export interface AgentState {
  presence?: AgentEntry["activity"];
  agentId: string;
  role: string;
  ideaId: number | null;
  listening: boolean;
  live: boolean;            // pid != null (registry — info only, not "active")
  active: boolean;          // seen activity within ACTIVE_WINDOW_MS, or listening
  current: ActivityEvent | null;   // latest meaningful action
  currentExp: string | null;       // label of the running experiment (persists past other events)
  recent: ActivityEvent[];  // newest-first, capped
  apiCalls: ApiCall[];      // last labapi/MCP calls, newest-first
  pendingCall: ApiCall | null;  // long-poll call in flight right now (e.g. /wait)
  lastActiveTs: number;     // epoch ms of most recent activity (0 = none seen)
  /** Most recent OWN action (api call / message / exp event) — drives the
   *  "thinking…" state. Passive signals (experiment heartbeats) refresh
   *  lastActiveTs but NOT this, so an agent waiting on a running experiment
   *  doesn't read as perpetually thinking. */
  lastWorkTs: number;
}

const FEED_MAX = 120;
const PER_AGENT_MAX = 12;  // events kept per agent (expanded rows page via the stepper)
const API_KEEP = 12;       // labapi/MCP calls kept per agent
// "Active" = we've seen activity from the agent this recently. Purely
// client-side (doesn't trust registry pid/pruning), so quiet/old agents drop
// off both the sidebar and the feed on their own.
const ACTIVE_WINDOW_MS = 120_000;
// Events that prove an agent is working but aren't worth their own feed line —
// they only refresh recency (progress heartbeats, log growth).
const TOUCH_TYPES = new Set(["experiment_progress_updated", "experiment_log_updated"]);

/** Global newest-first activity feed (structure B). */
export const activityFeed = signal<ActivityEvent[]>([]);
/** Per-agent state keyed by agent_id (structure A). */
export const agentStates = signal<Record<string, AgentState>>({});

// --- internal indexes -------------------------------------------------------
let _ideaToAgent: Record<number, string> = {};   // idea_id -> agent_id (live)
let _agentMeta: Record<string, AgentEntry> = {};  // agent_id -> entry
let _lastActive: Record<string, number> = {};     // agent_id -> epoch ms of last activity
let _apiByAgent: Record<string, ApiCall[]> = {};   // agent_id -> last API calls (newest-first)
let _pendingByAgent: Record<string, ApiCall> = {}; // agent_id -> in-flight long-poll call
let _curExp: Record<string, string | null> = {};   // agent_id -> running experiment label
let _seq = 0;
let _started = false;
let _pollTimer: ReturnType<typeof setInterval> | null = null;

let _lastWork: Record<string, number> = {};        // agent_id -> last OWN action

function touch(agentId: string | null | undefined, ts?: number): void {
  if (agentId) _lastActive[agentId] = Math.max(_lastActive[agentId] ?? 0, ts ?? Date.now());
}

/** An agent's own action (call/message/event) — counts toward "thinking".
 *  Uses the EVENT time, so a replayed backlog on page load doesn't fake
 *  freshness. */
function work(agentId: string | null | undefined, ts?: number): void {
  if (agentId) {
    const t = ts ?? Date.now();
    _lastActive[agentId] = Math.max(_lastActive[agentId] ?? 0, t);
    _lastWork[agentId] = Math.max(_lastWork[agentId] ?? 0, t);
  }
}

/** Real event time: the broadcaster stamps ts (epoch seconds); reconnect
 *  replays arrive in a burst, so arrival time is wrong for ages. */
function evTime(ev: Record<string, unknown>): number {
  return typeof ev.ts === "number" ? Math.round((ev.ts as number) * 1000) : Date.now();
}

function agentForIdea(ideaId: unknown): string | null {
  return typeof ideaId === "number" ? _ideaToAgent[ideaId] ?? null : null;
}

function excerpt(s: unknown, n = 52): string {
  return String(s ?? "").replace(/\s+/g, " ").trim().slice(0, n);
}

function nextKey(): string {
  _seq += 1;
  return `${Date.now()}-${_seq}`;
}

// Map a raw WS event to a normalized ActivityEvent (or null to ignore).
function normalize(ev: Record<string, unknown>): ActivityEvent | null {
  const type = String(ev.type ?? "");
  const ideaId = typeof ev.idea_id === "number" ? (ev.idea_id as number) : undefined;
  const byIdea = ideaId != null ? _ideaToAgent[ideaId] ?? null : null;
  const base = { key: nextKey(), ts: evTime(ev), ideaId };

  const expLabel = String(ev.label ?? ev.experiment_id ?? "") || undefined;
  switch (type) {
    case "experiment_started":
      return { ...base, agentId: byIdea, kind: "running", glyph: "▶", tone: "accent",
        expLabel, text: `started exp/${expLabel ?? "?"}` };
    case "experiment_finished": {
      const status = String(ev.status ?? "");
      const ok = status === "completed";
      const msg = ev.status_msg ? ` — ${excerpt(ev.status_msg, 40)}` : "";
      return { ...base, agentId: byIdea, kind: ok ? "done" : "failed",
        glyph: ok ? "✓" : "✗", tone: ok ? "good" : "bad",
        expLabel, text: `exp/${expLabel ?? "?"} ${status || "finished"}${msg}` };
    }
    case "experiment_cancelled":
      return { ...base, agentId: byIdea, kind: "cancelled", glyph: "✗", tone: "warn",
        expLabel, text: `cancelled exp/${expLabel ?? "?"}` };
    case "experiment_queued":
      return { ...base, agentId: byIdea, kind: "queued", glyph: "◽", tone: "neutral",
        expLabel, text: `queued exp/${expLabel ?? "?"}` };
    case "message_received":
    case "message": {
      const from = (ev.from_agent as string) || (ev.from_role as string) || null;
      const to = ev.to === "all" ? "all" : String(ev.to ?? "").replace(/^agent:|^role:/, "");
      // Agents often prefix their text with "[from → to]" — we already render
      // the routing, so strip the prefix instead of saying it twice. The ↔
      // glyph carries direction; "@to" avoids a second arrow symbol.
      const raw = String(ev.text ?? "").replace(/^\s*\[[^\]]{0,60}\]\s*/, "");
      const body = excerpt(raw, 40);
      return { ...base, agentId: from, kind: "message", glyph: "↔", tone: "accent",
        msgTo: to || "?", msgBody: body,
        msgId: typeof ev.id === "number" ? (ev.id as number) : undefined,
        text: body ? `@${to || "?"} "${body}"` : `@${to || "?"}` };
    }
    case "note_added":
      return { ...base, agentId: byIdea, kind: "note", glyph: "✎", tone: "neutral",
        text: `note on idea/${ideaId ?? "?"}${ev.level ? ` (${ev.level})` : ""}` };
    case "idea_changed":
      return { ...base, agentId: byIdea, kind: "idea", glyph: "◆", tone: "neutral",
        text: `idea/${ideaId ?? "?"} ${ev.change ?? "updated"}` };
    default:
      return null;   // api_call (per-agent, below), queue_changed, ping, init: not feed lines
  }
}

function mkState(id: string): AgentState {
  const entry = _agentMeta[id];
  return {
    agentId: id,
    presence: entry?.activity,
    role: entry?.role || "agent",
    ideaId: entry?.current_idea?.id ?? null,
    listening: !!entry?.listening,
    live: entry?.pid != null,
    active: false,
    current: null,
    currentExp: _curExp[id] ?? null,
    recent: [],
    apiCalls: _apiByAgent[id] ?? [],
    pendingCall: _pendingByAgent[id] ?? null,
    lastActiveTs: Math.max(_lastActive[id] ?? 0, Date.parse(entry?.activity?.last_activity_at || "") || 0),
    lastWorkTs: _lastWork[id] ?? 0,
  };
}

// Coalescing window for agentStates rebuilds triggered by the api_call trail.
// Each rebuild reassigns the signal and re-renders the whole agent tree, and
// api_call events are unbounded in rate: a client that re-waits the moment
// /wait returns produced ~36 calls/s (pending + completion each), i.e. ~70
// repaints/s, which reads as flicker — and the in-flight /wait row toggled on
// and off with it. Collapsing bursts to ~5 repaints/s keeps the panel readable
// without dropping any state: the tick always rebuilds from current data.
const REBUILD_COALESCE_MS = 200;
let _rebuildTimer: number | null = null;

function scheduleAgentStatesRebuild(): void {
  if (_rebuildTimer !== null) return;
  _rebuildTimer = window.setTimeout(() => {
    _rebuildTimer = null;
    rebuildAgentStates(activityFeed.value);
  }, REBUILD_COALESCE_MS);
}

function rebuildAgentStates(events: ActivityEvent[]): void {
  // A pending rebuild is now redundant — this call supersedes it.
  if (_rebuildTimer !== null) {
    window.clearTimeout(_rebuildTimer);
    _rebuildTimer = null;
  }
  const now = Date.now();
  // A pending long-poll that never saw its completion (socket drop, agent
  // gone) shouldn't spin forever — expire after 15min.
  for (const [id, c] of Object.entries(_pendingByAgent)) {
    if (now - c.ts > 15 * 60_000) delete _pendingByAgent[id];
  }
  const next: Record<string, AgentState> = {};
  // Only REAL registered agents get a state — attribute events to them by their
  // agent id. This drops phantom role-keyed entries (a pre-enrichment message
  // event that only carried from_role) so we always show the real agent id.
  for (const id of Object.keys(_agentMeta)) next[id] = mkState(id);
  for (const e of events) {
    if (!e.agentId || !next[e.agentId]) continue;   // ignore non-agent / unknown
    const st = next[e.agentId];
    if (st.recent.length < PER_AGENT_MAX) st.recent.push(e);
    if (!st.current) st.current = e;                 // first (newest) = current action
  }
  for (const st of Object.values(next)) {
    st.currentExp = _curExp[st.agentId] ?? null;
  }
  // Recency-based "active": trust observed activity, not the registry pid.
  for (const st of Object.values(next)) {
    st.lastActiveTs = Math.max(_lastActive[st.agentId] ?? 0, st.lastActiveTs);
    st.lastWorkTs = _lastWork[st.agentId] ?? 0;
    st.active = st.presence ? st.presence.working : st.listening || (st.lastActiveTs > 0 && now - st.lastActiveTs < ACTIVE_WINDOW_MS);
  }
  registerAgents(Object.keys(next));
  agentStates.value = next;
}

const EXP_KINDS = new Set(["running", "done", "failed", "queued", "cancelled"]);

function pushEvent(e: ActivityEvent): void {
  // Dedup guard: the backend has (had) double-emit paths (experiment_started
  // from dispatch+start, message re-broadcasts) — an identical line from the
  // same agent within 10s is the same event, not new activity.
  const dup = activityFeed.value.slice(0, 8).some(
    (p) => p.agentId === e.agentId && p.kind === e.kind && p.text === e.text && e.ts - p.ts < 10_000,
  );
  if (dup) return;
  work(e.agentId, e.ts);   // own action — counts toward "thinking"
  // Track the running experiment per agent.
  if (e.agentId) {
    if (EXP_KINDS.has(e.kind)) {
      if (e.kind === "running" && e.expLabel) _curExp[e.agentId] = e.expLabel;
      else if ((e.kind === "done" || e.kind === "failed" || e.kind === "cancelled")
        && (!e.expLabel || _curExp[e.agentId] === e.expLabel)) {
        _curExp[e.agentId] = null;
      }
    }
  }
  const feed = [e, ...activityFeed.value].slice(0, FEED_MAX);
  activityFeed.value = feed;
  rebuildAgentStates(feed);
}

let _agentsInflight: Promise<void> | null = null;
let _agentsAgain = false;

/** Coalesced: concurrent callers share one request, and calls that arrive
 *  while it is in flight collapse into ONE trailing refetch. */
function pollAgents(): Promise<void> {
  if (_agentsInflight) { _agentsAgain = true; return _agentsInflight; }
  _agentsInflight = _pollAgentsOnce().finally(() => {
    _agentsInflight = null;
    if (_agentsAgain) { _agentsAgain = false; void pollAgents(); }
  });
  return _agentsInflight;
}

async function _pollAgentsOnce(): Promise<void> {
  try {
    const agents = await listAgents();
    const meta: Record<string, AgentEntry> = {};
    const idea2agent: Record<number, string> = {};
    for (const a of agents) {
      meta[a.agent_id] = a;
      if (a.current_idea?.id != null) idea2agent[a.current_idea.id] = a.agent_id;
    }
    _agentMeta = meta;
    _ideaToAgent = idea2agent;
    rebuildAgentStates(activityFeed.value);   // refresh roster + attribution
  } catch {
    /* keep last-known roster on transient failure */
  }
}

/** Start the activity store (idempotent). Call once on app mount. */
export function startAgentActivity(): void {
  if (_started) return;
  _started = true;
  subscribeWsEvents((raw) => {
    const ev = raw as Record<string, unknown>;
    const type = String(ev.type);

    // Per-agent API/MCP endpoint trail (last N). Not a feed line — shown nested
    // under the agent in the tree.
    if (type === "agent_api_call") {
      const aid = ev.agent_id as string | undefined;
      if (aid) {
        const call: ApiCall = {
          method: String(ev.method ?? "GET"),
          path: String(ev.path ?? "").replace(/^\/api\/v1/, "") || "/",
          status: typeof ev.status === "number" ? (ev.status as number) : undefined,
          ts: evTime(ev),
          durationMs: typeof ev.duration_ms === "number" ? (ev.duration_ms as number) : undefined,
          respBytes: typeof ev.resp_bytes === "number" ? (ev.resp_bytes as number) : undefined,
          respKeys: Array.isArray(ev.resp_keys) ? (ev.resp_keys as string[]) : undefined,
        };
        if (ev.pending) {
          // Long-poll started (e.g. /wait) — show it as in-flight until the
          // completion event for the same path arrives.
          _pendingByAgent[aid] = call;
        } else {
          if (_pendingByAgent[aid]?.path === call.path) delete _pendingByAgent[aid];
          _apiByAgent[aid] = [call, ...(_apiByAgent[aid] ?? [])].slice(0, API_KEEP);
        }
        work(aid, call.ts);   // own action — counts toward "thinking"
        // Coalesced: this is the one unbounded-rate event type.
        scheduleAgentStatesRebuild();
      }
      return;
    }

    // Roster changes push now (P2.1): refetch the enriched roster right away
    // instead of waiting for the reconcile tick.
    if (type === "agent_changed") {
      // Replayed history (page load) must not refetch once per old event —
      // the initial pollAgents() below already has the current roster.
      if (Date.now() - evTime(ev) < 90_000) pollAgents();
      return;
    }

    const norm = normalize(ev);
    if (norm) { pushEvent(norm); return; }
    // Touch-only events (progress/log heartbeats) keep a running agent "active"
    // without adding feed noise.
    if (TOUCH_TYPES.has(type)) {
      const idea = agentForIdea(ev.idea_id);
      if (idea) { touch(idea, evTime(ev)); scheduleAgentStatesRebuild(); }
    }
  }, { replay: true });   // rebuilds the feed from history
  pollAgents();
  // Reconcile tick: refreshes the roster AND lets the time-based `active`
  // window expire for agents that went quiet. agent_changed events cover
  // the fast path, so this stays slow while the stream is healthy; state
  // recompute between polls is driven by the events themselves.
  const tick = () => {
    _pollTimer = setTimeout(() => {
      pollAgents().finally(tick);
    }, wsConnected.value ? 30_000 : 5_000);
  };
  tick();
}

export function stopAgentActivity(): void {
  if (_pollTimer) { clearTimeout(_pollTimer); _pollTimer = null; }
  _started = false;
}
