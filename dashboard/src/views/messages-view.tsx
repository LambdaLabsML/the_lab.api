import { memo, createPortal } from "preact/compat";
import { MessageWindowCache } from "../lib/message-window-cache";
import { threadLocation } from "../state/navigation";
import { useContext, useEffect, useLayoutEffect, useMemo, useRef, useState } from "preact/hooks";
import { SectionVisibility } from "../lib/section-visibility";
import {
  createThread,
  getMessage,
  getThreadConversation,
  getThreadContext,
  type ThreadGap,
  listAgents,
  sendMessage,
  updateThread,
  updateMessageRequest,
  getThreadState,
  updateThreadState,
} from "../state/api";
import { useLiveRefresh, useCopyToClipboard } from "../lib/hooks";
import { routePath } from "../lib/dashboard-url";
import type { AgentEntry, MessageEntry, ThreadMeta, InboxThread, ResponseChecklist, ReplyContext, ReplyGroup } from "../lib/types";
import { Badge, EmptyState, IconButton } from "../components/ui";
import { agentColor, registerAgents, agentInitials } from "../lib/colors";
import { isHuman, humanDisplayName, humanIdForName } from "../lib/identity";
import { messagesReadByMe, myName, serverDemoMode } from "../state/settings";
import { NameGate, requireName } from "../components/name-gate";
import {
  dashboardSentMessageIds,
  markMessagesReadByMe,
  humanReadScope, applyHumanReadAction, readActionNotice, undoHumanReadAction,
  registerDashboardUserMessage,
  isAddressedToMe,
  isMine,
  isSentHere,
  countsAsNew,
} from "../state/messages";
import { focusMessageId } from "../state/agent-activity";
import { MessageInbox } from "../components/message-inbox";
import { savedConversations, toggleSavedConversation, threadListWidth, threadPlaces, threadReadThrough, inboxQuery, inboxFilter, conversationAudience, conversationLayout } from "../state/inbox";
import { relativeTime } from "../lib/format";
import { RichText, stripRouting } from "../components/rich-text";
import { IdeaLink } from "../components/idea-link";
import { ExpLink } from "../components/exp-link";
import { MsgRef } from "../components/rich-text";
import { ThreadBoard } from "../components/thread-board";
import { RequestChecklist } from "../components/request-inbox";
import { RequestComposer, targetNames, type RequestMode } from "../components/request-composer";

const threadKey = (m: MessageEntry) => m.thread_id ?? m.id;
function canAnswerRequest(request: ResponseChecklist): boolean {
  const actor = humanIdForName(myName.value) ?? "user";
  const target = request.responders.includes(actor) ? actor : "user";
  return request.status === "open"
    && request.responses.some(response => response.identity === target && response.status !== "answered")
    && (!request.owner || request.owner === actor);
}
/** Grow a textarea with its content, between its CSS min and max height. */
function autoGrow(el: HTMLTextAreaElement | null) {
  if (!el) return;
  el.style.height = "auto";
  el.style.height = `${el.scrollHeight + 2}px`;
}
const timeOf = (m: MessageEntry) => Date.parse(m.created_at) || m.id;
const recipientOf = (m: MessageEntry) =>
  m.from_agent && isHuman(m.from_agent)
    ? (m.from_agent === "agent:user" ? "user" : m.from_agent)
    : m.from_agent
      ? `agent:${m.from_agent}`
      : m.from_role && m.from_role !== "user"
        ? `role:${m.from_role}`
        : null;

function Participant({ id }: { id: string }) {
  const color = agentColor(id);
  const label = isHuman(id) ? humanDisplayName(id) : id;
  return (
    <span class="thread-participant" style={{ "--participant-color": color } as Record<string, string>}>
      <span class="thread-participant-avatar" aria-hidden="true">{agentInitials(id)}</span>
      <span>{label}</span>
    </span>
  );
}

/** Copy a minimal, shareable link without the sender's inbox filters. */
function MessagePermalink({ message }: { message: MessageEntry }) {
  const { copied, error, copy } = useCopyToClipboard();
  const label = copied ? "Copied" : error ? "Copy failed — click to retry" : `Copy message link · Shift-click copies msg/${message.id}`;
  return <button
    type="button"
    class="thread-message-id"
    title={label}
    aria-label={label}
    onClick={event => {
      const path = routePath({ section: "messages", thread: threadKey(message), message: message.id });
      void copy(event.shiftKey ? `msg/${message.id}` : new URL(path, window.location.origin).href);
    }}
  >
    msg/{message.id}<span role="status">{copied ? " · Copied" : error ? " · Copy failed" : ""}</span>
  </button>;
}

function MessageReferences({ message }: { message: MessageEntry }) {
  if (!message.references?.length) return null;
  return (
    <div class="thread-message-references" aria-label="Attached references">
      {message.references.map((ref, index) => {
        if (ref.kind === "idea") return <IdeaLink key={`idea-${ref.id}-${index}`} id={ref.id} />;
        if (ref.kind === "experiment") return <ExpLink key={`exp-${ref.id}-${index}`} label={ref.id} />;
        if (ref.kind === "message") return <MsgRef key={`msg-${ref.id}-${index}`} id={ref.id} thread={ref.thread_id}>msg/{ref.id}</MsgRef>;
        if (ref.kind === "thread") return <MsgRef key={`thread-${ref.id}-${index}`} id={ref.id} thread={ref.id}>thread/{ref.id}</MsgRef>;
        const href = `/api/v1/files/${ref.path.split("/").map(encodeURIComponent).join("/")}`;
        return <a key={`resource-${ref.path}-${index}`} href={href} target="_blank" rel="noopener noreferrer">↗ {ref.path}</a>;
      })}
    </div>
  );
}

// Read flags and composer keystrokes should not reparse every message's Markdown.
// Full bodies behind a summary are parsed only when the reader expands them.
const MessageBody = memo(function MessageBody({ message }: { message: MessageEntry }) {
  const [expanded, setExpanded] = useState(false);
  const [full, setFull] = useState<MessageEntry | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const shown = full ?? message;
  const loadFull = async () => {
    if (loading || full || !message.body_truncated) return;
    setLoading(true); setError("");
    try { setFull(await getMessage(message.id)); }
    catch { setError("Could not load the full message."); }
    finally { setLoading(false); }
  };
  return <div class="thread-message-body">
    {shown.tldr ? <>
      <div class="thread-message-tldr"><RichText text={stripRouting(shown.tldr)} /></div>
      <details class="thread-message-full" onToggle={event => { setExpanded(event.currentTarget.open); if (event.currentTarget.open) void loadFull(); }}>
        <summary>Full message</summary>
        {expanded && (loading ? <p role="status">Loading message…</p> : <RichText text={stripRouting(shown.text)} />)}
      </details>
    </> : <><RichText text={stripRouting(shown.text)} />{shown.body_truncated && <button type="button" class="ui-btn thread-read-full" disabled={loading} onClick={() => loadFull()}>{loading ? "Loading message…" : "Read full message"}</button>}</>}
    {error && <p role="alert">{error} <button type="button" class="ui-btn" onClick={() => loadFull()}>Retry</button></p>}
    <MessageReferences message={shown} />
  </div>;
});

