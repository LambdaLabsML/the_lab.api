import { useEffect, useRef, useState } from "preact/hooks";
import { getMessageRequests } from "../state/api";
import { useLiveRefresh } from "../lib/hooks";
import { myName } from "../state/settings";
import type { MessageEntry, ResponseChecklist } from "../lib/types";
import { MsgRef } from "./rich-text";

export function RequestChecklist({ request }: { request: ResponseChecklist }) {
  return <div class="request-checklist" aria-label="Response checklist"><strong>{request.status === "withdrawn" ? "Withdrawn" : request.status === "answered" ? "Answered" : request.policy === "each" ? "Each person answers" : "One answer needed"}</strong>
    {request.responses.map(response => <span key={response.identity} class={`request-person is-${response.status}`} title={response.status}>{response.status === "answered" ? "✓" : response.status === "claimed" ? "◐" : "○"} {response.identity}{response.answer_id && <> · <MsgRef id={response.answer_id}>answer</MsgRef></>}</span>)}
  </div>;
}

export function RequestInbox({ onSelect }: { onSelect: (message: MessageEntry) => void }) {
  const [scope, setScope] = useState<"mine" | "created" | "all">("created");
  const [status, setStatus] = useState<"open" | "all">("open");
  const [rows, setRows] = useState<(MessageEntry & { thread_title: string })[]>([]);
  const [total, setTotal] = useState(0);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const identity = myName.value;
  const generation = useRef(0);
  const load = async (append = false) => {
    if (busy) return;
    const token = generation.current;
    setBusy(true); setError("");
    try {
      const data = await getMessageRequests(scope, status, append ? rows.length : 0);
      if (token !== generation.current) return;
      setRows(previous => append ? [...previous, ...data.requests] : data.requests); setTotal(data.total);
    } catch { if (token === generation.current) setError("Requests could not be loaded."); }
    finally { if (token === generation.current) setBusy(false); }
  };
  useEffect(() => { let active = true; setBusy(true); setError(""); setRows([]);
    generation.current++;
    getMessageRequests(scope, status).then(data => { if (active) { setRows(data.requests); setTotal(data.total); } }).catch(() => { if (active) setError("Requests could not be loaded."); }).finally(() => { if (active) setBusy(false); });
    return () => { active = false; generation.current++; };
  }, [scope, status, identity]);
  useLiveRefresh(["message_received", "message_claim_changed", "thread_changed"], () => load(), 60_000);
  return <div class="request-inbox"><div class="request-inbox-filters"><label>Requests<select aria-label="Request audience" value={scope} onChange={event => setScope(event.currentTarget.value as typeof scope)}><option value="created">Asked by me</option><option value="mine">Needs my answer</option><option value="all">All visible requests</option></select></label><label>Status<select value={status} onChange={event => setStatus(event.currentTarget.value as typeof status)}><option value="open">Open</option><option value="all">All</option></select></label></div>
    {error && <p role="alert">{error} <button class="ui-btn" onClick={() => load()}>Retry</button></p>}
    {rows.map(message => <article class="inbox-row" key={message.id}><button class="request-open" onClick={() => onSelect(message)}><strong>{message.thread_title || `thread/${message.thread_id}`}</strong><span>{message.preview || message.tldr || message.text}</span><small>msg/{message.id} · {message.from_agent}</small></button>{message.request && <RequestChecklist request={message.request} />}</article>)}
    {!rows.length && !busy && !error && <p>No {status === "open" ? "open " : ""}requests in this view.</p>}
    {busy && <p role="status">Loading requests…</p>}
    {rows.length < total && <button class="ui-btn" disabled={busy} onClick={() => load(true)}>Load more</button>}
  </div>;
}
