// ------------------------------------------------------------
// TypeScript interfaces for all API response types used by the
// dashboard, extracted from dashboard.html.
// ------------------------------------------------------------

/** A node in the idea graph returned by GET /api/v1/graph */
export interface IdeaNode {
  id: number;
  description: string;
  status: string; // 'active' | 'concluded' | 'abandoned' | 'suggested'
  source?: string; // 'agent' | 'human'
  priority?: string; // 'normal' | 'high'
  branch: string;
  conclusion?: string;
  created_at: string;
  first_start?: string;
  last_finish?: string;
  has_running?: boolean;
  has_queued?: boolean;
  parent_ids?: number[];
  /** Populated when fetching a single idea with ?notes=all */
  notes?: Note[];
  /** Populated when fetching a single idea */
  experiments?: Experiment[];
}

/** An edge in the idea graph */
export interface GraphEdge {
  from: number;
  to: number;
}

/** Response from GET /api/v1/graph */
export interface GraphResponse {
  nodes: IdeaNode[];
  edges: GraphEdge[];
}

/** Response from GET /api/v1/backlog */
export interface BacklogResponse {
  /** Omitted when requested with a ``fields`` projection; use active_count. */
  active_ideas?: unknown[];
  active_count?: number;
  total_running: number;
  total_pending: number;
  current_branch: string;
}

/** An experiment as returned in chart-data and idea detail endpoints */
export interface Experiment {
  id: number;
  idea_id: number;
  seq?: number;
  label?: string;
  description: string;
  status: string; // 'running' | 'completed' | 'failed' | 'cancelled' | 'pending'
  status_msg?: string | null; // terminal-reason detail (timeout/cap_abandoned/sigterm/error/…)
  idea_status?: string;
  idea_description?: string;
  metrics?: Record<string, number>;
  meta?: ExperimentMeta;
  tags?: string[];
  started_at?: string;
  finished_at?: string;
  created_at?: string;
  runtime?: string;
  runtime_seconds?: number | null;
  actual_started_at?: string | null;
  scheduler_state?: string | null;
  has_output?: boolean;
  /** 1-based count of how many times this experiment's job has (re)started
   * (slurm_restart_count + 1); always 1 for a run that's never been
   * preempted/requeued. Additive — see Store._enrich_experiment. */
  attempt?: number;
  /** Current attempt's allocation/process start; null while waiting.
   * started_at retains its legacy submission/dispatch semantics. */
  attempt_started_at?: string | null;
  /** Synthetic flag added by loadChartData for running experiments */
  _running?: boolean;
  _ideaMean?: boolean;
}

/** Scheduler lifecycle fields persisted by the native Slurm executor. */
export interface ExperimentMeta extends Record<string, unknown> {
  /** Stable Slurm allocation ID; native requeues retain this ID. */
  slurm_job_id?: string;
  /** Current scheduler state, e.g. PENDING or RUNNING. */
  slurm_state?: string;
  /** Number of native Slurm restart generations observed by the wrapper. */
  slurm_restart_count?: number;
  /** ISO timestamp for the most recently observed native restart. */
  slurm_last_restart_at?: string;
}

/** Response from GET /api/v1/chart-data */
export interface ChartDataResponse {
  experiments: Experiment[];
  running: Experiment[];
  /** Custom metric → "minimize" | "maximize" overrides. */
  metric_directions?: Record<string, string>;
}

/** A note attached to an idea */
export interface Note {
  text: string;
  level?: string; // e.g. 'observation', 'decision', 'result'
  created_at?: string;
}

/** Minimal typing for a parsed OpenAPI spec */
export interface OpenAPISpec {
  paths: Record<string, Record<string, OpenAPIOperation>>;
  components?: {
    schemas?: Record<string, unknown>;
  };
  [key: string]: unknown;
}

