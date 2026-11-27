import type { ChartDataResponse, Experiment, GraphResponse, IdeaNode } from "./types";

type Columns = Record<string, unknown[]>;
type MetricColumns = Record<string, [number[], unknown[]]>;
export interface ResearchData {
  nodes: Columns;
  edges: [number, number][];
  experiments: Columns;
  running: Columns;
  metric_directions: Record<string, string>;
  text_complete?: boolean;
  text_version?: string;
  preview_format?: "display-v1";
  metric_columns?: { experiments: MetricColumns; running: MetricColumns };
}
export interface ResearchText {
  nodes: Columns;
  experiments: Columns;
  running: Columns;
  text_version: string;
  text_format?: "suffix-v1";
  nodes_omitted?: boolean;
}
export interface KnownIdeaText {
  textVersion: string;
  descriptions: ReadonlyMap<number, string | null>;
}
export interface ResearchSnapshot {
  graph: GraphResponse;
  chart: ChartDataResponse;
  textComplete: boolean;
  textVersion?: string;
  previewFormat?: "display-v1";
}

function rows<T>(columns: Columns): T[] {
  const entries = Object.entries(columns);
  const count = entries[0]?.[1].length ?? 0;
  return Array.from({ length: count }, (_, index) =>
    Object.fromEntries(entries.map(([field, values]) => [field, values[index]])) as T);
}

/** Sparse metric columns restore every numeric/bool value without rounding. */
function metricRows(columns: MetricColumns, count: number): Record<string, unknown>[] {
  const metrics: Record<string, unknown>[] = Array.from({ length: count }, () => ({}));
  for (const [key, [gaps, values]] of Object.entries(columns)) {
    if (gaps.length !== values.length) throw new Error("Invalid metric column lengths");
    let index = 0;
    for (let offset = 0; offset < gaps.length; offset++) {
      const gap = gaps[offset];
      if (!Number.isSafeInteger(gap) || gap < (offset ? 1 : 0)) throw new Error("Invalid metric row delta");
      index += gap;
      if (index >= count) throw new Error("Metric row is outside the snapshot");
      // JSON allows this metric name as an ordinary own property.
      if (key === "__proto__") Object.defineProperty(metrics[index], key, { value: values[offset], enumerable: true, writable: true, configurable: true });
      else metrics[index][key] = values[offset];
    }
  }
  return metrics;
}

/** Restore the existing UI model without transmitting idea text per run. */
export function decodeResearchData(data: ResearchData): ResearchSnapshot {
  const nodes = rows<IdeaNode>(data.nodes);
  const ideas = new Map(nodes.map(node => [node.id, node]));
  const experiments = (columns: Columns, metricColumns?: MetricColumns) => {
    const source = rows<Experiment>(columns);
    const metrics = metricColumns ? metricRows(metricColumns, source.length) : null;
    return source.map((exp, index) => ({
      ...exp,
      ...(metrics ? { metrics: metrics[index] as Experiment["metrics"] } : {}),
      idea_description: ideas.get(exp.idea_id)?.description ?? "",
      idea_status: ideas.get(exp.idea_id)?.status,
    }));
  };
  return {
    graph: { nodes, edges: data.edges.map(([from, to]) => ({ from, to })) },
    chart: { experiments: experiments(data.experiments, data.metric_columns?.experiments), running: experiments(data.running, data.metric_columns?.running), metric_directions: data.metric_directions },
    textComplete: data.text_complete !== false,
    textVersion: data.text_version,
    previewFormat: data.preview_format,
  };
}

/** Exact idea text is reusable only for the complete matching graph generation. */
export function canReuseKnownIdeaText(snapshot: ResearchSnapshot, known?: KnownIdeaText): known is KnownIdeaText {
  return !!known && !!snapshot.textVersion && known.textVersion === snapshot.textVersion &&
    known.descriptions.size === snapshot.graph.nodes.length && snapshot.graph.nodes.every(node =>
      known.descriptions.has(node.id) && (known.descriptions.get(node.id) === null || typeof known.descriptions.get(node.id) === "string"));
}

/** Join only exact, complete companion text; a mismatch needs a full refresh. */
export function completeResearchText(snapshot: ResearchSnapshot, text: ResearchText, known?: KnownIdeaText): ResearchSnapshot | null {
  if (!snapshot.textVersion || snapshot.textVersion !== text.text_version) return null;
  if (text.text_format !== undefined && text.text_format !== "suffix-v1") return null;
  function restore<T extends { id: number; description?: string }>(source: T[], columns: Columns): T[] | null {
    const descriptions = new Map(rows<{ id: number; description: unknown }>(columns).map(row => [row.id, row.description]));
    if (descriptions.size !== source.length) return null;
    const restored: T[] = [];
    for (const row of source) {
      if (!descriptions.has(row.id)) return null;
      let description = descriptions.get(row.id);
      if (text.text_format === "suffix-v1" && description !== null) {
        if (!Array.isArray(description) || description.length !== 2) return null;
        const [count, suffix] = description;
        // Python's prefix lengths count Unicode code points, rather than
        // JavaScript's UTF-16 units (emoji can occupy two units each).
        const preview = Array.from(row.description ?? "");
        if (!Number.isSafeInteger(count) || count < 0 || count > preview.length || typeof suffix !== "string") return null;
        description = preview.slice(0, count).join("") + suffix;
      }
      if (description !== null && typeof description !== "string") return null;
      restored.push({ ...row, description } as T);
    }
    return restored;
  }
  const nodes = text.nodes_omitted === true
    ? canReuseKnownIdeaText(snapshot, known) ? snapshot.graph.nodes.map(node => ({ ...node, description: known.descriptions.get(node.id) } as IdeaNode)) : null
    : restore(snapshot.graph.nodes, text.nodes);
  const experiments = restore(snapshot.chart.experiments, text.experiments);
  const running = restore(snapshot.chart.running, text.running);
  if (!nodes || !experiments || !running) return null;
  const ideas = new Map(nodes.map(node => [node.id, node.description]));
  const parentText = (source: Experiment[]) => source.map(exp => ({ ...exp, idea_description: ideas.get(exp.idea_id) ?? "" }));
  return {
    ...snapshot,
    graph: { ...snapshot.graph, nodes },
    chart: { ...snapshot.chart, experiments: parentText(experiments), running: parentText(running) },
    textComplete: true,
  };
}
