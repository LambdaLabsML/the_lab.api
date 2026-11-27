import { ideasDataVisible, researchDataVisible, researchPreviewAllowed, subscribeDataDemand } from "./data-demand";
import { knownExperimentLabels } from "./references";
// ------------------------------------------------------------
// Centralized polling setup.
//
// Call `startPolling()` once (e.g. in the App component's
// useEffect) to kick off periodic fetches.  Each interval
// writes fresh data into the corresponding signal.
//
// Concurrent-call coalescing: each pollFoo() shares a single
// in-flight Promise, so overlapping callers (e.g. the initial
// startPolling fire + a manual refresh triggered around the
// same time) all piggy-back on one network request instead of
// firing the API multiple times.
//
// Polling is RECONCILIATION, not the data plane: WS events patch the
// signals directly (see patchExperiment/patchIdea below and ws.ts), so
// while the event stream is healthy the pollers stretch to slow
// reconcile intervals; they tighten when the stream is down. All timers
// pause while the tab is hidden and fire immediately on return.
//
//   poller    connected   disconnected
//   backlog     60 s         10 s
//   graph       90 s         15 s
//   chart      120 s         30 s
//   log         60 s         15 s
//   costs       60 s         60 s   (pull-sampled server-side; no events)
// ------------------------------------------------------------

import { getBacklog, getResearchData, getResearchText, getAllIdeas, getExperimentProgress, type KnownIdeaText } from "./api";
import { batch, signal } from "@preact/signals";
import { progressPct } from "../lib/progress";
import { resetGlobalBestBeforeCache, setMetricDirectionOverrides } from "../lib/colors";
import {
  backlogData,
  graphData,
  researchTextReady,
  allExperiments,
  allIdeas,
  logEntries,
  runningProgress,
  agentCostMap,
  totalAgentCost,
  totalAgentTokens,
  totalAgentInputTokens,
  totalAgentOutputTokens,
} from "./signals";
import type { AgentCostEntry } from "./signals";
// chartOpen and currentView no longer needed — dockview manages panel visibility
import type { IdeaNode, Experiment, LogEntry, IdeaDetail } from "../lib/types";

// ---------------------------------------------------------------------------
// Internal timer handles
// ---------------------------------------------------------------------------

type Poller = { fn: () => Promise<void>; fastMs: number; slowMs: number };
let pollTimers: ReturnType<typeof setTimeout>[] = [];
let pollersStarted = false;

/** Live view of stream health, set by ws.ts (avoids an import cycle). */
let streamHealthy = () => false;
export function _setStreamHealthProbe(fn: () => boolean): void {
  streamHealthy = fn;
}

// ---------------------------------------------------------------------------
// In-flight promise guards — ensure overlapping callers share one request.
// Each guard holds the Promise for an ongoing fetch and is cleared when it
// settles.  Subsequent calls while a fetch is pending return the same Promise.
// ---------------------------------------------------------------------------

let backlogInflight: Promise<void> | null = null;
let chartInflight: Promise<void> | null = null;
let reconcileRequested = false;
let initialPreviewRequested = false;
/** A direct Ideas open can use the small list until any graph load begins. */
export function hasResearchDataStarted(): boolean { return initialPreviewRequested; }
export const ideasListReady = signal(false);
export const ideasListError = signal(false);
let focusedIdeasInflight: Promise<void> | null = null;
let focusedIdeasEtag: string | null = null;
let focusedIdeasText: KnownIdeaText | undefined;
let focusedIdeaPatches: Map<number, Partial<IdeaNode> & { id: number }> | null = null;
let focusedIdeaPatchOverflow = false;
let researchPatchOverflow = false;
// Live events received while a snapshot travels must win when it arrives.
let researchPatches: (() => void)[] | null = null;
function recordResearchPatch(replay: () => void): void {
  if (!researchPatches || researchPatchOverflow) return;
  if (researchPatches.length >= 4096) {
    // Bound memory even on a stalled connection with a busy event stream.
    researchPatchOverflow = true;
    researchPatches = [];
  } else researchPatches.push(replay);
}
let appliedResearch: Awaited<ReturnType<typeof getResearchData>> | null = null;
let logInflight: Promise<void> | null = null;
let agentCostInflight: Promise<void> | null = null;
let costRetry: ReturnType<typeof setTimeout> | null = null;

