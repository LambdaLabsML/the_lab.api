import type { ChartDataResponse, Experiment, GraphResponse, IdeaNode } from "./types";

type Columns = Record<string, unknown[]>;
export interface ResearchData {
  nodes: Columns;
  edges: [number, number][];
  experiments: Columns;
  running: Columns;
  metric_directions: Record<string, string>;
}

function rows<T>(columns: Columns): T[] {
  const entries = Object.entries(columns);
  const count = entries[0]?.[1].length ?? 0;
  return Array.from({ length: count }, (_, index) =>
    Object.fromEntries(entries.map(([field, values]) => [field, values[index]])) as T);
}

/** Restore the existing UI model without transmitting idea text per run. */
export function decodeResearchData(data: ResearchData): { graph: GraphResponse; chart: ChartDataResponse } {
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
  };
}
