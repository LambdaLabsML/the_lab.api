import { navigateSection } from "../../state/navigation";
/**
 * AgentTree — structure A. Each live agent is a row: state dot (status color
 * language) + identity-colored id + current action, with nested (└) lines
 * beneath. Rows expand (click) into recent history — lab calls + events.
 * Reused in the Overview sidebar (compact) and the Activity pane (full).
 *
 * Data comes from the live agent-activity store.
 */
import { useState } from "preact/hooks";
import {
  agentStates, focusMessageId, showMessagePreview, hideMessagePreview,
  showCallPreview, hideCallPreview,
  type ActivityEvent, type AgentState, type ApiCall,
} from "../../state/agent-activity";
import { navigateToIdea } from "../../lib/navigate";
import { ExpLink } from "../exp-link";
import { AgentPill } from "../agent-pill";
import { RichText } from "../rich-text";
import { ApiIcon, MsgIcon } from "./icons";
import { fnCall, apiFocus } from "./fn-call";

/** Experiments live on the Overview page — switch there before focusing. */
function goOverview(ideaId: number, expLabel?: string): void {
  navigateSection("review");
  navigateToIdea(ideaId, expLabel);
}

function ago(ts: number): string {
  if (!ts) return "";
  const s = Math.max(0, Math.floor((Date.now() - ts) / 1000));
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m`;
  return `${Math.floor(s / 3600)}h`;
}

// Head state. Event texts are NOT repeated here — they live in the detail rows;
// the head answers "what is it doing right now":
//   running exp (caller) > thinking (fresh OWN work) > waiting (listening, no
//   fresh work — e.g. re-armed the listener for replies) > on idea/N > idle.
// Note thinking keys off lastWorkTs, not lastActiveTs: experiment heartbeats
// keep an agent active but must not read as the agent itself thinking.
const THINKING_MS = 30_000;

function head(st: AgentState): { kind: "thinking" | "waiting" | "active" | "idle"; text: string } {
  if (st.presence) {
    const state = st.presence.state;
    return { kind: state === "working" ? "active" : state === "waiting" ? "waiting" : "idle", text: state };
  }
  if (st.active && st.lastWorkTs > 0 && Date.now() - st.lastWorkTs < THINKING_MS) {
    return { kind: "thinking", text: "thinking" };
  }
  if (st.listening) {
    return { kind: "waiting", text: "waiting" };
  }
  if (st.active) {
    return { kind: "active", text: st.ideaId != null ? `on idea/${st.ideaId}` : "working" };
  }
  return { kind: "idle", text: "idle" };
}

/** Row glyph: ⟳ / ↔ get real SVG icons (stepper-chevron style); the rest stay text. */
function LineGlyph({ glyph }: { glyph: string }) {
  if (glyph === "⟳") return <ApiIcon />;
  if (glyph === "↔") return <MsgIcon />;
  return <>{glyph}</>;
}

function Line({ glyph, text, tone, age, onClick, pending, to, api, latest, fresh, hoverEv, hoverCall }: {
  glyph: string; text: string; tone?: string; age?: string;
  onClick?: () => void; pending?: boolean;
  /** Message recipient — rendered as a mini agent pill before the text. */
  to?: string;
  /** Lab-call row: yellow text; dimmed unless it's the newest (or hovered). */
  api?: boolean;
  latest?: boolean;
  /** Newest of its kind AND used in the last 30s — keeps color in quiet mode. */
  fresh?: boolean;
  /** Message event — hovering previews the full message in the main area. */
  hoverEv?: ActivityEvent;
  /** Lab call — hovering previews when/duration/size/shape in the main area. */
  hoverCall?: { agentId: string; call: ApiCall };
}) {
  const enter = hoverEv
    ? (e: MouseEvent) => showMessagePreview(hoverEv, e.currentTarget as Element)
    : hoverCall
      ? (e: MouseEvent) => showCallPreview(hoverCall.agentId, hoverCall.call, e.currentTarget as Element)
      : undefined;
  const leave = hoverEv ? hideMessagePreview : hoverCall ? hideCallPreview : undefined;
  return (
    <div
      class={`aa-sub aa-tone-${tone ?? "neutral"}${onClick ? " is-click" : ""}${api ? " is-api" : ""}${api && !latest ? " is-dimmed" : ""}${to != null ? " is-msg" : ""}${fresh ? " is-fresh" : ""}`}
      role={onClick ? "button" : undefined}
      onClick={onClick ? (e) => { e.stopPropagation(); onClick(); } : undefined}
      onMouseEnter={enter}
      onMouseLeave={leave}
    >
      <span class="aa-branch">└</span>
      <span class={`aa-glyph${pending ? " aa-glyph--pending" : ""}`}><LineGlyph glyph={glyph} /></span>
      {to && <AgentPill id={to} />}
      <span class="aa-sub-text"><RichText text={text} inline /></span>
      {age && <span class="aa-sub-age">{age}</span>}
    </div>
  );
}

/** One detail row: an api call or an event, unified for recency sorting. */
interface DetailRow {
  key: string;
  ts: number;
  glyph: string;
  tone?: string;
  text: string;
  to?: string;
  api?: boolean;
  hoverEv?: ActivityEvent;   // message rows: hover-preview source
  hoverCall?: { agentId: string; call: ApiCall };  // lab-call rows: hover card
  onClick?: () => void;
}

// Hysteresis for activeOnly listing: an agent ENTERS when active, but only
// LEAVES after this much quiet — so a row hovering at the active-window
// boundary dims instead of flapping in and out of the sidebar.
const LINGER_MS = 5 * 60_000;

/** Jump to the Messages tool (used by message rows). */
function openMessages(): void {
  navigateSection("messages");
}

export function AgentTree({ compact = false, activeOnly = false, historyLimit = 6 }: {
  compact?: boolean;
  activeOnly?: boolean;
  /** Detail rows shown per agent (the ^/v stepper steers this). Expanding a
   *  row shows everything kept (up to 12 calls + 12 events). */
  historyLimit?: number;
}) {
  // Per-row disclosure: expanded rows show the agent's recent history.
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const toggle = (id: string) =>
    setExpanded((prev) => {
      const n = new Set(prev);
      if (n.has(id)) n.delete(id);
      else n.add(id);
      return n;
    });

  let states = Object.values(agentStates.value);
  if (activeOnly) {
    const now = Date.now();
    states = states.filter(
      (s) => s.presence || s.active || (s.lastActiveTs > 0 && now - s.lastActiveTs < LINGER_MS),
    );
  }
  if (states.length === 0) {
    return <div class="aa-empty">{activeOnly ? "no active agents" : "no agents registered"}</div>;
  }
  // Active + most-recently-active first.
  states.sort((a, b) =>
    (Number(b.active) - Number(a.active)) || (b.lastActiveTs - a.lastActiveTs));

  return (
    <div class={`aa-tree${compact ? " aa-compact" : ""}`}>
      {states.map((st) => {
        const h = head(st);
        const lastOwn = st.presence ? Date.parse(st.presence.last_activity_at || "") || 0 : st.lastActiveTs;
        const active = st.presence ? st.presence.state === "working" : h.kind !== "idle";
        // Head prefers the assigned/running experiment (persists past other
        // events); then thinking… / on idea/N / idle.
        const showExp = active && st.currentExp;
        // Detail rows: lab calls + events merged and sorted by recency (newest
        // first), so messaging and labapi activity intertwine chronologically.
        const rows: DetailRow[] = [
          ...st.apiCalls.map((c, i): DetailRow => {
            const focus = apiFocus(c);
            return {
              key: `api-${c.ts}-${i}`, ts: c.ts, glyph: "⟳", tone: "warn", text: fnCall(c), api: true,
              hoverCall: { agentId: st.agentId, call: c },
              onClick: focus ? () => goOverview(focus.ideaId, focus.expLabel) : undefined,
            };
          }),
          ...st.recent.map((e): DetailRow => ({
            key: e.key, ts: e.ts, glyph: e.glyph, tone: e.tone,
            // Messages: pill for the recipient + the bare excerpt; hovering
            // previews the full message, clicking focuses it in Messages.
            text: e.kind === "message" ? (e.msgBody ? `"${e.msgBody}"` : "") : e.text,
            to: e.kind === "message" ? e.msgTo : undefined,
            hoverEv: e.kind === "message" ? e : undefined,
            onClick: e.kind === "message"
              ? () => { hideMessagePreview(); if (e.msgId != null) focusMessageId.value = e.msgId; openMessages(); }
              : e.ideaId != null
                ? () => goOverview(e.ideaId!, e.expLabel)
                : undefined,
          })),
        ].sort((a, b) => b.ts - a.ts);
        // Collapse consecutive identical rows (an agent polling get_experiment
        // shouldn't fill the list with copies) — keep the newest, count the rest.
        const dedup: (DetailRow & { n?: number })[] = [];
        for (const r of rows) {
          const last = dedup[dedup.length - 1];
          if (last && last.text === r.text && last.glyph === r.glyph && !last.to) {
            last.n = (last.n ?? 1) + 1;
          } else {
            dedup.push({ ...r });
          }
        }
        const open = expanded.has(st.agentId);
        // Only the NEWEST lab call is fully yellow; older ones dim (hovering
        // the agent block restores them — see .aa-agent:hover in scss). A
        // pending long-poll counts as the newest.
        // In the quiet (un-hovered) palette, only a RECENTLY-used latest call
        // or message keeps its color — stale ones read gray like the rest.
        const FRESH_MS = 30_000;
        const now = Date.now();
        let seenApi = !!st.pendingCall;
        let seenMsg = false;
        const shown = (open ? dedup : dedup.slice(0, historyLimit)).map((r) => {
          const latest = !!r.api && !seenApi;
          if (r.api) seenApi = true;
          const isMsg = r.to != null;
          const latestMsg = isMsg && !seenMsg;
          if (isMsg) seenMsg = true;
          const fresh = (latest || latestMsg) && now - r.ts < FRESH_MS;
          return { ...r, latest, fresh };
        });
        return (
          <div class={`aa-agent${active ? "" : " aa-quiet"}`} key={st.agentId}>
            {/* Row click = expand/collapse history. Clicking the action text
                still navigates to the idea. */}
            <div class="aa-head" role="button" tabIndex={0} aria-expanded={open} onKeyDown={e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); toggle(st.agentId); } }} onClick={() => toggle(st.agentId)}>
              {/* Status-language state dot: yellow = active/working, faint =
                  quiet; filled = listening on the-lab messages, hollow = not.
                  (Identity color lives on the agent id only.) */}
              <span
                class={`aa-dot aa-dot--state${active ? " is-active" : ""}${st.listening ? " is-listening" : ""}${st.listening && active ? " aa-pulse" : ""}`}
                title={st.presence ? `${st.presence.state}: ${st.presence.reason}${st.presence.goal_status ? ` · goal ${st.presence.goal_status}` : ""}` : `${st.listening ? "listening" : "not listening"} · ${active ? "working" : "quiet"}`}
              />
              <AgentPill id={st.agentId} />
              <span class="aa-role">{st.role}</span>
              {showExp ? (
                // Shared experiment link: canonical styling + hover card +
                // click-through to Overview (see components/exp-link.tsx).
                <>
                  <span class="aa-glyph aa-tone-accent">▶</span>
                  <ExpLink label={st.currentExp!} ideaId={st.ideaId} class="aa-head-text" />
                </>
              ) : h.kind === "thinking" ? (
                // Fresh OWN work — the agent is working between tool calls.
                <span class="aa-head-text aa-thinking">thinking<span class="aa-thinking-dots">…</span></span>
              ) : h.kind === "waiting" ? (
                // Listener armed, no fresh work — standing by for replies/results.
                <span class="aa-head-text aa-waiting">waiting</span>
              ) : (
                <>
                  {h.kind === "idle" && <span class="aa-glyph">○</span>}
                  <span
                    class={`aa-head-text${st.ideaId != null ? " is-link" : ""}`}
                    onClick={st.ideaId != null
                      ? (e) => { e.stopPropagation(); goOverview(st.ideaId!); }
                      : undefined}
                  >
                    {h.text}
                  </span>
                </>
              )}
              {lastOwn > 0 && <span class="aa-age" title="Last observed agent work">{ago(lastOwn)}</span>}
              <span class="aa-chev" aria-hidden="true">{open ? "▾" : "▸"}</span>
            </div>
            <div class="aa-subs">
              {/* In-flight long-poll (e.g. wait_for_experiment) pinned first,
                  blinking until its completion event clears it. */}
              {st.pendingCall && (open || historyLimit > 0) && (
                <Line glyph="⟳" tone="warn" pending api latest fresh
                  hoverCall={{ agentId: st.agentId, call: st.pendingCall }}
                  text={`${fnCall(st.pendingCall)} …`} age={ago(st.pendingCall.ts)} />
              )}
              {shown.map((r) => (
                <Line key={r.key} glyph={r.glyph} tone={r.tone} to={r.to} api={r.api} latest={r.latest}
                  fresh={r.fresh} hoverEv={r.hoverEv} hoverCall={r.hoverCall}
                  text={r.n && r.n > 1 ? `${r.text} ×${r.n}` : r.text}
                  age={ago(r.ts)} onClick={r.onClick} />
              ))}
              {open && rows.length === 0 && !st.pendingCall && (
                <div class="aa-sub"><span class="aa-branch">└</span><span class="aa-sub-text">no history yet</span></div>
              )}
            </div>
          </div>
        );
      })}
    </div>
  );
}
