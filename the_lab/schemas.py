"""Pydantic request schemas shared across route modules."""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ResourceItem(BaseModel):
    url: str
    label: str = ""


class NewIdeaRequest(BaseModel):
    # None  → infer parent from the currently checked-out branch
    # []    → no parent (root idea, branched from main)
    # [..]  → explicit parents
    parent_ids: list[int] | None = None
    description: str
    auto_checkout: bool = True
    # Pin the new idea branch to an exact commit instead of branching from
    # whatever HEAD the parent/base branch happens to be at. When set, the
    # branch is created with a plain ``git branch`` (update-ref), NEVER
    # checked out anywhere — auto_checkout is ignored — so this never touches
    # the caller's worktree or leaves a "carry-over" auto-commit on it.
    # Only valid with zero or one parent (a multi-parent merge inherently
    # needs a working tree). Full commit SHA required.
    commit: str | None = Field(
        default=None,
        description=(
            "Full commit SHA to point the new idea branch at directly, "
            "without checking anything out. Mutually exclusive with multiple "
            "parent_ids; forces auto_checkout to be ignored (always False)."
        ),
    )


class SuggestIdeaRequest(BaseModel):
    description: str
    parent_ids: list[int] = []
    priority: Literal["normal", "high"] = "normal"
    resources: list[ResourceItem] = []


class AdoptRequest(BaseModel):
    agent_note: str | None = None


class ResourceRequirements(BaseModel):
    model_config = ConfigDict(extra="forbid")
    units: int | None = Field(default=None, ge=0, strict=True,
        description="Units reserved for this experiment, e.g. 1 or 8 GPUs when kind='gpu'. Omit (or legacy 0) to use the pool's default. Must be an integer, not a boolean.")
    # kind: "gpu" | "cpu" | "none" | "any" (or None) — None/any matches any
    # resource. Most experiments don't need to pin to a specific kind; vLLM
    # client experiments in particular share a host-side server and just
    # consume queue width.
    kind: Literal["gpu", "cpu", "none", "any"] | None = None
    tags: list[str] = []


class ReparentRequest(BaseModel):
    """Move an idea under other parents in the idea graph (POST /ideas/{id}/reparent)."""
    model_config = ConfigDict(extra="forbid")
    parent_ids: list[int] = Field(
        ..., description="New parents; [] makes the idea a root (branched from the default branch)."
    )
    rebase: bool = Field(
        True,
        description="Also rebase the idea's branch onto the new parent's branch (single parent only). "
        "false only re-hangs the idea in the graph and leaves git alone.",
    )
    note: str | None = Field(None, description="Optional reason, saved in the idea's note about the move.")


class NewExperimentRequest(BaseModel):
    # Unknown top-level fields are a 422, not a silent drop. Pydantic's
    # default (extra="ignore") is exactly how a "flat" meta — hyperparameters
    # the caller meant to nest under ``meta`` but flattened at the top level
    # instead — went missing with no error (idea 1007).
    model_config = ConfigDict(extra="forbid")

    description: str
    meta: dict | None = Field(
        default=None,
        description=(
            "Arbitrary caller-supplied config/hyperparameters for this run. "
            "Must be a JSON object (not flattened into the request body). "
            "Keys the Lab itself writes at runtime (see LAB_WRITTEN_META_KEYS) "
            "are rejected here — the Lab owns those."
        ),
    )
    script_content: str | None = Field(
        default=None, description="Full shell script body to run (``#!/bin/bash...``).")
    tags: list[str] = Field(default=[], description="Free-form labels for filtering/comparison.")
    auto_start: bool | None = None  # legacy, still accepted (ignored — queue handles it)
    priority: int = Field(default=0, description="Higher runs first among queued experiments.")
    requirements: ResourceRequirements | None = Field(
        default=None, description="Resource constraints (unit count/kind/tags) for scheduling.")
    depends_on: list[str] = Field(
        default=[], description="Experiment labels that must finish before this one is dispatched.")
    depends_on_success: bool = Field(
        default=True, description="If true, a failed dependency blocks this experiment too.")


class BatchExperimentEntry(BaseModel):
    """One experiment within a batch-create request's ``metas`` list."""
    model_config = ConfigDict(extra="forbid")

    label: str | None = Field(default=None, description="Advisory label; recorded as meta.requested_label.")
    meta: dict | None = Field(default=None, description="Per-experiment config/hyperparameters (JSON object).")
    tags: list[str] | None = None
    description: str | None = None