export interface OpenAPIOperation {
  summary?: string;
  operationId?: string;
  parameters?: unknown[];
  requestBody?: unknown;
  responses?: Record<string, unknown>;
  [key: string]: unknown;
}

// ---- Layout types produced by buildSubwayLayout ----

export interface Lane {
  ideas: number[];
  lastActivity: string;
}

export interface LaneChildEntry {
  childLane: number;
  forkCol: number;
}

export interface SubwayLayout {
  nodeMap: Record<number, IdeaNode>;
  childMap: Record<number, number[]>;
  depth: Record<number, number>;
  ideaLane: Record<number, number>;
  laneRow: Record<number, number>;
  laneChildren: Record<number, LaneChildEntry[]>;
  lanes: Lane[];
  numLanes: number;
  maxDepth: number;
}

/** Position of a station in the rendered graph */
export interface StationPos {
  x: number;
  y: number;
  w: number;
  h: number;
}

/** Chart data returned by buildChartData */
export interface ChartDataResult {
  labels: string[];
  pointColors: string[];
  pointBgColors: string[];
  pointStyles: string[];
  pointRadii: number[];
  pointBorderWidths: number[];
  values: number[];
  expData: Experiment[];
}

/** Response from GET /api/v1/experiments/:id/progress */
export interface ProgressResponse {
  progress: Record<string, unknown> | null;
  /** Heartbeat timing (M3): last_at / avg_interval_sec / since_last_sec / count. */
  heartbeat?: Record<string, unknown> | null;
  status?: string;
}

/** Request body for POST /api/v1/ideas/suggest */
export interface SuggestIdeaRequest {
  description: string;
  parent_ids?: number[];
  priority?: "normal" | "high";
  resources?: { url: string; label: string }[];
}

export interface SandboxCapabilities {
  available: boolean;
  missing: string[];
  details: string;
  /** One-line headline. Absent on servers predating the actionable messages. */
  summary?: string;
  /** "missing_binaries" | "probe_failed" */
  reason?: string;
  /** Per-missing-binary explanation: what it does and which package ships it. */
  requirements?: { binary: string; package: string; purpose: string }[];
  /** Distro-appropriate install command for the missing packages. */
  install_command?: string;
}

export interface SandboxObservedEntry {
  host: string;
  port: number;
  kind: string;
  ips: string[];
  labels: string[];
  attempts: number;
  allowed: number;
  blocked: number;
  first_seen?: string;
  last_seen?: string;
  top_reason: string;
}

export interface SandboxFileBind {
  path: string;
  mode: "rw" | "ro";
}

export interface PromptMeta {
  role: string;
  size: number;
  updated_at: string;
}

export interface MessageEntry {
  body_truncated?: boolean;
  preview?: string;
  ref?: string;
  notify?: string[];
  answers?: number;
  request?: ResponseChecklist;
  /** Server-resolved personal addressing on compact notification previews. */
  addressed_to_me?: boolean;
  claim?: { message_id: number; owner: string; status: "active" | "completed"; claimed_at: string; expires_at: string | null; result_message_id?: number | null };
  id: number;
  from_agent: string | null;
  from_role?: string | null;
  /** "agent:<id>" | "role:<role>" | "all" | "user" | "thread:<id>" */
  to: string;
  text: string;
  /** Optional compact one-line summary supplied by the sender. */
  tldr?: string;
  created_at: string;
  read_by: string[];
  /** Root message id for a conversation. Absent on legacy/root messages. */
  thread_id?: number | null;
  /** Immediate parent message id when this is a reply. */
  in_reply_to?: number | null;
  references?: Array<
    | { kind: "idea"; id: number }
    | { kind: "experiment"; id: string }
    | { kind: "resource"; path: string }
    | { kind: "message"; id: number; thread_id?: number }
    | { kind: "thread"; id: number }
  >;
}

