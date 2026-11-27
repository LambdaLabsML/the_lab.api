// ------------------------------------------------------------
// Typed fetch wrappers for all API endpoints used by the dashboard.
// Every function returns a typed Promise; callers decide what to
// do with the data (typically write it into a signal).
// ------------------------------------------------------------

import type {
  AgentEntry,
  BacklogResponse,
  GraphResponse,
  ChartDataResponse,
  HumanEntry,
  IdeaDetail,
  Experiment,
  MessageEntry,
  MessagePage,
  ProgressResponse,
  OpenAPISpec,
  PromptMeta,
  QueueSnapshot,
  ResourceState,
  ResourceUpsertBody,
  SandboxState,
  SuggestIdeaRequest,
  ThreadMeta,
  ThreadPage,
} from "../lib/types";
import { myName, messagesMyNames } from "./settings";
import { nameToSlug } from "../lib/identity";
import { RESEARCH_PREVIEW_URL } from "../lib/research-preview-url";
import { canReuseKnownIdeaText, completeResearchText, decodeResearchData, type ResearchData, type ResearchSnapshot, type ResearchText, type KnownIdeaText } from "../lib/research-data";

export type { KnownIdeaText } from "../lib/research-data";

/** This browser's `as_user` slug, or {} once there's no name set — spread
 *  into a POST body so every composer identifies the same way automatically. */