class BatchCreateExperimentsRequest(BaseModel):
    """Body of ``POST /ideas/{idea_id}/experiments/batch``."""
    model_config = ConfigDict(extra="forbid")

    shared_script_content: str | None = Field(
        default=None, description="Script body shared by every entry in metas.")
    metas: list[BatchExperimentEntry] = Field(
        description="One entry per experiment to create; each may override meta/tags/description.")


class CloneExperimentRequest(BaseModel):
    """Body of ``POST /experiments/clone``: create new experiment(s) that
    copy an existing run's settings and script, with overrides applied on
    top."""
    model_config = ConfigDict(extra="forbid")

    clone_of: str = Field(description="Label or id of the source experiment to clone (e.g. '1026.1').")
    overrides: dict | None = Field(
        default=None,
        description=(
            "Meta keys to change relative to the source. Applied after "
            "lab-written runtime keys are stripped from the copied meta; "
            "overrides may not set lab-written runtime keys either."
        ),
    )
    seed: int | None = Field(
        default=None,
        description="If set, written to meta.seed (incremented per clone when count>1).",
    )
    count: int = Field(default=1, ge=1, le=50, description="Number of clones to create.")
    commit: str | None = Field(
        default=None,
        description=(
            "Full commit SHA to pin the clone(s) to, instead of inheriting "
            "the source idea branch's HEAD at dispatch time."
        ),
    )
    description: str | None = Field(
        default=None, description="Description for the clone(s); defaults to 'clone of <source>'.")
    tags: list[str] | None = Field(
        default=None, description="Tags for the clone(s); defaults to the source's tags.")


class PriorityRequest(BaseModel):
    priority: int


class QueueConfigRequest(BaseModel):
    paused: bool | None = None
    dispatch_interval_s: float | None = None


class ResourceRequest(BaseModel):
    name: str
    kind: str = "local"
    unit_kind: str = "gpu"
    capacity: int = 1
    jobs_per_unit: float = 1.0
    tags: list[str] = []
    executor_config: dict = {}


class StartExperimentRequest(BaseModel):
    timeout: float | None = None


class NoteRequest(BaseModel):
    text: str
    level: str = "observation"
    resources: list[ResourceItem] = []


class ConcludeRequest(BaseModel):
    conclusion: str


class AbandonRequest(BaseModel):
    reason: str


class ReopenRequest(BaseModel):
    reason: str


class SandboxConfigRequest(BaseModel):
    enabled: bool = True
    allowlist: list[str] = []
    denylist: list[str] = []
    file_rw: list[str] = []
    file_ro: list[str] = []
    disable_password: str | None = Field(default=None, max_length=1024)
    new_disable_password: str | None = Field(default=None, min_length=1, max_length=1024)


class AnalyzeRequest(BaseModel):
    experiment_ids: list[int]
    script: str
    args: list[str] = []


class ChatRequest(BaseModel):
    messages: list[dict]


class TaskRequest(BaseModel):
    text: str


class RenameTagRequest(BaseModel):
    old: str
    new: str


class UpdateTagsRequest(BaseModel):
    add: list[str] = []
    remove: list[str] = []


class _SummaryRequest(BaseModel):
    @field_validator("text", mode="before", check_fields=False, json_schema_input_type=str | list[str])
    @classmethod
    def join_body_words(cls, value):
        if isinstance(value, list):
            if not all(isinstance(word, str) for word in value):
                raise ValueError("text words must be strings")
            parts = []
            previous = ""
            for word in value:
                if not word:
                    continue
                if previous and not previous.endswith(("\n", "\r")) and not word.startswith(("\n", "\r")):
                    parts.append(" ")
                parts.append(word)
                previous = word
            return "".join(parts)
        return value

    @field_validator("tldr", mode="before", check_fields=False, json_schema_input_type=str | list[str] | None)
    @classmethod
    def join_summary_words(cls, value):
        if isinstance(value, list):
            if not all(isinstance(word, str) for word in value):
                raise ValueError("tldr words must be strings")
            return " ".join(word.strip() for word in value if word.strip())
        return value


class ResponseRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    policy: Literal['single', 'each'] = Field(default='single', description='One accountable answer, or one answer from each named responder. Discussion needs no request.')
    responders: list[str] = Field(default_factory=list, max_length=100, description='Agent IDs or user:<name>. Empty uses the resolved direct audience, frozen when posted.')