export interface ResponseChecklist {
  policy: "single" | "each";
  responders: string[];
  status: "open" | "answered" | "withdrawn";
  owner?: string;
  responses: { identity: string; status: "pending" | "claimed" | "answered"; answer_id?: number }[];
}
export interface ResponseSpec { policy: "single" | "each"; responders?: string[] }
export interface ThreadStateEntry {
  id: string; category: "decision" | "item" | "pin"; text: string;
  owner?: string; status: "open" | "done" | "superseded"; source_message_id?: number;
  ref?: string; updated_at: string; updated_by: string;
}
export interface ThreadState {
  version: number; entries: ThreadStateEntry[];
  history?: { version: number; entry: ThreadStateEntry; previous: ThreadStateEntry | null }[];
}

/** Thread metadata (GET /api/v1/threads). A thread id is its root message id. */
export interface ThreadMeta {
  members?: { agent_id: string; muted?: boolean }[];
  id: number;
  title: string;
  visibility: "public" | "private";
  status: "open" | "closed";
  kind?: "discussion" | "suggestion";
  idea_id?: number;
  summary?: string;
  conclusion?: string;
  created_by?: string | null;
  created_at?: string;
  member_count: number;
  joined: boolean;
  muted: boolean;
  message_count?: number;
  last_activity?: string;
}

export interface ThreadPage {
  threads: ThreadMeta[];
  total: number;
  limit: number;
  offset: number;
}

export interface MessagePage {
  messages: MessageEntry[];
  total: number;
  limit: number;
  offset: number;
}

export interface ReplyContext { id: number; from_agent: string | null; preview: string }
export interface ReplyGroup { total: number; unread_ids: number[]; participants: string[]; latest_id: number; latest?: MessageEntry | null }
export type ConversationPage = ThreadMeta & MessagePage & {
  next_before_id?: number | null; next_after_id?: number | null; gaps?: { after_id: number | null; before_id: number | null; count: number }[];
  reply_groups?: Record<string, ReplyGroup>; reply_contexts?: Record<string, ReplyContext>; focus_parent_id?: number | null;
};

/** A known human identity (GET /api/v1/humans): the catch-all "user" (name
 *  null) or a named "user:<name>". */
export interface HumanEntry {
  id: string;
  name: string | null;
  last_active: string | null;
}

export interface AgentEntry {
  activity?: { state: "working" | "waiting" | "idle" | "paused" | "blocked" | "complete" | "limited" | "offline" | "unknown"; working: boolean; goal_status?: string | null; last_activity_at?: string | null; idle_since?: string | null; idle_seconds?: number | null; idle_candidate: boolean; reason: string; source?: string };
  agent_id: string;
  role: string;
  branch: string;
  parent_branch: string;
  worktree: string;
  pid: number | null;
  created_at: string;
  /** Live branch currently checked out in the agent's worktree (may differ
   *  from `branch`, which is the initial agent_init_<id>). */
  current_branch?: string;
  /** When current_branch matches idea/<N>, summary of that idea. */
  current_idea?: { id: number; description: string; status: string };
  /** Count of unread messages addressed to this agent. */
  unread_messages?: number;
  /** True when the agent recently polled its inbox (running `the-lab messages`). */
  listening?: boolean;
  /** ISO timestamp of the agent's last inbox poll (null if never). */
  last_message_poll?: string | null;
}

export interface SandboxState {
  enabled: boolean;
  mode: string;
  allowlist: string[];
  denylist: string[];
  file_rw: string[];
  file_ro: string[];
  builtin_allowlist: string[];
  builtin_file_rw: string[];
  builtin_file_ro: string[];
  builtin_file_binds: SandboxFileBind[];
  has_disable_password: boolean;
  capabilities: SandboxCapabilities;
  observed: SandboxObservedEntry[];
}

/** Full idea detail (single idea endpoint with notes + experiments) */
export type IdeaDetail = IdeaNode;

/** Response shape from GET /api/v1/ideas/:id/experiments */
export type IdeaExperimentsResponse = Experiment[];