// Shared list-ideas fetch — used by pollLog. Exposed so callers can await
// the same list-response if one is already in flight.
let ideasListInflight: Promise<IdeaDetail[]> | null = null;

// Fields the log view actually needs — everything else (experiment_summary,
// latest_metrics, tags, branch, parent_ids, …) is fetched on demand when the
// detail panel opens. On a large lab this cuts the /ideas response from
// several MB down to a few KB.
const LOG_IDEA_FIELDS = "id,status,description,created_at,conclusion,notes";

async function fetchIdeasList(): Promise<IdeaDetail[]> {
  if (ideasListInflight) return ideasListInflight;
  ideasListInflight = (async () => {
    try {
      return await getAllIdeas(LOG_IDEA_FIELDS);
    } finally {
      ideasListInflight = null;
    }
  })();
  return ideasListInflight;
}

// ---------------------------------------------------------------------------
// Individual fetch-and-update helpers
// ---------------------------------------------------------------------------

function pollBacklog(): Promise<void> {
  if (backlogInflight) return backlogInflight;
  backlogInflight = (async () => {
    try {
      backlogData.value = await getBacklog();
    } catch {
      // Network error — keep stale data.
    } finally {
      backlogInflight = null;
    }
  })();
  return backlogInflight;
}

function pollGraph(): Promise<void> {
  // Graph and chart are one snapshot; concurrent refreshes share its request.
  return pollChartData();
}

/** Existing projected endpoint: exact idea text, without graph/chart metrics. */
function pollFocusedIdeas(): Promise<void> {
  if (!ideasDataVisible || hasResearchDataStarted()) return Promise.resolve();
  if (focusedIdeasInflight) return focusedIdeasInflight;
  focusedIdeasInflight = (async () => {
    focusedIdeaPatches = new Map();
    focusedIdeaPatchOverflow = false;
    try {
      const headers: Record<string, string> = { "X-The-Lab-Source": "dashboard" };
      if (focusedIdeasEtag) headers["If-None-Match"] = focusedIdeasEtag;
      const response = await fetch("/api/v1/ideas?fields=id%2Cstatus%2Cdescription", { headers });
      const textVersion = response.headers.get("X-The-Lab-Text-Version");
      if (response.status === 304) {
        if (textVersion && focusedIdeasText) focusedIdeasText = { ...focusedIdeasText, textVersion };
        ideasListError.value = false;
        return;
      }
      if (!response.ok) throw new Error(`Ideas returned ${response.status}`);
      const etag = response.headers.get("ETag");
      if (etag && etag === focusedIdeasEtag) {
        void response.body?.cancel();
        if (textVersion && focusedIdeasText) focusedIdeasText = { ...focusedIdeasText, textVersion };
        ideasListError.value = false;
        return;
      }
      const rows = await response.json() as IdeaNode[];
      // Keep the server generation's raw text separate from the live model.
      // Event patches win publication but cannot become a suffix-join prefix.
      focusedIdeasText = textVersion && rows.every(row => row.description === null || typeof row.description === "string") ? {
        textVersion,
        descriptions: new Map(rows.map(row => [row.id, row.description])),
      } : undefined;
      // A graph request started while this list travelled. Retain raw text for
      // a version-checked join, but its snapshot now owns model publication.
      if (hasResearchDataStarted()) return;
      if (focusedIdeaPatchOverflow) throw new Error("Too many idea changes during listing");
      const updated: Record<number, IdeaNode> = {};
      const current = allIdeas.value;
      for (const row of rows) {
        const previous = current[row.id];
        updated[row.id] = previous && row.description === previous.description && row.status === previous.status
          ? previous : { ...previous, ...row };
      }
      for (const [id, patch] of focusedIdeaPatches ?? []) updated[id] = { ...updated[id], ...patch } as IdeaNode;
      const unchanged = Object.keys(current).length === Object.keys(updated).length && Object.keys(updated).every(id => updated[Number(id)] === current[Number(id)]);
      batch(() => { if (!unchanged) allIdeas.value = updated; ideasListReady.value = true; ideasListError.value = false; });
      focusedIdeasEtag = etag;
    } catch { ideasListError.value = true; }
    finally { focusedIdeaPatches = null; focusedIdeasInflight = null; }
  })();
  return focusedIdeasInflight;
}