export function MessagesView() {
  const visible = useContext(SectionVisibility);
  const [agents, setAgents] = useState<AgentEntry[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [pendingFocus, setPendingFocus] = useState<number | null>(null);
  const [newThreadOpen, setNewThreadOpen] = useState(false);
  const [mobile, setMobile] = useState(() => matchMedia("(max-width: 760px)").matches);
  const composerDialog = useRef<HTMLDialogElement>(null);
  const replyLauncher = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    const media = matchMedia("(max-width: 760px)");
    const change = () => setMobile(media.matches);
    media.addEventListener("change", change);
    return () => media.removeEventListener("change", change);
  }, []);
  // Phones show the composer only when requested, retaining the draft on close.
  const [composeOpen, setComposeOpen] = useState(false);
  const [newMode, setNewMode] = useState<RequestMode>("discussion");
  const [replyMode, setReplyMode] = useState<RequestMode>("discussion");
  const [newTargets, setNewTargets] = useState("");
  const [replyTargets, setReplyTargets] = useState("");
  const [answerId, setAnswerId] = useState<number | null>(null);
  const [replyTarget, setReplyTarget] = useState<MessageEntry | null>(null);
  const [actionMessage, setActionMessage] = useState<MessageEntry | null>(null);
  const [actionBusy, setActionBusy] = useState(false);
  const [readScope, setReadScope] = useState<{thread: number; ids: number[]; identity: string} | null>(null);
  const hold = useRef<{timer: ReturnType<typeof setTimeout>; x: number; y: number} | null>(null);
  const cancelHold = () => { if (hold.current) clearTimeout(hold.current.timer); hold.current = null; };
  const beginReply = (message: MessageEntry, answer = false) => {
    setReplyTarget(message); setAnswerId(answer ? message.id : null); setActionMessage(null);
    if (answer) { setReplyMode('discussion'); setReplyTargets(''); }
    openComposer();
  };
  function openComposer() {
    const open = () => {
      if (mobile && composerDialog.current && !composerDialog.current.open) composerDialog.current.showModal();
      setComposeOpen(true);
      replyBoxRef.current?.focus({ preventScroll: true });
    };
    if (requireName(open)) open();
  }
  function closeComposer() {
    replyBoxRef.current?.blur();
    composerDialog.current?.close();
    setComposeOpen(false);
    if (mobile) replyLauncher.current?.focus({ preventScroll: true });
  }
  // Writing needs a name (name-gate.tsx asks for one first).
  const hasName = !!(myName.value || "").trim();
  const replyBoxRef = useRef<HTMLTextAreaElement>(null);
  // Message to put in the URL after a jump.
  const urlMessage = threadLocation.value.message;
  const setUrlMessage = (message: number | null) => { threadLocation.value = { ...threadLocation.value, message }; };
  const inPerspective = false;
  const selectedThread = threadLocation.value.thread;
  const setSelectedThread = (thread: number | null) => { threadLocation.value = { thread, message: thread === threadLocation.value.thread ? threadLocation.value.message : null }; };
  const [threadMessages, setThreadMessages] = useState<MessageEntry[]>([]),
    [threadTotal, setThreadTotal] = useState(0),
    [threadLoading, setThreadLoading] = useState(false),
    [threadError, setThreadError] = useState<string | null>(null);
  const [contextGaps, setContextGaps] = useState<ThreadGap[]>([]);
  const [contextBusy, setContextBusy] = useState<Record<string, boolean>>({});
  const [contextErrors, setContextErrors] = useState<Record<string, string>>({});
  const contextGeneration = useRef(0);
  const contextScrollTop = useRef<number | null>(null);
  type BranchPage = { messages: MessageEntry[]; before: number | null; after: number | null; total: number; loading: boolean; error?: string };
  const [replyGroups, setReplyGroups] = useState<Record<string, ReplyGroup>>({});
  const [replyContexts, setReplyContexts] = useState<Record<string, ReplyContext>>({});
  const [branchPages, setBranchPages] = useState<Record<string, BranchPage>>({});
  const [expandedBranches, setExpandedBranches] = useState<Set<number>>(new Set());
  const branchGeneration = useRef(0);
  const branchRequests = useRef(new Map<number, AbortController>());
  const [threadMeta, setThreadMeta] = useState<Map<number, ThreadMeta>>(new Map());
  // Inline rename of the open thread: the draft title while editing, else null.
  const [renameDraft, setRenameDraft] = useState<string | null>(null);
  // Escape unmounts the input, which can still fire blur with the old draft.
  const renameCancelled = useRef(false);
  // Phones hide the global top bars while a thread is open (more room to read).
  useEffect(() => {
    document.body.classList.toggle("thread-open", visible && (selectedThread != null || newThreadOpen));
    return () => document.body.classList.remove("thread-open");
  }, [selectedThread, newThreadOpen, visible]);
  useEffect(() => { setRenameDraft(null); setComposeOpen(false); setReplyTarget(null); setActionMessage(null); setAnswerId(null); setReplyMode("discussion"); setReplyTargets(""); }, [selectedThread]);
  useEffect(() => {
    if (threadLocation.value.message != null) focusMessageId.value = threadLocation.value.message;
  }, [selectedThread, urlMessage]);
  // Focus + select the title when editing starts (autoFocus misses dblclick).
  const renameInputRef = useRef<HTMLInputElement>(null);
  const renaming = renameDraft !== null;
  useEffect(() => {
    if (renaming) { renameInputRef.current?.focus(); renameInputRef.current?.select(); }
  }, [renaming]);
  const [newTo, setNewTo] = useState("all"),
    [newTitle, setNewTitle] = useState(""),
    [newTldr, setNewTldr] = useState(""),
    [newText, setNewText] = useState(""),
    [replyTo, setReplyTo] = useState("all"),
    [replyTldr, setReplyTldr] = useState(""),
    [replyText, setReplyText] = useState(""),
    [sending, setSending] = useState<"new" | "reply" | null>(null),
    [sendError, setSendError] = useState<string | null>(null);
  // Drafts switch with the thread: size the reply box to its draft.
  useEffect(() => { autoGrow(replyBoxRef.current); }, [replyText, selectedThread]);
  const cancelled = useRef(false),
    requestNumber = useRef(0),
    selectedThreadRef = useRef<number | null>(null),
    replyTargetThreadRef = useRef<number | null>(null);
  const sendingRef = useRef(false);
  const replyDrafts = useRef(new Map<number, string>());
  const replyTldrDrafts = useRef(new Map<number, string>());
  const messageListRef = useRef<HTMLOListElement>(null);
  const followNewestRef = useRef(true);
  const scrollSnapshot = useRef<{ thread: number; first: number; last: number; height: number; top: number } | null>(null);
  const readMap = messagesReadByMe.value;
  const demo = serverDemoMode.value;
  const readByMe = (id: number) => !!readMap[String(id)];
  const setReadByMe = (ids: number[], read: boolean) =>
    markMessagesReadByMe(ids, read);
  // Distinct colours for every agent in view (registry in lib/colors).
  registerAgents([...agents.map((a) => a.agent_id), ...threadMessages.map((m) => m.from_agent)]);
  const roles = useMemo(
    () => [...new Set(agents.map((a) => a.role).filter(Boolean))].sort(),
    [agents],
  );
  const roleByAgent = useMemo(
    () =>
      Object.fromEntries(agents.map((a) => [a.agent_id, a.role || "default"])),
    [agents],
  );
  const labelAgent = (id: string) =>
    roleByAgent[id] ? `${id} · ${roleByAgent[id]}` : id;
  const describeRecipient = (to: string) =>
    to === "all"
      ? "everyone"
      : to.startsWith("thread:")
        ? "thread members"
        : to.replace(/^agent:/, "").replace(/^role:/, "role:");
  selectedThreadRef.current = selectedThread;
  const anchorRef = useRef<number | null>(null);
  const lastFocusedMessage = useRef<number | null>(null);
  const focusSettlingUntil = useRef(0);
  const beforeRef = useRef<number | null>(null);
  const afterRef = useRef<number | null>(null);
  const [hasBefore, setHasBefore] = useState(false);
  const [hasAfter, setHasAfter] = useState(false);
  const [personalUnreadIds, setPersonalUnreadIds] = useState<Set<number>>(new Set());
  const addressedToMe = (m: MessageEntry) => m.addressed_to_me ?? (personalUnreadIds.has(m.id) || isAddressedToMe(m));
  const isRead = (m: MessageEntry) => isSentHere(m) || readByMe(m.id) || !(addressedToMe(m) || countsAsNew(m));

  const threadRequest = useRef<AbortController | null>(null);
  const currentMessages = useRef(threadMessages);
  currentMessages.current = threadMessages;
  type Window = { messages: MessageEntry[]; gaps: ThreadGap[]; total: number; before: number | null; after: number | null; groups?: Record<string, ReplyGroup>; contexts?: Record<string, ReplyContext> };
  const windows = useRef(new MessageWindowCache<Window>());
  const windowKey = (id: number) => JSON.stringify([id, conversationAudience.value, conversationLayout.value, myName.value, dashboardSentMessageIds()]);

  async function refreshAgents() {
    try {
      const agents = await listAgents();
      if (!cancelled.current) setAgents(agents);
    } catch { /* Conversation loading is independent of the agent picker. */ }
  }
  async function refresh() {
    const selected = selectedThreadRef.current;
    // Never compete with navigation or paging on a slow connection.
    if (selected != null && !threadRequest.current) {
      if (conversationLayout.peek() === "replies") {
        anchorRef.current = threadPlaces.peek()[selected] ?? currentMessages.current[0]?.id ?? null;
        await loadThread(selected);
      } else if (afterRef.current == null) await loadThread(selected, 0, true, "newer");
    }
  }
  async function loadThread(id: number, _offset = 0, append = false, direction: "older" | "newer" = "older") {
    const request = ++requestNumber.current;
    threadRequest.current?.abort();
    const controller = new AbortController();
    threadRequest.current = controller;
    setThreadLoading(true);
    setThreadError(null);
    try {
      const cursor = append ? direction === "older" ? { before_id: beforeRef.current ?? undefined } : { after_id: afterRef.current ?? currentMessages.current[currentMessages.current.length - 1]?.id }
        : anchorRef.current != null ? { around_id: anchorRef.current } : {};
      const page = await getThreadConversation(id, cursor, conversationAudience.value, dashboardSentMessageIds(), controller.signal,
        conversationLayout.peek(), Object.keys(messagesReadByMe.peek()).filter(key => messagesReadByMe.peek()[key]).map(Number));
      if (conversationLayout.peek() === 'replies' && page.reply_groups == null) {
        throw new Error('Grouped replies is unavailable on this server. Use Timeline or restart the Lab server.');
      }
      if (
        !cancelled.current &&
        request === requestNumber.current &&
        selectedThreadRef.current === id
      ) {
        setReplyGroups(previous => ({ ...previous, ...page.reply_groups }));
        setReplyContexts(previous => ({ ...previous, ...page.reply_contexts }));
        if (page.focus_parent_id && cursor.around_id != null && page.reply_groups?.[page.focus_parent_id]?.latest_id !== cursor.around_id) {
          setExpandedBranches(previous => new Set([...previous, page.focus_parent_id!]));
          void loadBranch(page.focus_parent_id, "initial", cursor.around_id);
        }
        const pageIds = new Set(page.messages.map(message => message.id));
        setContextGaps(previous => [...new Map([...previous.filter(gap => !pageIds.has(gap.after_id ?? -1) && !pageIds.has(gap.before_id ?? -1)), ...(page.gaps ?? [])].map(gap => [gapKey(gap), gap])).values()]);
        setThreadTotal(page.total);
        setThreadMeta(old => new Map(old).set(id, page));
        const keepsOlder = !append && currentMessages.current[0]?.id < page.messages[0]?.id
          && threadKey(currentMessages.current[0]) === id;
        if ((!append && !keepsOlder) || (append && direction === "older" && page.messages.length)) { beforeRef.current = page.next_before_id ?? null; setHasBefore(beforeRef.current != null); }
        if (!append || (direction === "newer" && page.messages.length)) { afterRef.current = page.next_after_id ?? null; setHasAfter(afterRef.current != null); }
        anchorRef.current = null;
        if (page.messages.length) setThreadMessages((old) =>
          [
            ...new Map(
              [...old.filter((m) => threadKey(m) === id), ...page.messages].map((m) => [
                m.id,
                m,
              ]),
            ).values(),
          ].sort((a, b) => timeOf(a) - timeOf(b)),
        );
        if (!append && replyTargetThreadRef.current !== id) {
          const newestFirst = [...page.messages].sort((a, b) => timeOf(b) - timeOf(a));
          // Follow the conversation's addressing: thread-addressed threads
          // reply to their members; older ones to the last other speaker.
          const threadAddressed = newestFirst.find((m) => m.to.startsWith("thread:"));
          const latestOther = newestFirst.find(recipientOf);
          setReplyTo(
            threadAddressed
              ? threadAddressed.to
              : latestOther ? recipientOf(latestOther)! : page.messages[0]?.to || "all",
          );
          replyTargetThreadRef.current = id;
        }
      }
    } catch (e) {
      if (!controller.signal.aborted && !cancelled.current && request === requestNumber.current && selectedThreadRef.current === id)
        setThreadError(e instanceof Error ? e.message : String(e));
    } finally {
      if (threadRequest.current === controller) threadRequest.current = null;
      if (!cancelled.current && request === requestNumber.current)
        setThreadLoading(false);
    }
  }
  async function loadBranch(parent: number, direction: "initial" | "older" | "newer" = "initial", around?: number) {
    const thread = selectedThreadRef.current, generation = branchGeneration.current;
    if (thread == null) return;
    branchRequests.current.get(parent)?.abort();
    const controller = new AbortController(); branchRequests.current.set(parent, controller);
    const previous = branchPages[parent];
    setBranchPages(pages => ({ ...pages, [parent]: { ...(pages[parent] ?? { messages: [], before: null, after: null, total: replyGroups[parent]?.total ?? 0 }), loading: true, error: undefined } }));
    const cursor = around != null ? { around_id: around } : direction === "older" ? { before_id: previous?.before ?? undefined }
      : direction === "newer" ? { after_id: previous?.after ?? previous?.messages[previous.messages.length - 1]?.id } : {};
    try {
      const page = await getThreadConversation(thread, { parent_id: parent, ...cursor }, conversationAudience.peek(), dashboardSentMessageIds(), controller.signal,
        "replies", Object.keys(messagesReadByMe.peek()).filter(key => messagesReadByMe.peek()[key]).map(Number));
      if (controller.signal.aborted || branchGeneration.current !== generation || thread !== selectedThreadRef.current) return;
      setReplyContexts(contexts => ({ ...contexts, ...page.reply_contexts }));
      setBranchPages(pages => {
        const old = pages[parent];
        return { ...pages, [parent]: { messages: [...new Map([...(direction === "initial" ? [] : old?.messages ?? []), ...page.messages].map(message => [message.id, message])).values()].sort((a,b) => a.id - b.id),
          before: direction === "newer" ? old?.before ?? null : page.next_before_id ?? null,
          after: direction === "older" ? old?.after ?? null : page.next_after_id ?? null,
          total: page.total, loading: false } };
      });
    } catch (error) {
      if (!controller.signal.aborted && generation === branchGeneration.current) setBranchPages(pages => ({ ...pages, [parent]: { ...pages[parent], loading: false, error: error instanceof Error ? error.message : String(error) } }));
    } finally { if (branchRequests.current.get(parent) === controller) branchRequests.current.delete(parent); }
  }
  function toggleBranch(parent: number) {
    followNewestRef.current = false;
    if (expandedBranches.has(parent)) {
      setExpandedBranches(previous => { const next = new Set(previous); next.delete(parent); return next; });
      setPendingFocus(null); setUrlMessage(parent); lastFocusedMessage.current = parent;
    } else {
      setExpandedBranches(previous => new Set([...previous, parent]));
      if (!branchPages[parent]?.messages.length) void loadBranch(parent, "initial", replyGroups[parent]?.unread_ids.find(id => !readByMe(id)));
    }
  }
  useEffect(() => {
    if (conversationLayout.value !== "replies") return;
    for (const parent of expandedBranches) {
      const page = branchPages[parent], summary = replyGroups[parent];
      if (page && summary && !page.loading && !page.error && page.after == null && page.total < summary.total) void loadBranch(parent, "newer");
    }
  }, [replyGroups, expandedBranches]);
  const gapKey = (gap: ThreadGap) => `${gap.after_id ?? "start"}:${gap.before_id ?? "end"}`;
  function gapContents(gap: ThreadGap) {
    const revealed = threadMessages.filter(message => (gap.after_id == null || message.id > gap.after_id) && (gap.before_id == null || message.id < gap.before_id));
    return { revealed, remaining: Math.max(0, gap.count - revealed.length) };
  }
  async function revealContext(gap: ThreadGap) {
    const id = selectedThreadRef.current;
    if (id == null) return;
    const key = gapKey(gap), generation = contextGeneration.current;
    if (contextBusy[key]) return;
    const { revealed } = gapContents(gap);
    const after = revealed.length ? Math.max(...revealed.map(message => message.id)) : gap.after_id;
    setContextBusy(previous => ({ ...previous, [key]: true }));
    setContextErrors(previous => ({ ...previous, [key]: "" }));
    try {
      const page = await getThreadContext(id, { after_id: after, before_id: gap.before_id });
      if (cancelled.current || generation !== contextGeneration.current || selectedThreadRef.current !== id) return;
      followNewestRef.current = false;
      contextScrollTop.current = messageListRef.current?.scrollTop ?? 0;
      setContextGaps(previous => previous.map(item => gapKey(item) === key ? { ...item, count: revealed.length + page.total } : item));
      setThreadMessages(previous => [...new Map([...previous, ...page.messages].map(message => [message.id, message])).values()].sort((a, b) => timeOf(a) - timeOf(b)));
    } catch (error) {
      if (generation === contextGeneration.current) setContextErrors(previous => ({ ...previous, [key]: error instanceof Error ? error.message : String(error) }));
    } finally {
      if (generation === contextGeneration.current) setContextBusy(previous => ({ ...previous, [key]: false }));
    }
  }
  function renderGap(gap: ThreadGap) {
    const { remaining } = gapContents(gap), key = gapKey(gap);
    if (!remaining || conversationAudience.value === "all") return null;
    if (gap.after_id != null && !threadMessages.some(message => message.id === gap.after_id)) return null;
    return <li key={`gap:${key}`} class="thread-context-gap" data-context-gap={key}>
      <button class="ui-btn" disabled={contextBusy[key]} onClick={() => revealContext(gap)}>{contextBusy[key] ? "Loading…" : `Show ${Math.min(3, remaining)} more`}</button>
      <span>{remaining} {remaining === 1 ? "message hidden" : "messages hidden"}</span>
      {contextErrors[key] && <span class="thread-context-error" role="alert">{contextErrors[key]}</span>}
    </li>;
  }
  const forSelectedThread = (event: { type: string; [key: string]: unknown }) => event.thread_id == null || event.thread_id === selectedThreadRef.current;
  useLiveRefresh(["message_received"], refresh, 60_000, forSelectedThread);
  useLiveRefresh(["agent_changed"], refreshAgents, 120_000);
  // Changes to older claims or thread metadata require a fresh window, but
  // ordinary message arrivals only fetch messages after the newest loaded id.
  useLiveRefresh(["thread_changed", "message_claim_changed"], () => {
    const id = selectedThreadRef.current;
    if (id != null && !threadRequest.current) { if (conversationLayout.peek() === "replies") void refresh(); else void loadThread(id); }
  }, 120_000, forSelectedThread);
  useEffect(() => {
    cancelled.current = false;
    void refreshAgents();
    return () => {
      cancelled.current = true;
      threadRequest.current?.abort();
      for (const controller of branchRequests.current.values()) controller.abort();
    };
  }, []);
  const identity = myName.value;
  useEffect(() => {
    branchGeneration.current++; for (const controller of branchRequests.current.values()) controller.abort(); branchRequests.current.clear();
    setReplyGroups({}); setReplyContexts({}); setBranchPages({}); setExpandedBranches(new Set());
    contextGeneration.current++; setContextGaps([]); setContextBusy({}); setContextErrors({}); contextScrollTop.current = null;
    threadRequest.current?.abort();
    requestNumber.current++;
    threadRequest.current = null;
    beforeRef.current = afterRef.current = null;
    setHasBefore(false); setHasAfter(false); setThreadError(null); setThreadLoading(false);
    if (selectedThread != null) {
      setReplyText(replyDrafts.current.get(selectedThread) || "");
      setReplyTldr(replyTldrDrafts.current.get(selectedThread) || "");
      replyTargetThreadRef.current = null;
      const cached = windows.current.get(windowKey(selectedThread));
      anchorRef.current ??= threadLocation.value.message;
      const anchor = anchorRef.current;
      // Grouped windows render the latest reply from the group summary too;
      // that message need not occur among the top-level thread messages.
      if (cached && (anchor == null || cached.messages.some(message => message.id === anchor)
        || Object.values(cached.groups ?? {}).some(group => group.latest?.id === anchor))) {
        setThreadMessages(cached.messages);
        setReplyGroups(cached.groups ?? {}); setReplyContexts(cached.contexts ?? {});
        currentMessages.current = cached.messages;
        setContextGaps(cached.gaps); setThreadTotal(cached.total);
        beforeRef.current = cached.before; afterRef.current = cached.after;
        setHasBefore(cached.before != null); setHasAfter(cached.after != null);
      } else {
        setThreadMessages([]); currentMessages.current = [];
        setThreadTotal(0);
      }
      // Cached content is immediately readable while the selected window is
      // revalidated. Never cache errors or replace the page with a spinner.
      void loadThread(selectedThread);
    } else { setThreadMessages([]); currentMessages.current = []; }
  }, [selectedThread, inPerspective, conversationAudience.value, conversationLayout.value, identity]);
  useEffect(() => {
    if (selectedThread == null || !threadMessages.length || threadMessages.some(message => threadKey(message) !== selectedThread)) return;
    windows.current.set(windowKey(selectedThread), {
      messages: threadMessages, gaps: contextGaps, total: threadTotal,
      before: beforeRef.current, after: afterRef.current, groups: replyGroups, contexts: replyContexts,
    });
  }, [threadMessages, contextGaps, threadTotal, replyGroups, replyContexts]);

  const focusId = focusMessageId.value;
  useLayoutEffect(() => {
    const list = messageListRef.current;
    if (!list || selectedThread == null || !threadMessages.length || threadKey(threadMessages[0]) !== selectedThread) return;
    const first = threadMessages[0].id;
    const last = threadMessages[threadMessages.length - 1].id;
    const previous = scrollSnapshot.current;
    const changedThread = previous?.thread !== selectedThread;
    if (contextScrollTop.current != null) {
      list.scrollTop = contextScrollTop.current; contextScrollTop.current = null;
    } else if (pendingFocus == null && focusId == null) {
      if (!changedThread && previous.first !== first && previous.last === last) {
        // Prepending history should keep the message being read in place.
        list.scrollTop = previous.top + list.scrollHeight - previous.height;
      } else if (changedThread || followNewestRef.current) {
        list.scrollTop = list.scrollHeight;
        followNewestRef.current = true;
      }
    } else {
      // Explicit message links take precedence over following the newest reply.
      followNewestRef.current = false;
    }
    scrollSnapshot.current = { thread: selectedThread, first, last, height: list.scrollHeight, top: list.scrollTop };
  }, [selectedThread, threadMessages, pendingFocus, focusId]);
  useEffect(() => {
    if (focusId == null) return;
    if (selectedThread != null && threadLocation.value.message === focusId) {
      // The URL already names the thread: its anchored request is sufficient.
      focusMessageId.value = null;
      lastFocusedMessage.current = focusId;
      setPendingFocus(focusId);
      return;
    }
    const focus = (message: MessageEntry) => {
      if (cancelled.current || focusMessageId.value !== focusId) return;
      focusMessageId.value = null;
      if (threadLocation.value.message !== message.id) conversationAudience.value = "all";
      setNewThreadOpen(false);
      anchorRef.current = message.id;
      lastFocusedMessage.current = message.id;
      setPendingFocus(message.id);
      const keepInUrl = () => setUrlMessage(message.id);
      window.setTimeout(keepInUrl, 0);  // after the thread switch resets it
      if (selectedThreadRef.current === threadKey(message)) {
        if (!currentMessages.current.some(item => item.id === message.id)) void loadThread(threadKey(message));
      } else setSelectedThread(threadKey(message));
    };
    const found = threadMessages.find((m) => m.id === focusId);
    if (found) focus(found);
    else
      getMessage(focusId)
        .then(focus)
        .catch((e) => { if (!cancelled.current) setError(String(e)); });
  }, [focusId]);
  useEffect(() => {
    // A cached target is already readable while revalidation is in flight.
    // Missing targets naturally wait until their message/branch arrives.
    if (pendingFocus == null || !threadMessages.length || threadKey(threadMessages[0]) !== selectedThread) return;
    const element = document.getElementById(`thread-message-${pendingFocus}`);
    if (element) {
      const fullMessage = element.querySelector<HTMLDetailsElement>("details.thread-message-full");
      if (fullMessage) fullMessage.open = true;
      focusSettlingUntil.current = Date.now() + 800;
      element.scrollIntoView({ behavior: "smooth", block: "center" });
      // Flash it so the eye finds it after the scroll (restart if repeated).
      element.classList.remove("is-flash");
      void element.offsetWidth;
      element.classList.add("is-flash");
      window.setTimeout(() => element.classList.remove("is-flash"), 2200);
      setPendingFocus(null);
    }
  }, [pendingFocus, threadMessages, branchPages, threadLoading, threadTotal, threadError]);
  // ◀ / ▶ through your own messages in the open thread, relative to what is
  // in view; at the top of what's loaded, ◀ fetches older messages first.
  const [mineCursor, setMineCursor] = useState<number | null>(null);
  const olderJump = useRef<number | null>(null); // first loaded id before an older-page fetch
  useEffect(() => { setMineCursor(null); olderJump.current = null; }, [selectedThread]);
  const mineIds = threadMessages.filter((m) => isMine(m)).map((m) => m.id);
  const hasOlder = hasBefore;
  function focusMine(id: number) {
    setMineCursor(id);
    setPendingFocus(id);
  }
  function jumpMine(dir: -1 | 1) {
    const list = messageListRef.current;
    if (!list || selectedThread == null) return;
    const box = list.getBoundingClientRect();
    const center = box.top + box.height / 2;
    const rect = (id: number) => document.getElementById(`thread-message-${id}`)?.getBoundingClientRect();
    // Step from the last one jumped to while it's still on screen (a short
    // thread can't scroll it to the middle); after scrolling away, start from
    // the middle of the view.
    const cur = mineCursor != null ? mineIds.indexOf(mineCursor) : -1;
    const curRect = cur >= 0 ? rect(mineIds[cur]) : undefined;
    const target = curRect && curRect.bottom > box.top && curRect.top < box.bottom
      ? mineIds[cur + dir]
      : dir > 0
        ? mineIds.find((id) => { const r = rect(id); return !!r && r.top > center + 4; })
        : [...mineIds].reverse().find((id) => { const r = rect(id); return !!r && r.bottom < center - 4; });
    if (target != null) focusMine(target);
    else if (dir < 0 && hasOlder && !threadLoading && threadMessages.length) {
      olderJump.current = threadMessages[0].id;
      void loadThread(selectedThread, threadMessages.length, true);
    }
  }
  useEffect(() => {
    // After an older page arrived for ◀: go to the newest of mine in it, or
    // keep paging back while there is more and none of mine yet.
    const before = olderJump.current;
    if (before == null || threadLoading || selectedThread == null) return;
    if (!threadMessages.length || threadMessages[0].id === before) return;
    const older = threadMessages.filter((m) => m.id < before && isMine(m));
    if (older.length) { olderJump.current = null; focusMine(older[older.length - 1].id); }
    else if (hasBefore) {
      olderJump.current = threadMessages[0].id;
      void loadThread(selectedThread, threadMessages.length, true);
    } else olderJump.current = null;
  }, [threadMessages, threadLoading]);
  useEffect(() => {
    if (selectedThread == null) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "[" && e.key !== "]") return;
      if (e.ctrlKey || e.metaKey || e.altKey) return;
      const t = e.target as HTMLElement | null;
      if (t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName))) return;
      e.preventDefault();
      jumpMine(e.key === "[" ? -1 : 1);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  });
  async function submit(kind: "new" | "reply") {
    const text = (kind === "new" ? newText : replyText).trim(),
      to = kind === "new" ? newTo : replyTo,
      tldr = (kind === "new" ? newTldr : replyTldr).trim() || undefined;
    if (!text || sendingRef.current || demo || inPerspective) return;
    if (!requireName(() => { void submit(kind); })) return;
    if (kind === "reply" && (threadLoading || !threadMessages.length || threadKey(threadMessages[0]) !== selectedThread)) return;
    sendingRef.current = true;
    const sentThread = selectedThread;
    setSending(kind);
    setSendError(null);
    try {
      const parent = kind === "reply" ? replyTarget : undefined;
      const title = kind === "new" ? newTitle.trim() || text.split("\n")[0].replace(/^[#*\s]+/, "").slice(0, 80) || "New conversation" : "";
      const mode = kind === "new" ? newMode : replyMode;
      const targets = targetNames(kind === "new" ? newTargets : replyTargets);
      const intent = { notify: targets, ...(mode !== "discussion" ? { request: { policy: mode, responders: targets } } : {}) };
      const sent = title
        ? (await createThread({
            title,
            text,
            tldr,
            ...intent,
            // "All agents" announces a public thread; otherwise the chosen
            // agent / role members join it.
            announce: to === "all",
            members: to.startsWith("agent:")
              ? [to.slice("agent:".length)]
              : to.startsWith("role:")
                ? agents.filter((a) => `role:${a.role}` === to).map((a) => a.agent_id)
                : [],
          })).message
        : await sendMessage(
            to,
            text,
            kind === "reply" ? { thread_id: selectedThread!, in_reply_to: parent?.id, tldr, ...intent, ...(answerId ? { answers: answerId } : {}) } : { tldr, ...intent },
          );
      if (parent) setReplyContexts(contexts => ({ ...contexts, [parent.id]: { id: parent.id, from_agent: parent.from_agent, preview: parent.tldr || parent.text.slice(0, 180) } }));
      registerDashboardUserMessage(sent);
      if (kind === "new") {
        lastFocusedMessage.current = sent.id;
        anchorRef.current = sent.id;
        setNewText("");
        setNewTitle("");
        setNewTldr("");
        setNewMode("discussion"); setNewTargets("");
        setNewThreadOpen(false);
        setSelectedThread(threadKey(sent));
      } else {
        if (sentThread != null) replyDrafts.current.delete(sentThread);
        if (sentThread != null) replyTldrDrafts.current.delete(sentThread);
        if (selectedThreadRef.current === sentThread) {
          followNewestRef.current = true;
          setReplyText("");
          setReplyTldr("");
          if (mobile) closeComposer();
          setReplyMode("discussion"); setReplyTargets(""); setReplyTarget(null); setAnswerId(null);
          if (sentThread != null) threadPlaces.value = { ...threadPlaces.value, [sentThread]: sent.id };
          if (conversationLayout.peek() === "replies") {
            anchorRef.current = sent.id; lastFocusedMessage.current = sent.id; setPendingFocus(sent.id);
            await loadThread(sentThread!);
          } else if (afterRef.current != null) {
            setThreadMessages([sent]);
            // An anchored historical window was replaced by the new reply.
            // Its old cursor cannot page backwards from this new position.
            beforeRef.current = sent.id; setHasBefore(true);
          }
          else setThreadMessages((old) => [...old, sent]);
          if (conversationLayout.peek() !== "replies") { afterRef.current = null; anchorRef.current = null; setHasAfter(false); }
        }
      }
      await refresh();
      window.dispatchEvent(new Event("the-lab:refresh-inbox"));
    } catch (e) {
      setSendError(e instanceof Error ? e.message : String(e));
    } finally {
      sendingRef.current = false;
      setSending(null);
    }
  }
  const picker = (value: string, set: (v: string) => void, label: string, threadId?: number | null) => (
    <select
      class="messages-select"
      aria-label={label}
      disabled={demo || inPerspective || !!sending}
      value={value}
      onChange={(e) => set((e.target as HTMLSelectElement).value)}
    >
      {threadId != null && <option value={`thread:${threadId}`}>Thread members</option>}
      <option value="all">All agents</option>
      {value !== "all" && value !== `thread:${threadId}` && !agents.some((a) => value === `agent:${a.agent_id}`) && !roles.some((r) => value === `role:${r}`) && (
        <option value={value}>{isHuman(value) ? humanDisplayName(value) : value}</option>
      )}
      <optgroup label="Agents">
        {agents.map((a) => (
          <option key={a.agent_id} value={`agent:${a.agent_id}`}>
            {labelAgent(a.agent_id)}
          </option>
        ))}
      </optgroup>
      {roles.length > 0 && (
        <optgroup label="Roles">
          {roles.map((r) => (
            <option key={r} value={`role:${r}`}>
              role:{r}
            </option>
          ))}
        </optgroup>
      )}
    </select>
  );
  function openInboxThread(thread: InboxThread) {
    if (conversationLayout.peek() === 'replies') setExpandedBranches(new Set());
    setThreadMeta(old => new Map(old).set(thread.id, thread));
    setPersonalUnreadIds(new Set(thread.unread_ids));
    setNewThreadOpen(false); setSendError(null);
    const target = inboxQuery.peek() || inboxFilter.peek() === 'saved' ? thread.focus.id : conversationLayout.peek() === 'replies' ? thread.latest.id : threadPlaces.peek()[thread.id] ?? thread.unread_ids[0] ?? thread.focus.id;
    anchorRef.current = target;
    lastFocusedMessage.current = target;
    setPendingFocus(target);
    if (selectedThreadRef.current === thread.id) {
      if (!currentMessages.current.some(message => message.id === target)) void loadThread(thread.id);
    }
    else setSelectedThread(thread.id);
    setUrlMessage(target);
  }
  const updateMetadata = useRef((threads: InboxThread[]) => {
    setThreadMeta(old => { const next = new Map(old); for (const thread of threads) next.set(thread.id, thread); return next; });
  }).current;
  useEffect(() => {
    const showInbox = () => { setSelectedThread(null); setNewThreadOpen(false); };
    window.addEventListener("the-lab:show-inbox", showInbox);
    return () => window.removeEventListener("the-lab:show-inbox", showInbox);
  }, []);
  useEffect(() => {
    const dialog = composerDialog.current;
    if (!dialog) return;
    if (!mobile || !composeOpen || !visible || selectedThread == null || newThreadOpen) { if (dialog.open) dialog.close(); return; }
    if (!dialog.open) dialog.showModal();
    const viewport = window.visualViewport;
    const position = () => {
      dialog.style.setProperty("--composer-keyboard", `${Math.max(0, window.innerHeight - (viewport?.height ?? window.innerHeight) - (viewport?.offsetTop ?? 0))}px`);
      dialog.style.setProperty("--composer-viewport", `${viewport?.height ?? window.innerHeight}px`);
    };
    position(); viewport?.addEventListener("resize", position); viewport?.addEventListener("scroll", position);
    return () => { viewport?.removeEventListener("resize", position); viewport?.removeEventListener("scroll", position); if (dialog.open) dialog.close(); };
  }, [mobile, composeOpen, selectedThread, newThreadOpen, visible]);
  const readIdentity = `${myName.value}:${dashboardSentMessageIds().join(",")}`;
  useEffect(() => {
    if (selectedThread == null) return;
    let active = true;
    humanReadScope(selectedThread).then(ids => { if (active) setReadScope({thread: selectedThread, ids, identity: readIdentity}); }).catch(() => { /* Loaded messages still acknowledge normally; explicit actions can retry. */ });
    return () => { active = false; };
  }, [selectedThread, readIdentity]);
  useEffect(() => {
    const close = (event: KeyboardEvent) => { if (event.key === "Escape") setActionMessage(null); };
    window.addEventListener("keydown", close);
    return () => { window.removeEventListener("keydown", close); cancelHold(); };
  }, []);
  useEffect(() => {
    if (!actionMessage) return;
    const previous = document.activeElement as HTMLElement | null;
    const menu = document.querySelector<HTMLElement>(".message-action-menu");
    menu?.querySelector<HTMLButtonElement>("button")?.focus();
    const trap = (event: KeyboardEvent) => {
      if (event.key !== "Tab" || !menu) return;
      const buttons = [...menu.querySelectorAll<HTMLButtonElement>("button:not(:disabled)")];
      const first = buttons[0], last = buttons[buttons.length - 1];
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
    };
    window.addEventListener("keydown", trap);
    return () => { window.removeEventListener("keydown", trap); if (previous?.isConnected) previous.focus({ preventScroll: true }); };
  }, [actionMessage]);
  async function readAction(message: MessageEntry, scope: "one" | "through" | "thread" | "notifications", read = true) {
    setActionBusy(true);
    try {
      const ids = scope === "one" ? [message.id] : await humanReadScope(scope === "notifications" ? undefined : threadKey(message), scope === "through" ? message.id : undefined);
      applyHumanReadAction(ids, read, scope === "notifications" ? "All notifications marked read" : scope === "thread" ? "Thread marked read" : scope === "through" ? "Earlier messages marked read" : read ? "Message marked read" : "Message kept unread");
      setActionMessage(null);
    } catch { setSendError("Could not change read state. Please retry."); }
    finally { setActionBusy(false); }
  }
  async function pinMessage(message: MessageEntry) {
    setActionBusy(true);
    try {
      const board = await getThreadState(threadKey(message));
      await updateThreadState(threadKey(message), { expected_version: board.version, category: "pin", text: (message.tldr || message.text).slice(0, 1000), status: "open", source_message_id: message.id });
      setActionMessage(null);
    } catch { setSendError("Could not pin this message. The thread may have changed; please retry."); }
    finally { setActionBusy(false); }
  }
  // Read acknowledgement is about what was visible, never the whole fetched
  // page. A short dwell avoids clearing replies while merely scrolling past.
  useEffect(() => {
    const list = messageListRef.current;
    if (!list || selectedThread == null || !visible || (mobile && composeOpen)) return;
    const timers = new Map<Element, ReturnType<typeof setTimeout>>();
    const observer = new IntersectionObserver(entries => {
      for (const entry of entries) {
        const old = timers.get(entry.target);
        if (old) clearTimeout(old);
        timers.delete(entry.target);
        if (!entry.isIntersecting || entry.intersectionRect.height < Math.min(48, entry.boundingClientRect.height)) continue;
        timers.set(entry.target, setTimeout(() => {
          timers.delete(entry.target);
          if (document.hidden || entry.target.closest("[hidden]") || !entry.target.getClientRects().length) return;
          const box = entry.target.getBoundingClientRect(), bounds = list.getBoundingClientRect();
          if (box.bottom <= bounds.top || box.top >= bounds.bottom) return;
          const id = Number((entry.target as HTMLElement).dataset.messageId);
          if (!id) return;
          threadPlaces.value = { ...threadPlaces.peek(), [selectedThread]: id };
          const scope = conversationLayout.peek() === "timeline" && threadReadThrough.peek() && readScope?.thread === selectedThread && readScope.identity === readIdentity ? [...readScope.ids, ...threadMessages.map(message => message.id)].filter(other => other <= id) : [id];
          if (scope.some(other => !messagesReadByMe.peek()[String(other)])) markMessagesReadByMe(scope);
        }, 400));
      }
    }, { root: list, threshold: [0, 0.05, 0.5, 1] });
    list.querySelectorAll("[data-message-id]").forEach(node => observer.observe(node));
    return () => { observer.disconnect(); for (const timer of timers.values()) clearTimeout(timer); };
  }, [threadMessages, branchPages, expandedBranches, selectedThread, newThreadOpen, readScope, readIdentity, mobile, composeOpen, visible]);

  const loadedById = new Map([...threadMessages, ...Object.values(branchPages).flatMap(page => page.messages), ...Object.values(replyGroups).flatMap(group => group.latest ? [group.latest] : [])].map(message => [message.id, message]));
  const contextFor = (id: number): ReplyContext | undefined => {
    const message = loadedById.get(id);
    return message ? { id, from_agent: message.from_agent, preview: (message.tldr || message.text).replace(/\s+/g, " ").slice(0, 180) } : replyContexts[id];
  };
  function renderMessage(m: MessageEntry, branchRoot?: number) {
    const parentId = m.in_reply_to ?? m.answers, parent = parentId ? contextFor(parentId) : undefined;
    const parentMine = !!parentId && (dashboardSentMessageIds().includes(parentId) || (!!myName.value && parent?.from_agent === humanIdForName(myName.value)));
    return (
                  <article
                    id={`thread-message-${m.id}`}
                    data-message-id={m.id}
                    onContextMenu={event => { if ((event.target as Element).closest("a,pre,code")) return; event.preventDefault(); setActionMessage(m); }}
                    onPointerDown={event => { if (event.pointerType === "mouse" || (event.target as Element).closest("button,a,summary,pre,code,input")) return; cancelHold(); hold.current = { x: event.clientX, y: event.clientY, timer: setTimeout(() => { setActionMessage(m); hold.current = null; }, 550) }; }}
                    onPointerMove={event => { if (hold.current && Math.hypot(event.clientX - hold.current.x, event.clientY - hold.current.y) > 10) cancelHold(); }}
                    onPointerUp={cancelHold} onPointerCancel={cancelHold}
                    key={m.id}
                    class={`thread-message${isRead(m) ? " is-read" : " is-unread"}${!inPerspective && !isSentHere(m) && addressedToMe(m) ? " is-for-me" : ""}${isMine(m) ? " is-from-user" : isHuman(m.from_agent) ? " is-from-human" : ""}`}
                  >
                    <div class="thread-message-meta">
                      <span
                        class="msg-dot"
                        style={{ background: agentColor(m.from_agent) }}
                      />
                      <Participant id={m.from_agent ?? m.from_role ?? "system"} />
                      {isMine(m) ? <span class="thread-message-kind is-you">You</span> : addressedToMe(m) ? <span class="thread-message-kind is-personal">{parentMine ? "Reply to you" : "For you"}</span> : null}
                      <span class={`thread-message-recipient${m.to.startsWith("thread:") ? " is-thread" : ""}`}><span>→</span><Participant id={describeRecipient(m.to)} /></span>
                      <time title={m.created_at}>
                        {relativeTime(m.created_at)}
                      </time>
                      {m.claim && <span class="thread-message-claim" title={m.claim.status === "completed" ? "Answer completed" : `Answer claimed until ${m.claim.expires_at ? new Date(m.claim.expires_at).toLocaleString() : "released"}`}>
                        {m.claim.status === "completed" ? "Answered" : "Claimed"} by {m.claim.owner}
                        {m.claim.result_message_id != null && <button class="ui-btn" title="Go to answer" onClick={() => { focusMessageId.value = m.claim!.result_message_id!; }}>↗</button>}
                      </span>}
                      <MessagePermalink message={m} />
                      {!inPerspective && (
                        <button
                          class={`msg-readdot${isRead(m) ? " is-read" : ""}`}
                          onClick={() => setReadByMe([m.id], !isRead(m))}
                          title="Toggle your local read state"
                        />
                      )}
                    </div>
                    {parentId && parentId !== branchRoot && <div class="thread-message-parent"><MsgRef id={parentId} thread={m.thread_id ?? undefined}><span class="thread-reply-icon" aria-hidden="true">↳</span><span class="thread-reply-source">{parent ? (isHuman(parent.from_agent) ? humanDisplayName(parent.from_agent) : parent.from_agent) : "Earlier message"}</span>{parent?.preview && <span class="thread-reply-excerpt">{parent.preview}</span>}</MsgRef></div>}
                    <MessageBody message={m} />
                    <div class="thread-message-actions"><button class="ui-btn" onClick={() => beginReply(m)}>Reply</button><button class="ui-btn" aria-label={`Actions for msg/${m.id}`} onClick={() => setActionMessage(m)}>⋯</button></div>
                    {m.request && <div class="thread-request"><RequestChecklist request={m.request} />
                      {canAnswerRequest(m.request) && <button class="ui-btn" disabled={demo || !hasName} onClick={() => beginReply(m, true)}>Answer this request</button>}
                      {m.request.status === "open" && isMine(m) && <button class="ui-btn" disabled={demo} onClick={async () => { try { await updateMessageRequest(m.id, "withdrawn"); await loadThread(threadKey(m)); } catch { setSendError("Could not withdraw this request."); } }}>Withdraw</button>}
                    </div>}
                  </article>
    );
  }

  const replyComposer = selectedThread == null ? null : (
              <form
                class={`thread-compose thread-compose-reply compose-card${!mobile && !composeOpen && !replyText.trim() && !replyTldr.trim() ? " is-collapsed" : ""}`}
                onFocusCapture={() => setComposeOpen(true)}
                onBlurCapture={(e) => {
                  // Collapse again when focus leaves the (empty) form.
                  const form = e.currentTarget as HTMLFormElement;
                  window.setTimeout(() => { if (!mobile && !form.contains(document.activeElement)) setComposeOpen(false); }, 120);
                }}
                onSubmit={(e) => {
                  e.preventDefault();
                  submit("reply");
                }}
              >
                {replyTarget && <div class="compose-reply-context"><span>{answerId ? "Answering" : "Replying to"} {isHuman(replyTarget.from_agent) ? humanDisplayName(replyTarget.from_agent) : replyTarget.from_agent} · msg/{replyTarget.id}<q>{replyTarget.tldr || replyTarget.text.slice(0, 180)}</q></span><button type="button" class="ui-btn" aria-label="Cancel targeted reply" onClick={() => { setReplyTarget(null); setAnswerId(null); }}>×</button></div>}
                <details class="compose-options" open={replyMode !== "discussion"}><summary>Options{replyMode !== "discussion" ? " · response requested" : ""}</summary>
                <div class="compose-meta">
                  <label class="compose-field" title="Recipient"><span>To</span>{picker(replyTo, setReplyTo, "Reply recipient", selectedThread)}</label>
                  <input
                    class="thread-compose-tldr compose-tldr"
                    disabled={demo || inPerspective || !!sending}
                    readOnly={!hasName}
                    value={replyTldr}
                    maxLength={500}
                    onInput={(e) => {
                      const text = (e.target as HTMLInputElement).value;
                      if (selectedThread != null) replyTldrDrafts.current.set(selectedThread, text);
                      setReplyTldr(text);
                    }}
                    placeholder="TL;DR (optional)"
                  />
                </div>
                <RequestComposer mode={replyMode} setMode={setReplyMode} targets={replyTargets} setTargets={setReplyTargets} to={replyTo} text={replyText} agents={agents} members={threadMeta.get(selectedThread)?.members} disabled={demo || !!sending} />
                </details>
                <textarea
                  ref={replyBoxRef}
                  class="compose-text"
                  rows={2}
                  disabled={demo || inPerspective || !!sending}
                  readOnly={!hasName}
                  onFocus={(e) => { if (!requireName(() => replyBoxRef.current?.focus())) (e.target as HTMLTextAreaElement).blur(); }}
                  onKeyDown={(e) => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); void submit("reply"); } }}
                  value={replyText}
                  onInput={(e) => {
                    const el = e.target as HTMLTextAreaElement;
                    if (selectedThread != null) replyDrafts.current.set(selectedThread, el.value);
                    setReplyText(el.value);
                    autoGrow(el);
                  }}
                  placeholder={
                    demo
                      ? "Messaging is disabled in demo mode"
                      : hasName ? "Reply in this thread…" : "Choose your name to write…"
                  }
                />
                <div class="compose-foot">
                  <label class="compose-request-toggle"><input type="checkbox" checked={replyMode !== "discussion"} onChange={event => setReplyMode(event.currentTarget.checked ? "single" : "discussion")} />Ask for an answer</label>
                  <button
                    class="ui-btn compose-send"
                    disabled={
                      demo ||
                      inPerspective ||
                      threadLoading ||
                      !threadMessages.length ||
                      !replyText.trim() ||
                      !!sending
                    }
                  >
                    {sending === "reply" ? "Sending…" : "Send"}
                  </button>
                </div>
              </form>
  );

  return (
    <div id="messages-container" class={`message-threads${selectedThread != null || newThreadOpen ? " has-selection" : ""}`}>
      <NameGate />
      {readActionNotice.value && <div class="message-read-notice" role="status"><span>{readActionNotice.value.label}</span><button class="ui-btn" onClick={undoHumanReadAction}>Undo</button><button class="ui-btn" aria-label="Dismiss read action" onClick={() => { readActionNotice.value = null; }}>×</button></div>}
      {actionMessage && createPortal(<div class="message-action-layer" onClick={() => { if (!actionBusy) setActionMessage(null); }}><section class="message-action-menu" role="dialog" aria-modal="true" aria-label={`Actions for msg/${actionMessage.id}`} onClick={event => event.stopPropagation()}><strong>msg/{actionMessage.id}</strong>
        <button disabled={actionBusy} onClick={() => beginReply(actionMessage)}>Reply</button>
        {actionMessage.request && canAnswerRequest(actionMessage.request) && <button disabled={actionBusy} onClick={() => beginReply(actionMessage, true)}>Answer this request</button>}
        <button disabled={actionBusy} onClick={() => readAction(actionMessage, "one", !readByMe(actionMessage.id))}>{readByMe(actionMessage.id) ? "Keep message unread" : "Mark message read"}</button>
        <button disabled={actionBusy} onClick={() => readAction(actionMessage, "through")}>Mark read through this message</button>
        <button disabled={actionBusy} onClick={() => readAction(actionMessage, "thread")}>Mark entire thread read</button>
        <button disabled={actionBusy} onClick={() => readAction(actionMessage, "notifications")}>Mark all notifications read</button>
        <button disabled={actionBusy || demo} onClick={() => pinMessage(actionMessage)}>Pin in thread</button>
        <button disabled={actionBusy} onClick={() => { toggleSavedConversation(threadKey(actionMessage), actionMessage.id); setActionMessage(null); }}>Save thread at this message</button>
        <button disabled={actionBusy} onClick={() => setActionMessage(null)}>Cancel</button>
      </section></div>, document.body)}
      <div class="thread-layout" style={{ "--thread-list-width": `${threadListWidth.value}%` }}>
        <MessageInbox selectedId={selectedThread} agents={agents} onSelect={openInboxThread}
          onSelectRequest={message => {
            const thread = threadKey(message);
            anchorRef.current = message.id; lastFocusedMessage.current = message.id; setPendingFocus(message.id);
            setNewThreadOpen(false);
            if (selectedThreadRef.current === thread) void loadThread(thread);
            else setSelectedThread(thread);
            setUrlMessage(message.id);
          }}
          onMetadata={updateMetadata} onNew={() => {
            const open = () => { setSendError(null); setSelectedThread(null); setNewThreadOpen(true); };
            if (requireName(open)) open();
          }} />
        <div class="thread-list-resize" role="separator" aria-label="Resize conversation list" aria-orientation="vertical" aria-valuemin={20} aria-valuemax={65} aria-valuenow={Math.round(threadListWidth.value)} tabIndex={0}
          onKeyDown={e => {
            if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
              e.preventDefault();
              threadListWidth.value = Math.max(20, Math.min(65, threadListWidth.value + (e.key === "ArrowRight" ? 2 : -2)));
            }
          }}
          onPointerDown={e => {
            if (e.button !== 0) return;
            e.preventDefault();
            e.currentTarget.setPointerCapture(e.pointerId);
          }}
          onPointerMove={e => {
            if (!e.currentTarget.hasPointerCapture(e.pointerId)) return;
            const bounds = e.currentTarget.parentElement!.getBoundingClientRect();
            threadListWidth.value = Math.max(20, Math.min(65, (e.clientX - bounds.left) / bounds.width * 100));
          }}
          onPointerUp={e => { if (e.currentTarget.hasPointerCapture(e.pointerId)) e.currentTarget.releasePointerCapture(e.pointerId); }} />
        <section class="thread-detail">
          {newThreadOpen ? (
            <div class="thread-new-panel">
              <div class="thread-detail-head">
                <button class="thread-back" type="button" onClick={() => setNewThreadOpen(false)} aria-label="Back to conversations">←</button>
                <span>New thread</span>
              </div>
              <form class="thread-new-form compose-card" onSubmit={(e) => { e.preventDefault(); submit("new"); }}>
                <div class="compose-meta">
                  <label class="compose-field" title="Recipient"><span>To</span>{picker(newTo, setNewTo, "New thread recipient")}</label>
                  <input class="thread-compose-tldr compose-title" disabled={demo || inPerspective || !!sending} readOnly={!hasName} value={newTitle} maxLength={200} onInput={(e) => setNewTitle((e.target as HTMLInputElement).value)} placeholder="Thread title (optional)" />
                </div>
                <details class="compose-options" open={newMode !== "discussion"}><summary>Options{newMode !== "discussion" ? " · response requested" : ""}</summary>
                <RequestComposer mode={newMode} setMode={setNewMode} targets={newTargets} setTargets={setNewTargets} to={newTo} text={newText} agents={agents} disabled={demo || !!sending} />
                <input class="thread-compose-tldr compose-tldr" disabled={demo || inPerspective || !!sending} readOnly={!hasName} value={newTldr} maxLength={500} onInput={(e) => setNewTldr((e.target as HTMLInputElement).value)} placeholder="TL;DR (optional)" />
                </details>
                <textarea class="compose-text compose-text--tall" autoFocus={hasName} rows={8} disabled={demo || inPerspective || !!sending} readOnly={!hasName}
                  onFocus={(e) => { if (!requireName(() => (e.target as HTMLTextAreaElement).focus())) (e.target as HTMLTextAreaElement).blur(); }}
                  onKeyDown={(e) => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); void submit("new"); } }}
                  value={newText} onInput={(e) => setNewText((e.target as HTMLTextAreaElement).value)}
                  placeholder={demo ? "Messaging is disabled in demo mode" : hasName ? "Write to agents…" : "Choose your name to write…"} />
                {sendError && <div class="agents-error">{sendError}</div>}
                <div class="compose-foot">
                  <label class="compose-request-toggle"><input type="checkbox" checked={newMode !== "discussion"} onChange={event => setNewMode(event.currentTarget.checked ? "single" : "discussion")} />Ask for an answer</label>
                  <button type="button" class="ui-btn" onClick={() => setNewThreadOpen(false)}>Cancel</button>
                  <button class="ui-btn compose-send" disabled={demo || inPerspective || !newText.trim() || !!sending}>{sending === "new" ? "Sending…" : "Send"}</button>
                </div>
              </form>
            </div>
          ) : selectedThread == null ? (
            <EmptyState
              icon="✉"
              title="Select a thread"
              body="Choose a conversation to read and reply."
            />
          ) : (
            <>
              <div class="thread-detail-head">
                <button class="thread-back" type="button"
                  onClick={() => setSelectedThread(null)}
                  aria-label="Back to conversations" title="Back to conversations">←</button>
                <div class="thread-heading-copy">
                {renameDraft !== null ? (
                  <input
                    class="thread-rename-input"
                    ref={renameInputRef}
                    maxLength={200}
                    value={renameDraft}
                    aria-label="Thread title"
                    onInput={(e) => setRenameDraft((e.target as HTMLInputElement).value)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter") (e.target as HTMLInputElement).blur();
                      if (e.key === "Escape") { renameCancelled.current = true; setRenameDraft(null); }
                    }}
                    onBlur={async () => {
                      const title = renameDraft?.trim() ?? "";
                      const cancelled = renameCancelled.current;
                      renameCancelled.current = false;
                      setRenameDraft(null);
                      if (cancelled || !title || title === threadMeta.get(selectedThread)?.title) return;
                      try {
                        await updateThread(selectedThread, { title });
                        await refresh();
                      } catch (e) {
                        setSendError(e instanceof Error ? e.message : String(e));
                      }
                    }}
                  />
                ) : (
                  <span
                    class="thread-detail-title"
                    onDblClick={() => {
                      const meta = threadMeta.get(selectedThread);
                      if (meta && !inPerspective && !demo) setRenameDraft(meta.title ?? "");
                    }}
                  >
                    {threadMeta.get(selectedThread)?.title ?? `Thread #${selectedThread}`}
                  </span>
                )}

                  <div class="thread-heading-meta"><span>{threadMeta.get(selectedThread)?.message_count ?? threadTotal} messages</span><span>{threadMeta.get(selectedThread)?.member_count ?? 0} participants</span>{threadMeta.get(selectedThread)?.status === "closed" && <span class="inbox-closed-pill">Closed</span>}</div>
                </div>

                {/* icon-only on phones (see messages.scss) */}
                <div class="thread-header-actions">
                <button type="button" title={savedConversations.value.includes(selectedThread) ? "Saved — click to remove" : "Keep for later"} class={`ui-btn thread-save${savedConversations.value.includes(selectedThread) ? " is-saved" : ""}`} aria-pressed={savedConversations.value.includes(selectedThread)} onClick={() => toggleSavedConversation(selectedThread, lastFocusedMessage.current ?? threadMessages[threadMessages.length - 1]?.id)}><span class="thread-save-icon" aria-hidden="true">{savedConversations.value.includes(selectedThread) ? "★" : "☆"}</span><span class="thread-save-text">{savedConversations.value.includes(selectedThread) ? "Saved · Remove" : "Keep for later"}</span></button>
                <details class="thread-options"><summary title="Options"><span class="thread-options-icon" aria-hidden="true">⋯</span><span class="thread-options-text">Options</span></summary><div>
                {!demo && <button class="ui-btn" onClick={() => setRenameDraft(threadMeta.get(selectedThread)?.title ?? "")}>Rename conversation</button>}
                {(mineIds.length > 0 || hasOlder) && !inPerspective && (
                  <span class="thread-mine-nav" title="Jump between your own messages in this thread (keys [ and ])">
                    <button type="button" onClick={() => jumpMine(-1)} aria-label="Previous message of mine"
                      disabled={threadLoading && olderJump.current != null}>◀</button>
                    <span>
                      {mineCursor != null && mineIds.includes(mineCursor)
                        ? `${mineIds.indexOf(mineCursor) + 1}/${mineIds.length}${hasOlder ? "+" : ""}`
                        : `${mineIds.length}${hasOlder ? "+" : ""}`} mine
                    </span>
                    <button type="button" onClick={() => jumpMine(1)} aria-label="Next message of mine"
                      disabled={mineIds.length === 0}>▶</button>
                  </span>
                )}
                {threadMeta.get(selectedThread) && !inPerspective && !demo && (
                  <IconButton
                    onClick={async () => {
                      const meta = threadMeta.get(selectedThread)!;
                      try {
                        await updateThread(selectedThread, {
                          status: meta.status === "closed" ? "open" : "closed",
                        });
                        await refresh();
                      } catch (e) {
                        setSendError(e instanceof Error ? e.message : String(e));
                      }
                    }}
                    title={threadMeta.get(selectedThread)!.status === "closed" ? "Reopen this thread" : "Close this thread (posts a closing message)"}
                  >
                    {threadMeta.get(selectedThread)!.status === "closed" ? "Reopen" : "Close"}
                  </IconButton>
                )}
                {!inPerspective && (
                  <IconButton
                    onClick={() => { const message = threadMessages[0]; if (message) void readAction(message, "thread"); }}
                    title="Mark entire thread read"
                  >
                    Mark entire thread read
                  </IconButton>
                )}
                <label class="thread-read-preference"><input type="checkbox" checked={threadReadThrough.value} onChange={event => { threadReadThrough.value = event.currentTarget.checked; }} />Reading marks earlier messages read</label>
                </div></details>
                </div>
              </div>
              <div class="thread-context-strip">
              <ThreadBoard key={selectedThread} threadId={selectedThread} sourceId={threadMessages.find(message => message.id === lastFocusedMessage.current)?.id} disabled={demo || inPerspective} />
              {(threadMeta.get(selectedThread)?.summary || threadMeta.get(selectedThread)?.conclusion) && (
                // Collapsed by default (summaries get long); the header shows
                // what is inside plus the start of the text.
                <details class="thread-summary" key={`summary-${selectedThread}`}>
                  <summary>
                    <strong>{[threadMeta.get(selectedThread)!.summary && "Summary", threadMeta.get(selectedThread)!.conclusion && "Conclusion"].filter(Boolean).join(" · ")}</strong>
                    <span class="thread-summary-preview">
                      {stripRouting(threadMeta.get(selectedThread)!.conclusion || threadMeta.get(selectedThread)!.summary || "").replace(/\s+/g, " ").slice(0, 160)}
                    </span>
                  </summary>
                  {threadMeta.get(selectedThread)!.summary && <div class="thread-summary-part"><strong>Summary</strong><RichText text={threadMeta.get(selectedThread)!.summary!} /></div>}
                  {threadMeta.get(selectedThread)!.conclusion && <div class="thread-summary-part"><strong>Conclusion</strong><RichText text={threadMeta.get(selectedThread)!.conclusion!} /></div>}
                </details>
              )}
              <div class="thread-audience" role="group" aria-label="Messages shown">{([["all", "All"], ["me", "Me + replies"], ["users", "Users + replies"]] as const).map(([mode, label]) => <button class={`ui-btn${conversationAudience.value === mode ? " is-active" : ""}`} aria-pressed={conversationAudience.value === mode} onClick={() => {
                anchorRef.current = null; lastFocusedMessage.current = null; setPendingFocus(null);
                conversationAudience.value = mode;
              }}>{label}</button>)}</div>
              <div class="thread-layout-choice"><button type="button" class={`ui-btn${conversationLayout.value === "replies" ? " is-active" : ""}`} aria-pressed={conversationLayout.value === "replies"} title="Group replies under their original message" onClick={() => {
                const list = messageListRef.current, bounds = list?.getBoundingClientRect();
                const center = bounds ? (bounds.top + bounds.bottom) / 2 : 0;
                const shown = list ? [...list.querySelectorAll<HTMLElement>('[data-message-id]')].filter(element => { const box = element.getBoundingClientRect(); return bounds && box.bottom > bounds.top && box.top < bounds.bottom; }) : [];
                const closest = shown.sort((left, right) => Math.abs((left.getBoundingClientRect().top + left.getBoundingClientRect().bottom) / 2 - center) - Math.abs((right.getBoundingClientRect().top + right.getBoundingClientRect().bottom) / 2 - center))[0];
                const explicit = pendingFocus ?? (Date.now() < focusSettlingUntil.current ? lastFocusedMessage.current : null);
                const place = explicit ?? (closest ? Number(closest.dataset.messageId) : lastFocusedMessage.current ?? threadLocation.value.message);
                anchorRef.current = place ?? null; setPendingFocus(place ?? null);
                conversationLayout.value = conversationLayout.value === "replies" ? "timeline" : "replies";
              }}>Group replies</button></div>
              {conversationLayout.value === "replies" ? <div class="thread-read-hint">Earlier replies stay unread until opened.</div> : threadReadThrough.value && <div class="thread-read-hint">Reading marks earlier messages in this thread read · change in ⋯</div>}
              </div>
              {threadError && <div class="agents-error">{threadError}</div>}
              {sendError && <div class="agents-error">{sendError}</div>}
              {hasBefore && (
                <button
                  class="thread-load-more"
                  disabled={threadLoading}
                  onClick={() =>
                    loadThread(selectedThread, threadMessages.length, true)
                  }
                >
                  {threadLoading
                    ? "Loading…"
                    : "Load earlier messages"}
                </button>
              )}
              <ol
                class="thread-message-list"
                ref={messageListRef}
                onScroll={() => {
                  const list = messageListRef.current;
                  if (!list) return;
                  followNewestRef.current = list.scrollHeight - list.scrollTop - list.clientHeight < 48;
                  if (scrollSnapshot.current) {
                    scrollSnapshot.current.top = list.scrollTop;
                    scrollSnapshot.current.height = list.scrollHeight;
                  }
                }}
                onLoadCapture={() => {
                  const list = messageListRef.current;
                  if (list && followNewestRef.current) list.scrollTop = list.scrollHeight;
                }}
              >
                {!threadLoading && !threadMessages.length && <li class="thread-audience-empty">No messages in this view. Try All to see the full conversation.</li>}
                {threadMessages.map(m => {
                  const summary = replyGroups[m.id], expanded = expandedBranches.has(m.id), page = branchPages[m.id];
                  const unread = summary?.unread_ids.filter(id => !readByMe(id)).length ?? 0;
                  return <li key={m.id} class={`thread-entry${conversationLayout.value === "replies" ? " is-grouped" : ""}`}>
                    <ol class="thread-entry-messages">{contextGaps.filter(gap => gap.before_id === m.id).map(renderGap)}<li>{renderMessage(m)}</li></ol>
                    {conversationLayout.value === "replies" && summary && summary.total > 0 && <>
                      <button type="button" class={`thread-group-toggle${unread ? " has-unread" : ""}`} aria-expanded={expanded} aria-controls={`replies-${m.id}`} aria-label={expanded ? "Collapse replies" : "Show replies"} onClick={() => toggleBranch(m.id)}><span aria-hidden="true">{expanded ? "▾" : "▸"}</span><strong>{summary.total} {summary.total === 1 ? "reply" : "replies"}</strong>{unread > 0 && <span class="thread-group-unread">{unread} unread for you</span>}<span class="thread-group-people">{summary.participants.slice(0, 3).map(id => isHuman(id) ? humanDisplayName(id) : id).join(", ")}{summary.participants.length > 3 ? ` +${summary.participants.length - 3}` : ""}</span></button>
                      {expanded && <section class="thread-subthread" id={`replies-${m.id}`} aria-label={`Replies to msg/${m.id}`}>
                        {page?.before != null && <button class="thread-load-more" disabled={page.loading} onClick={() => loadBranch(m.id, "older")}>Load earlier replies</button>}
                        {page?.error && <p class="inbox-error" role="alert">{page.error}<button class="ui-btn" onClick={() => loadBranch(m.id)}>Retry replies</button></p>}
                        <ol class="thread-entry-messages">{page?.messages.map(reply => <li key={reply.id}>{renderMessage(reply, m.id)}</li>)}</ol>
                        {page?.loading && <p class="thread-branch-loading" role="status">Loading replies…</p>}
                        {page?.after != null && <button class="thread-load-more" disabled={page.loading} onClick={() => loadBranch(m.id, "newer")}>Load newer replies</button>}
                      </section>}
                      {summary.latest && (!expanded || !page?.messages.some(message => message.id === summary.latest!.id)) && <section class="thread-latest-reply" aria-label="Latest reply"><span class="thread-latest-caption">Latest reply</span>{renderMessage(summary.latest)}</section>}
                    </>}
                  </li>;
                })}
                {contextGaps.filter(gap => gap.before_id == null).map(renderGap)}
              </ol>
              {hasAfter && <button class="thread-load-more" disabled={threadLoading} onClick={() => loadThread(selectedThread, 0, true, "newer")}>{threadLoading ? "Loading…" : "Load newer messages"}</button>}
              {threadLoading && !threadMessages.length && (
                <div class="thread-loading">Loading thread…</div>
              )}
              {mobile ? <>
                <button ref={replyLauncher} type="button" class={`thread-reply-launcher${replyText.trim() || replyTldr.trim() ? " has-draft" : ""}`} aria-haspopup="dialog" aria-controls="thread-reply-sheet" disabled={demo || !!sending} onClick={openComposer}><span aria-hidden="true">↩</span>{replyText.trim() || replyTldr.trim() ? "Continue draft" : "Reply"}</button>
                <dialog ref={composerDialog} id="thread-reply-sheet" class="thread-composer-dialog" aria-labelledby="thread-reply-sheet-title"
                  onCancel={event => { if (sending) event.preventDefault(); else setComposeOpen(false); }}
                  onClose={event => { if (!event.currentTarget.open) setComposeOpen(false); }}
                  onClick={event => { const rect = event.currentTarget.getBoundingClientRect(); if (!sending && event.target === event.currentTarget && event.clientY < rect.top) closeComposer(); }}>
                  <div class="thread-composer-sheet-head"><strong id="thread-reply-sheet-title">{answerId ? "Answer request" : replyTarget ? "Reply to message" : "Reply in thread"}</strong><button type="button" class="ui-btn" aria-label="Close reply, keep draft" disabled={!!sending} onClick={closeComposer}>×</button></div>
                  {replyComposer}
                </dialog>
              </> : <div class="thread-desktop-composer">{replyComposer}</div>}
            </>
          )}
        </section>
      </div>
    </div>
  );
}