class MessageRequest(_SummaryRequest):
    to: str | None = Field(
        default=None,
        description=(
            "Recipient: 'agent:<id>' (one agent), 'role:<role>' (every agent "
            "with that role), 'all' (every agent), 'user' (every human — the "
            "catch-all, before accounts exist), 'user:<name>' (one named "
            "human — see GET /api/v1/humans for who's known), or "
            "'thread:<id>' (the thread's members). May be omitted when "
            "thread_id or in_reply_to is given — the message then goes to "
            "that thread."
        ),
    )
    text: str = Field(
        default="",
        description=(
            "Message body: a string or words joined with spaces. Array entries "
            "containing newlines preserve line breaks and code indentation. "
            "May be omitted/blank if tldr is given — the tldr "
            "then stands in as the body too."
        ),
    )
    tldr: str | None = Field(
        default=None,
        description=(
            "Optional concise, one-line summary: a string or an array of words "
            "joined with spaces (recommended for reliable word spacing). Used for inbox and event "
            "previews. Kept short (500 chars): a longer one is stored "
            "truncated at a word boundary, with a warning in the response."
        ),
    )
    notify: list[str] = Field(default_factory=list, max_length=100, description='Explicit agent IDs or user:<name> to notify without subscribing them. @agent mentions also notify in public threads.')
    request: ResponseRequest | None = Field(default=None, description='Optional question needing a single answer or individual answers from each responder.')
    answers: int | str | None = Field(default=None, description='Explicitly answer this request: numeric ID, msg/<id>, or msg/<thread>/<id>. A discussion reply alone does not close a request.')
    in_reply_to: int | str | None = Field(
        default=None,
        description="Message ID, msg/<id>, or msg/<thread>/<id> this replies to. Inherits its thread_id "
                    "unless you pass a contradictory one.",
    )
    thread_id: int | None = Field(
        default=None,
        description="Id of an existing thread (its root message's id) to post "
                    "into. Normally inferred from in_reply_to or to='thread:<id>' — "
                    "only needed on its own, e.g. {thread_id, text} with no 'to'.",
    )
    references: list[dict] = Field(
        default=[],
        description="Explicit handles this message is about, e.g. "
                    "[{'kind':'idea','id':42}, {'kind':'experiment','id':'12.3'}, "
                    "{'kind':'resource','path':'reports/x.md'}]. Mentions like "
                    "Typed msg/27149 and thread/6463 handles, plus 'exp 12.3' or 'idea 42', are added automatically "
                    "when they exist.",
    )
    as_user: str | None = Field(
        default=None,
        description="Dashboard only: the operator's name slug "
                    "([a-z0-9][a-z0-9_-]{0,31}), e.g. 'david'. Stamps the message as "
                    "'user:<name>' instead of the plain 'user' catch-all. Ignored "
                    "for agent callers — an agent can never post as a human.",
    )


class _MessageIdsRequest(BaseModel):
    @field_validator('ids', mode='before', check_fields=False)
    @classmethod
    def validate_ids(cls, value):
        from .message_refs import message_id
        if isinstance(value, list):
            for ident in value:
                message_id(ident)
        return value


class MessageAckRequest(_MessageIdsRequest):
    ids: list[int | str] = Field(min_length=1, max_length=200, description="Positive message IDs or msg/<id> / msg/<thread>/<id> references (max 200).")
    delivered: bool = Field(default=False, description="Acknowledge delivery only when explicitly true; does not mark read.")
    read: bool = Field(default=False, description="Mark read only when explicitly true; independent of delivery.")


class MessageReadRequest(_MessageIdsRequest):
    ids: list[int | str] = Field(min_length=1, max_length=200, description='Message IDs or msg/<id> / msg/<thread>/<id> references. All are validated before anything is marked read.')


class RequestUpdate(BaseModel):
    status: Literal['open', 'withdrawn']
    as_user: str | None = None


class ThreadStateUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    expected_version: int = Field(ge=0, description='Version returned by get_thread_state; stale edits return 409 with current state.')
    entry_id: str | None = Field(default=None, max_length=40)
    category: Literal['decision', 'item', 'pin']
    text: str = Field(min_length=1, max_length=1000)
    owner: str | None = Field(default=None, max_length=100)
    status: Literal['open', 'done', 'superseded'] = 'open'
    source_message_id: int | str | None = None
    ref: str | None = Field(default=None, max_length=500)
    as_user: str | None = None


class MessageClaimRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["acquire", "renew", "release", "complete"] = Field(
        default="acquire", description="Acquire before answering a targeted question; renew during long work, complete after answering, or release when yielding.")
    ttl_seconds: int = Field(default=3600, ge=60, le=86400,
        description="Lease duration in seconds (default one hour); expired active claims may be acquired by another agent.")
    result_message_id: int | None = Field(default=None, ge=1,
        description="On completion, the message containing the answer, in the same thread.")
    as_user: str | None = Field(default=None, description='Dashboard only: named human accepting or answering a request.')