function applyResearchSnapshot(snapshot: Awaited<ReturnType<typeof getResearchData>>): boolean {
  const patches = researchPatches ?? [];
  researchPatches = null;
  if (researchPatchOverflow) {
    researchPatchOverflow = false;
    reconcileRequested = true;
    return false;
  }
  if (snapshot === appliedResearch) return true;
  const { graph, chart: data } = snapshot;
  const running: Experiment[] = data.running.map(e => ({ ...e, _running: true }));
  const merged = [...data.experiments, ...running];
  merged.sort(compareExps);
  setMetricDirectionOverrides(data.metric_directions);
  resetGlobalBestBeforeCache();
  const progress: Record<string, number> = {};
  for (const e of running) {
    const pct = progressPct(e.metrics as Record<string, unknown> | undefined);
    if (typeof pct === "number") progress[e.label || String(e.id)] = pct;
  }
  batch(() => {
    const updated: Record<number, IdeaNode> = {};
    for (const node of graph.nodes) {
      const previous = allIdeas.value[node.id];
      updated[node.id] = { ...previous, ...node,
        // Keep exact text from the focused listing readable during an on-demand
        // graph preview. The untouched wire snapshot still owns suffix joins.
        description: !snapshot.textComplete && ideasListReady.value && previous ? previous.description : node.description };
    }
    graphData.value = graph;
    allIdeas.value = updated;
    allExperiments.value = !snapshot.textComplete && ideasListReady.value
      ? merged.map(exp => ({ ...exp, idea_description: updated[exp.idea_id]?.description ?? exp.idea_description }))
      : merged;
    runningProgress.value = progress;
    researchTextReady.value = snapshot.textComplete;
    for (const replay of patches) replay();
  });
  appliedResearch = snapshot;
  return true;
}

function pollChartData(): Promise<void> {
  if (!researchDataVisible) return Promise.resolve();
  if (chartInflight) return chartInflight;
  chartInflight = (async () => {
    try {
      researchPatches = [];
      const preview = appliedResearch == null && !initialPreviewRequested && researchPreviewAllowed;
      initialPreviewRequested = true;
      const snapshot = await getResearchData(preview);
      const previewPatches = researchPatches;
      if (!applyResearchSnapshot(snapshot)) return;
      if (!snapshot.textComplete) {
        // Hydration reconstructs the original wire preview. Carry its in-flight
        // event patches forward as well as events received during text transfer.
        researchPatches = previewPatches ?? [];
        // Begin the text transfer after publishing all graph nodes, edges and
        // metric rows. Direct Database opens request the full snapshot first.
        if (!applyResearchSnapshot(await getResearchText(snapshot, () => {
          // A version mismatch starts a new authoritative request; earlier
          // events are already included in that server generation.
          researchPatches = [];
          researchPatchOverflow = false;
        }, focusedIdeasText))) return;
      }
      const missing = allExperiments.value.filter(e => e._running &&
        progressPct(e.metrics as Record<string, unknown> | undefined) == null);
      await Promise.all(missing.map(async e => {
        const label = e.label || String(e.id);
        try {
          const response = await getExperimentProgress(label);
          // A newer live progress report always wins over this fallback read.
          if (runningProgress.value[label] == null && allExperiments.value.some(row => row._running && (row.label || String(row.id)) === label)) {
            const pct = progressPct(response.progress as Record<string, unknown> | undefined);
            if (typeof pct === "number") runningProgress.value = { ...runningProgress.value, [label]: pct };
          }
        } catch { /* Keep metrics already loaded. */ }
      }));
    } catch {
      // Keep the populated graph; retry the exact text/full snapshot next poll.
    } finally {
      researchPatches = null;
      researchPatchOverflow = false;
      chartInflight = null;
      if (reconcileRequested) { reconcileRequested = false; void pollChartData(); }
    }
  })();
  return chartInflight;
}