function asUserBody(): { as_user: string } | Record<string, never> {
  const slug = nameToSlug(myName.value);
  return slug ? { as_user: slug } : {};
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

async function fetchJson<T>(url: string, init?: RequestInit): Promise<T> {
  const headers = new Headers(init?.headers);
  headers.set("X-The-Lab-Source", "dashboard");
  const res = await fetch(url, { ...init, headers });
  if (!res.ok) {
    throw new Error(`${init?.method ?? "GET"} ${url} returned ${res.status}`);
  }
  return res.json() as Promise<T>;
}

// ---------------------------------------------------------------------------
// Orientation
// ---------------------------------------------------------------------------

/** GET /api/v1/backlog */
export async function getBacklog(): Promise<BacklogResponse> {
  // Only the summary fields the dashboard shows; the full per-idea list is
  // ~800 KB on a large lab and was re-downloaded on every poll.
  return fetchJson<BacklogResponse>(
    "/api/v1/backlog?fields=current_branch,total_pending,total_running,active_count",
  );
}

/** GET /api/v1/graph */
export async function getGraph(): Promise<GraphResponse> {
  return fetchJson<GraphResponse>("/api/v1/graph");
}

/** GET /api/v1/chart-data */
export async function getChartData(): Promise<ChartDataResponse> {
  return fetchJson<ChartDataResponse>("/api/v1/chart-data");
}

let researchSnapshot: { etag: string; data: ResearchSnapshot } | null = null;
const previewFullValidators = new WeakMap<ResearchSnapshot, string>();

/** Full snapshots remain the conditional polling/reconciliation contract. */
export async function getResearchData(preview = false): Promise<ResearchSnapshot> {
  const headers: Record<string, string> = { "X-The-Lab-Source": "dashboard" };
  if (!preview && researchSnapshot) headers["If-None-Match"] = researchSnapshot.etag;
  const response = await fetch(preview ? RESEARCH_PREVIEW_URL : "/api/v1/dashboard/research-data", { headers });
  if (response.status === 304 && researchSnapshot) return researchSnapshot.data;
  // Allow cached/new frontend assets to work during a rolling server restart.
  if (response.status === 404) {
    const [graph, chart] = await Promise.all([getGraph(), getChartData()]);
    return { graph, chart, textComplete: true };
  }
  if (!response.ok) throw new Error(`Research data returned ${response.status}`);
  const etag = response.headers.get("ETag");
  if (!preview && etag && researchSnapshot?.etag === etag) {
    void response.body?.cancel();
    return researchSnapshot.data;
  }
  const data = decodeResearchData(await response.json() as ResearchData);
  if (!preview && etag) researchSnapshot = { etag, data };
  const fullValidator = response.headers.get("X-The-Lab-Full-ETag");
  if (preview && fullValidator) {
    previewFullValidators.set(data, fullValidator);
    if (data.textComplete) researchSnapshot = { etag: fullValidator, data };
  }
  return data;
}

/** Finish the one cold preview without downloading graph metrics twice. */
export async function getResearchText(snapshot: ResearchSnapshot, onFullRefresh?: () => void, known?: KnownIdeaText): Promise<ResearchSnapshot> {
  if (snapshot.textComplete) return snapshot;
  const reuseIdeas = canReuseKnownIdeaText(snapshot, known);
  const response = await fetch(`/api/v1/dashboard/research-data?view=text&text_format=suffix-v1${reuseIdeas ? "&nodes=known" : ""}${snapshot.previewFormat ? `&preview_format=${snapshot.previewFormat}` : ""}&version=${encodeURIComponent(snapshot.textVersion ?? "")}`, {
    headers: { "X-The-Lab-Source": "dashboard" },
  });
  const fullRefresh = () => { onFullRefresh?.(); return getResearchData(); };
  if (response.status === 409 || response.status === 404) return fullRefresh();
  if (!response.ok) throw new Error(`Research text returned ${response.status}`);
  const result = completeResearchText(snapshot, await response.json() as ResearchText, reuseIdeas ? known : undefined);
  if (!result) return fullRefresh();
  const etag = previewFullValidators.get(snapshot);
  if (etag) researchSnapshot = { etag, data: result };
  return result;
}

// ---------------------------------------------------------------------------
// Ideas
// ---------------------------------------------------------------------------

/**
 * GET /api/v1/ideas/:id
 * When `allNotes` is true the query param `?notes=all` is appended so the
 * response includes every note attached to the idea.
 */
export async function getIdea(
  id: number,
  allNotes?: boolean,
): Promise<IdeaDetail> {
  // Always request full experiments so the detail panel shows meta/config keys.
  // The slim default strips meta (it's designed for agent token budgets, not the UI).
  const params = new URLSearchParams({ experiments: "full" });
  if (allNotes) params.set("notes", "all");
  return fetchJson<IdeaDetail>(`/api/v1/ideas/${id}?${params}`);
}

/** GET /api/v1/ideas — returns the full list of ideas (summary form).
 *
 * Pass `fields` to project down to a specific subset of keys, reducing
 * payload size significantly on large labs. The `?fields=` param is
 * handled server-side and also skips building fields that weren't
 * requested (e.g. experiment_summary).
 */
export async function getAllIdeas(fields?: string): Promise<IdeaDetail[]> {
  const qs = fields ? `?fields=${encodeURIComponent(fields)}` : "";
  return fetchJson<IdeaDetail[]>(`/api/v1/ideas${qs}`);
}

/** POST /api/v1/ideas/suggest */
export async function suggestIdea(req: SuggestIdeaRequest): Promise<unknown> {
  return fetchJson<unknown>("/api/v1/ideas/suggest", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(req),
  });
}

// ---------------------------------------------------------------------------
// Experiments
// ---------------------------------------------------------------------------

/** GET /api/v1/ideas/:ideaId/experiments (if the endpoint exists) */
export async function getIdeaExperiments(
  ideaId: number,
): Promise<Experiment[]> {
  return fetchJson<Experiment[]>(`/api/v1/ideas/${ideaId}/experiments`);
}

/** GET /api/v1/experiments/:expRef/log */
export async function getExperimentLog(
  expRef: string | number,
  tail?: number,
): Promise<{ log: string }> {
  // UI always requests the full log — tail=25 default is for agent API calls.
  const qs = tail ? `?tail=${tail}` : "?full=true";
  return fetchJson<{ log: string }>(`/api/v1/experiments/${expRef}/log${qs}`);
}

/** GET /api/v1/agents/costs — per-agent cost/token records (completed = one
 *  record at completion ts; live = a readings time-series). */
export async function getAgentCosts(): Promise<Record<string, import("./signals").AgentCostEntry>> {
  return fetchJson("/api/v1/agents/costs");
}

