import type { IdeaNode } from "./types";

/** Preview matches are provisional until every possible tail has been searched. */
export function selectDatabaseIdeas(ideas: IdeaNode[], query: string, textReady: boolean): { matches: IdeaNode[]; pendingCount: number } {
  if (!query) return { matches: ideas, pendingCount: 0 };
  const matches: IdeaNode[] = [];
  let pendingCount = 0;
  for (const idea of ideas) {
    if (`${idea.id} ${idea.description ?? ""} ${idea.status ?? ""}`.toLowerCase().includes(query)) matches.push(idea);
    else if (!textReady) pendingCount++;
  }
  return { matches, pendingCount };
}