function pollLog(): Promise<void> {
  if (logInflight) return logInflight;
  logInflight = (async () => {
    try {
      // Use the list endpoint only — it already returns `experiment_summary`
      // plus insight/milestone notes per idea. We then pull full experiment
      // rows from the `allExperiments` signal (populated by pollChartData),
      // so we don't need to fetch /ideas/{id} per idea.
      const ideas = await fetchIdeasList();
      const entries: LogEntry[] = [];

      // Index experiments by idea_id so we can join them with ideas in O(n).
      const expByIdea: Record<number, Experiment[]> = {};
      for (const e of allExperiments.value) {
        const arr = expByIdea[e.idea_id] || (expByIdea[e.idea_id] = []);
        arr.push(e);
      }

      for (const idea of ideas) {
        // Idea created
        entries.push({
          type: "idea",
          time: idea.created_at,
          ideaId: idea.id,
          title: `Idea #${idea.id} created`,
          body: idea.description,
          status: idea.status,
          extra: idea.conclusion ? `Conclusion: ${idea.conclusion}` : undefined,
        });

        // Experiments (joined from the chart-data experiments signal)
        for (const e of expByIdea[idea.id] || []) {
          const t = e.finished_at || e.started_at || e.created_at || "";
          let suffix = ` ${e.status}`;
          if (e.status === "completed") suffix = " completed";
          else if (e.status === "failed") suffix = " failed";
          else if (e.status === "running") suffix = " running";
          entries.push({
            type: "experiment",
            time: t,
            ideaId: idea.id,
            title: `exp/${e.label || e.id}${suffix}`,
            body: e.description,
            status: e.status,
            metrics: e.metrics,
            runtime: e.runtime,
          });
        }

        // Notes from the list endpoint (insight + milestone levels only;
        // observation/debug levels are only loaded on the detail panel to
        // keep the list response small).
        for (const n of idea.notes || []) {
          entries.push({
            type: `note-${n.level || "observation"}`,
            time: n.created_at || "",
            ideaId: idea.id,
            title: n.level || "observation",
            body: n.text,
          });
        }
      }

      entries.sort((a, b) => (b.time || "").localeCompare(a.time || ""));
      logEntries.value = entries;
    } catch {
      // Network error — keep stale data.
    } finally {
      logInflight = null;
    }
  })();
  return logInflight;
}

// The log (ideas list + notes, ~2 MB on a 900-idea lab) is only rendered by
// LogView, so it is polled only while at least one LogView is mounted.
let logViewers = 0;

function pollLogIfViewed(): Promise<void> {
  return researchDataVisible && logViewers > 0 ? pollLog() : Promise.resolve();
}

/** Call from a LogView mount effect; returns the release fn for unmount. */
export function retainLogPolling(): () => void {
  logViewers++;
  if (logViewers === 1) void pollLog();
  return () => { logViewers = Math.max(0, logViewers - 1); };
}

// ---------------------------------------------------------------------------
// Agent cost polling — always-on, server-persisted in .the_lab/agent_costs.json
// ---------------------------------------------------------------------------

function lastReading(e: AgentCostEntry): { cost: number; inTok: number; outTok: number } {
  if (e.live && e.readings?.length) {
    const r = e.readings[e.readings.length - 1];
    return { cost: r.cost ?? 0, inTok: r.inTok, outTok: r.outTok };
  }
  return { cost: e.cost ?? 0, inTok: e.inTok ?? 0, outTok: e.outTok ?? 0 };
}

function recomputeTotals(map: Record<string, AgentCostEntry>): void {
  const vals = Object.values(map);
  if (!vals.length) return;
  let cost = 0, inTok = 0, outTok = 0;
  for (const e of vals) {
    const r = lastReading(e);
    cost += r.cost; inTok += r.inTok; outTok += r.outTok;
  }
  totalAgentCost.value = vals.some(entry => entry.cost_status === "loading" || entry.cost_complete === false) ? null : cost;
  totalAgentInputTokens.value = inTok;
  totalAgentOutputTokens.value = outTok;
  totalAgentTokens.value = inTok + outTok;
}