/** GET /api/v1/ideas/:ideaId/diff */
export async function getIdeaDiff(
  ideaId: number,
  base?: string,
): Promise<{
  stat: string;
  diff: string;
  base: string;
  branch: string;
  merge_base: string;
}> {
  const qs = base ? `?base=${encodeURIComponent(base)}` : "";
  return fetchJson(`/api/v1/ideas/${ideaId}/diff${qs}`);
}

/** GET /api/v1/experiments/:expRef/script */
export async function getExperimentScript(
  expRef: string | number,
): Promise<{ script: string }> {
  return fetchJson<{ script: string }>(`/api/v1/experiments/${expRef}/script`);
}

/** GET /api/v1/experiments/:expRef/output */
export async function getExperimentOutput(
  expRef: string | number,
): Promise<{ output: string; base_path: string; format?: "md" | "html" }> {
  return fetchJson<{
    output: string;
    base_path: string;
    format?: "md" | "html";
  }>(`/api/v1/experiments/${expRef}/output`);
}

/** GET /api/v1/experiments/:expRef/progress */
export async function getExperimentProgress(
  expRef: string | number,
): Promise<ProgressResponse> {
  return fetchJson<ProgressResponse>(`/api/v1/experiments/${expRef}/progress`);
}

// ---------------------------------------------------------------------------
// Tags
// ---------------------------------------------------------------------------

/** PATCH /api/v1/experiments/{label}/tags — returns the new tag list. */
export async function updateExperimentTags(
  label: string,
  add: string[],
  remove: string[],
): Promise<{ tags?: string[] }> {
  return fetchJson<{ tags?: string[] }>(`/api/v1/experiments/${encodeURIComponent(label)}/tags`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ add, remove }),
  });
}

/** POST /api/v1/ideas/{id}/reparent — move an idea in the graph (optionally rebasing its branch). */
export async function reparentIdea(
  ideaId: number,
  parentIds: number[],
  rebase: boolean,
): Promise<{ parent_ids: number[]; rebase: { commits: number; backup_ref: string } | null }> {
  const res = await fetch(`/api/v1/ideas/${ideaId}/reparent`, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-The-Lab-Source": "dashboard" },
    body: JSON.stringify({ parent_ids: parentIds, rebase }),
  });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) {
    const d = body?.detail;
    const msg = typeof d === "string" ? d
      : d?.conflicts ? `${d.error}: ${d.conflicts.join(", ")}`
      : `reparent failed (${res.status})`;
    throw new Error(msg);
  }
  return body;
}

/** POST /api/v1/experiments/tags/rename */
export async function renameTag(
  oldTag: string,
  newTag: string,
): Promise<unknown> {
  return fetchJson<unknown>("/api/v1/experiments/tags/rename", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ old: oldTag, new: newTag }),
  });
}

// ---------------------------------------------------------------------------
// OpenAPI spec (used by the API explorer view)
// ---------------------------------------------------------------------------

/** GET /openapi.json */
export async function getOpenApiSpec(): Promise<OpenAPISpec> {
  return fetchJson<OpenAPISpec>("/openapi.json");
}

// ---------------------------------------------------------------------------
// Stats
// ---------------------------------------------------------------------------

export interface ApiStatsResponse {
  total_calls: number;
  pattern_length: number;
  calls: { endpoint: string; count: number }[];
  patterns: { sequence: string; count: number }[];
  // calls = measured (successful MCP) responses; all_calls = total traffic incl.
  // curl + dashboard polling, absent on servers predating the split.
  response_sizes: {
    endpoint: string;
    calls: number;
    all_calls?: number;
    total_kb: number;
    avg_kb: number;
    max_kb: number;
  }[];
}

/** GET /api/v1/stats */
export async function getApiStats(
  patternLength = 2,
  sinceHours?: number | null,
): Promise<ApiStatsResponse> {
  return fetchJson<ApiStatsResponse>(
    `/api/v1/stats?pattern_length=${patternLength}${sinceHours ? `&since_hours=${sinceHours}` : ""}`,
  );
}

