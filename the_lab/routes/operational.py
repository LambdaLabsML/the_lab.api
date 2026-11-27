"""Operational endpoints: task, config, sandbox, stats, chat, debug."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time as _time
from pathlib import Path
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from anthropic.types import MessageParam

from ..client_views import client_data, redact_text

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, StreamingResponse

from .. import jsonio
from ..response_views import conditional_json, json_bytes
from ..deps import (
    bindings,
    _INTERNAL_META_KEYS,
    _read_task,
    _write_task,
    _read_metric_directions,
)
from ..prompts import (
    DEFAULT_ROLE,
    InvalidRoleError,
    list_roles,
    read_prompt,
    validate_role,
)
from ..sandbox import (
    list_observed_accesses,
    load_sandbox_config,
    save_sandbox_config,
    sandbox_capabilities,
)
from ..schemas import (
    TaskRequest,
    SandboxConfigRequest,
    ChatRequest,
)
from ..store import Store

logger = logging.getLogger(__name__)

router = APIRouter()


# --- Instructions ---

_PROMPT_API_PATH = Path(__file__).parent.parent / "PROMPT_api.md"


@router.get("/api/v1/instructions")
def get_instructions(request: Request, role: str | None = None, include_api: bool = True, section: str | None = None):
    """Return the combined project instructions (PROMPT<.role>.md + PROMPT_api.md).

    Role-specific prompts live in ``.the_lab/`` — ``PROMPT.md`` for the
    default role, ``PROMPT.<role>.md`` for named roles. Pass ``?role=<name>``
    to select one. When the requested role doesn't exist, the default
    prompt is returned along with the list of available roles so the
    caller can retry with a valid name.

    PROMPT_api.md ships with the_lab and is appended to every response.

    Example:
        GET /api/v1/instructions?role=instructor
        -> {"content": "...", "role": "instructor"}

        GET /api/v1/instructions?role=typo     # role doesn't exist
        -> {"content": "<default content>", "role": "default",
            "requested_role": "typo",
            "available_roles": ["default", "instructor", "worker"]}
    """
    if section not in {None, "project", "api", "all"}:
        raise HTTPException(400, "section must be project, api or all")
    if section is not None:
        include_api = section in {"api", "all"}
    requested = role
    resolved = role if role else DEFAULT_ROLE
    # Validate role syntax — invalid syntax falls back to default, not an error.
    if resolved != DEFAULT_ROLE:
        try:
            validate_role(resolved)
        except InvalidRoleError:
            resolved = DEFAULT_ROLE

    content = read_prompt(bindings.repo_dir, resolved)
    fell_back = False
    if content is None and resolved != DEFAULT_ROLE:
        fell_back = True
        resolved = DEFAULT_ROLE
        content = read_prompt(bindings.repo_dir, DEFAULT_ROLE)

    parts = []
    if content and section != "api":
        parts.append(f"# Problem\n\n{content.strip()}")
    if include_api and _PROMPT_API_PATH.exists():
        parts.append(_PROMPT_API_PATH.read_text().strip())

    response: dict = {
        "content": "\n\n---\n\n".join(parts),
        "role": resolved,
    }
    if not include_api:
        response["api_reference"] = "GET /api/v1/instructions?section=api"
    # Hint back which roles exist if the caller asked for something unknown
    # and we actually have more than just the default configured.
    if fell_back:
        roles = [r["role"] for r in list_roles(bindings.repo_dir)]
        if len(roles) > 1:
            response["requested_role"] = requested
            response["available_roles"] = roles
    return conditional_json(request, response)


# --- Current task ---

@router.get("/api/v1/task")
def get_task():
    """Get the current task (default direction when no ideas are suggested).

    Returns the task text and when it was last updated, or ``null`` if no
    task is set.

    Example:
        GET /api/v1/task
        -> {"text": "Focus on improving group_accuracy on problem 066", "updated_at": "..."}
    """
    return _read_task()


@router.put("/api/v1/task")
def set_task(req: TaskRequest):
    """Set or update the current task.

    The task acts as a standing directive for agents when there are no
    suggested ideas to adopt. Set an empty ``text`` to clear it.

    Example:
        PUT /api/v1/task {"text": "Explore cascade strategies with swarm_size=7"}
        -> {"text": "Explore cascade strategies...", "updated_at": "..."}
    """
    task_path = bindings.repo_dir / ".the_lab" / "task.json"
    if not req.text.strip():
        if task_path.exists():
            task_path.unlink()
            # Invalidate caches that embed the task (list_ideas, backlog).
            bindings.store._version += 1
        return None
    return _write_task(req.text.strip())


# --- Dashboard config ---

@router.get("/api/v1/config")
def get_dashboard_config():
    """Dashboard UI defaults for this project.

    Reads ``.the_lab/dashboard.json`` from the repo root. Any key present
    in this file is used as the default for new users (before localStorage
    overrides). Missing file or missing keys -> empty defaults.

    Supported keys: ``tagFilters``, ``tagFilterMode``, ``selectedMetric``,
    ``colorMode``, ``improvementsOnly``, ``reverseTime``, ``showAbandoned``,
    ``showConcluded``, ``showRunning``.

    Example ``.the_lab/dashboard.json``:
        {"tagFilters": ["held-out"], "selectedMetric": "accuracy_per_mtoken"}
    """
    from ..deps import DEMO_MODE
    config_path = bindings.repo_dir / ".the_lab" / "dashboard.json"
    out: dict = {}
    if config_path.exists():
        try:
            out = json.loads(config_path.read_text())
        except (json.JSONDecodeError, OSError):
            out = {}
    if DEMO_MODE:
        out["demo"] = True
    return out


# --- Metric directions ---

@router.get("/api/v1/config/metric-directions")
def get_metric_directions():
    """Get custom metric direction overrides.

    Returns a dict mapping metric key → "minimize" | "maximize".
    These override the default pattern-based inference.
    Missing file returns an empty dict (all defaults apply).

    Example:
        GET /api/v1/config/metric-directions
        -> {"my_custom_score": "maximize", "some_loss": "minimize"}
    """
    return _read_metric_directions()


@router.post("/api/v1/config/metric-directions")
def set_metric_directions(directions: dict):
    """Set custom metric direction overrides.

    Keys are metric names, values must be "minimize" or "maximize".
    Overwrites the full config (use GET first to merge with existing).

    Example:
        POST /api/v1/config/metric-directions
        {"ttft_p50_ms": "minimize", "custom_accuracy": "maximize"}
        -> {"ttft_p50_ms": "minimize", "custom_accuracy": "maximize"}
    """
    for k, v in directions.items():
        if v not in ("minimize", "maximize"):
            raise HTTPException(400, f"Invalid direction '{v}' for key '{k}': must be 'minimize' or 'maximize'")
    path = bindings.repo_dir / ".the_lab" / "metric_directions.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    jsonio.write_json(path, directions)
    return directions


# --- Reload from disk ---

@router.post("/api/v1/reload")
def reload_from_disk():
    """Rescan ``.the_lab/experiments`` and replace the server's in-memory state.

    The server loads ideas, notes and experiments once at startup; use this
    after editing or adding files on disk to pick them up without a restart.
    Queued/running experiments whose files vanished are kept (reported in
    ``kept_active_missing_on_disk``) so live jobs aren't orphaned. Writes block
    while the scan runs. 422 if any file fails to parse (state unchanged).
    For a single experiment prefer ``POST /experiments/{ref}/reload``.

    Example:
        POST /api/v1/reload
        -> {"ideas": 41, "experiments": 212, "added": ["41.1"], "removed": [],
            "kept_active_missing_on_disk": []}
    """
    try:
        result = bindings.store.reload_all()
    except ValueError as e:
        raise HTTPException(422, str(e))
    try:
        from .. import ws as ws_mod
        ws_mod.broadcaster.broadcast_soon({"type": "lab_reloaded", **{k: result[k] for k in ("ideas", "experiments")}})
    except Exception:
        pass
    return result


# --- Sandbox ---

@router.get("/api/v1/sandbox")
def get_sandbox_state():
    config = load_sandbox_config(bindings.repo_dir)
    capabilities = sandbox_capabilities()
    observed = list_observed_accesses(bindings.repo_dir)
    return {
        **config,
        "capabilities": capabilities,
        "observed": observed,
    }


@router.put("/api/v1/sandbox")
def update_sandbox_state(req: SandboxConfigRequest):
    try:
        config = save_sandbox_config(
            bindings.repo_dir,
            {
                "enabled": req.enabled,
                "allowlist": req.allowlist,
                "denylist": req.denylist,
                "file_rw": req.file_rw,
                "file_ro": req.file_ro,
            },
            password=req.disable_password or "",
            new_password=req.new_disable_password,
        )
    except PermissionError as exc:
        raise HTTPException(403, "Sandbox policy could not be changed with these credentials") from exc
    except ValueError as exc:
        # Rejected by the bind denylist (mounting /, a home dir, a system root).
        raise HTTPException(400, str(exc))
    capabilities = sandbox_capabilities()
    observed = list_observed_accesses(bindings.repo_dir)
    return {
        **config,
        "capabilities": capabilities,
        "observed": observed,
    }


# --- API Stats ---

@router.get("/api/v1/events")
async def get_events(
    request: Request,
    since: int = Query(default=0, ge=0, description="Return only events with seq > since. 0 = everything still buffered."),
    timeout: float = Query(default=25.0, ge=0, le=60, description="Long-poll: seconds to wait when no newer events exist yet. 0 = return immediately."),
    types: str | None = Query(default=None, description="Comma-separated event types to include (e.g. experiment_finished,message_received). Others are filtered out."),
    after_seq: int | None = Query(default=None, ge=0, description="Resume cursor; takes precedence over since and Last-Event-ID."),
    tail: bool = Query(default=False, description="Start at the current event sequence, without replaying history."),
    recent: bool = Query(default=False, description="Bootstrap a new snapshot-based client from the retained event ring instead of the journal. Resume subsequent polls with the returned seq."),
):
    """Drain the server event stream over plain HTTP — the WS fallback.

    Same events, same ``seq``/``ts`` envelope, same ring buffer as
    ``/api/v1/ws``: push and pull are two drains of one stream, so any
    client that can't hold a WebSocket (proxy strips upgrades, older
    runtime, curl) can long-poll this instead::

        GET /api/v1/events?since=0            -> {"events":[...], "seq": 42, ...}
        GET /api/v1/events?since=42&timeout=25  (blocks until something new)

    A new dashboard with authoritative REST snapshots can bootstrap with
    ``recent=true&timeout=0`` for the same retained history as a fresh socket.
    Explicit ``since=0`` / ``after_seq=0`` keep journal replay by default.

    Pass the returned ``seq`` as the next ``since``. ``oldest`` is the
    oldest seq still buffered — if your ``since`` is older than that, you
    missed events and should resnapshot via the REST endpoints.
    """
    from .. import ws as ws_mod

    broadcaster = ws_mod.broadcaster
    if after_seq is not None:
        since = after_seq
    elif "since" not in request.query_params and request.headers.get("last-event-id"):
        try:
            since = int(request.headers["last-event-id"])
            if since < 0:
                raise ValueError
        except ValueError:
            raise HTTPException(422, "Last-Event-ID must be a nonnegative integer")
    if tail:
        since = broadcaster.sequence
    type_filter = None
    if types:
        type_filter = {t.strip() for t in types.split(",") if t.strip()}

    def _visible(evs: list[dict]) -> list[dict]:
        if type_filter is None:
            return evs
        return [e for e in evs if e.get("type") in type_filter]

    async def _envelope(events: list[dict], last_seq: int) -> Response:
        ring = broadcaster.replay_since(0)
        oldest = ring[0]["seq"] if ring else None

        def publish() -> Response:
            # Explicit historical resumes can contain the entire journal.
            # Keep redaction AND JSON encoding off the event loop, and send
            # the encoded entity directly rather than walking it again in
            # FastAPI's response encoder.
            envelope = {"events": client_data(events), "seq": last_seq,
                        "oldest": oldest, "now": _time.time()}
            return Response(json_bytes(envelope), media_type="application/json")

        return await asyncio.to_thread(publish)

    # Subscribe BEFORE replaying so an event landing in between reaches the
    # queue instead of falling into the gap; dedupe by seq afterwards.
    q = broadcaster.subscribe()
    try:
        if recent:
            # Match a fresh WebSocket's bounded bootstrap, including history
            # used by the activity feed. Snapshot the ring and its high-water
            # mark together, after subscribing and before yielding the loop.
            replayed = broadcaster.replay_since(since)
            last_seq = max(since, broadcaster.sequence)
        else:
            replayed = await asyncio.get_event_loop().run_in_executor(
                None, broadcaster.replay_with_journal, since)
            last_seq = max([since, *(e.get("seq", 0) for e in replayed)])
        events = _visible(replayed)
        if events or timeout <= 0:
            return await _envelope(events, last_seq)

        deadline = asyncio.get_event_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_event_loop().time()
            if remaining <= 0:
                return await _envelope([], last_seq)
            try:
                ev = await asyncio.wait_for(q.get(), timeout=remaining)
            except asyncio.TimeoutError:
                return await _envelope([], last_seq)
            batch = [ev]
            while True:  # drain whatever arrived in the same burst
                try:
                    batch.append(q.get_nowait())
                except asyncio.QueueEmpty:
                    break
            fresh = _visible([e for e in batch if e.get("seq", 0) > last_seq])
            last_seq = max([last_seq, *(e.get("seq", 0) for e in batch)])
            if fresh:
                return await _envelope(fresh, last_seq)
            # everything was filtered out — keep waiting for a match
    finally:
        broadcaster.unsubscribe(q)


@router.get("/api/v1/stats")
def get_api_stats(
    pattern_length: int = Query(default=2, ge=2, le=5, description="Length of call patterns to return (2=pairs, 3=triples, etc.)"),
    since_hours: float | None = Query(default=None, gt=0, description="Filter call counts, sizes and traffic to the last N hours (hourly buckets; patterns remain all-time)."),
    source: str | None = Query(default=None, description="Filter comprehensive traffic telemetry: agent, mcp, dashboard or internal. Legacy counters remain unchanged."),
):
    """Get API endpoint usage statistics.

    Returns per-endpoint call counts and the most common sequential call
    patterns. Use ``pattern_length`` to control the sequence length:
    2 for pairs (A->B), 3 for triples (A->B->C), up to 5.

    Example:
        GET /api/v1/stats?pattern_length=3
        -> {"total_calls": 5048, "pattern_length": 3,
            "calls": [{"endpoint": "GET /api/v1/digest", "count": 420}, ...],
            "patterns": [{"sequence": "digest -> suggested -> new", "count": 80}, ...]}
    """
    if source not in {None, "agent", "mcp", "dashboard", "internal"}:
        raise HTTPException(400, "source must be agent, mcp, dashboard or internal")
    result = bindings.stats.get_stats(pattern_length=pattern_length, since_hours=since_hours, source=source)
    # Older telemetry includes arbitrary request payloads. Apply the current
    # publication policy to these records too.
    from ..api_telemetry import safe_query
    result["history"] = [
        {**row, "body": "", "query": safe_query(str(row.get("query") or "").encode())}
        for row in bindings.stats.get_history(limit=100)
    ]
    return result


@router.post("/api/v1/stats/import")
def import_api_stats(data: dict):
    """Import/merge external stats (e.g. from backfill script).

    Accepts ``{"calls": {...}, "patterns": {...}, "patterns_by_n": {"2": {...}, "3": {...}}}``
    and merges them into the current running stats.
    """
    bindings.stats.merge(
        data.get("calls", {}),
        data.get("patterns", {}),
        patterns_by_n=data.get("patterns_by_n"),
        reset=bool(data.get("reset")),
    )
    bindings.stats.flush()
    return {"status": "ok", "total_calls": bindings.stats.get_stats()["total_calls"]}


# --- Debug chart test page ---

_CHART_TEST_HTML = """\
<!DOCTYPE html>
<html><head><title>Chart Test</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4"></script>
</head><body style="background:#0d1117;color:#c9d1d9;font-family:monospace;padding:20px">
<h3>Chart.js Test</h3>
<div id="status">Loading chart-data...</div>
<div style="height:300px;background:#161b22;border:1px solid #30363d;padding:10px">
  <canvas id="test-chart"></canvas>
