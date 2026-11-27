import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "preact/hooks";
import { MessageWindowCache } from "../lib/message-window-cache";
import { SearchRefresh } from "../lib/search-refresh";
import { getDashboardInbox } from "../state/api";
import { RequestInbox } from "./request-inbox";
import { inboxView, inboxFilter, inboxUnreadCount, savedConversations, savedConversationFocus, inboxQuery, inboxStatus, inboxSender, repliesUnreadOnly } from "../state/inbox";
import { dashboardSentMessageIds, messagesUnreadCount, markMessagesReadByMe, humanReadScope, applyHumanReadAction } from "../state/messages";
import { focusMessageId } from "../state/agent-activity";
import { messagesReadByMe, messagesMyNames, myName } from "../state/settings";
import { useLiveRefresh } from "../lib/hooks";
import { relativeTime } from "../lib/format";
import { humanDisplayName, isHuman } from "../lib/identity";
import { IdeaLink } from "./idea-link";
import { allIdeas } from "../state/signals";
import type { AgentEntry, DashboardInboxPage, InboxReply, InboxThread, MessageEntry } from "../lib/types";

// Small inline icons for the view tabs (same style as the chart controls).
const SV = { fill: "none", stroke: "currentColor", "stroke-width": 1.6, "stroke-linecap": "round", "stroke-linejoin": "round" } as const;
const VIEW_ICONS: Record<string, any> = {
  for_you: <><circle {...SV} cx="8" cy="8" r="2.6" /><path {...SV} d="M10.6 8v1.2a1.8 1.8 0 0 0 3.4.8A6.2 6.2 0 1 0 11.5 13" /></>,
  replies: <path {...SV} d="M6.5 4 2.5 8l4 4M2.5 8h7a4 4 0 0 1 4 4v1" />,
  mine: <><circle {...SV} cx="8" cy="5.5" r="2.7" /><path {...SV} d="M2.8 14c.8-3 2.8-4.3 5.2-4.3S12.4 11 13.2 14" /></>,
  all: <><path {...SV} d="M2.5 4.5h11v7h-6l-3 2.5v-2.5h-2Z" /></>,
  requests: <><path {...SV} d="M4 2.5h8v11H4zM6 5h4M6 8h4M6 11h2" /></>,
};
function ViewIcon({ id }: { id: string }) {
  return <svg class="inbox-view-icon" width="14" height="14" viewBox="0 0 16 16" aria-hidden="true">{VIEW_ICONS[id]}</svg>;
}