// ---------------------------------------------------------------------------
// Sandbox
// ---------------------------------------------------------------------------

/** GET /api/v1/sandbox */
export async function getSandboxState(): Promise<SandboxState> {
  return fetchJson<SandboxState>("/api/v1/sandbox");
}

/** PUT /api/v1/sandbox */
export async function updateSandboxState(req: {
  enabled: boolean;
  allowlist: string[];
  denylist: string[];
  file_rw: string[];
  file_ro: string[];
  disable_password?: string;
  new_disable_password?: string;
}): Promise<SandboxState> {
  return fetchJson<SandboxState>("/api/v1/sandbox", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(req),
  });
}

// ---------------------------------------------------------------------------
// Prompts
// ---------------------------------------------------------------------------

/** GET /api/v1/prompts */
export async function listPrompts(): Promise<PromptMeta[]> {
  return fetchJson<PromptMeta[]>("/api/v1/prompts");
}

/** GET /api/v1/prompts/:role */
export async function getPrompt(
  role: string,
): Promise<{ role: string; content: string }> {
  return fetchJson<{ role: string; content: string }>(
    `/api/v1/prompts/${encodeURIComponent(role)}`,
  );
}

/** PUT /api/v1/prompts/:role */
export async function putPrompt(
  role: string,
  content: string,
): Promise<PromptMeta> {
  return fetchJson<PromptMeta>(`/api/v1/prompts/${encodeURIComponent(role)}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ content }),
  });
}

/** DELETE /api/v1/prompts/:role */
export async function deletePromptRole(
  role: string,
): Promise<{ status: string; role: string }> {
  return fetchJson<{ status: string; role: string }>(
    `/api/v1/prompts/${encodeURIComponent(role)}`,
    {
      method: "DELETE",
    },
  );
}

// ---------------------------------------------------------------------------
// Agents
// ---------------------------------------------------------------------------

/** GET /api/v1/agents */
let agentsInflight: Promise<AgentEntry[]> | null = null;
let agentsSnapshot: { at: number; value: AgentEntry[] } | null = null;
export async function listAgents(): Promise<AgentEntry[]> {
  if (agentsSnapshot && Date.now() - agentsSnapshot.at < 1_000) return agentsSnapshot.value;
  if (agentsInflight) return agentsInflight;
  agentsInflight = fetchJson<AgentEntry[]>("/api/v1/agents").then(value => {
    agentsSnapshot = value.some(agent => agent.activity?.reason === "Checking session telemetry") ? null : { at: Date.now(), value }; return value;
  }).finally(() => { agentsInflight = null; });
  return agentsInflight;
}

/** GET /api/v1/messages */
export async function listMessages(
  limit: number = 100,
): Promise<MessageEntry[]> {
  const res = await fetchJson<MessagePage>(`/api/v1/messages?limit=${limit}`);
  return res.messages ?? [];
}

/** GET /api/v1/messages — pageable recent log (operator/dashboard identity). */
export async function listMessagesPage(
  limit: number = 200,
  offset: number = 0,
): Promise<MessagePage> {
  const params = new URLSearchParams({
    limit: String(limit),
    offset: String(offset),
  });
  return fetchJson<MessagePage>(`/api/v1/messages?${params}`);
}

/** GET /api/v1/messages — one pageable conversation, newest first. */
export async function getMessagePage(
  threadId: number,
  limit: number = 200,
  offset: number = 0,
): Promise<MessagePage> {
  const params = new URLSearchParams({
    thread_id: String(threadId),
    limit: String(limit),
    offset: String(offset),
  });
  return fetchJson<MessagePage>(`/api/v1/messages?${params}`);
}

/** Resolve a deep-linked message outside the dashboard's recent-message page. */
export interface MessageSearchHit {
  id: number;
  thread_id: number | null;
  from_agent: string;
  to?: string;
  created_at: string;
  tldr?: string | null;
  snippet: string;
}

/** GET /api/v1/messages/search — newest first; here used to list one sender's messages. */
export async function searchMessages(params: { from_agent?: string; q?: string; limit?: number; offset?: number }):
  Promise<{ results: MessageSearchHit[]; total: number }> {
  const qs = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== "") qs.set(k, String(v));
  return fetchJson(`/api/v1/messages/search?${qs}`);
}

const threadTitleCache = new Map<number, Promise<string | null>>();
/** A thread's title (cached per page load); null when it has none. */
export function getThreadTitle(threadId: number): Promise<string | null> {
  let p = threadTitleCache.get(threadId);
  if (!p) {
    p = fetchJson<{ title?: string | null }>(`/api/v1/threads/${threadId}?limit=1`)
      .then((t) => t.title ?? null)
      .catch(() => { threadTitleCache.delete(threadId); return null; });
    threadTitleCache.set(threadId, p);
  }
  return p;
}

export async function getMessage(id: number | string): Promise<MessageEntry> {
  return fetchJson<MessageEntry>(`/api/v1/messages/${encodeURIComponent(id)}`);
}

/** POST /api/v1/messages — send a message to agents. Identifies this
 *  browser's human as `as_user` (see settings.myName) when a name is set. */
export async function sendMessage(
  to: string,
  text: string,
  options: Pick<MessageEntry, "thread_id" | "in_reply_to" | "tldr" | "notify" | "answers"> & { request?: import("../lib/types").ResponseSpec } = {},
): Promise<MessageEntry> {
  return fetchJson<MessageEntry>("/api/v1/messages", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ to, text, ...options, ...asUserBody() }),
  });
}

/** One entry of the shared .the_lab/artifacts tree. */
export interface ArtifactEntry {
  name: string;
  kind: "dir" | "file";
  size: number | null;
  mtime: string | null;
  external?: boolean;
}

export function listExperimentFiles(ref: string, path: string, signal?: AbortSignal): Promise<{ path: string; base: string; entries: ArtifactEntry[]; truncated: boolean }> {
  return fetchJson(`/api/v1/experiments/${encodeURIComponent(ref)}/files?path=${encodeURIComponent(path)}`, { signal });
}

export function previewExperimentFile(ref: string, path: string, signal?: AbortSignal): Promise<{ text: string; truncated: boolean }> {
  return fetchJson(`/api/v1/experiments/${encodeURIComponent(ref)}/file-preview?path=${encodeURIComponent(path)}`, { signal });
}

/** GET /api/v1/artifacts?path= — one directory of .the_lab/artifacts. */
export async function listArtifacts(path: string): Promise<{ path: string; base: string; entries: ArtifactEntry[]; truncated: boolean }> {
  return fetchJson(`/api/v1/artifacts?path=${encodeURIComponent(path)}`);
}

/** URL of an artifact file (served by /api/v1/files). */
export function artifactUrl(path: string): string {
  return `/api/v1/files/.the_lab/artifacts/${path.split("/").map(encodeURIComponent).join("/")}`;
}

/** Text of an artifact file; at most ``maxBytes`` (the rest is reported as cut). */
export async function getArtifactText(path: string, maxBytes = 2_000_000): Promise<{ text: string; truncated: boolean }> {
  const res = await fetch(artifactUrl(path), { headers: { "X-The-Lab-Source": "dashboard" } });
  if (!res.ok) throw new Error(`GET ${path} returned ${res.status}`);
  const buf = await res.arrayBuffer();
  const truncated = buf.byteLength > maxBytes;
  const text = new TextDecoder().decode(truncated ? buf.slice(0, maxBytes) : buf);
  return { text, truncated };
}

/** An artifact opened for editing (text, ≤ 2 MB). */
export interface ArtifactFile { path: string; content: string; version: string; size: number; mtime: string; editable: boolean }

/** GET /api/v1/artifacts/file — content + version of a text artifact. */
export async function readArtifactFile(path: string): Promise<ArtifactFile> {
  return fetchJson(`/api/v1/artifacts/file?path=${encodeURIComponent(path)}`);
}

/** PUT /api/v1/artifacts/file — create (``create``) or update from ``baseVersion``.
 *  A 409 resolves to ``{ conflict: true, version }`` (changed meanwhile / exists). */
export async function writeArtifactFile(
  path: string, content: string, opts: { baseVersion?: string; create?: boolean },
): Promise<{ version: string; conflict?: false } | { conflict: true; version?: string; detail: string }> {
  const res = await fetch(`/api/v1/artifacts/file?path=${encodeURIComponent(path)}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json", "X-The-Lab-Source": "dashboard" },
    body: JSON.stringify({ content, base_version: opts.baseVersion ?? null, create: !!opts.create }),
  });
  const body = await res.json().catch(() => ({}));
  if (res.status === 409) return { conflict: true, version: body.version, detail: body.detail || "conflict" };
  if (!res.ok) throw new Error(body.detail || `saving ${path} failed (${res.status})`);
  return { version: body.version };
}