</div>
<script>
fetch('/api/v1/chart-data').then(r=>r.json()).then(d=>{
  const exps=d.experiments.filter(e=>e.metrics&&e.metrics.accuracy_per_mtoken!==undefined);
  exps.sort((a,b)=>(a.finished_at||'').localeCompare(b.finished_at||''));
  document.getElementById('status').textContent=
    'Loaded '+exps.length+' experiments with accuracy_per_mtoken';
  new Chart(document.getElementById('test-chart'),{
    type:'line',
    data:{
      labels:exps.map(e=>'exp/'+e.id),
      datasets:[{label:'accuracy_per_mtoken',
        data:exps.map(e=>e.metrics.accuracy_per_mtoken),
        borderColor:'#58a6ff',pointRadius:4,pointBackgroundColor:'#58a6ff',tension:0}]
    },
    options:{responsive:true,maintainAspectRatio:false,
      scales:{y:{ticks:{color:'#8b949e'}},x:{ticks:{color:'#8b949e',maxRotation:0,autoSkip:true}}}}
  });
}).catch(e=>{document.getElementById('status').textContent='ERROR: '+e.message});
</script></body></html>
"""


@router.get("/debug/chart-test", response_class=HTMLResponse, include_in_schema=False)
def chart_test_page():
    """Minimal Chart.js test page -- for debugging chart rendering issues."""
    return _CHART_TEST_HTML


# --- Chat ---

_CHAT_SYSTEM_PROMPT = """\
You are a research assistant for a project tracked in The Lab. \
Below is the complete project state. Cite specific idea/experiment IDs, \
highlight config differences, and be precise with numbers.\
"""


def _build_chat_context() -> str:
    """Serialize the full project state into structured text for an LLM."""
    all_ideas = client_data(bindings.store.list_ideas())
    all_exps = client_data(bindings.store.list_all_experiments())
    exps_by_idea: dict[int, list[dict]] = {}
    for exp in all_exps:
        exps_by_idea.setdefault(exp["idea_id"], []).append(exp)
    lines: list[str] = []
    lines.append(f"# Project: {len(all_ideas)} ideas, {len(all_exps)} experiments\n")
    for idea in all_ideas:
        iid = idea["id"]
        parents = ", ".join(f"#{p}" for p in idea.get("parent_ids", [])) or "root"
        lines.append(f"## Idea #{iid} [{idea.get('status')}] \"{idea.get('description', '')}\"")
        lines.append(f"  Parents: {parents}")
        if idea.get("conclusion"):
            lines.append(f"  Conclusion: \"{idea['conclusion']}\"")
        for note in bindings.store.get_notes(iid, levels=Store.ALL_LEVELS):
            lines.append(f"  [{note.get('level', 'observation')}] \"{note['text']}\"")
        for exp in sorted(exps_by_idea.get(iid, []), key=lambda e: e.get("created_at", "")):
            line = f"  #{exp['id']} [{exp.get('status')}] \"{exp.get('description', '')}\""
            if exp.get("metrics"):
                line += f"  metrics: {{{', '.join(f'{k}: {v}' for k, v in exp['metrics'].items() if v is not None)}}}"
            meta = {k: v for k, v in (exp.get("meta") or {}).items() if k not in _INTERNAL_META_KEYS}
            if meta:
                line += f"  meta: {{{', '.join(f'{k}: {v}' for k, v in meta.items())}}}"
            lines.append(line)
        lines.append("")
    return redact_text("\n".join(lines))


@router.get("/api/v1/chat/status")
def chat_status():
    """Check whether the chat feature is available."""
    return {"available": bool(os.environ.get("ANTHROPIC_API_KEY"))}


def _chat_message_params(messages: list[dict]) -> list[MessageParam]:
    """Narrow provider-required fields while preserving supported rich content."""
    result: list[MessageParam] = []
    for message in messages:
        role = message.get("role")
        if role == "user":
            provider_role: Literal["user", "assistant"] = "user"
        elif role == "assistant":
            provider_role = "assistant"
        else:
            raise HTTPException(422, "chat messages require a user/assistant role and content")
        content = message.get("content")
        if not isinstance(content, (str, list)):
            raise HTTPException(422, "chat messages require text or content blocks")
        result.append({"role": provider_role, "content": content})
    return result


@router.post("/api/v1/chat")
async def chat(req: ChatRequest):
    """Ask a question about the research project using Claude. Streams SSE."""
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise HTTPException(501, "ANTHROPIC_API_KEY not set")
    try:
        import anthropic
    except ImportError:
        raise HTTPException(501, "anthropic package not installed")
    provider_messages = _chat_message_params(req.messages)
    context = _build_chat_context()
    system = _CHAT_SYSTEM_PROMPT + "\n---\n\n" + context
    client = anthropic.Anthropic(api_key=api_key)

    async def _stream():
        try:
            with client.messages.stream(
                model="claude-sonnet-4-20250514", max_tokens=4096,
                system=system, messages=provider_messages,
            ) as stream:
                for text in stream.text_stream:
                    yield f"data: {json.dumps({'type': 'text', 'text': text})}\n\n"
            yield 'data: {"type": "done"}\n\n'
        except Exception as e:
            logger.exception("Chat stream error")
            yield f"data: {json.dumps({'type': 'error', 'error': str(e)})}\n\n"

    return StreamingResponse(_stream(), media_type="text/event-stream")
