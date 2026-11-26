"""Inter-agent messages and threads: send, list, search, join, mark read.

Messages address a specific agent (``to=agent:<id>``), a role
(``to=role:<role>``), every agent (``to=all``), every human (``to=user``), a
named human (``to=user:<name>`` — see ``GET /api/v1/humans``), or a thread's
members (``to=thread:<id>``). Threads are shared spaces: public ones can be
listed, searched, read in full and joined by any agent. Unread messages for
the caller are surfaced by the notifications middleware on every dict-shaped
API response, and an arriving message wakes any ``/wait`` long-poll the
recipient is parked on.

Human identities are an interim stand-in for real accounts: ``user`` is the
catch-all (every person using the dashboard, until they've named themselves)
and ``user:<name>`` addresses one of them personally. Only the dashboard
itself may post or act as a human (via ``as_user``, admin-tier and
anonymous) — agents can address a human but never impersonate one.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Request

from .. import agents as agents_mod
from .. import messages as messages_mod
from .. import message_claims
from .. import message_coordination as coordination
from .. import thread_state
from ..message_refs import message_id as parse_message_id, handles, prose
from ..deps import bindings
from ..schemas import DashboardConversationQuery, DashboardInboxQuery, MessageRequest, MessageClaimRequest, MessageAckRequest, ThreadCreateRequest, ThreadMembersRequest, ThreadUpdateRequest
from ..schemas import MessageReadRequest, RequestUpdate, ThreadStateUpdate, DashboardReadScope
from typing import Literal


router = APIRouter()


def _resolve_sender(request: Request) -> tuple[str | None, str | None]:
    """Return (agent_id, role) from the X-Agent-Id header, if registered."""
    agent_id = getattr(request.state, "agent_id", None)
    if not agent_id:
        return None, None
    entry = agents_mod.lookup_agent(bindings.repo_dir, agent_id) or {}
    return agent_id, entry.get("role")


def _is_dashboard_user_sender(request: Request, agent_id: str | None) -> bool:
    """Whether this anonymous, authenticated dashboard request is the UI user.

    The source header is only a presentation hint in general, so it is paired
    with the auth tier here.  In particular an experiment bearer token cannot
    impersonate the dashboard user merely by supplying the header.
    """
    return bool(
        agent_id is None
        and getattr(request.state, "auth_tier", "admin") == "admin"
        and request.headers.get("x-the-lab-source") == "dashboard"
    )


def _as_user(request: Request, agent_id: str | None, as_user: str | None) -> str | None:
    """Resolve an ``as_user`` field/param to a ``user:<name>`` identity.

    Only the dashboard (anonymous, admin-tier, ``X-The-Lab-Source: dashboard``)
    may name itself this way — an agent always carries ``X-Agent-Id`` and so
    never reaches this branch, which is how agents are kept from posting as
    a human. Raises ``ValueError`` (→ 400 at the call site) for a bad name.
    """
    if not as_user or not _is_dashboard_user_sender(request, agent_id):
        return None
    return messages_mod.human_id(as_user)


def _message_ref(value: object, request: Request | None = None) -> dict:
    if not isinstance(value, (int, str)):
        raise HTTPException(400, "Use a positive message ID, msg/<id>, or msg/<thread>/<id>")
    try:
        ident, thread = parse_message_id(value)
    except ValueError as error:
        raise HTTPException(400, str(error)) from None
    message = messages_mod.get_message(bindings.repo_dir, ident)
    if message is None:
        raise HTTPException(404, 'Message not found')
    if request is not None:
        actor, role = _resolve_sender(request)
        if not _is_operator(request) and not messages_mod.can_see(message, agent_id=actor, role=role):
            raise HTTPException(403, 'Message is not accessible')
    if thread is not None and messages_mod.thread_key(message) != thread:
        raise HTTPException(400, f'msg/{thread}/{ident} does not belong to thread/{thread}')
    return message


def _addressing(req, text, to, sender, request, *, members=None, visibility=None, thread_id=None):
    """Resolve a frozen audience; mentions never grant private-thread access."""
    roster = agents_mod.list_agents(bindings.repo_dir)
    identities = {entry['agent_id']: entry['agent_id'] for entry in roster}
    for human in messages_mod.list_humans(bindings.repo_dir, agent_id=sender, operator=_is_operator(request)):
        if human.get('name'):
            identities.setdefault(human['name'], human['id'])
    meta = messages_mod.thread_meta(bindings.repo_dir, thread_id) if thread_id is not None else None
    if to.startswith('thread:'):
        meta = messages_mod.thread_meta(bindings.repo_dir, int(to.split(':')[1])) or {}
        audience = {identity for identity, member in meta.get('members', {}).items() if not member.get('muted')}
    elif to == 'all':
        audience = {entry['agent_id'] for entry in roster}
    elif to.startswith('role:'):
        audience = {entry['agent_id'] for entry in roster if entry.get('role') == to[5:]}
    elif to.startswith('agent:'):
        audience = {to[6:]}
    elif to == 'thread':
        audience = set(members or [])
    else:
        audience = {to}
    private_members = set((meta or {}).get('members', {})) if meta else set(members or []) | {sender}
    private = (meta or {}).get('visibility', visibility) == 'private'
    if private and not audience <= private_members:
        raise ValueError('Private thread recipients must already be members')
    def identity(value):
        value = value.strip().removeprefix('@').removeprefix('agent:')
        value = identities.get(value, value)
        if not re.fullmatch(r'[a-zA-Z0-9_-]+|user:[a-z0-9][a-z0-9_-]{0,31}', value):
            raise ValueError('Use an agent ID or user:<name> for a recipient')
        if private and value not in private_members:
            raise ValueError(f'{value} is not a member of this private thread; invite them before addressing them')
        return value
    explicit = {identity(value) for value in req.notify}
    for match in re.finditer(r'(?<![\w@])@([a-zA-Z0-9_-]+)\b', prose(text)):
        name = match[1]
        if name in identities and (not private or identities[name] in private_members):
            explicit.add(identities[name])
    responders: set[str] = set()
    if req.request:
        responders = {identity(value) for value in req.request.responders} if req.request.responders else audience | explicit
        responders.discard(sender)
        if not responders:
            raise ValueError('A request needs at least one responder; select recipients or name responders explicitly')
        if private and not responders <= private_members:
            raise ValueError('Request responders must already belong to this private thread')
        explicit.update(responders)
    explicit.discard(sender)
    audience = (audience | explicit) - {sender}
    spec = {'policy': req.request.policy, 'responders': sorted(responders)} if req.request else None
    return sorted(explicit), spec, sorted(audience)


def _answer_claim(question: dict, actor: str | None) -> str:
    if not actor or not coordination.responder_identity(question, actor):
        raise HTTPException(403, 'Only a named responder can answer this request')
    if question['request'].get('withdrawn'):
        raise HTTPException(409, 'This request was withdrawn')
    outcome = message_claims.change_claim(bindings.repo_dir, question['id'], owner=actor,
        scope=coordination.claim_scope(question, actor))
    if not outcome['acquired']:
        raise HTTPException(409, detail={'message': 'This answer is already owned or completed', 'claim': outcome['claim']})
    return actor


@router.post("/api/v1/messages", status_code=201)
def send_message(req: MessageRequest, request: Request, view: Literal["full", "ack"] = "full"):
    """Send a message to an agent, a role, all agents, a human, or a thread.

    The sender's ``X-Agent-Id`` (and role, looked up from the registry) is
    stamped onto the message automatically. The body's ``to`` field accepts:

      - ``agent:<id>`` — a specific registered agent
      - ``role:<role>`` — every agent currently registered with that role
        (resolved at read-time, not at send-time)
      - ``all`` — every agent
      - ``user`` — every human (the dashboard's catch-all identity before
        real accounts exist); ``user:<name>`` — one named human, see
        ``GET /api/v1/humans`` for who's known
      - ``thread:<id>`` (or omit ``to`` and pass ``thread_id`` /
        ``in_reply_to``) — the members of that thread

    Posting into a thread you can see (any public thread, or a private one
    you belong to) makes you a member. Mentions such as ``exp 12.3`` or
    ``idea 42`` are added to ``references`` automatically. The response may
    carry ``hints`` (e.g. use a thread instead of broadcasting).

    The message will appear in the recipient's notifications on the next
    API call and wake any ``/wait`` they're currently parked on.

    Example:
        POST /api/v1/messages {"to": "role:engineer",
                                "text": "please run a 2x cache_size variant"}
        POST /api/v1/messages {"thread_id": 42, "text": "exp 12.3 confirms it"}
    """
    from_agent, from_role = _resolve_sender(request)
    operator = _is_operator(request)
    try:
        as_user = _as_user(request, from_agent, req.as_user)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if as_user:
        from_agent = from_role = as_user
    elif _is_dashboard_user_sender(request, from_agent):
        from_agent = from_role = messages_mod.UI_USER
    try:
        parent = None
        answer_owner = ""
        answer = _message_ref(req.answers, request) if req.answers is not None else None
        if answer and not answer.get('request'):
            raise ValueError('answers must refer to a message with a request')
        if req.in_reply_to is not None:
            parent = _message_ref(req.in_reply_to)
            if not parent:
                raise ValueError(f"parent message {req.in_reply_to} not found")
            # An identified admin is still an agent for message visibility.
            # The anonymous dashboard/operator may intervene in any thread it
            # can display, while its newly-created message remains stamped as
            # the reserved ``user`` identity.
            if not operator and not messages_mod.can_see(
                parent, agent_id=from_agent, role=from_role,
            ):
                raise ValueError("you cannot reply to a message you cannot see")
        if answer:
            if parent and messages_mod.thread_key(parent) != messages_mod.thread_key(answer):
                raise ValueError('An answer must be posted in its request thread')
            parent = parent or answer
        thread_id = req.thread_id
        if req.to and req.to.startswith("thread:"):
            addressed = int(req.to[len("thread:"):]) if req.to[len("thread:"):].isdigit() else None
            if thread_id is not None and addressed != thread_id:
                thread_id = _resolve_thread_id_conflict(
                    addressed, thread_id, what="to='thread:<id>'",
                )
            else:
                thread_id = addressed
        if parent:
            inherited = parent.get("thread_id") or parent["id"]
            if thread_id is not None and thread_id != inherited:
                thread_id = _resolve_thread_id_conflict(
                    inherited, thread_id, what="the parent message's thread",
                )
            else:
                thread_id = inherited
        elif thread_id is not None:
            try:
                visible = messages_mod.thread_visible(
                    bindings.repo_dir, thread_id, agent_id=from_agent, role=from_role, operator=operator,
                )
            except KeyError:
                raise ValueError(f"thread {thread_id} not found") from None
            if not visible:
                raise ValueError("you cannot post to a private thread you are not a member of")
        to = req.to or ("thread" if thread_id is not None else None)
        if not to:
            raise ValueError("'to' is required unless thread_id or in_reply_to is given")
        # A tldr-only post (no separate body) falls back to the tldr for
        # mention-scanning too, matching what add_message will store.
        effective_text = (req.text or "").strip() or (req.tldr or "").strip()
        references = _merge_references(_validate_references(req.references, request), effective_text, request)
        notify, question, audience = _addressing(req, effective_text + '\n' + (req.tldr or ''),
            f'thread:{thread_id}' if to == 'thread' else to, from_agent, request, thread_id=thread_id)
        if answer:
            if not effective_text:
                raise ValueError('An answer needs text or a summary')
            answer_owner = _answer_claim(answer, from_agent)
        warnings = []
        if len((req.tldr or "").strip()) > messages_mod.TLDR_MAX_LENGTH:
            warnings.append(
                f"tldr exceeded {messages_mod.TLDR_MAX_LENGTH} characters; shortened to fit."
            )
        msg = messages_mod.add_message(
            bindings.repo_dir,
            from_agent=from_agent,
            from_role=from_role,
            to=to,
            text=req.text,
            tldr=req.tldr,
            in_reply_to=parent['id'] if parent else None,
            thread_id=thread_id,
            references=references,
            notify=notify, request=question, answers=answer['id'] if answer else None,
        )
        if answer:
            # Claims persist synchronously; their answer must reach disk first.
            messages_mod.flush()
            message_claims.change_claim(bindings.repo_dir, answer['id'], owner=answer_owner, action='complete',
                result_message_id=msg['id'], scope=coordination.claim_scope(answer, answer_owner))
            messages_mod._thread_changed(messages_mod.thread_key(answer))
    except ValueError as e:
        raise HTTPException(400, str(e))
    # add_message already broadcasts an (enriched) message_received event via
    # broadcast_soon (loop-safe). Re-broadcasting here caused duplicate feed
    # lines, so we no longer do it.
    # Store objects are cached mutable dictionaries: never add response-only
    # state to one or it would silently persist on the next unrelated write.
    out = {**coordination.enrich(bindings.repo_dir, [msg])[0], "recipients": _recipient_listening(msg["to"]), 'audience': audience}
    hints = _send_hints(msg)
    if hints:
        out["hints"] = hints
    if warnings:
        out["warnings"] = warnings
    out = _message_ack(out) if view == "ack" else out
    return coordination.agent_message(out) if getattr(request.state, 'agent_id', None) else out


def _message_ack(message: dict) -> dict:
    return {**{key: message[key] for key in ("id", "ref", "to", "created_at", "audience", "warnings", "hints", "request") if key in message},
            "thread_id": messages_mod.thread_key(message)}


def _message_preview(message: dict) -> dict:
    return {**messages_mod._compact_entry(message), "thread_id": messages_mod.thread_key(message),
            **({"preview": message["snippet"]} if "snippet" in message else {}),
            **{key: message[key] for key in ("in_reply_to", "references", "claim") if key in message}}


def _resolve_thread_id_conflict(expected: int | None, given: int, *, what: str) -> int | None:
    """Lenient thread_id check: resolve *given* before rejecting a mismatch.

    Agents sometimes pass the id of a message that belongs to the right
    thread (e.g. the thread's last message) rather than the thread's own
    id. Resolve it through that message's own thread key and only raise if
    it genuinely points elsewhere.
    """
    candidate = messages_mod.get_message(bindings.repo_dir, given)
    resolved = messages_mod.thread_key(candidate) if candidate else None
    if resolved == expected:
        return resolved
    raise ValueError(
        f"thread_id {given} does not match {what} (thread {expected}); "
        "omit thread_id to infer it automatically"
    )


# Mentions turned into reference handles: "exp 12.3", "experiment/12.3",
# "exp #12.3", "idea 42", "idea/42". Only existing entities are kept.
_EXP_MENTION = re.compile(r"\bexp(?:eriment)?s?[\s/#:]*(\d+\.\d+)\b", re.IGNORECASE)
_IDEA_MENTION = re.compile(r"\bideas?[\s/#:]*(\d+)\b(?!\.\d)", re.IGNORECASE)
_MAX_AUTO_REFERENCES = 10


def _merge_references(explicit: list[dict], text: str, request: Request | None = None) -> list[dict]:
    """Explicit references plus validated mentions found in *text*, deduped."""
    out = list(explicit)
    seen = {(r["kind"], str(r.get("id", r.get("path")))) for r in out}
    found: list[tuple[str, str]] = []
    for reference in handles(text):
        if reference['kind'] in {'message', 'thread'}:
            try:
                validated = _validate_references([reference], request)[0]
            except HTTPException as error:
                if error.status_code == 400:
                    raise
                continue
            except ValueError:
                continue
            key = (validated['kind'], str(validated['id']))
            if key not in seen and len(out) - len(explicit) < _MAX_AUTO_REFERENCES:
                out.append(validated); seen.add(key)
    for m in _EXP_MENTION.finditer(prose(text)):
        found.append(("experiment", m.group(1)))
    for m in _IDEA_MENTION.finditer(prose(text)):
        found.append(("idea", m.group(1)))
    added = len(out) - len(explicit)
    for kind, ident in found:
        if (kind, ident) in seen or added >= _MAX_AUTO_REFERENCES:
            continue
        exists = bindings.store.get_experiment(ident) if kind == "experiment" else bindings.store.get_idea(int(ident))
        if not exists:
            continue
        out.append({"kind": kind, "id": int(ident) if kind == "idea" else ident})
        seen.add((kind, ident))
        added += 1
    return out


_LONG_THREAD = 150


def _send_hints(msg: dict) -> list[str]:
    """Nudges returned with a sent message; never block sending."""
    hints: list[str] = []
    to = msg.get("to") or ""
    tid = msg.get("thread_id")
    if to == "all" and tid in (None, msg["id"]):
        hints.append(
            "Broadcasts notify every agent. For an ongoing discussion, find or start a "
            "thread instead: GET /api/v1/threads?q=<topic>, POST /api/v1/threads "
            "{title, text}, then post with {thread_id, text}."
        )
    if to.startswith("agent:") and to != f"agent:{messages_mod.UI_USER}":
        aid = to[len("agent:"):]
        if not agents_mod.lookup_agent(bindings.repo_dir, aid):
            hints.append(
                f"No agent '{aid}' is registered right now; it only sees this if resumed "
                "under that id. Check GET /api/v1/agents."
            )
    if tid is not None:
        meta = messages_mod.thread_meta(bindings.repo_dir, tid)
        if meta and meta.get("status") == "closed":
            hints.append(
                f"Thread {tid} is closed. Reopen it with PATCH /api/v1/threads/{tid} "
                "{\"status\": \"open\"} if the discussion continues, or start a new thread."
            )
        if meta and meta.get("message_count", 0) >= _LONG_THREAD:
            hints.append(
                f"Thread {tid} has {meta['message_count']} messages. Start a new thread for a "
                "new topic (POST /api/v1/threads) and mention it here so others can follow."
            )
    return hints


def _validate_references(references: list[dict], request: Request | None = None) -> list[dict]:
    """Validate compact handles; messages never accept uploaded/blob content."""
    out: list[dict] = []
    for ref in references:
        if not isinstance(ref, dict) or "data" in ref or "content" in ref:
            raise ValueError("references must be handles, not uploaded content")
        kind = ref.get("kind") or ref.get("type")
        if kind == 'message':
            raw = ref.get('id')
            if ref.get('thread_id') is not None:
                raw = f"msg/{ref['thread_id']}/{raw}"
            message = _message_ref(raw, request)
            out.append({'kind': 'message', 'id': message['id'], 'thread_id': messages_mod.thread_key(message)})
        elif kind == 'thread':
            raw = str(ref.get('id', '')).removeprefix('thread/')
            if not raw.isdigit() or int(raw) < 1:
                raise ValueError('Use a positive thread ID or thread/<id>')
            ident = int(raw)
            meta = messages_mod.thread_meta(bindings.repo_dir, ident)
            if not meta:
                raise ValueError('Referenced thread is unavailable')
            if request:
                actor, role = _resolve_sender(request)
                if not messages_mod.thread_visible(bindings.repo_dir, ident, agent_id=actor, role=role, operator=_is_operator(request)):
                    raise ValueError('Referenced thread is unavailable')
            out.append({'kind': 'thread', 'id': ident})
        elif kind == "idea":
            idea_id = ref.get("id", ref.get("idea_id"))
            if not isinstance(idea_id, int) or not bindings.store.get_idea(idea_id):
                raise ValueError("referenced idea does not exist")
            out.append({"kind": "idea", "id": idea_id})
        elif kind == "experiment":
            experiment_id = ref.get("id", ref.get("experiment_id", ref.get("ref")))
            if experiment_id is None or not bindings.store.get_experiment(experiment_id):
                raise ValueError("referenced experiment does not exist")
            out.append({"kind": "experiment", "id": str(experiment_id)})
        elif kind == "resource":
            path = ref.get("path")
            if (not isinstance(path, str) or not path or Path(path).is_absolute()
                    or ".." in Path(path).parts):
                raise ValueError("resource reference must be a repo-relative path")
            resolved = (bindings.repo_dir / path).resolve()
            if bindings.repo_dir.resolve() not in resolved.parents or not resolved.exists():
                raise ValueError("referenced resource does not exist in this repository")
            # Keep the caller's safe repo-relative handle: resolving here is
            # solely for containment/existence validation and would otherwise
            # turn a useful in-repo symlink handle into its opaque target.
            out.append({"kind": "resource", "path": path})
        else:
            raise ValueError("reference kind must be message, thread, idea, experiment, or resource")
    return out


def _recipient_listening(to: str) -> list[dict]:
    if to in (messages_mod.UI_USER, f"agent:{messages_mod.UI_USER}") or to.startswith("user:"):
        # Humans are browser-local; never an agent listener.
        return []
    members: dict = {}
    if to.startswith("thread:"):
        meta = messages_mod.thread_meta(bindings.repo_dir, int(to[len("thread:"):])) or {}
        members = {a: m for a, m in (meta.get("members") or {}).items() if not m.get("muted")}
    listeners = agents_mod.read_listening(bindings.repo_dir)
    recipients = []
    for entry in agents_mod.list_agents(bindings.repo_dir):
        if (to == "all" or to == f"agent:{entry.get('agent_id')}" or to == f"role:{entry.get('role')}"
                or entry.get("agent_id") in members):
            aid = entry.get("agent_id")
            recipients.append({"agent_id": aid, "listening": agents_mod.is_listening(listeners.get(aid))})
    return recipients


def _is_operator(request: Request) -> bool:
    """True when the caller is the operator (dashboard/CLI), not an agent.

    Admin tier is set by the auth gate: Basic credentials, or auth disabled
    entirely. An experiment bearer token is tier "experiment" and does not
    qualify, so a single experiment cannot dump the whole message log.
    """
    return (
        not getattr(request.state, "agent_id", None)
        and getattr(request.state, "auth_tier", "admin") == "admin"
    )


@router.get("/api/v1/messages")
def list_messages(
    request: Request,
    for_me: bool = False,
    unread: bool = False,
    limit: int = 20,
    offset: int = 0,
    peek: bool = False,
    thread_id: int | None = None,
    undelivered: bool = False,
    fields: Literal["full", "all", "tldr"] = "full",
    after_id: int | None = Query(default=None, ge=0, description="Forward cursor: return oldest unseen messages first, and next_after_id. Unlike since, safe to advance after every page."),
    since: int | None = Query(
        default=None,
        description="Only messages with id > since. A cursor for a long-running "
                    "listener to resume with — pass back the highest id you've "
                    "already seen instead of re-paging from offset 0, which would "
                    "otherwise re-walk (and, without peek, re-acknowledge) the "
                    "whole backlog on every reconnect.",
    ),
):
    """List messages, newest first.

    Use ``?for_me=1`` to restrict to messages addressed to the caller (by id,
    role, or ``all``), and ``?unread=1`` for unread-only. Both flags require
    ``X-Agent-Id``. Supports pagination via ``?limit=N&offset=N``, or cursor
    paging via ``?since=<id>`` (combine with ``unread=1``/``undelivered=1``
    for a watch loop that never re-scans what it already delivered).

    Returns ``{messages, total, limit, offset}`` so callers can page through.
    """
    if after_id is not None:
        if since is not None:
            raise HTTPException(400, "use either after_id or since")
        since = after_id
    agent_id, role = _resolve_sender(request)
    if (for_me or unread) and not agent_id:
        raise HTTPException(
            400,
            "for_me / unread require X-Agent-Id; the server can't infer the recipient.",
        )
    # A for_me/unread poll means this agent is actively waiting for messages
    # (the `the-lab messages` loop). Record it so the UI can flag "listening".
    if (for_me or unread) and agent_id:
        try:
            agents_mod.note_message_poll(bindings.repo_dir, agent_id)
        except Exception:
            pass
    if limit < 1 or limit > 200 or offset < 0:
        raise HTTPException(400, "limit must be 1..200 and offset must be non-negative")
    if since is not None and since < 0:
        raise HTTPException(400, "since must be non-negative")
    if undelivered and not agent_id:
        raise HTTPException(400, "undelivered requires X-Agent-Id")
    msgs: list[dict] = []
    if unread:
        msgs = messages_mod.unread_for(bindings.repo_dir, agent_id=agent_id, role=role, limit=None, since=since)
        total = len(msgs)
        page = msgs[offset: offset + limit]
    elif for_me:
        all_msgs, _ = messages_mod.list_messages(bindings.repo_dir, limit=None)
        msgs = [m for m in all_msgs if messages_mod.is_for(m, agent_id=agent_id, role=role)
                and (since is None or m.get("id", 0) > since)]
        total = len(msgs)
        page = msgs[offset: offset + limit]
    elif agent_id or role:
        # Identified caller, no explicit filter: scope to what this identity can
        # legitimately see — messages addressed to it, plus its own sent ones.
        # The unfiltered branch below used to run for EVERY caller, so a request
        # with no headers at all returned every message in the store (review
        # read a private DM between two other agents anonymously).
        all_msgs, _ = messages_mod.list_messages(bindings.repo_dir, limit=None)
        msgs = [
            m for m in all_msgs
            if (messages_mod.is_for(m, agent_id=agent_id, role=role)
                or (agent_id and m.get("from_agent") == agent_id))
            and (since is None or m.get("id", 0) > since)
        ]
        total = len(msgs)
        page = msgs[offset: offset + limit]
    elif _is_operator(request):
        # The dashboard/operator view legitimately shows the whole message log.
        if after_id is not None:
            msgs, _ = messages_mod.list_messages(bindings.repo_dir, limit=None)
            msgs = [message for message in msgs if message["id"] > after_id]
            total = len(msgs)
            page = msgs[offset:offset + limit]
        else:
            page, total = messages_mod.list_messages(bindings.repo_dir, limit=limit, offset=offset)
        if since is not None and after_id is None:
            page = [m for m in page if m.get("id", 0) > since]
    else:
        raise HTTPException(
            403,
            "identify yourself with X-Agent-Id to read messages "
            "(the full message log is operator-only).",
        )

    if undelivered:
        msgs = messages_mod.undelivered_for(bindings.repo_dir, agent_id=agent_id, role=role, limit=None, since=since)
        total = len(msgs)
        page = msgs[offset: offset + limit]
    if thread_id is not None:
        # A thread is a shared space: list every message in it the caller can
        # see (public-thread posts included), not only their own inbox.
        if not (for_me or unread or undelivered):
            all_msgs, _ = messages_mod.list_messages(bindings.repo_dir, limit=None)
            msgs = [m for m in all_msgs if _is_operator(request) and not (agent_id or role)
                    or messages_mod.can_see(m, agent_id=agent_id, role=role)]
        msgs = [m for m in msgs if (m.get("thread_id") or m["id"]) == thread_id]
        total = len(msgs)
        page = msgs[offset: offset + limit]

    if after_id is not None:
        page = sorted(msgs, key=lambda message: message["id"])[offset:offset + limit]

    # Listing an inbox is an automatic delivery acknowledgement, never a
    # read acknowledgement.  `peek` and the explicit CLI undelivered mode are
    # deliberately side-effect free so a client can render then POST /delivered.
    if agent_id and not peek and not undelivered:
        registered_at = messages_mod._created_at_for(bindings.repo_dir, agent_id)
        ids = [m["id"] for m in page if (
            messages_mod.is_for(m, agent_id=agent_id, role=role)
            and messages_mod.automatic_delivery_eligible(
                bindings.repo_dir, m, agent_id, registered_at=registered_at,
            )
        )]
        if ids:
            messages_mod.mark_delivered_many(bindings.repo_dir, ids, agent_id)

    shown = _with_claims(page, request)
    if fields == "tldr":
        shown = [_message_preview(message) for message in shown]
        if agent_id:
            shown = [coordination.agent_message(message) for message in shown]
    result = {"messages": shown, "total": total, "limit": limit, "offset": offset}
    if after_id is not None:
        result.update(next_after_id=page[-1]["id"] if page else after_id, has_more=offset + len(page) < total)
    return result


@router.post("/api/v1/messages/ack")
def acknowledge_messages(req: MessageAckRequest, request: Request):
    """Batch explicit delivery/read acknowledgements. Validate every id before writing."""
    agent_id, role = _resolve_sender(request)
    if not agent_id:
        raise HTTPException(400, "X-Agent-Id required")
    if not (req.delivered or req.read):
        raise HTTPException(400, "set delivered and/or read explicitly")
    requested = {_message_ref(value, request)['id'] for value in req.ids}
    try:
        return messages_mod.acknowledge_many(bindings.repo_dir, requested, agent_id, role=role, delivered=req.delivered, read=req.read)
    except KeyError:
        raise HTTPException(404, 'One or more messages not found') from None
    except PermissionError as error:
        raise HTTPException(403, str(error)) from None


@router.post('/api/v1/messages/read')
def mark_messages_read(req: MessageReadRequest, request: Request):
    """Mark a list of messages read atomically. Accept numeric IDs and msg/ handles."""
    return acknowledge_messages(MessageAckRequest(ids=req.ids, read=True), request)


def _caller(request: Request) -> tuple[str | None, str | None, bool]:
    """(agent_id, role, operator) — 403 when the caller is neither."""
    agent_id, role = _resolve_sender(request)
    operator = _is_operator(request)
    if not (agent_id or operator):
        raise HTTPException(403, "identify yourself with X-Agent-Id")
    return agent_id, role, operator


@router.get("/api/v1/humans")
def list_humans(request: Request):
    """Known human identities: the catch-all ``user`` plus any named
    ``user:<name>`` seen as a sender, recipient, or thread member, each with
    the time they were last active. Address one personally with
    ``to: "user:<name>"``, or every human with ``to: "user"``. Read-only.

    Example:
        GET /api/v1/humans
        -> {"humans": [{"id": "user:david", "name": "david",
                        "last_active": "2026-10-09T12:00:00Z"},
                       {"id": "user", "name": null, "last_active": "..."}]}
    """
    agent_id, role, operator = _caller(request)
    return {"humans": messages_mod.list_humans(
        bindings.repo_dir, agent_id=agent_id, role=role, operator=operator)}


@router.get("/api/v1/ideas/{idea_id}/mentions")
def idea_experiment_mentions(idea_id: int, request: Request):
    """Threads that discuss each experiment of an idea.

    A message counts when its text mentions the experiment (``12.3``,
    ``exp/12.3``, ``12.1/.2``) or it carries an ``experiment:12.3``
    reference. Per experiment label: the visible threads, most recently
    active first, with the number of mentioning messages and the first / last
    one. Read-only.

    Example:
        GET /api/v1/ideas/1035/mentions
        -> {"mentions": {"1035.1": [{"thread_id": 6484, "title": "idea 1035: …",
                                     "count": 4, "first_id": 6484, "last_id": 6512, …}]}}
    """
    agent_id, role, operator = _caller(request)
    return {"mentions": messages_mod.experiment_mentions(
        bindings.repo_dir, idea_id, agent_id=agent_id, role=role, operator=operator)}


@router.get("/api/v1/messages/search")
def search_messages(
    request: Request,
    q: str | None = Query(default=None, description="Space-separated terms; all must match (case-insensitive)"),
    query: str | None = Query(default=None, description="Alias for q (accepted so either name works)"),
    from_agent: str | None = Query(default=None, description="Only messages sent by this agent id"),
    thread_id: int | None = Query(default=None, description="Only messages in this thread"),
    ref: str | None = Query(default=None, description="Reference handle, e.g. experiment:12.3, idea:42, resource:path"),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    fields: Literal["full", "all", "tldr"] = "full",
):
    """Search the messages you can see, newest first, with a text snippet.

    Covers your inbox, your own messages and every public thread. Combine
    filters, e.g. who discussed an experiment: ``?ref=experiment:12.3``.
    Does not change delivery or read state. ``query`` is accepted as an
    alias for ``q``.

    Example:
        GET /api/v1/messages/search?q=kv cache oom
        GET /api/v1/messages/search?ref=experiment:747.1
    """
    q = q or query
    if not (q or from_agent or thread_id is not None or ref):
        raise HTTPException(400, "give at least one of q (or query), from_agent, thread_id, ref")
    agent_id, role, operator = _caller(request)
    results, total = messages_mod.search_messages(
        bindings.repo_dir, agent_id=agent_id, role=role, operator=operator, q=q,
        from_agent=from_agent, thread_id=thread_id, ref=ref, limit=limit, offset=offset,
    )
    shown = [_message_preview(message) for message in results] if fields == "tldr" else results
    if agent_id:
        shown = [coordination.agent_message(message) for message in shown]
    return {"results": shown, "total": total, "limit": limit, "offset": offset}


def _with_claims(messages: list[dict], request: Request | None = None) -> list[dict]:
    return coordination.enrich(bindings.repo_dir, messages, agent=bool(request and getattr(request.state, 'agent_id', None)))


@router.post("/api/v1/messages/{msg_id:path}/claim")
def claim_message(msg_id: str, req: MessageClaimRequest, request: Request):
    """Atomically claim the direct answer to one message, without blocking discussion.

    First caller wins; concurrent/repeated callers receive acquired=false and
    the existing owner. A caller's own acquire retry succeeds without renewal.
    General posts, reviews and multi-view discussions do not require claims.
    Before answering a targeted user question, acquire its message id; if taken,
    coordinate with that owner instead of duplicating the answer. Complete the
    claim after posting the answer, or release it when yielding.
    """
    agent_id, role, operator = _caller(request)
    try:
        actor = _as_user(request, agent_id, req.as_user) or agent_id
    except ValueError as error:
        raise HTTPException(400, str(error)) from None
    if not actor and not (operator and req.action == "release"):
        raise HTTPException(403, "claiming requires a registered agent (X-Agent-Id)")
    if agent_id and not agents_mod.lookup_agent(bindings.repo_dir, agent_id):
        raise HTTPException(403, "claiming requires a registered agent")
    message = _message_ref(msg_id)
    resolved_id: int = message['id']
    if not message or not messages_mod.thread_visible(bindings.repo_dir, messages_mod.thread_key(message), agent_id=agent_id, role=role, operator=operator):
        raise HTTPException(404, "message not found")
    spec = message.get('request')
    if spec and req.action != 'release':
        if spec.get('withdrawn'):
            raise HTTPException(409, 'This request was withdrawn')
        if not coordination.responder_identity(message, actor):
            raise HTTPException(403, 'Only a named responder can claim this request')
        if req.action == 'complete' and req.result_message_id is None:
            raise HTTPException(400, 'Completing a request requires result_message_id linking to the answer')
    if req.result_message_id is not None:
        result = messages_mod.get_message(bindings.repo_dir, req.result_message_id)
        if req.action != "complete" or not result or messages_mod.thread_key(result) != messages_mod.thread_key(message) or result.get("from_agent") != actor:
            raise HTTPException(400, "result_message_id must be your answer in the same thread, used with complete")
    outcome = message_claims.change_claim(bindings.repo_dir, resolved_id, owner=actor or "user",
        action=req.action, ttl_seconds=req.ttl_seconds, result_message_id=req.result_message_id, operator=operator,
        scope=coordination.claim_scope(message, actor))
    if outcome["changed"]:
        from .. import ws as ws_mod
        ws_mod.broadcaster.broadcast_soon({"type": "message_claim_changed", "message_id": resolved_id,
            "thread_id": messages_mod.thread_key(message)})
    return outcome


@router.get('/api/v1/messages/requests')
def list_message_requests(request: Request, scope: Literal['mine', 'created', 'all'] = 'mine',
                          status: Literal['open', 'answered', 'withdrawn', 'all'] = 'open',
                          thread_id: int | None = None, as_user: str | None = None,
                          limit: int = Query(default=30, ge=1, le=100), offset: int = Query(default=0, ge=0)):
    """Pending response checklist. mine=needs my answer; created=my outgoing questions.

    Reading, delivery and ordinary replies do not answer or claim a request.
    Use answers=<request ID> when posting the actual answer, or complete a claim.
    """
    actor, role, operator = _caller(request)
    try:
        viewer = _as_user(request, actor, as_user) or actor or messages_mod.UI_USER
    except ValueError as error:
        raise HTTPException(400, str(error)) from None
    rows, _ = messages_mod.list_messages(bindings.repo_dir, limit=None)
    claims = message_claims.list_claims(bindings.repo_dir)
    found = []
    for message in rows:
        spec = message.get('request')
        if not spec or (thread_id is not None and messages_mod.thread_key(message) != thread_id):
            continue
        if not operator and not messages_mod.can_see(message, agent_id=actor, role=role):
            continue
        view = coordination.request_view(message, claims)
        if status != 'all' and view['status'] != status:
            continue
        if scope == 'created' and message.get('from_agent') != viewer:
            continue
        if scope == 'mine':
            mine = [response for response in view['responses'] if response['identity'] == coordination.responder_identity(message, viewer)]
            if not mine:
                continue
            if status == 'open' and (mine[0]['status'] == 'answered' or (view.get('owner') and view['owner'] != viewer)):
                continue
        compact = messages_mod._compact_entry(message)
        compact.update(thread_id=messages_mod.thread_key(message), request=view, ref=f"msg/{message['id']}")
        found.append(coordination.agent_message(compact) if actor else compact)
    page = found[offset:offset + limit]
    titles = {}
    for row in page:
        tid = row['thread_id']
        if tid not in titles:
            titles[tid] = (messages_mod.thread_meta(bindings.repo_dir, tid) or {}).get('title', '')
        row['thread_title'] = titles[tid]
    return {'requests': page, 'total': len(found), 'limit': limit, 'offset': offset}


@router.get('/api/v1/msg/{msg_id:path}', include_in_schema=False)
@router.get("/api/v1/messages/{msg_id:path}")
def get_message(msg_id: str, request: Request):
    """Read a message by ID, msg/<id>, or msg/<thread>/<id>. IDs are Lab-global.

    Human-writable aliases: /api/v1/msg/27149 and /api/v1/msg/6463/27149.
    Contextual handles are checked against the message's actual thread.
    """
    if re.fullmatch(r'\d+/\d+', str(msg_id)):
        msg_id = 'msg/' + str(msg_id)
    msg = _message_ref(msg_id, request)
    agent_id, role = _resolve_sender(request)
    if not _is_operator(request) and not messages_mod.can_see(
        msg, agent_id=agent_id, role=role,
    ):
        raise HTTPException(403, "you cannot see this message")
    return _with_claims([msg], request)[0]


@router.patch('/api/v1/messages/{msg_id}/request')
def update_message_request(msg_id: int, req: RequestUpdate, request: Request):
    message = _message_ref(msg_id, request)
    if not message.get('request'):
        raise HTTPException(404, 'Request not found')
    actor, _ = _resolve_sender(request)
    if not _is_operator(request) and message.get('from_agent') != actor:
        raise HTTPException(403, 'Only the requester or operator can withdraw or reopen a request')
    changed = messages_mod.set_request_status(bindings.repo_dir, msg_id, withdrawn=req.status == 'withdrawn')
    return _with_claims([changed], request)[0]


@router.post("/api/v1/messages/{msg_id:path}/read")
def mark_message_read(msg_id: str, request: Request):
    """Mark a message as read by the calling agent. Idempotent."""
    agent_id, _ = _resolve_sender(request)
    if not agent_id:
        raise HTTPException(
            400, "X-Agent-Id required so the server knows who is reading."
        )
    msg = _message_ref(msg_id)
    resolved_id: int = msg['id']
    if msg is None:
        raise HTTPException(404, f"message {msg_id} not found")
    _, role = _resolve_sender(request)
    if not messages_mod.can_see(msg, agent_id=agent_id, role=role):
        raise HTTPException(403, "you cannot mark a message you cannot see")
    messages_mod.mark_read(bindings.repo_dir, resolved_id, agent_id)
    return {"status": "ok", "id": resolved_id}


@router.post("/api/v1/messages/{msg_id:path}/delivered")
def mark_message_delivered(msg_id: str, request: Request):
    """Acknowledge receipt without marking a message read."""
    agent_id, role = _resolve_sender(request)
    if not agent_id:
        raise HTTPException(400, "X-Agent-Id required.")
    msg = _message_ref(msg_id)
    resolved_id: int = msg['id']
    if msg is None:
        raise HTTPException(404, f"message {msg_id} not found")
    if not messages_mod.is_for(msg, agent_id=agent_id, role=role):
        raise HTTPException(403, "you cannot acknowledge a message not addressed to you")
    messages_mod.mark_delivered(bindings.repo_dir, resolved_id, agent_id)
    return {"status": "ok", "id": resolved_id}


@router.post("/api/v1/messages/read_all")
def mark_all_messages_read(request: Request, before_id: int | None = None, older_than: str | None = None):
    """Mark every message currently addressed to the caller as read."""
    agent_id, role = _resolve_sender(request)
    if not agent_id:
        raise HTTPException(400, "X-Agent-Id required.")
    cutoff = None
    if older_than is not None:
        try:
            cutoff = datetime.fromisoformat(older_than.replace("Z", "+00:00"))
            if cutoff.tzinfo is None:
                cutoff = cutoff.replace(tzinfo=timezone.utc)
        except ValueError:
            raise HTTPException(400, "older_than must be an ISO-8601 timestamp")
    if before_id is not None and before_id < 1:
        raise HTTPException(400, "before_id must be positive")
    n = messages_mod.mark_all_read(bindings.repo_dir, agent_id, role, before_id=before_id, older_than=cutoff)
    return {"marked_read": n}


@router.delete("/api/v1/messages/{msg_id}")
def delete_message(msg_id: int):
    """Remove a message from the inbox. Useful for cleanup."""
    if not messages_mod.delete_message(bindings.repo_dir, msg_id):
        raise HTTPException(404, f"message {msg_id} not found")
    return {"status": "deleted", "id": msg_id}


# --- Threads ----------------------------------------------------------------

def _thread_errors(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except KeyError:
        raise HTTPException(404, "thread not found") from None
    except PermissionError as e:
        raise HTTPException(403, str(e)) from None
    except ValueError as e:
        raise HTTPException(400, str(e)) from None


@router.post("/api/v1/threads", status_code=201)
def create_thread(req: ThreadCreateRequest, request: Request, view: Literal["full", "ack"] = "full"):
    """Start a titled thread (a shared conversation) with an opening message.

    ``visibility=public`` (default) lets every agent find, read and join it;
    ``private`` limits it to ``members``. You and ``members`` receive
    messages posted to it. ``announce=true`` sends the opening message to
    ``all`` once so everyone notices it; otherwise others discover it via
    ``GET /threads``. Then post with ``POST /messages {thread_id, text}``.

    Example:
        POST /api/v1/threads {"title": "KV-cache OOMs on long contexts",
                              "text": "exp 12.3 and 12.4 OOM at 200k ...",
                              "members": ["ab12c"], "announce": true}
        -> {"thread": {"id": 57, "title": ..., "member_count": 2, ...},
            "message": {"id": 57, ...}}
    """
    agent_id, role, operator = _caller(request)
    try:
        as_user = _as_user(request, agent_id, req.as_user)
        references = _merge_references(_validate_references(req.references, request), req.text, request)
    except ValueError as e:
        raise HTTPException(400, str(e))
    creator = as_user or agent_id or messages_mod.UI_USER
    creator_role = as_user or (role if agent_id else messages_mod.UI_USER)
    try:
        notify, question, audience = _addressing(req, req.text + '\n' + (req.tldr or ''),
            'all' if req.announce else 'thread', creator, request, members=req.members, visibility=req.visibility)
    except ValueError as error:
        raise HTTPException(400, str(error)) from None
    meta, root = _thread_errors(
        messages_mod.create_thread, bindings.repo_dir, from_agent=creator, from_role=creator_role,
        title=req.title, text=req.text, tldr=req.tldr, visibility=req.visibility,
        members=req.members, announce=req.announce, references=references, notify=notify, request=question,
    )
    out = {"thread": meta, "message": {**_with_claims([root], request)[0], "audience": audience}}
    hints = []
    unknown = [a for a in req.members
               if not messages_mod.is_human(a) and not agents_mod.lookup_agent(bindings.repo_dir, a)]
    if unknown:
        hints.append(f"Not currently registered (added anyway): {', '.join(unknown)}")
    if hints:
        out["hints"] = hints
    if len((req.tldr or "").strip()) > messages_mod.TLDR_MAX_LENGTH:
        out["warnings"] = [
            f"tldr exceeded {messages_mod.TLDR_MAX_LENGTH} characters; shortened to fit."
        ]
    return {"thread": {key: meta[key] for key in ("id", "title", "status") if key in meta}, "message": _message_ack(out["message"]), **{key: out[key] for key in ("warnings", "hints") if key in out}} if view == "ack" else out


@router.post("/api/v1/dashboard/message-notifications")
def dashboard_message_notifications(req: DashboardInboxQuery, request: Request):
    """Compact global badges/feed, resolved over the full archive on the server."""
    agent_id, _ = _resolve_sender(request)
    if not _is_dashboard_user_sender(request, agent_id) or not _is_operator(request):
        raise HTTPException(403, "personal notifications are dashboard/operator-only")
    try:
        viewer = _as_user(request, agent_id, req.as_user)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return messages_mod.dashboard_notifications(
        bindings.repo_dir, viewer=viewer, aliases=req.aliases, sent_ids=set(req.sent_ids),
    )


@router.post("/api/v1/dashboard/inbox")
def dashboard_inbox(req: DashboardInboxQuery, request: Request):
    """Read-only thread index, with the dashboard browser's personal read state.

    Operator/dashboard access is required, matching the existing full message
    log. Browser read flags do not acknowledge or mutate any agent inbox.
    """
    agent_id, _ = _resolve_sender(request)
    if not _is_dashboard_user_sender(request, agent_id) or not _is_operator(request):
        raise HTTPException(403, "the personal inbox is dashboard/operator-only")
    try:
        viewer = _as_user(request, agent_id, req.as_user)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return messages_mod.dashboard_inbox(
        bindings.repo_dir, viewer=viewer, aliases=req.aliases, sent_ids=set(req.sent_ids),
        read_ids=set(req.read_ids), saved_threads=set(req.saved_threads), view=req.view,
        q=req.q, status=req.status, sender=req.sender, before_id=req.before_id, limit=req.limit,
        saved_focus=req.saved_focus, unread_only=req.unread_only,
        saved_only=req.saved_only, response_status=req.response_status,
    )


@router.post('/api/v1/dashboard/message-read-scope')
def dashboard_message_read_scope(req: DashboardReadScope, request: Request):
    """Resolve all history IDs for a human read action; agent read state is unchanged."""
    agent_id, _ = _resolve_sender(request)
    if not _is_dashboard_user_sender(request, agent_id) or not _is_operator(request):
        raise HTTPException(403, 'Read scopes are dashboard/operator-only')
    try:
        viewer = _as_user(request, agent_id, req.as_user)
        return messages_mod.dashboard_read_scope(bindings.repo_dir, viewer=viewer, aliases=req.aliases,
            sent_ids=req.sent_ids, thread_id=req.thread_id, through_id=req.through_id)
    except ValueError as error:
        raise HTTPException(400, str(error)) from None
    except KeyError:
        raise HTTPException(404, 'Thread not found') from None


@router.post("/api/v1/dashboard/threads/{thread_id}")
def dashboard_conversation(thread_id: int, req: DashboardConversationQuery, request: Request):
    """Read-only conversation filters, applied before paging the archive."""
    agent_id, _ = _resolve_sender(request)
    if not _is_dashboard_user_sender(request, agent_id) or not _is_operator(request):
        raise HTTPException(403, "conversation filters are dashboard/operator-only")
    try:
        viewer = _as_user(request, agent_id, req.as_user)
    except ValueError as e:
        raise HTTPException(400, str(e))
    out = _thread_errors(
        messages_mod.get_thread, bindings.repo_dir, thread_id, agent_id=viewer, role=None,
        operator=True, audience=req.audience, viewer=viewer, sent_ids=set(req.sent_ids),
        before_id=req.before_id, after_id=req.after_id, around_id=req.around_id, limit=req.limit, context=req.context,
        layout=req.layout, parent_id=req.parent_id, read_ids=req.read_ids, aliases=req.aliases,
    )
    out["messages"] = _with_claims(out["messages"], request)
    groups = out.get('reply_groups', {})
    keys = [key for key, group in groups.items() if group.get('latest')]
    if keys:
        latest = _with_claims([groups[key]['latest'] for key in keys], request)
        for key, message in zip(keys, latest):
            groups[key]['latest'] = message
    return out


@router.get("/api/v1/threads")
def list_threads(
    request: Request,
    q: str | None = Query(default=None, description="Terms matched against title, summary and opening message"),
    status: str = Query(default="open", description="open | closed | all"),
    mine: bool = Query(default=False, description="Only threads you are a member of"),
    kind: str | None = Query(default=None, description="discussion | suggestion"),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
):
    """Find threads you can see, most recently active first.

    Each entry has ``title``, ``summary``, ``status``, ``kind`` (suggestion
    threads carry ``idea_id``), ``message_count``, ``member_count``,
    ``joined``/``muted`` for you, and a preview of the last message. Join one
    with ``POST /threads/{id}/join`` or just post into it.

    Example:
        GET /api/v1/threads?q=oom
        GET /api/v1/threads?mine=1&status=all
    """
    if status not in ("open", "closed", "all"):
        raise HTTPException(400, "status must be open, closed or all")
    agent_id, role, operator = _caller(request)
    threads, total = messages_mod.list_threads(
        bindings.repo_dir, agent_id=agent_id, role=role, operator=operator,
        q=q, status=status, mine=mine, kind=kind, limit=limit, offset=offset,
    )
    return {"threads": threads, "total": total, "limit": limit, "offset": offset}


def _board_access(thread_id, request, *, editing=False, as_user=None):
    actor, role, operator = _caller(request)
    try:
        if not messages_mod.thread_visible(bindings.repo_dir, thread_id, agent_id=actor, role=role, operator=operator):
            raise HTTPException(403, 'Thread is not accessible')
    except KeyError:
        raise HTTPException(404, 'Thread not found') from None
    meta = messages_mod.thread_meta(bindings.repo_dir, thread_id)
    if meta is None:
        raise HTTPException(404, "Thread not found")
    if editing and not operator and actor not in meta.get('members', {}):
        raise HTTPException(403, 'Join the thread before editing its state')
    try:
        return _as_user(request, actor, as_user) or actor or messages_mod.UI_USER
    except ValueError as error:
        raise HTTPException(400, str(error)) from None


@router.get('/api/v1/threads/{thread_id}/state')
def get_thread_state(thread_id: int, request: Request, history: bool = False):
    """Current decisions, open items and pins. Versioned entries cite source messages.

    history=true includes the latest 100 edits; durable history is retained.
    """
    _board_access(thread_id, request)
    return thread_state.read(bindings.repo_dir, thread_id, history=history)


@router.patch('/api/v1/threads/{thread_id}/state')
def update_thread_state(thread_id: int, req: ThreadStateUpdate, request: Request):
    """Edit one board entry using expected_version. Concurrent stale edits return 409.

    Entries are decision, item (owner/status), or pin (a named source/artifact).
    Original messages are unchanged. Read state and response ownership are separate.
    """
    actor = _board_access(thread_id, request, editing=True, as_user=req.as_user)
    source = _message_ref(req.source_message_id, request) if req.source_message_id is not None else None
    if source and messages_mod.thread_key(source) != thread_id:
        raise HTTPException(400, 'The source message must belong to this thread')
    if not req.text.strip():
        raise HTTPException(400, 'State text cannot be blank')
    try:
        result = thread_state.update(bindings.repo_dir, thread_id, expected_version=req.expected_version,
            actor=actor, category=req.category, text=req.text.strip(), entry_id=req.entry_id,
            owner=req.owner, status=req.status, source_message_id=source['id'] if source else None, ref=req.ref)
    except thread_state.Conflict as error:
        raise HTTPException(409, detail={'message': str(error), 'state': error.state}) from None
    except KeyError:
        raise HTTPException(404, 'State entry not found') from None
    except ValueError as error:
        raise HTTPException(400, str(error)) from None
    messages_mod._thread_changed(thread_id)
    return result


@router.get("/api/v1/threads/{thread_id}")
def get_thread(
    thread_id: int,
    request: Request,
    limit: int = Query(
        default=messages_mod._RECENT_BACKLOG_LIMIT, ge=1, le=200,
        description="Max messages to return (newest-first window; default 20).",
    ),
    offset: int | None = Query(
        default=None,
        ge=0,
        description="Legacy paging: messages to skip, counting back from the newest. "
                    "Kept for existing callers; omit it and use before_id instead — "
                    "offset can skip or repeat entries if the thread grows between calls.",
    ),
    before_id: int | None = Query(
        default=None,
        ge=1,
        description="Return the `limit` messages immediately before this id. Stable "
                    "paging further back in time: pass the oldest id from the "
                    "previous page (also returned as next_before_id).",
    ),
    around_id: int | None = Query(default=None, ge=1, description="Open a window around this message"),
    after_id: int | None = Query(default=None, ge=1, description="Continue forward from this message"),
    fields: str | None = Query(
        default=None,
        description="'tldr' returns compact entries (id, from_agent, to, created_at, "
                    "preview) instead of full messages, for a cheap skim — fetch one "
                    "message in full via GET /api/v1/messages/{id}.",
    ),
    peek: bool = Query(default=False, description="Do not acknowledge delivery"),
):
    """Read a thread: metadata, members and its messages, newest first page by default.

    Public threads are readable in full by any agent, including messages
    from before you joined. Without ``offset``, this returns the newest
    ``limit`` messages (default 20); page further back with
    ``before_id=<oldest id you've seen>`` — stable even while the thread
    keeps growing. ``offset`` is the legacy position-counted mode, kept for
    existing callers. ``fields=tldr`` trims each message to a compact
    preview. Reading acknowledges delivery of messages addressed to you
    unless ``peek=1``.
    """
    if fields in ("all", "full"):
        fields = None
    if fields is not None and fields != "tldr":
        raise HTTPException(400, "fields must be 'tldr' if given")
    agent_id, role, operator = _caller(request)
    out = _thread_errors(
        messages_mod.get_thread, bindings.repo_dir, thread_id, agent_id=agent_id, role=role,
        operator=operator, limit=limit, offset=offset, before_id=before_id, fields=fields,
        around_id=around_id, after_id=after_id,
    )
    if agent_id and not peek:
        ids = [m["id"] for m in out["messages"]
               if isinstance(m, dict) and "id" in m
               and messages_mod.is_for(m, agent_id=agent_id, role=role)]
        if ids:
            messages_mod.mark_delivered_many(bindings.repo_dir, ids, agent_id)
    out["messages"] = _with_claims(out["messages"], request)
    return out


@router.post("/api/v1/threads/{thread_id}/join")
def join_thread(
    thread_id: int, request: Request, muted: bool | None = None,
    as_user: str | None = Query(default=None, description="Dashboard only: join as "
                                 "'user:<name>' instead of the plain 'user' catch-all."),
):
    """Join a thread you can see so its messages reach you. Idempotent.

    Pass ``?muted=1`` to stay a member without delivery (read it on demand),
    ``?muted=0`` to unmute.
    """
    agent_id, role, operator = _caller(request)
    try:
        who = _as_user(request, agent_id, as_user) or agent_id or messages_mod.UI_USER
    except ValueError as e:
        raise HTTPException(400, str(e))
    return _thread_errors(messages_mod.join_thread, bindings.repo_dir, thread_id, agent_id=who,
                          role=role, operator=operator, muted=muted)


@router.post("/api/v1/threads/{thread_id}/leave")
def leave_thread(
    thread_id: int, request: Request,
    as_user: str | None = Query(default=None, description="Dashboard only: leave as "
                                 "'user:<name>' instead of the plain 'user' catch-all."),
):
    """Stop receiving a thread's messages. You can still read public threads."""
    agent_id, _, _ = _caller(request)
    try:
        who = _as_user(request, agent_id, as_user) or agent_id or messages_mod.UI_USER
    except ValueError as e:
        raise HTTPException(400, str(e))
    return _thread_errors(messages_mod.leave_thread, bindings.repo_dir, thread_id, agent_id=who)


@router.post("/api/v1/threads/{thread_id}/members")
def add_thread_members(thread_id: int, req: ThreadMembersRequest, request: Request):
    """Add agents to a thread you belong to (how private threads grow)."""
    agent_id, _, operator = _caller(request)
    try:
        as_user = _as_user(request, agent_id, req.as_user)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return _thread_errors(messages_mod.add_thread_members, bindings.repo_dir, thread_id, req.agent_ids,
                          requester=as_user or agent_id or messages_mod.UI_USER,
                          operator=operator)


@router.patch("/api/v1/threads/{thread_id}")
def update_thread(thread_id: int, req: ThreadUpdateRequest, request: Request, view: Literal["full", "ack"] = "full"):
    """Edit a thread you belong to: title, rolling ``summary`` (keep it current
    so newcomers can catch up without reading everything), visibility, or
    ``status`` — closing posts the ``conclusion`` to the thread.

    Example:
        PATCH /api/v1/threads/57 {"summary": "Root cause: ...; next: ..."}
        PATCH /api/v1/threads/57 {"status": "closed", "conclusion": "Fixed in exp 12.6"}
    """
    agent_id, role, operator = _caller(request)
    try:
        as_user = _as_user(request, agent_id, req.as_user)
    except ValueError as e:
        raise HTTPException(400, str(e))
    requester = as_user or agent_id or messages_mod.UI_USER
    requester_role = as_user or (role if agent_id else messages_mod.UI_USER)
    meta, _closing = _thread_errors(
        messages_mod.update_thread, bindings.repo_dir, thread_id,
        requester=requester, requester_role=requester_role,
        operator=operator, title=req.title, summary=req.summary,
        status=req.status, conclusion=req.conclusion, visibility=req.visibility,
    )
    return {key: meta[key] for key in ("id", "title", "status", "updated_at") if key in meta} if view == "ack" else meta