/** Where an experiment is discussed: one thread with the number of mentioning
 *  messages and the first / last one. */
export interface ThreadMention {
  thread_id: number;
  title: string;
  count: number;
  first_id: number;
  last_id: number;
  last_at?: string;
}

/** GET /api/v1/ideas/:id/mentions — per experiment label, the threads that mention it. */
export async function getIdeaMentions(ideaId: number): Promise<Record<string, ThreadMention[]>> {
  const r = await fetchJson<{ mentions: Record<string, ThreadMention[]> }>(`/api/v1/ideas/${ideaId}/mentions`);
  return r.mentions || {};
}

/** GET /api/v1/threads — thread metadata (titles, status, kind) for the
 *  operator view; ``status=all`` includes closed threads. */
export async function listThreads(
  params: { status?: "open" | "closed" | "all"; q?: string; limit?: number } = {},
): Promise<ThreadPage> {
  const qs = new URLSearchParams({
    status: params.status ?? "all",
    limit: String(params.limit ?? 100),
  });
  if (params.q) qs.set("q", params.q);
  return fetchJson<ThreadPage>(`/api/v1/threads?${qs}`);
}

/** POST /api/v1/threads — start a titled thread with an opening message.
 *  Identifies this browser's human as `as_user` when a name is set. */
export async function createThread(body: {
  title: string;
  text: string;
  tldr?: string;
  members?: string[];
  announce?: boolean;
  visibility?: "public" | "private";
  notify?: string[];
  request?: import("../lib/types").ResponseSpec;
}): Promise<{ thread: ThreadMeta; message: MessageEntry }> {
  return fetchJson("/api/v1/threads", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ...body, ...asUserBody() }),
  });
}