/** A queued, running, or recently-finished experiment as returned by /queue */
export interface QueueExp {
  id: string | number;
  label: string;
  idea_id: number;
  description: string;
  status: string;
  priority: number;
  requirements: { units?: number; kind: string; tags: string[] };
  depends_on: string[];
  created_at: string;
  started_at: string | null;
  actual_started_at?: string | null;
  attempt_started_at?: string | null;
  attempt?: number;
  runtime_seconds?: number | null;
  queued_at: string | null;
  finished_at?: string | null;
  tags: string[];
  assigned_resource: string | null;
  assigned_units: number[] | null;
  /** Native Slurm runs: "PENDING" while still waiting for an allocation. */
  slurm_state?: string | null;
  /** Populated for finished rows in the `recent` history section. */
  error?: string | null;
  metrics?: Record<string, unknown> | null;
}

/** A holder of a unit slot on a resource */
export interface ResourceHolder {
  experiment_label: string;
  units: number[];
}

/** Computed utilization for a resource */
export interface ResourceUtilization {
  capacity: number;
  in_use_units: number;
  free_units: number;
  running_jobs: number;
  max_parallel_jobs: number;
  default_units_per_job: number;
  holders: ResourceHolder[];
}

/** A queue resource (e.g. a GPU pool) returned by GET /api/v1/resources */
export interface ResourceState {
  name: string;
  kind: string;
  unit_kind: string;
  capacity: number;
  jobs_per_unit: number;
  default_units_per_job: number;
  max_parallel_jobs: number;
  tags: string[];
  executor_config: Record<string, unknown>;
  utilization: ResourceUtilization;
}

/** Snapshot returned by GET /api/v1/queue */
export interface QueueSnapshot {
  queued: QueueExp[];
  running: QueueExp[];
  /** Recent history: completed / failed / cancelled, newest first. */
  recent?: QueueExp[];
  resources: ResourceState[];
  config: { paused: boolean; dispatch_interval_s: number };
}

/** Body for PUT /api/v1/resources/:name */
export interface ResourceUpsertBody {
  name: string;
  kind: string;
  unit_kind: string;
  capacity: number;
  jobs_per_unit: number;
  tags: string[];
  executor_config: Record<string, unknown>;
}

/** A log entry built from idea, experiment, and note data */
export interface LogEntry {
  type: string;
  time: string;
  ideaId: number;
  title: string;
  body: string;
  status?: string;
  metrics?: Record<string, number>;
  runtime?: string;
  extra?: string;
}

/** Compact personal previews from the full-history dashboard thread index. */
export interface InboxMessagePreview {
  id: number;
  thread_id: number;
  from_agent: string | null;
  from_role?: string | null;
  to: string;
  created_at: string;
  preview: string;
  mine?: boolean;
  in_reply_to?: number | null;
}
export interface InboxThread extends ThreadMeta {
  responses?: { waiting: number; answered: number; waiting_on: string[] };
  my_message_count: number;
  participants?: string[];
  idea_ids?: number[];
  cursor_id: number;
  latest: InboxMessagePreview;
  focus: InboxMessagePreview;
  question: InboxMessagePreview | null;
  latest_mine: InboxMessagePreview | null;
  unread_for_me: number;
  unread_ids: number[];
  you_posted_last: boolean;
  saved: boolean;
}
/** A single message for the viewer (view "replies"), with its read flag. */
export interface InboxReply extends InboxMessagePreview {
  read: boolean;
  thread_title: string;
  /** The viewer's message this replies to, if any. */
  question: InboxMessagePreview | null;
}
export interface DashboardInboxPage {
  threads: InboxThread[];
  /** Only for view "replies". */
  replies?: InboxReply[];
  total: number;
  counts: Record<"for_you" | "mine" | "all" | "saved", number> & { replies?: number };
  next_before_id: number | null;
}
