import { useEffect, useMemo, useState } from "preact/hooks";
import { databaseTab, databaseScope } from "../state/database";
import { filterText, useSetting } from "../state/settings";
import { getIdea } from "../state/api";
import type { Experiment } from "../lib/types";
import { allIdeas, graphData, researchTextReady } from "../state/signals";
import { navigateToIdea } from "../lib/navigate";
import { TablePanel } from "../components/table-panel";
import { DagView } from "./dag-view";
import { LogView } from "./log-view";
import { FilterBar } from "../components/filter-bar";
import { selectDatabaseIdeas } from "../lib/database-ideas";
import { ideasListReady, ideasListError, refreshGraphData } from "../state/polling";

const ideaQuery = useSetting("databaseIdeaQuery", "");

export function DatabaseView() {
  const tab = databaseTab.value;
  const scope = databaseScope.value;
  const [scopeRows, setScopeRows] = useState<Experiment[] | undefined>();
  const [scopeError, setScopeError] = useState(false);
  useEffect(() => {
    setScopeRows(undefined); setScopeError(false);
    if (!scope || tab !== "experiments") return;
    let cancelled = false;
    getIdea(scope.ideaId, true).then(idea => { if (!cancelled) setScopeRows(idea.experiments ?? []); }).catch(() => { if (!cancelled) setScopeError(true); });
    return () => { cancelled = true; };
  }, [scope, tab]);
  useEffect(() => {
    if (tab !== "graph" || !scope) return;
    const timer = setTimeout(() => {
      document.querySelector(`.subway-station[data-id="${scope.ideaId}"], .subway-dot[data-id="${scope.ideaId}"]`)?.scrollIntoView({ block: "center", inline: "center", behavior: "smooth" });
    }, 200);
    return () => clearTimeout(timer);
  }, [tab, scope]);
  const textReady = researchTextReady.value;
  const tableReady = textReady || !filterText.value.trim();
  const ideaSource = tab === "ideas" ? allIdeas.value : undefined;
  const ideasLoaded = tab !== "ideas" || graphData.value !== null || ideasListReady.value;
  const ideasError = tab === "ideas" && !ideasLoaded && ideasListError.value;
  const query = tab === "ideas" ? ideaQuery.value.toLowerCase() : "";
  const orderedIdeas = useMemo(() => ideaSource
    ? Object.values(ideaSource).sort((a,b) => b.id - a.id)
    : [], [ideaSource]);
  const ideas = useMemo(() => selectDatabaseIdeas(orderedIdeas, query, textReady && ideasLoaded), [orderedIdeas, query, textReady, ideasLoaded]);
  return <main class="database-view">
    <div class="database-header"><div><h1>Database</h1><p>Browse experiments, ideas, and their history.</p></div></div>
    <div class="database-tabs" role="tablist" aria-label="Database view">{([ ["experiments", "Experiments"], ["ideas", "Ideas"], ["graph", "Idea graph"], ["log", "Log"] ] as const).map(([id, label]) => <button role="tab" aria-selected={tab === id} class="ui-btn" onClick={() => { databaseTab.value = id; }}>{label}</button>)}</div>
    {scope && <div class="database-scope"><span>{tab === "graph" ? `Idea #${scope.ideaId}` : `Experiment ${scope.label}`}</span><button class="ui-btn" onClick={() => { databaseScope.value = null; }}>Clear selection filter</button></div>}
    {!scope && <FilterBar />}
    {scopeError && <p role="status">Could not load the selected experiment. Showing available records.</p>}
    <section class={`database-content${tab === "experiments" ? " database-content--table" : ""}`} role="tabpanel" aria-label={tab}>
      {!textReady && tab !== "ideas" && <p role="status">{tab === "experiments" && tableReady ? "Descriptions show previews while complete text loads." : "Loading complete research text…"}</p>}
      {tableReady && tab === "experiments" && <TablePanel ideaId={scope?.ideaId} experimentLabel={scope?.label} records={scopeRows} />}
      {tab === "ideas" && <><input class="database-search" aria-label="Search ideas" placeholder="Search ideas…" aria-describedby={!textReady || !ideasLoaded ? "database-ideas-search-status" : undefined} value={ideaQuery.value} onInput={e => { ideaQuery.value = e.currentTarget.value; }} />
        {(!textReady || !ideasLoaded) && <p id="database-ideas-search-status" role="status">{ideasError ? <>Could not load ideas. <button class="ui-btn" onClick={() => { void refreshGraphData(); }}>Retry</button></> : !ideasLoaded ? "Loading ideas…" : query ? `${ideas.matches.length} matching available text. Searching complete descriptions for ${ideas.pendingCount} more ideas…` : "Showing available descriptions while complete text loads. Open any idea to read its full description."}</p>}
        <div class="database-ideas">{ideas.matches.map(idea => <button key={idea.id} class="database-idea" onClick={() => navigateToIdea(idea.id)}><span class="database-idea-id">#{idea.id}</span><span>{idea.description}</span><span class="database-idea-status">{idea.status}</span></button>)}
          {ideasLoaded && textReady && !ideas.matches.length && <p role="status">No matching ideas.</p>}
        </div></>}
      {tab === "graph" && <DagView />}
      {textReady && tab === "log" && <LogView />}
    </section>
  </main>;
}
