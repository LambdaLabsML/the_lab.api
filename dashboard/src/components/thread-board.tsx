import { useEffect, useState } from "preact/hooks";
import { getThreadState, updateThreadState } from "../state/api";
import type { ThreadState, ThreadStateEntry } from "../lib/types";
import { useLiveRefresh } from "../lib/hooks";
import { myName } from "../state/settings";
import { RichText, MsgRef } from "./rich-text";
import { relativeTime } from "../lib/format";

type Draft = Omit<ThreadStateEntry, "id" | "updated_at" | "updated_by"> & { entry_id?: string };
const empty = (): Draft => ({ category: "item", text: "", status: "open" });

export function ThreadBoard({ threadId, sourceId, disabled }: { threadId: number; sourceId?: number; disabled: boolean }) {
  const [board, setBoard] = useState<ThreadState | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [history, setHistory] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [version, setVersion] = useState(0);
  useEffect(() => {
    let active = true;
    getThreadState(threadId, history).then(value => { if (active) { setBoard(value); if (!draft) setVersion(value.version); } }).catch(() => { if (active) setError("Thread state could not be loaded."); });
    return () => { active = false; };
  }, [threadId, history]);
  const refresh = async () => {
    try { const value = await getThreadState(threadId, history); setBoard(value); if (!draft) setVersion(value.version); }
    catch { setError("Thread state could not be refreshed."); }
  };
  useLiveRefresh(["thread_changed"], refresh, 60_000);
  const edit = (entry?: ThreadStateEntry) => {
    if (!board) return;
    setVersion(board.version); setError(""); setExpanded(true);
    if (entry) { const { id, updated_at, updated_by, ...values } = entry; setDraft({ ...values, entry_id: id }); }
    else setDraft({ ...empty(), source_message_id: sourceId });
  };
  const save = async (event: Event) => {
    event.preventDefault();
    if (!draft || busy) return;
    setBusy(true); setError("");
    try {
      const value = await updateThreadState(threadId, { ...draft, owner: draft.owner?.trim() || undefined, ref: draft.ref?.trim() || undefined, expected_version: version });
      setBoard(value); setVersion(value.version); setDraft(null);
    } catch {
      setError("Could not save. The board may have changed; review the current entries, then retry with the latest version. Your draft is preserved.");
      await refresh();
    } finally { setBusy(false); }
  };
  const visible = board?.entries.filter(entry => entry.status === "open") ?? [];
  const counts = ([['decision', 'decision'], ['item', 'open item'], ['pin', 'pin']] as const).flatMap(([category, label]) => {
    const count = visible.filter(entry => entry.category === category).length;
    return count ? [`${count} ${label}${count === 1 ? '' : 's'}`] : [];
  });
  return <details class={`thread-board${visible.length ? ' has-entries' : ''}`} open={expanded} onToggle={event => setExpanded(event.currentTarget.open)}>
    <summary><strong>Current state</strong><span>{counts.join(' · ') || "Decisions, open items, and pins"}</span></summary>
    {error && <p role="alert" class="inbox-error">{error}</p>}
    {board && <div class="thread-board-content">
      {(["decision", "item", "pin"] as const).map(category => <section key={category}>
        <h4>{category === "decision" ? "Decisions" : category === "item" ? "Open items" : "Pins"}</h4>
        {visible.filter(entry => entry.category === category).map(entry => <div class="thread-board-entry" key={entry.id}>
          <RichText text={entry.text} />
          <div class="thread-board-entry-meta">{entry.owner && <span>{entry.owner}</span>}{entry.ref && <RichText text={entry.ref} />}{entry.source_message_id && <MsgRef id={entry.source_message_id} thread={threadId}>msg/{entry.source_message_id}</MsgRef>}<time title={`${entry.updated_by} · ${entry.updated_at}`}>{relativeTime(entry.updated_at)}</time>
            {!disabled && <button class="ui-btn" onClick={() => edit(entry)}>Edit</button>}
          </div>
        </div>)}
        {!visible.some(entry => entry.category === category) && <p class="muted">None yet</p>}
      </section>)}
      <div class="thread-board-tools">{!disabled && <button class="ui-btn" disabled={!myName.value} onClick={() => edit()}>+ Add entry</button>}<button class="ui-btn" aria-pressed={history} onClick={() => setHistory(value => !value)}>{history ? "Hide history" : "History"}</button></div>
      {history && <div class="thread-board-history">{[...(board.history ?? [])].reverse().map(change => <div key={change.version}><span>v{change.version} · {change.entry.updated_by} · {change.entry.status}</span><RichText text={change.entry.text} /></div>)}{!board.history?.length && <p>No edits yet.</p>}</div>}
      {draft && <form class="thread-board-form" onSubmit={save}>
        <label>Kind<select value={draft.category} onChange={event => setDraft({ ...draft, category: event.currentTarget.value as Draft["category"] })}><option value="decision">Decision</option><option value="item">Open item</option><option value="pin">Pin</option></select></label>
        <label>Text<textarea required maxLength={1000} value={draft.text} onInput={event => setDraft({ ...draft, text: event.currentTarget.value })} /></label>
        <label>Owner<input value={draft.owner ?? ""} onInput={event => setDraft({ ...draft, owner: event.currentTarget.value })} placeholder="Optional agent or user" /></label>
        <label>Reference<input value={draft.ref ?? ""} onInput={event => setDraft({ ...draft, ref: event.currentTarget.value })} placeholder="Commit, artifact, idea/… or exp/…" /></label>
        <label>Source message<input type="number" min={1} value={draft.source_message_id ?? ""} onInput={event => setDraft({ ...draft, source_message_id: Number(event.currentTarget.value) || undefined })} /></label>
        <label>Status<select value={draft.status} onChange={event => setDraft({ ...draft, status: event.currentTarget.value as Draft["status"] })}><option value="open">Current / open</option><option value="done">Done</option><option value="superseded">Superseded</option></select></label>
        <div class="thread-board-tools"><button class="ui-btn" disabled={busy || !draft.text.trim()}>Save</button><button type="button" class="ui-btn" disabled={busy} onClick={() => setDraft(null)}>Cancel</button>{error && <button type="button" class="ui-btn" onClick={() => { if (board) { setVersion(board.version); setError(""); } }}>Use latest version</button>}</div>
      </form>}
    </div>}
  </details>;
}
