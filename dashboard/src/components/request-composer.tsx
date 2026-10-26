import type { AgentEntry } from "../lib/types";
import { humanIdForName } from "../lib/identity";
import { myName } from "../state/settings";

export type RequestMode = "discussion" | "single" | "each";
export const targetNames = (text: string) => [...new Set(text.split(/[\s,;]+/).map(value => value.replace(/^@|^agent:/, "")).filter(Boolean))];

export function RequestComposer({ mode, setMode, targets, setTargets, to, text, agents, members = [], disabled }: {
  mode: RequestMode; setMode: (mode: RequestMode) => void; targets: string; setTargets: (text: string) => void;
  to: string; text: string; agents: AgentEntry[]; members?: { agent_id: string; muted?: boolean }[]; disabled: boolean;
}) {
  const explicit = targetNames(targets);
  const base = to === "all" ? agents.map(agent => agent.agent_id) : to.startsWith("thread:") ? members.filter(member => !member.muted).map(member => member.agent_id)
    : to.startsWith("role:") ? agents.filter(agent => `role:${agent.role}` === to).map(agent => agent.agent_id) : [to.replace(/^agent:/, "")];
  const prose = text.replace(/```[\s\S]*?(?:```|$)|~~~[\s\S]*?(?:~~~|$)|`[^`\n]*`/g, "");
  const mentioned = [...prose.matchAll(/(?:^|\s)@([a-zA-Z0-9_-]+)/g)].map(match => match[1]).filter(name => agents.some(agent => agent.agent_id === name));
  const audience = [...new Set([...base, ...explicit, ...mentioned])].filter(identity => identity !== humanIdForName(myName.value));
  return <div class="compose-coordination">
    <label>Response<select aria-label="Response policy" disabled={disabled} value={mode} onChange={event => setMode(event.currentTarget.value as RequestMode)}><option value="discussion">Discussion</option><option value="single">One answer</option><option value="each">Each person answers</option></select></label>
    <label>{mode === "discussion" ? "Also notify" : "Responders"}<input aria-label={mode === "discussion" ? "Additional recipients" : "Requested responders"} disabled={disabled} value={targets} placeholder={mode === "discussion" ? "Optional: @agent, @agent" : "Names, or leave empty to use recipients"} onInput={event => setTargets(event.currentTarget.value)} /></label>
    <small>Audience: {audience.join(", ") || "thread members"}{mode !== "discussion" && <> · {mode === "each" ? "Each" : "One"} answer from {explicit.length ? explicit.join(", ") : "these recipients"}</>}</small>
  </div>;
}
