/**
 * NavRail — the thin primary navigation rail (level 1 of the two-level left nav).
 * The ⬡ mark doubles as the connection-status indicator (color + hover tooltip).
 * Settings is a toggle (not a content section): it reveals the SettingsPanel in
 * the secondary panel without changing the center content.
 * SecondaryPanel — the resizable / collapsible level-2 panel next to the rail.
 */
import type { ComponentChildren } from "preact";
import { useState, useEffect } from "preact/hooks";
import { serverDemoMode, sidebarWidth, sidebarCollapsed } from "../state/settings";
import { wsCatchingUp, wsConnected, wsAuthFailed, wsLastMessageAt } from "../state/ws";
import { messagesUnreadCount } from "../state/messages";
import { inboxUnreadCount, inboxView } from "../state/inbox";
import { Tooltip } from "./ui";
import { AgentBar, liveAgents, workingAgents, useAgentRoster } from "./agent-bar";
import { prefetchArtifactRoot } from "../state/artifact-listings";

const prefetchArtifactsOnIntent = () => { void prefetchArtifactRoot(); };

function relAgo(ms: number | null): string {
  if (!ms) return "—";
  const s = Math.max(0, Math.floor((Date.now() - ms) / 1000));
  if (s < 60) return `${s}s ago`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ago`;
  return `${Math.floor(m / 60)}h ago`;
}

export type NavSection = "review" | "database" | "queue" | "messages" | "artifacts";

interface RailItem { id: NavSection; label: string; icon: string }

const PRIMARY: RailItem[] = [
  { id: "review",    label: "Overview",  icon: "▦" },
  { id: "messages",  label: "Messages",  icon: "✉" },
  { id: "artifacts", label: "Artifacts", icon: "▤" },
  { id: "database",  label: "Database",  icon: "▤" },
  { id: "queue",     label: "Queue",     icon: "≡" },
];

export function NavRail({
  section,
  onSelect,
  settingsOpen,
  onToggleSettings,
}: {
  section: NavSection;
  onSelect: (s: NavSection) => void;
  settingsOpen: boolean;
  onToggleSettings: () => void;
}) {
  // tick every 6s so the "last update Xs ago" stat stays live while hovering
  const [, setTick] = useState(0);
  useEffect(() => {
    const t = window.setInterval(() => setTick((n) => n + 1), 6000);
    return () => window.clearInterval(t);
  }, []);

  // Active agents: count on the ⬡ mark, list in a popover (was a top bar).
  useAgentRoster();
  const agentCount = workingAgents.value.length;   // badge: agents working on an idea
  const liveCount = liveAgents.value.length;
  const [agentsOpen, setAgentsOpen] = useState(false);

  const demo = serverDemoMode.value;
  const wsState = wsAuthFailed.value ? "auth" : wsCatchingUp.value ? "busy" : wsConnected.value ? "on" : "off";
  const wsLabel = wsAuthFailed.value ? "auth failed" : wsCatchingUp.value ? "catching up…" : wsConnected.value ? "connected" : "reconnecting…";
  const lastStr = relAgo(wsLastMessageAt.value);
  const unreadMessages = inboxUnreadCount.value ?? messagesUnreadCount.value;
  const fmtCount = (n: number) => (n > 99 ? "99+" : String(n));

  const item = (it: RailItem) => {
    const active = section === it.id && !settingsOpen;
    const warmArtifacts = it.id === "artifacts" ? prefetchArtifactsOnIntent : undefined;
    return <div key={it.id} class="nav-rail-item">
      <button type="button" class={`nav-rail-btn${active ? " is-active" : ""}`} onPointerEnter={warmArtifacts} onPointerDown={warmArtifacts} onFocus={warmArtifacts} onClick={() => onSelect(it.id)} title={it.label} aria-label={it.label} aria-current={active ? "page" : undefined}>
        <span class="nav-rail-icon" aria-hidden="true">{it.icon}</span>
        <span class="nav-rail-label">{it.label}</span>
      </button>
      {it.id === "messages" && unreadMessages > 0 && <button class="nav-rail-unread" title={`${unreadMessages} unread replies and messages for you`} aria-label={`Open ${unreadMessages} unread replies and messages for you`} onClick={() => {
        inboxView.value = "mine"; window.dispatchEvent(new Event("the-lab:show-inbox")); onSelect("messages");
      }}>{fmtCount(unreadMessages)}</button>}
    </div>;
  };

  return (
    <nav class="nav-rail" aria-label="Primary navigation">
      {demo && <span class="nav-rail-demo" title="Read-only demo — mutations are disabled">demo</span>}
      <Tooltip
        content={
          <>
            <span class="ui-tip-title">the_lab</span>
            <span class="ui-tip-row"><span>websocket</span><b class={`ws-word ws-word--${wsState}`}>{wsLabel}</b></span>
            <span class="ui-tip-row"><span>last update</span><b>{lastStr}</b></span>
          </>
        }
        placement="bottom"
      >
        <button
          type="button"
          class={`nav-rail-mark nav-rail-mark--${wsState}${agentsOpen ? " is-open" : ""}`}
          aria-label={`Connection: ${wsLabel}; ${agentCount} agent${agentCount === 1 ? "" : "s"} working, ${liveCount} running`}
          aria-expanded={agentsOpen}
          onClick={() => setAgentsOpen(!agentsOpen)}
        >⬡{agentCount > 0 && <span class="nav-rail-agent-count">{agentCount}</span>}</button>
      </Tooltip>
      {agentsOpen && <>
        <button class="nav-agents-scrim" tabIndex={-1} aria-label="Close active agents" onClick={() => setAgentsOpen(false)} />
        <div class="nav-agents-popover" role="dialog" aria-label="Active agents"
          onKeyDown={(e) => { if (e.key === "Escape") setAgentsOpen(false); }}>
          <div class="nav-agents-title">Active work · {agentCount} working · {liveCount} running</div>
          <AgentBar vertical />
        </div>
      </>}

      <div class="nav-rail-group">{PRIMARY.map(item)}</div>
      <div class="nav-rail-spacer" />
      <div class="nav-rail-group">
        <button
          type="button"
          class={`nav-rail-btn${settingsOpen ? " is-active" : ""}`}
          onClick={onToggleSettings}
          title="Settings"
          aria-pressed={settingsOpen}
        >
          <span class="nav-rail-icon" aria-hidden="true">⚙</span>
          <span class="nav-rail-label">Settings</span>
        </button>
      </div>
    </nav>
  );
}

/**
 * SecondaryPanel — wraps the contextual level-2 content. Drag the right edge to
 * resize (persisted), or collapse it to a thin re-open tab.
 */
export function SecondaryPanel({
  label,
  children,
}: {
  label: string;
  children: ComponentChildren;
}) {
  // Mobile: a dismissible slide-over overlay (default closed) opened from a thin
  // left-edge tab. Desktop: the in-flow resizable / collapsible panel.
  const [isMobile, setIsMobile] = useState(
    () => typeof window !== "undefined" && window.matchMedia("(max-width: 760px)").matches,
  );
  const [mobileOpen, setMobileOpen] = useState(false);
  useEffect(() => {
    const open = () => setMobileOpen(true);
    const close = () => setMobileOpen(false);
    window.addEventListener("the-lab:open-monitor", open);
    window.addEventListener("the-lab:close-monitor", close);
    return () => { window.removeEventListener("the-lab:open-monitor", open); window.removeEventListener("the-lab:close-monitor", close); };
  }, []);
  useEffect(() => {
    const mq = window.matchMedia("(max-width: 760px)");
    const onChange = () => { setIsMobile(mq.matches); if (!mq.matches) setMobileOpen(false); };
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, []);

  if (isMobile) {
    if (!mobileOpen) {
      return (
        <button
          class="nav-secondary-reopen nav-secondary-reopen--mobile"
          title="Show panel"
          aria-label="Show panel"
          onClick={() => setMobileOpen(true)}
        >
          ›
        </button>
      );
    }
    return (
      <>
        <button class="nav-secondary-scrim" aria-label="Close panel" onClick={() => setMobileOpen(false)} />
        <aside class="nav-secondary nav-secondary--overlay" aria-label={label}>
          <div class="nav-secondary-inner">{children}</div>
          <button
            class="nav-secondary-collapse"
            title="Close panel"
            aria-label="Close panel"
            onClick={() => setMobileOpen(false)}
          >
            ✕
          </button>
        </aside>
      </>
    );
  }

  const collapsed = sidebarCollapsed.value;
  const width = sidebarWidth.value;

  if (collapsed) {
    return (
      <button
        class="nav-secondary-reopen"
        title="Show panel"
        aria-label="Show panel"
        onClick={() => { sidebarCollapsed.value = false; }}
      >
        ›
      </button>
    );
  }

  const startDrag = (e: PointerEvent) => {
    e.preventDefault();
    const startX = e.clientX;
    const startW = width;
    const move = (ev: PointerEvent) => {
      sidebarWidth.value = Math.max(190, Math.min(560, startW + (ev.clientX - startX)));
    };
    const up = () => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", up);
      document.body.style.cursor = "";
    };
    document.body.style.cursor = "col-resize";
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up);
  };

  return (
    <aside class="nav-secondary" style={{ width: `${width}px` }} aria-label={label}>
      <div class="nav-secondary-inner">{children}</div>
      <button
        class="nav-secondary-collapse"
        title="Hide panel"
        aria-label="Hide panel"
        onClick={() => { sidebarCollapsed.value = true; }}
      >
        ‹
      </button>
      <div class="nav-secondary-resize" onPointerDown={startDrag} title="Drag to resize" />
    </aside>
  );
}