class ThreadCreateRequest(_SummaryRequest):
    title: str = Field(description="Short thread title (max 200 chars).")
    text: str = Field(description="The opening message's body: a string or words joined with spaces. Newline entries preserve Markdown and code indentation.")
    tldr: str | None = Field(
        default=None,
        description="Optional one-line summary: string or array of words joined with spaces "
                    "(recommended for reliable spacing). For the opening message (same "
                    "500-char soft limit as MessageRequest.tldr).",
    )
    visibility: str = Field(
        default="public",
        description="'public': every agent can find, read and join it. "
                    "'private': only 'members' (and the creator) can.",
    )
    members: list[str] = Field(
        default=[], description="Agent ids to add as members; they receive "
                                 "messages posted to this thread.",
    )
    announce: bool = Field(
        default=False,
        description="If true, send the opening message to 'all' once so every "
                    "agent is notified; otherwise others discover it via "
                    "GET /threads?q=<topic>. Only valid for public threads.",
    )
    notify: list[str] = Field(default_factory=list, max_length=100, description='Additional identities to notify; mentions also notify without subscribing.')
    request: ResponseRequest | None = Field(default=None, description='Optional single-answer or each-person response checklist on the opening message.')
    references: list[dict] = Field(
        default=[], description="Same shape as MessageRequest.references, for "
                                 "the opening message.",
    )
    as_user: str | None = Field(
        default=None, description="Same as MessageRequest.as_user: dashboard-only "
                    "name slug, stamping the creator as 'user:<name>'.",
    )


class ThreadUpdateRequest(BaseModel):
    title: str | None = Field(default=None, description="New title (max 200 chars).")
    summary: str | None = Field(
        default=None,
        description="Rolling summary so newcomers can catch up without reading "
                    "every message; keep it current.",
    )
    status: str | None = Field(default=None, description="'open' or 'closed'. "
                                "Closing posts 'conclusion' (if given) to the thread.")
    conclusion: str | None = Field(
        default=None, description="Outcome text posted to the thread when closing it.")
    visibility: str | None = Field(default=None, description="'public' or 'private'.")
    as_user: str | None = Field(
        default=None, description="Same as MessageRequest.as_user: attributes this "
                    "edit (and any closing message) to 'user:<name>'.",
    )


class ThreadMembersRequest(BaseModel):
    agent_ids: list[str] = Field(description="Agent ids to add as members of this thread.")
    as_user: str | None = Field(
        default=None, description="Same as MessageRequest.as_user: attributes the "
                    "add to 'user:<name>'.",
    )


class RequeueRequest(BaseModel):
    reason: str = "preempted"
    job_id: str | None = None
    restart_count: int | None = None


class SlurmDoneRequest(BaseModel):
    exit_code: int = 0
    job_id: str | None = None
    restart_count: int | None = None


class DashboardInboxQuery(BaseModel):
    """Browser-local identity/read state for a read-only dashboard query."""
    as_user: str | None = None
    aliases: list[str] = Field(default_factory=list)
    sent_ids: list[int] = Field(default_factory=list)
    read_ids: list[int] = Field(default_factory=list)
    saved_threads: list[int] = Field(default_factory=list)
    saved_focus: dict[str, int] = Field(default_factory=dict)
    view: Literal["for_you", "mine", "all", "saved", "replies"] = "for_you"
    unread_only: bool = False
    saved_only: bool = False
    response_status: Literal['all', 'waiting', 'answered'] = 'all'
    q: str = ""
    status: Literal["all", "open", "closed"] = "all"
    sender: str = ""
    before_id: int | None = Field(default=None, ge=1)
    limit: int = Field(default=30, ge=1, le=100)


class DashboardReadScope(BaseModel):
    as_user: str | None = None
    aliases: list[str] = Field(default_factory=list)
    sent_ids: list[int] = Field(default_factory=list)
    thread_id: int | None = Field(default=None, ge=1)
    through_id: int | None = Field(default=None, ge=1)


class DashboardConversationQuery(BaseModel):
    layout: Literal['timeline', 'replies'] = 'timeline'
    parent_id: int | None = Field(default=None, ge=1)
    read_ids: list[int] = Field(default_factory=list)
    aliases: list[str] = Field(default_factory=list)
    context: bool = False
    as_user: str | None = None
    audience: Literal["all", "me", "users"] = "all"
    sent_ids: list[int] = Field(default_factory=list)
    before_id: int | None = Field(default=None, ge=1)
    after_id: int | None = Field(default=None, ge=1)
    around_id: int | None = Field(default=None, ge=1)
    limit: int = Field(default=80, ge=1, le=200)