export function MessageInbox({ selectedId, agents, onSelect, onNew, onMetadata, onSelectRequest }: {
  selectedId: number | null;
  agents: AgentEntry[];
  onSelect: (thread: InboxThread) => void;
  onNew: () => void;
  onMetadata: (threads: InboxThread[]) => void;
  onSelectRequest: (message: MessageEntry) => void;
}) {
  const [rows, setRows] = useState<InboxThread[]>([]);
  const [replies, setReplies] = useState<InboxReply[]>([]);
  const unreadOnly = repliesUnreadOnly.value;
  // Replies marked read this session stay listed so they can be re-marked.
  const touched = useRef(new Set<number>());
  const [counts, setCounts] = useState<DashboardInboxPage["counts"]>({for_you: 0, mine: 0, all: 0, saved: 0, replies: 0});
  const [next, setNext] = useState<number | null>(null);
  const [total, setTotal] = useState(0);
  const query = inboxQuery.value, status = inboxStatus.value, sender = inboxSender.value;
  const typingSearch = useRef(false);
  const previousQuery = useRef(query);
  const searchRefresh = useRef(new SearchRefresh());
  const setQuery = (value: string, typing = false) => { typingSearch.current = typing; if (value && !inboxQuery.peek()) { inboxView.value = "all"; inboxFilter.value = "all"; inboxStatus.value = "all"; inboxSender.value = ""; } inboxQuery.value = value; };
  const setStatus = (value: "all" | "open" | "closed") => { inboxStatus.value = value; };
  const setSender = (value: string) => { inboxSender.value = value; };
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [editingName, setEditingName] = useState(false);
  const [nameDraft, setNameDraft] = useState("");
  const list = useRef<HTMLDivElement>(null);
  const sentinel = useRef<HTMLDivElement>(null);
  const request = useRef(0);
  const alive = useRef(true);
  const busy = useRef(false);
  const controller = useRef<AbortController | null>(null);
  const refreshPending = useRef(false);
  const nextRef = useRef<number | null>(null);
  const snapshot = useRef<Parameters<typeof getDashboardInbox>[0] | null>(null);
  const snapshotKey = useRef("");
  const firstPages = useRef(new MessageWindowCache<DashboardInboxPage>());
  const pagesLoaded = useRef(0);
  const initialLoad = useRef(true);
  const initialReadEffect = useRef(true);
  const view = inboxView.value;
  const filter = inboxFilter.value;
  const read = messagesReadByMe.value;
  const aliases = messagesMyNames.value;
  const name = myName.value;
  const saved = savedConversations.value;
  const savedFocus = savedConversationFocus.value;
  const badgeCount = inboxUnreadCount.value ?? messagesUnreadCount.value;
  snapshot.current = {
    view: view === 'requests' ? 'all' : view, unread_only: view === "replies" ? unreadOnly : filter === "unread", saved_only: filter === "saved", response_status: filter === "waiting" || filter === "answered" ? filter : "all", q: query, status, sender, aliases: aliases.split(/[,;]/).map(s => s.trim()).filter(Boolean),
    sent_ids: dashboardSentMessageIds(), read_ids: Object.keys(read).filter(id => read[id]).map(Number),
    saved_threads: saved, saved_focus: savedFocus,
  };
  // Include the implicit API identity as well as every explicit filter/read
  // input. A return to another person's inbox must never reuse these rows.
  snapshotKey.current = JSON.stringify([name, snapshot.current]);
  const load = useCallback(async (append = false, replace = false) => {
    if (inboxView.peek() === "requests") return;
    if (searchRefresh.current.isPending) return;
    if (!snapshot.current || (append && nextRef.current == null)) return;
    if (busy.current) { if (!append) refreshPending.current = true; return; }
    const token = ++request.current;
    const abort = new AbortController(); controller.current = abort;
    busy.current = true; setLoading(true); setError(null);
    const body = { ...snapshot.current, sent_ids: dashboardSentMessageIds(), ...(append ? { before_id: nextRef.current! } : {}) };
    const key = snapshotKey.current;
    try {
      const page = await getDashboardInbox(body, abort.signal);
      if (!alive.current || token !== request.current) return;
      // Read state can change while the request is running, before the reset
      // effect gets a chance to abort it. Reconcile the latest scope instead.
      if (key !== snapshotKey.current) { refreshPending.current = true; return; }
      if (!append) firstPages.current.set(key, page);
      // A refreshed first page updates loaded rows without deleting older
      // pages. Their query/identity is unchanged; filtering resets separately.
      setRows(previous => {
        const state = body;
        const readSet = new Set(state.read_ids);
        const keep = previous.filter(row => {
          if (state.view === "saved") return state.saved_threads.includes(row.id);
          if (state.view === "for_you") return (row.unread_ids ?? [row.focus.id]).some(id => !readSet.has(id));
          return true;
        });
        const merged = new Map((replace ? [] : keep).map(row => [row.id, row]));
        for (const row of page.threads) merged.set(row.id, row);
        return [...merged.values()].sort((a,b) => b.cursor_id - a.cursor_id);
      });
      if (body.view === "replies") {
        setReplies(previous => {
          const merged = new Map((replace || !append ? [] : previous).map(r => [r.id, r]));
          if (!append && !replace) for (const r of previous) merged.set(r.id, r);
          for (const r of page.replies ?? []) merged.set(r.id, r);
          return [...merged.values()].sort((a, b) => b.id - a.id);
        });
      }
      onMetadata(page.threads);
      setCounts(page.counts); inboxUnreadCount.value = page.counts.for_you;
      setTotal(page.total);
      if (append || replace || pagesLoaded.current <= 1) {
        setNext(page.next_before_id); nextRef.current = page.next_before_id;
      }
      pagesLoaded.current = append ? pagesLoaded.current + 1 : Math.max(1, pagesLoaded.current);
    } catch (e) {
      if (!abort.signal.aborted && alive.current && token === request.current) setError(e instanceof Error ? e.message : String(e));
    } finally {
      if (alive.current && token === request.current) {
        busy.current = false; setLoading(false); controller.current = null;
        if (refreshPending.current) { refreshPending.current = false; void load(); }
      }
    }
  }, []);
  useEffect(() => { alive.current = true; return () => { alive.current = false; request.current++; controller.current?.abort(); }; }, []);
  // Query and identity changes reset the cursor. Read-state updates refresh
  // counts without scrolling the list back to the top.
  useLayoutEffect(() => {
    controller.current?.abort(); refreshPending.current = false;
    request.current++; busy.current = false; nextRef.current = null; pagesLoaded.current = 0;
    const cached = firstPages.current.get(snapshotKey.current);
    setRows(cached?.threads ?? []); setReplies(cached?.replies ?? []);
    setNext(cached?.next_before_id ?? null); nextRef.current = cached?.next_before_id ?? null;
    setTotal(cached?.total ?? 0); setError(null); setLoading(false);
    if (cached) {
      pagesLoaded.current = 1;
      setCounts(cached.counts); inboxUnreadCount.value = cached.counts.for_you;
      onMetadata(cached.threads);
    }
    if (list.current) list.current.scrollTop = 0;
    // Give a newly opened Mine view a short opportunity to be changed to All
    // before starting server work that aborting a browser fetch cannot stop.
    const initialDelay = initialLoad.current && view === "mine" && !query ? 180 : 0;
    initialLoad.current = false;
    // Cached pages are immediately usable, and always revalidated. Search is
    // trailing; clearing it and later view/filter changes fetch immediately.
    const debounce = !!query && query !== previousQuery.current && typingSearch.current;
    previousQuery.current = query; typingSearch.current = false;
    setLoading(true);
    searchRefresh.current.schedule(() => { void load(false, true); }, debounce, query, initialDelay);
    return () => searchRefresh.current.cancel();
  }, [view, filter, query, status, sender, name, aliases, unreadOnly]);
  useEffect(() => { if (initialReadEffect.current) { initialReadEffect.current = false; return; } const timer = setTimeout(() => { void load(); }, 600); return () => clearTimeout(timer); }, [read, saved, savedFocus]);
  useEffect(() => {
    const refresh = () => { void load(); };
    const showPersonal = () => {
      const generation = request.current;
      setQuery(""); setStatus("all"); setSender("");
      if (list.current) list.current.scrollTop = 0;
      // A changed filter already starts a replacement request in the reset
      // effect. Only request explicitly when that effect did not run.
      setTimeout(() => { if (alive.current && request.current === generation) void load(false, true); }, 0);
    };
    window.addEventListener("the-lab:refresh-inbox", refresh);
    window.addEventListener("the-lab:show-inbox", showPersonal);
    return () => { window.removeEventListener("the-lab:refresh-inbox", refresh); window.removeEventListener("the-lab:show-inbox", showPersonal); };
  }, []);
  useLiveRefresh(["message_received", "message_claim_changed", "thread_changed"], () => load(), 60_000);
  useEffect(() => {
    const node = sentinel.current;
    if (view === "requests" || !node || loading || error || next == null) return;
    const observer = new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting)) void load(true);
    }, { root: list.current, rootMargin: "180px" });
    observer.observe(node);
    return () => observer.disconnect();
  }, [next, loading, error]);
  const labels: Record<string, string> = {for_you: "For you", replies: "Replies", mine: "My threads", all: "All threads", saved: "Saved", requests: "Requests"};
  const titles: Record<string, string> = {
    for_you: "For you: conversations with unread messages for you",
    replies: "Replies: each reply to your messages (and messages to you), to open, mark read or keep unread",
    mine: "My conversations: ones you wrote in or joined",
    all: "All conversations",
    requests: "Open questions and response checklists",
  };
  const readMap = messagesReadByMe.value;
  const isReplyRead = (r: InboxReply) => readMap[String(r.id)] ?? r.read;
  const shownReplies = replies.filter(r => !unreadOnly || !isReplyRead(r) || touched.current.has(r.id));
  return <aside class="thread-sidebar message-inbox" aria-label="Conversations">
    <div class="inbox-heading"><strong>Messages</strong><button class="ui-btn" onClick={onNew}>+ New conversation</button></div>
    <div class="inbox-views" role="tablist" aria-label="Conversation views">{(["mine", "all"] as const).map(id => <button role="tab" aria-label={labels[id]} aria-selected={view === id} title={titles[id]} class={view === id ? "is-active" : ""} onClick={() => { inboxView.value = id; }}><ViewIcon id={id} /><span class="inbox-view-label">{labels[id]}</span><span class="inbox-view-count">{counts[id]}</span></button>)}</div>
    {view !== "requests" && <div class="inbox-search"><input type="search" aria-label="Search all threads" placeholder="Search all threads…" value={query}
      onInput={e => setQuery(e.currentTarget.value, e.inputType !== "insertFromPaste" && e.inputType !== "insertFromDrop")}
      onKeyDown={e => { if (e.key === "Enter") searchRefresh.current.flush(); }} /></div>}
    <div class="inbox-shortcuts">
      {view !== "mine" && view !== "all" && <button class="ui-btn" onClick={() => { inboxView.value = "mine"; inboxFilter.value = "all"; }}>Show my threads</button>}
      <select class="inbox-show" aria-label="Show threads" value={filter} onChange={event => { inboxFilter.value = event.currentTarget.value as typeof filter; if (view !== "mine" && view !== "all") inboxView.value = "mine"; }}><option value="all">Everything</option><option value="unread">Unread for me</option><option value="waiting">Awaiting answers</option><option value="answered">Answered</option><option value="saved">Saved · {saved.length}</option></select>
      <details class="inbox-filters inbox-bulk"><summary aria-label="Read actions">⋯</summary><div><button class="ui-btn" onClick={async event => { const menu = event.currentTarget.closest('details'); try { const ids = await humanReadScope(); applyHumanReadAction(ids, true, 'All notifications marked read'); if (menu) menu.open = false; } catch { setError('Could not mark notifications read. Please retry.'); } }}>Mark all notifications read</button></div></details>
      {view !== "requests" && <details class="inbox-filters"><summary>Filters{status !== "all" || sender ? " · active" : ""}</summary><div><label>Status<select aria-label="Conversation status" value={status} onChange={e => setStatus(e.currentTarget.value as typeof status)}><option value="all">Open and closed</option><option value="open">Open</option><option value="closed">Closed</option></select></label><label>Participant<select aria-label="Conversation participant" value={sender} onChange={e => setSender(e.currentTarget.value)}><option value="">Everyone</option>{agents.map(a => <option value={a.agent_id}>{a.role || a.agent_id}</option>)}</select></label><button class="ui-btn" onClick={() => { setStatus("all"); setSender(""); inboxFilter.value = "all"; }}>Reset filters</button></div></details>}
      <button class="ui-btn inbox-identity" onClick={() => { setNameDraft(name); setEditingName(v => !v); }}>You: {name || "set your name"}</button>
    </div>
    {editingName && <form class="inbox-name-form" onSubmit={e => { e.preventDefault(); myName.value = nameDraft.trim(); setEditingName(false); }}><label>Your name<input autoFocus value={nameDraft} onInput={e => setNameDraft(e.currentTarget.value)} /></label><button class="ui-btn">Save</button></form>}
    {!name && <p class="inbox-identity-note">Set your name to include conversations from your other browsers.</p>}
    <div class="inbox-description">{view === "requests" ? "Questions awaiting a response" : view === "replies" ? <span class="inbox-replies-head">{badgeCount} unread {badgeCount === 1 ? "reply" : "replies"} for you<span class="inbox-reply-filter" role="group" aria-label="Replies shown">{([false, true] as const).map(only => <button type="button" class={`ui-btn${unreadOnly === only ? " is-active" : ""}`} aria-pressed={unreadOnly === only} onClick={() => { touched.current.clear(); repliesUnreadOnly.value = only; }}>{only ? "Unread" : "All"}</button>)}</span></span> : view === "for_you" ? `${badgeCount} unread ${badgeCount === 1 ? "reply or message" : "replies and messages"} for you` : `${query ? "Search results" : labels[view]} · ${total}${filter !== "all" ? " · filtered" : ""}`}</div>
    <div ref={list} class="inbox-list" role="tabpanel" aria-label={labels[view]}>
      {view === "requests" && <RequestInbox onSelect={onSelectRequest} />}
      {view !== "requests" && error && <div class="inbox-error" role="alert">{error}<button class="ui-btn" onClick={() => load()}>Retry</button></div>}
      {view === "replies" && shownReplies.map(r => {
        const read = isReplyRead(r);
        const who = r.from_agent ? (isHuman(r.from_agent) ? humanDisplayName(r.from_agent) : (agents.find(a => a.agent_id === r.from_agent)?.role ? `${r.from_agent} · ${agents.find(a => a.agent_id === r.from_agent)!.role}` : r.from_agent)) : (r.from_role ?? "system");
        const toggle = (e: Event) => { e.stopPropagation(); touched.current.add(r.id); markMessagesReadByMe([r.id], !read); };
        const open = () => { touched.current.add(r.id); focusMessageId.value = r.id; };
        return <div key={`r${r.id}`} role="button" tabIndex={0} class={`inbox-reply${read ? " is-read" : ""}`} onClick={open}
          onKeyDown={e => { if (e.target === e.currentTarget && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); open(); } }}>
          <span class="inbox-reply-top">
            <span class={`inbox-reply-dot${read ? "" : " is-unread"}`} aria-hidden="true" />
            <strong>{who}</strong>
            <span class="inbox-reply-thread" title={r.thread_title || `Conversation #${r.thread_id}`}>in {r.thread_title || `#${r.thread_id}`}</span>
            <time dateTime={r.created_at} title={r.created_at}>{relativeTime(r.created_at)}</time>
          </span>
          {r.question && <span class="inbox-reply-quote" title={r.question.preview}>↳ you: {r.question.preview}</span>}
          <span class="inbox-reply-text">{r.preview}</span>
          <span class="inbox-reply-actions">
            <button type="button" class="ui-btn" onClick={e => { e.stopPropagation(); open(); }} title="Open the conversation at this message">Open</button>
            <button type="button" class="ui-btn" onClick={toggle} title={read ? "Mark unread again (keep it for later)" : "Mark read"}>{read ? "◌ Keep unread" : "✓ Mark read"}</button>
          </span>
        </div>;
      })}
      {view !== "replies" && view !== "requests" && rows.map(row => {
        const participants = row.participants ?? [];
        const participantLabel = (id: string) => isHuman(id) ? humanDisplayName(id) : (agents.find(agent => agent.agent_id.replace(/^agent:/, "") === id.replace(/^agent:/, ""))?.role || id.replace(/^agent:/, ""));
        const ideaIds = (row.idea_ids ?? []).filter(id => allIdeas.value[id]);
        return <div role="button" tabIndex={0} onKeyDown={e => { if (e.target === e.currentTarget && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); onSelect(row); } }} key={row.id} class={`inbox-row${selectedId === row.id ? " is-selected" : ""}${row.unread_for_me ? " has-reply" : ""}`} onClick={() => onSelect(row)}>
          <span class="inbox-row-top"><strong title={row.title || `Conversation #${row.id}`}>{row.title || `Conversation #${row.id}`}</strong><span class="inbox-row-badges">
            {row.unread_for_me > 0 && <span class="inbox-unread-pill" aria-label={`${row.unread_for_me} unread messages for you`}>{row.unread_for_me} unread</span>}
            {row.status === "closed" && <span class="inbox-closed-pill">Closed</span>}
          </span></span>
          <span class="inbox-row-meta">
            <time dateTime={row.last_activity} title={row.last_activity}>{relativeTime(row.last_activity || row.latest.created_at)}</time>
            <span>{row.message_count} {row.message_count === 1 ? "message" : "messages"}</span>
            <span class="inbox-my-count">{row.my_message_count ?? 0} from you</span>
          </span>
          {query && row.focus.preview && <span class="inbox-row-preview">{row.focus.preview}</span>}
          {row.responses && (row.responses.waiting > 0 || row.responses.answered > 0) && <span class={`inbox-response-state${row.responses.waiting ? " is-waiting" : ""}`}>{row.responses.waiting ? `Awaiting ${row.responses.waiting} ${row.responses.waiting === 1 ? "answer" : "answers"} · ${row.responses.waiting_on.join(", ")}` : `${row.responses.answered} answered`}</span>}
          {ideaIds.length > 0 && <span class="inbox-row-ideas" aria-label="Ideas mentioned">Ideas {ideaIds.slice(0, 4).map(id => <IdeaLink key={id} id={id} />)}{ideaIds.length > 5 && <span title={`${ideaIds.length - 5} more ideas mentioned`}>…</span>}{ideaIds.length > 4 && <IdeaLink id={ideaIds[ideaIds.length - 1]} />}</span>}
          {participants.length > 0 && <span class="inbox-row-participants" title={participants.map(id => `${isHuman(id) ? "User" : "Agent"}: ${participantLabel(id)} (${id})`).join(" · ")}>
            <span>{participants.length} {participants.length === 1 ? "participant" : "participants"} · </span>
            {participants.map((id, index) => <span class={isHuman(id) ? "is-human" : "is-agent"}>{index > 0 ? ", " : ""}{participantLabel(id)}</span>)}
          </span>}
        </div>;
      })}
      {!loading && !error && view === "replies" && !shownReplies.length && <div class="inbox-empty"><strong>{query ? "No matching replies" : "You're caught up"}</strong><p>Replies to your messages and messages addressed to you appear here, one by one.</p></div>}
      {!loading && !error && view !== "replies" && view !== "requests" && !rows.length && <div class="inbox-empty"><strong>{query || status !== "all" || sender ? "No matching conversations" : view === "for_you" ? "You're caught up" : view === "saved" ? "No saved conversations" : "No conversations yet"}</strong><p>{query || status !== "all" || sender ? "Clear search or reset filters to see more conversations." : view === "for_you" ? "New replies and messages addressed to you will appear here. Reading clears unread status; Save keeps a conversation for later." : view === "saved" ? "Use “Keep for later” in a conversation to save it here." : "Try another view or start a conversation."}</p></div>}
      <div ref={sentinel} class="inbox-sentinel" style={view === "requests" ? { display: "none" } : undefined}>{loading ? "Loading…" : next != null ? <button class="ui-btn" onClick={() => load(true)}>{view === "replies" ? "Load older replies" : "Load more conversations"}</button> : (view === "replies" ? replies.length : rows.length) ? (view === "replies" ? "End of replies" : "End of conversations") : ""}</div>
    </div>
  </aside>;
}
