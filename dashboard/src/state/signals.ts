// ------------------------------------------------------------
// Shared application-state signals.
//
// These hold the "live" data fetched from the API as well as
// ephemeral UI state that is NOT persisted to localStorage.
// For user preferences see ./settings.ts.
// ------------------------------------------------------------

import { signal, computed } from "@preact/signals";
import type {
  BacklogResponse,
  GraphResponse,
  Experiment,
  IdeaNode,
  SubwayLayout,
  OpenAPISpec,
  LogEntry,
} from "../lib/types";
import { buildSubwayLayout } from "../lib/subway-layout";

// ---------------------------------------------------------------------------
// Core data populated by polling (see ./polling.ts)
// ---------------------------------------------------------------------------

/** Latest response from GET /api/v1/backlog. */
export const backlogData = signal<BacklogResponse | null>(null);

/** Latest response from GET /api/v1/graph. */
export const graphData = signal<GraphResponse | null>(null);

/** False only while a cold graph preview is awaiting its exact descriptions. */
export const researchTextReady = signal(true);

/** Merged list of completed + running experiments from chart-data. */
export const allExperiments = signal<Experiment[]>([]);

/**
 * Map of idea id -> IdeaNode.
 * Populated from graph data and updated incrementally as nodes arrive.
 */
export const allIdeas = signal<Record<number, IdeaNode>>({});

// ---------------------------------------------------------------------------
// Derived / computed state
// ---------------------------------------------------------------------------

/**
 * Subway layout computed from the current graph data.
 * Automatically recomputes whenever `graphData` changes.
 */
export const currentLayout = computed<SubwayLayout | null>(() => {
  const g = graphData.value;
  if (!g || !g.nodes.length) return null;
  return buildSubwayLayout(g);
});

// ---------------------------------------------------------------------------
// UI state (not persisted)
// ---------------------------------------------------------------------------

/** Idea currently hovered / highlighted in the graph or chart. */
export const highlightedIdea = signal<number | null>(null);

/** Experiment currently selected in the shared inspector. */
export const selectedExperiment = signal<string | null>(null);

/** Experiment label to scroll to in the detail panel (e.g. "5.2"). */
export const scrollToExperiment = signal<string | null>(null);

/** Global ref to reveal a panel from any component.
 *  Skips activation when a group is maximized (to avoid exiting fullscreen). */
export let activatePanel: ((panelId: string) => void) | null = null;
export function setActivatePanel(fn: (panelId: string) => void) { activatePanel = fn; }

/** Global ref to clone a chart panel with given settings. */
export let cloneChartPanel: ((type: "metrics" | "scatter", metric?: string, xMetric?: string, yMetric?: string) => void) | null = null;
export function setCloneChartPanel(fn: typeof cloneChartPanel) { cloneChartPanel = fn; }

/** Global ref to update a dockview panel's tab title. */
export let updatePanelTitle: ((panelId: string, title: string) => void) | null = null;
export function setUpdatePanelTitle(fn: typeof updatePanelTitle) { updatePanelTitle = fn; }

/** Global ref to send a panel to the tray (removes from layout, adds to tray bar). */
export let sendToTray: ((panelId: string) => void) | null = null;
export function setSendToTray(fn: typeof sendToTray) { sendToTray = fn; }

/** Parsed OpenAPI spec (loaded lazily when the API view opens). */
export const apiSpec = signal<OpenAPISpec | null>(null);

/** Log entries built from all ideas + experiments + notes. */
export const logEntries = signal<LogEntry[]>([]);

/** Progress pct_complete for running experiments, keyed by label. */
export const runningProgress = signal<Record<string, number>>({});

// ---------------------------------------------------------------------------
// Agent cost / token data — populated by polling.ts (always-on, not pane-dependent)
// ---------------------------------------------------------------------------

export interface AgentCostReading {
  ts: string;
  cost: number | null;
  inTok: number;
  outTok: number;
}

/** Per-agent cost+token data. Key = agent_id. Updated by pollAgentCosts(). */
export interface AgentCostEntry {
  provider?: "claude" | "codex" | "mixed";
  cost_estimated?: boolean;
  cost_complete?: boolean;
  // price_unknown: tokens counted for a model without a price; cost is null.
  cost_status?: "loading" | "ready" | "price_unknown" | "incomplete" | "no_usage";
  unpriced_models?: string[];
  pricing_basis?: string;
  models?: string[];
  cachedInTok?: number;
  cacheWriteInTok?: number;
  reasoningOutTok?: number;
  // Completed agents: flat record
  cost?: number | null;
  inTok?: number;
  outTok?: number;
  /** Completion time (completed) or creation time (live). */
  ts: string;
  live: boolean;
  // Live agents: time-series of snapshots
  readings?: AgentCostReading[];
}
export const agentCostMap = signal<Record<string, AgentCostEntry>>({});

/** Total USD cost across all agents. null = not yet loaded. */
export const totalAgentCost = signal<number | null>(null);

/** Total tokens (input+output) across all agents. */
export const totalAgentTokens = signal<number | null>(null);

/** Total input (prompt) tokens consumed across all agents. */
export const totalAgentInputTokens = signal<number | null>(null);

/** Total output (completion) tokens generated across all agents. */
export const totalAgentOutputTokens = signal<number | null>(null);
