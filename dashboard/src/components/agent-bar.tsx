/**
 * AgentBar — the work in flight: the main git worktree as a "you" pill,
 * followed by each live agent and the idea it has checked out, as clickable
 * `idea/{id}` badges with hover cards. Shown in a popover from the ⬡ logo,
 * whose badge counts the live agents (the roster is shared state below).
 */
import { useEffect } from "preact/hooks";
import { computed, signal } from "@preact/signals";
import { listAgents } from "../state/api";
import { useLiveRefresh } from "../lib/hooks";
import { navigateToIdea } from "../lib/navigate";
import { ideaTitle } from "../lib/format";
import { allIdeas, backlogData } from "../state/signals";
import { Tooltip } from "./ui";
import { agentColor } from "../lib/colors";
import type { AgentEntry } from "../lib/types";

function branchIdeaId(branch: string): number | null {
  if (!branch.startsWith("idea/")) return null;
  const n = Number(branch.slice(5));
  return Number.isFinite(n) ? n : null;
}

const agentRoster = signal<AgentEntry[]>([]);
/** Agents with a live process. */
export const liveAgents = computed(() => agentRoster.value.filter((a) => a.pid != null));
/** Live agents that are working on something (an idea checked out). */
export const workingAgents = computed(() => liveAgents.value.filter((a) => a.current_idea));

/** Keeps the roster current; mount once (the nav rail does). */
export function useAgentRoster(): void {
  const load = () => listAgents().then((a) => { agentRoster.value = a; }).catch(() => {});
  useEffect(() => { load(); }, []);
  // agent_changed events push roster changes; the hook keeps a slow reconcile.
  useLiveRefresh(["agent_changed", "message_received"], load, 30_000);
}

export function AgentBar({ vertical = false }: { vertical?: boolean } = {}) {
  const ideas = allIdeas.value;
  const branch = backlogData.value?.current_branch ?? "";
  const live = liveAgents.value;
  if (live.length === 0 && !branch) return null;

  const bIdea = branch ? branchIdeaId(branch) : null;
  const bTitle = bIdea != null ? ideaTitle(ideas[bIdea]?.description ?? "") : "";

  return (
    <div class={`agent-bar${vertical ? " agent-bar--vertical" : ""}`} aria-label="Active work">
      <div class="agent-bar-list">
        {branch && (
          <Tooltip
            placement="bottom"
            content={
              <>
                <span class="ui-tip-title">you · main worktree</span>
                <span class="ui-tip-row"><span>branch</span><b>{branch}</b></span>
                {bTitle && <span class="ui-tip-dim">{bTitle}</span>}
              </>
            }
          >
            <button
              type="button"
              class="agent-bar-badge agent-bar-badge--user"
              onClick={() => { if (bIdea != null) navigateToIdea(bIdea); }}
              disabled={bIdea == null}
            >
              <span class="agent-bar-dot agent-bar-dot--user" />
              <span class="agent-bar-role">you</span>
              <span class="agent-bar-idea">{branch}</span>
            </button>
          </Tooltip>
        )}

        {live.map((a) => {
          const idea = a.current_idea;
          const title = idea ? ideaTitle(idea.description ?? ideas[idea.id]?.description ?? "") : "";
          return (
            <Tooltip
              key={a.agent_id}
              placement="bottom"
              content={
                <>
                  <span class="ui-tip-title" style={{ color: agentColor(a.agent_id) }}>{a.role || a.agent_id}</span>
                  <span class="ui-tip-row"><span>agent</span><b>{a.agent_id}</b></span>
                  {idea ? (
                    <>
                      <span class="ui-tip-row"><span>idea</span><b>#{idea.id} · {idea.status}</b></span>
                      {title && <span class="ui-tip-dim">{title}</span>}
                    </>
                  ) : (
                    <span class="ui-tip-dim">no idea checked out</span>
                  )}
                  <span class="ui-tip-row">
                    <span>messages</span>
                    <b>{a.listening
                      ? <><span style={{ color: "var(--accent)" }}>●</span> listening now</>
                      : "not listening"}</b>
                  </span>
                </>
              }
            >
              <button
                type="button"
                class="agent-bar-badge"
                onClick={() => { if (idea) navigateToIdea(idea.id); }}
                disabled={!idea}
              >
                <span
                  class={`agent-bar-dot${a.listening ? " is-listening" : ""}`}
                  style={{ background: agentColor(a.agent_id) }}
                />
                <span class="agent-bar-role">{a.role || a.agent_id}</span>
                <span class="agent-bar-idea">{a.activity ? a.activity.state : idea ? `idea/${idea.id}` : "unknown"}</span>
              </button>
            </Tooltip>
          );
        })}
      </div>
    </div>
  );
}