function pollAgentCosts(): Promise<void> {
  if (agentCostInflight) return agentCostInflight;
  agentCostInflight = (async () => {
    try {
      const resp = await fetch("/api/v1/agents/costs");
      if (!resp.ok) return;
      const data = await resp.json() as Record<string, AgentCostEntry>;
      agentCostMap.value = data;
      recomputeTotals(data);
      if (Object.values(data).some(entry => entry.cost_status === "loading") && costRetry == null) {
        costRetry = setTimeout(() => { costRetry = null; if (!document.hidden && pollersStarted) void pollAgentCosts(); }, 5_000);
      }
    } catch { /* network error — keep stale data */ }
    finally {
      agentCostInflight = null;
    }
  })();
  return agentCostInflight;
}

// Sort: completed by finish time, running at end by start time.
function compareExps(a: Experiment, b: Experiment): number {
  if (a._running && !b._running) return 1;
  if (!a._running && b._running) return -1;
  const ta = a.finished_at || a.started_at || "";
  const tb = b.finished_at || b.started_at || "";
  return ta.localeCompare(tb);
}

// ---------------------------------------------------------------------------
// Event reducers — WS events carry the changed entity (P2.1), so the stream
// can PATCH these signals directly instead of refetching /chart-data and
// /graph wholesale on every doorbell. Pollers above remain the reconcile
// path; each patcher mirrors the corresponding endpoint's row semantics.
// ---------------------------------------------------------------------------

/**
 * Upsert/remove one experiment row from an event payload, mirroring
 * /chart-data composition: running rows and completed-with-metrics rows are
 * present; anything else (queued, failed, cancelled, metric-less) is absent.
 * Returns false when the caller should fall back to a full refresh.
 */
export function patchExperiment(row: Partial<Experiment>): boolean {
  recordResearchPatch(() => patchExperiment(row));
  if (!row || (!row.label && row.id == null)) return false;
  const key = row.label ?? String(row.id);
  const list = allExperiments.value;
  const idx = list.findIndex((e) => (e.label || String(e.id)) === key);
  const isRunning = row.status === "running";
  const belongs = isRunning ||
    (row.status === "completed" && row.metrics && Object.keys(row.metrics).length > 0);

  if (!belongs) {
    // Terminal-without-metrics / queued / failed / cancelled / deleted:
    // absent from chart-data, so drop any stale row (e.g. it was running).
    if (idx >= 0) {
      const next = list.filter((_, i) => i !== idx);
      resetGlobalBestBeforeCache();
      allExperiments.value = next;
    }
    clearProgress(key);
    return true;
  }

  const merged = {
    ...(idx >= 0 ? list[idx] : null),
    ...row,
    _running: isRunning || undefined,
  } as Experiment;
  if (!isRunning) delete merged._running;
  // Event payloads carry the RECORD's metrics, which are empty while the
  // experiment runs — the plotted values for running rows come from the
  // progress file (via /chart-data or progress events). Never clobber
  // populated metrics with an empty dict, or the chart triangle vanishes.
  if (isRunning && idx >= 0 &&
      (!row.metrics || Object.keys(row.metrics).length === 0)) {
    merged.metrics = list[idx].metrics;
  }
  const next = idx >= 0 ? [...list] : [...list, merged];
  if (idx >= 0) next[idx] = merged;
  next.sort(compareExps);
  resetGlobalBestBeforeCache();
  allExperiments.value = next;
  if (!isRunning) clearProgress(key);
  return true;
}

/** Remove an experiment row entirely (experiment_deleted). */
export function removeExperiment(key: string): void {
  recordResearchPatch(() => removeExperiment(key));
  const list = allExperiments.value;
  const next = list.filter((e) => (e.label || String(e.id)) !== key);
  if (next.length !== list.length) {
    resetGlobalBestBeforeCache();
    allExperiments.value = next;
  }
  clearProgress(key);
}

/** Merge an idea payload into allIdeas + the graph node (idea_changed).
 *  Returns false for unknown nodes — new ideas need a full graph fetch
 *  (edges/layout). Computed graph flags (has_running, …) are preserved. */
