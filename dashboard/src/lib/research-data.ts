import type { ChartDataResponse, Experiment, GraphResponse, IdeaNode } from "./types";

type Columns = Record<string, unknown[]>;
export interface ResearchData {
  nodes: Columns;
  edges: [number, number][];
  experiments: Columns;
  running: Columns;
  metric_directions: Record<string, string>;
  text_complete?: boolean;
  text_version?: string;
}
export interface ResearchText {
  nodes: Columns;
  experiments: Columns;
  running: Columns;
  text_version: string;
  text_format?: "suffix-v1";
}
export interface ResearchSnapshot {
  graph: GraphResponse;
  chart: ChartDataResponse;
  textComplete: boolean;
  textVersion?: string;
}

function rows<T>(columns: Columns): T[] {
  const entries = Object.entries(columns);
  const count = entries[0]?.[1].length ?? 0;
  return Array.from({ length: count }, (_, index) =>
    Object.fromEntries(entries.map(([field, values]) => [field, values[index]])) as T);
}

/** Restore the existing UI model without transmitting idea text per run. */
export function decodeResearchData(data: ResearchData): ResearchSnapshot {
  const nodes = rows<IdeaNode>(data.nodes);
  const ideas = new Map(nodes.map(node => [node.id, node]));
  const experiments = (columns: Columns) => rows<Experiment>(columns).map(exp => ({
    ...exp,
    idea_description: ideas.get(exp.idea_id)?.description ?? "",
    idea_status: ideas.get(exp.idea_id)?.status,
  }));
  return {
    graph: { nodes, edges: data.edges.map(([from, to]) => ({ from, to })) },
    chart: { experiments: experiments(data.experiments), running: experiments(data.running), metric_directions: data.metric_directions },
    textComplete: data.text_complete !== false,
    textVersion: data.text_version,
  };
}

/** Join only exact, complete companion text; a mismatch needs a full refresh. */
export function completeResearchText(snapshot: ResearchSnapshot, text: ResearchText): ResearchSnapshot | null {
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
  const nodes = restore(snapshot.graph.nodes, text.nodes);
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