/** GET /api/v1/humans — known human identities (for pills/filters). */
export async function listHumans(): Promise<HumanEntry[]> {
  const r = await fetchJson<{ humans: HumanEntry[] }>("/api/v1/humans");
  return r.humans || [];
}

/** PATCH /api/v1/threads/:id — title, summary, status (open|closed), conclusion.
 *  Identifies this browser's human as `as_user` when a name is set (so e.g.
 *  a closing message is attributed to them, not the plain "user" catch-all). */
export async function updateThread(
  id: number,
  patch: Partial<Pick<ThreadMeta, "title" | "summary" | "status" | "conclusion" | "visibility">>,
): Promise<ThreadMeta> {
  return fetchJson(`/api/v1/threads/${id}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ...patch, ...asUserBody() }),
  });
}

/** DELETE /api/v1/agents/:id?keep_branch=true|false */
export async function unregisterAgent(
  id: string,
  keepBranch: boolean = true,
): Promise<{ status: string; agent_id: string }> {
  const qs = `?keep_branch=${keepBranch ? "true" : "false"}`;
  return fetchJson<{ status: string; agent_id: string }>(
    `/api/v1/agents/${encodeURIComponent(id)}${qs}`,
    { method: "DELETE" },
  );
}

// ---------------------------------------------------------------------------
// Queue + Resources
// ---------------------------------------------------------------------------

/** GET /api/v1/queue */
export async function getQueue(): Promise<QueueSnapshot> {
  return fetchJson<QueueSnapshot>("/api/v1/queue");
}

/** GET /api/v1/queue/config */
export async function getQueueConfig(): Promise<{
  paused: boolean;
  dispatch_interval_s: number;
}> {
  return fetchJson<{ paused: boolean; dispatch_interval_s: number }>(
    "/api/v1/queue/config",
  );
}

/** PUT /api/v1/queue/config */
export async function setQueueConfig(req: {
  paused?: boolean;
  dispatch_interval_s?: number;
}): Promise<{ paused: boolean; dispatch_interval_s: number }> {
  return fetchJson<{ paused: boolean; dispatch_interval_s: number }>(
    "/api/v1/queue/config",
    {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(req),
    },
  );
}

/** POST /api/v1/queue/pause */
export async function pauseQueue(): Promise<{
  paused: boolean;
  dispatch_interval_s: number;
}> {
  return fetchJson<{ paused: boolean; dispatch_interval_s: number }>(
    "/api/v1/queue/pause",
    {
      method: "POST",
    },
  );
}

/** POST /api/v1/queue/resume */
export async function resumeQueue(): Promise<{
  paused: boolean;
  dispatch_interval_s: number;
}> {
  return fetchJson<{ paused: boolean; dispatch_interval_s: number }>(
    "/api/v1/queue/resume",
    {
      method: "POST",
    },
  );
}

/** GET /api/v1/resources */
export async function listResources(): Promise<ResourceState[]> {
  return fetchJson<ResourceState[]>("/api/v1/resources");
}

/** GET /api/v1/resources/:name */
export async function getResource(name: string): Promise<ResourceState> {
  return fetchJson<ResourceState>(
    `/api/v1/resources/${encodeURIComponent(name)}`,
  );
}

/** PUT /api/v1/resources/:name */
export async function upsertResource(
  name: string,
  body: ResourceUpsertBody,
): Promise<ResourceState> {
  return fetchJson<ResourceState>(
    `/api/v1/resources/${encodeURIComponent(name)}`,
    {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    },
  );
}

/** DELETE /api/v1/resources/:name */
export async function deleteResource(
  name: string,
): Promise<{ status: string; name: string }> {
  return fetchJson<{ status: string; name: string }>(
    `/api/v1/resources/${encodeURIComponent(name)}`,
    { method: "DELETE" },
  );
}

/** POST /api/v1/experiments/:ref/priority */
export async function setExperimentPriority(
  ref: string | number,
  priority: number,
): Promise<unknown> {
  return fetchJson<unknown>(`/api/v1/experiments/${ref}/priority`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ priority }),
  });
}

/** POST /api/v1/experiments/:ref/cancel */
export async function cancelExperiment(ref: string | number): Promise<unknown> {
  return fetchJson<unknown>(`/api/v1/experiments/${ref}/cancel`, {
    method: "POST",
  });
}

// ---------------------------------------------------------------------------
// Chat
// ---------------------------------------------------------------------------

/** GET /api/v1/chat/status */
export async function getChatStatus(): Promise<{ available: boolean }> {
  return fetchJson<{ available: boolean }>("/api/v1/chat/status");
}

/**
 * POST /api/v1/chat — streams Claude's response via SSE.
 * Calls `onText` for each text chunk and `onDone` when finished.
 */
export async function streamChat(
  messages: Array<{ role: string; content: string }>,
  onText: (text: string) => void,
  onDone: () => void,
  onError: (err: string) => void,
  signal?: AbortSignal,
): Promise<void> {
  const res = await fetch("/api/v1/chat", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ messages }),
    signal,
  });
  if (!res.ok) {
    const body = await res.text();
    onError(`HTTP ${res.status}: ${body}`);
    return;
  }
  const reader = res.body?.getReader();
  if (!reader) {
    onError("No response body");
    return;
  }
  const decoder = new TextDecoder();
  let buffer = "";
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const lines = buffer.split("\n");
    buffer = lines.pop() ?? "";
    for (const line of lines) {
      if (!line.startsWith("data: ")) continue;
      try {
        const evt = JSON.parse(line.slice(6));
        if (evt.type === "text") onText(evt.text);
        else if (evt.type === "done") onDone();
        else if (evt.type === "error") onError(evt.error);
      } catch {
        /* skip malformed lines */
      }
    }
  }
  onDone();
}

/** Read-only POST: browser read/identity state can exceed practical URL limits. */
export async function getDashboardMessageNotifications(aliases: string[], sentIds: number[]): Promise<{
  messages: MessageEntry[]; personal_ids: number[]; latest_id: number;
}> {
  return fetchJson("/api/v1/dashboard/message-notifications", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ aliases, sent_ids: sentIds, ...asUserBody() }),
  });
}

export async function getDashboardInbox(query: {
  view: import("./inbox").InboxView;
  unread_only?: boolean;
  saved_only?: boolean;
  response_status?: 'all' | 'waiting' | 'answered';
  q: string;
  status: "all" | "open" | "closed";
  sender: string;
  aliases: string[];
  sent_ids: number[];
  read_ids: number[];
  saved_threads: number[];
  saved_focus: Record<string, number>;
  before_id?: number;
}, signal?: AbortSignal): Promise<import("../lib/types").DashboardInboxPage> {
  return fetchJson("/api/v1/dashboard/inbox", {
    method: "POST", headers: { "Content-Type": "application/json" },
    signal, body: JSON.stringify({ ...query, limit: 20, ...asUserBody() }),
  });
}

export function getDashboardReadScope(threadId?: number, throughId?: number, identity: { aliases: string[]; sent_ids: number[] } = { aliases: [], sent_ids: [] }): Promise<{ ids: number[] }> {
  return fetchJson('/api/v1/dashboard/message-read-scope', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ thread_id: threadId, through_id: throughId,
      ...identity, ...asUserBody() }),
  });
}

export interface ThreadGap { after_id: number | null; before_id: number | null; count: number }

export async function getThreadConversation(id: number, page: { before_id?: number; after_id?: number; around_id?: number; parent_id?: number } = {}, audience: "all" | "me" | "users" = "all", sentIds: number[] = [], signal?: AbortSignal, layout: 'timeline' | 'replies' = 'timeline', readIds: number[] = []): Promise<import('../lib/types').ConversationPage> {
  return fetchJson(`/api/v1/dashboard/threads/${id}`, {
    method: "POST", headers: { "Content-Type": "application/json" },
    signal, body: JSON.stringify({ ...page, limit: 30, audience, layout, read_ids: readIds,
      aliases: messagesMyNames.value.split(/[,;]/).map(value => value.trim()).filter(Boolean), sent_ids: sentIds, ...asUserBody() }),
  });
}

export async function getThreadContext(id: number, gap: Pick<ThreadGap, "after_id" | "before_id">): Promise<MessagePage> {
  return fetchJson(`/api/v1/dashboard/threads/${id}`, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ...gap, context: true, limit: 3, ...asUserBody() }),
  });
}

export function getThreadState(id: number, history = false): Promise<import("../lib/types").ThreadState> {
  return fetchJson(`/api/v1/threads/${id}/state?history=${history}`);
}

export function updateThreadState(id: number, change: Omit<import("../lib/types").ThreadStateEntry, "id" | "updated_at" | "updated_by"> & { entry_id?: string; expected_version: number }): Promise<import("../lib/types").ThreadState> {
  return fetchJson(`/api/v1/threads/${id}/state`, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ ...change, ...asUserBody() }) });
}

export function getMessageRequests(scope: "mine" | "created" | "all", status: "open" | "answered" | "withdrawn" | "all", offset = 0): Promise<{ requests: (MessageEntry & { thread_title: string })[]; total: number }> {
  const query = new URLSearchParams({ scope, status, offset: String(offset), limit: "30", ...asUserBody() });
  return fetchJson(`/api/v1/messages/requests?${query}`);
}

export function updateMessageRequest(id: number, status: "open" | "withdrawn"): Promise<MessageEntry> {
  return fetchJson(`/api/v1/messages/${id}/request`, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ status, ...asUserBody() }) });
}