export function patchIdea(idea: Partial<IdeaNode> & { id: number }): boolean {
  recordResearchPatch(() => patchIdea(idea));
  if (!idea || idea.id == null) return false;
  if (focusedIdeaPatches) {
    if (focusedIdeaPatches.has(idea.id) || focusedIdeaPatches.size < 4096) focusedIdeaPatches.set(idea.id, { ...focusedIdeaPatches.get(idea.id), ...idea });
    else focusedIdeaPatchOverflow = true;
  }
  const cur = allIdeas.value[idea.id];
  allIdeas.value = { ...allIdeas.value, [idea.id]: { ...cur, ...idea } as IdeaNode };
  const g = graphData.value;
  const nidx = g ? g.nodes.findIndex((n) => n.id === idea.id) : -1;
  if (!g || nidx < 0) return false;
  const nodes = [...g.nodes];
  nodes[nidx] = { ...nodes[nidx], ...idea };
  graphData.value = { ...g, nodes };
  return true;
}

/** Flatten a progress body to numeric leaves with dotted keys — the same
 *  shape /chart-data produces for running rows (_numeric_metrics). */
function numericMetrics(obj: Record<string, unknown>, prefix = ""): Record<string, number> {
  const out: Record<string, number> = {};
  for (const [k, v] of Object.entries(obj)) {
    const key = prefix ? `${prefix}.${k}` : k;
    if (typeof v === "number" && isFinite(v)) out[key] = v;
    else if (v && typeof v === "object" && !Array.isArray(v) && !prefix.includes(".")) {
      Object.assign(out, numericMetrics(v as Record<string, unknown>, key));
    }
  }
  return out;
}

/** Apply an experiment_progress_updated body: refresh the pct map AND the
 *  running row's plotted metrics, so the chart triangle appears with the
 *  first progress report and moves live (the old 30s /chart-data poll did
 *  this; as a slow reconcile it no longer can). */
export function patchProgress(label: string, prog: Record<string, unknown>): void {
  recordResearchPatch(() => patchProgress(label, prog));
  if (!label || !prog || typeof prog !== "object") return;
  const pct = progressPct(prog);
  if (typeof pct === "number") {
    runningProgress.value = { ...runningProgress.value, [label]: pct };
  }
  const nums = numericMetrics(prog);
  if (Object.keys(nums).length === 0) return;
  const list = allExperiments.value;
  const idx = list.findIndex((e) => (e.label || String(e.id)) === label);
  if (idx < 0 || !(list[idx]._running || list[idx].status === "running")) return;
  const next = [...list];
  next[idx] = { ...list[idx], metrics: nums };
  resetGlobalBestBeforeCache();
  allExperiments.value = next;
}

function clearProgress(label: string): void {
  if (label in runningProgress.value) {
    const p = { ...runningProgress.value };
    delete p[label];
    runningProgress.value = p;
  }
}

// ---------------------------------------------------------------------------
// Public: one-shot refresh (useful after mutations like tag rename)
// ---------------------------------------------------------------------------

/** Re-fetch graph data immediately (e.g. after suggesting an idea). */
export function refreshGraphData(): Promise<void> {
  if (ideasDataVisible && !hasResearchDataStarted()) return pollFocusedIdeas();
  if (chartInflight) reconcileRequested = true;
  return pollGraph();
}

/** Re-fetch chart data immediately regardless of the chartOpen setting. */
export function refreshChartData(): Promise<void> {
  if (ideasDataVisible && !hasResearchDataStarted()) return pollFocusedIdeas();
  if (chartInflight) reconcileRequested = true;
  return pollChartData();
}

/** Re-fetch backlog data immediately. */
export function refreshBacklogData(): Promise<void> {
  return pollBacklog();
}

let stopDemand: (() => void) | null = null;
async function pollReferenceIndex(): Promise<void> {
  if (researchDataVisible) return;
  const before = allIdeas.value;
  try {
    const response = await fetch("/api/v1/reference-index", { headers: { "X-The-Lab-Source": "dashboard" } });
    if (!response.ok) return;
    const index = await response.json() as { nodes: IdeaNode[]; labels: string[] };
    // Reference labels remain useful after a direct Ideas open, but their
    // clipped/older nodes must not replace an authoritative list or live edit.
    if (!ideasListReady.value && !hasResearchDataStarted()) {
      const updated = { ...allIdeas.value };
      for (const node of index.nodes) {
        const previous = updated[node.id];
        if (previous !== before[node.id]) continue;
        updated[node.id] = { ...previous, ...node,
          description: previous?.description?.startsWith(node.description) ? previous.description : node.description };
      }
      allIdeas.value = updated;
    }
    knownExperimentLabels.value = new Set(index.labels);
  } catch { /* Keep labels already loaded. */ }
}

// ---------------------------------------------------------------------------
// Public: start / stop
// ---------------------------------------------------------------------------

/**
 * Start all polling intervals and fire the initial fetch immediately.
 * Safe to call multiple times — subsequent calls are no-ops.
 *
 * Log polling waits for the initial chart-data fetch so the log view
 * has experiments to join against on first paint (avoids a second
 * refresh once chart-data arrives).
 */
export function startPolling(): void {
  if (pollersStarted) return; // already running
  pollersStarted = true;

  // Immediate initial fetches — run in parallel, then build log once chart
  // data is available so it can be joined against allExperiments.
  stopDemand = subscribeDataDemand(() => {
    if (researchDataVisible) { void pollGraph(); void pollChartData(); }
    else { void pollReferenceIndex(); void pollFocusedIdeas(); }
  });
  if (!researchDataVisible) void pollReferenceIndex();
  void pollFocusedIdeas();
  pollBacklog();
  pollGraph();
  const chartPromise = pollChartData();
  chartPromise.then(() => pollLogIfViewed());
  pollAgentCosts();

  const pollers: Poller[] = [
    { fn: pollBacklog,    fastMs: 10_000, slowMs: 60_000 },
    { fn: pollReferenceIndex, fastMs: 60_000, slowMs: 120_000 },
    { fn: pollChartData,  fastMs: 15_000, slowMs: 90_000 },
    { fn: pollFocusedIdeas, fastMs: 15_000, slowMs: 90_000 },
    // Log polling reuses the experiments already in `allExperiments`, so it
    // only needs to re-fetch the ideas list.
    { fn: pollLogIfViewed,       fastMs: 15_000, slowMs: 60_000 },
    // Agent costs are SAMPLED by the GET itself server-side — no push
    // events exist, so this one keeps its cadence in both modes.
    { fn: pollAgentCosts, fastMs: 60_000, slowMs: 60_000 },
  ];

  // Self-scheduling chains: each round re-reads stream health so the
  // cadence adapts without restarting timers. Hidden tabs skip the fetch
  // entirely (cheap re-check loop) — the visibilitychange handler below
  // refreshes everything the moment the tab returns.
  const schedule = (p: Poller): void => {
    const delay = streamHealthy() ? p.slowMs : p.fastMs;
    const t = setTimeout(async () => {
      pollTimers = pollTimers.filter((x) => x !== t);
      if (!document.hidden) {
        try { await p.fn(); } catch { /* poller guards internally */ }
      }
      if (pollersStarted) schedule(p);
    }, document.hidden ? Math.max(delay, 60_000) : delay);
    pollTimers.push(t);
  };
  pollers.forEach(schedule);

  document.addEventListener("visibilitychange", onVisibility);
}

function onVisibility(): void {
  if (!document.hidden) {
    // Tab is back — reconcile everything now rather than waiting a round.
    pollBacklog();
    pollGraph();
    void pollFocusedIdeas();
    pollChartData().then(() => pollLogIfViewed());
    pollAgentCosts();
  }
}

/** Stop all polling intervals. */
export function stopPolling(): void {
  if (costRetry != null) { clearTimeout(costRetry); costRetry = null; }
  stopDemand?.(); stopDemand = null;
  pollersStarted = false;
  for (const t of pollTimers) clearTimeout(t);
  pollTimers = [];
  document.removeEventListener("visibilitychange", onVisibility);
}
