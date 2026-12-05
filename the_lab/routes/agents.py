"""CRUD for per-agent worktrees / registry."""
from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path
from typing import TypedDict

from ..client_views import ClientViewRoute

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel

from .. import agent_presence, codex_usage
from .. import agents as agents_mod
from .. import jsonio
from .. import messages as messages_mod
from ..deps import bindings, sanitize_error
from ..git_ops import get_current_branch

_costs_lock = threading.Lock()

router = APIRouter(route_class=ClientViewRoute)


_IDEA_BRANCH_RE = re.compile(r"^idea/(\d+)$")


def _enrich(entry: dict) -> dict:
    """Augment a registry entry with live worktree state.

    Adds ``current_branch`` (the branch currently checked out in the agent's
    worktree) and, when that branch is ``idea/<N>``, a ``current_idea`` block
    summarising which idea the agent is working on. Best-effort — git or
    store errors degrade silently because the registry entry itself is
    still useful.
    """
    out = dict(entry)
    worktree = entry.get("worktree")
    try:
        if worktree and Path(worktree).exists():
            branch = get_current_branch(cwd=worktree)
            out["current_branch"] = branch
            m = _IDEA_BRANCH_RE.match(branch or "")
            if m:
                idea_id = int(m.group(1))
                idea = bindings.store.get_idea(idea_id)
                if idea:
                    out["current_idea"] = {
                        "id": idea["id"],
                        "description": idea.get("description"),
                        "status": idea.get("status"),
                    }
    except Exception:
        pass
    try:
        unread = messages_mod.unread_for(
            bindings.repo_dir, agent_id=entry.get("agent_id"), role=entry.get("role"),
            automatic_only=True,
        )
        out["unread_messages"] = len(unread)
    except Exception:
        out["unread_messages"] = 0
    # Is the agent actively waiting on `the-lab messages` right now?
    try:
        lp = agents_mod.read_listening(bindings.repo_dir).get(entry.get("agent_id"))
        out["last_message_poll"] = lp
        out["listening"] = agents_mod.is_listening(lp)
    except Exception:
        out["listening"] = False
    try:
        exact_claude = Path.home() / ".claude" / "projects" / _worktree_project_dir(worktree) if worktree else None
        out["activity"] = agent_presence.snapshot(bindings.repo_dir, out, claude_dir=exact_claude)
    except Exception:
        out["activity"] = {"state": "unknown", "working": False, "idle_candidate": False,
                           "reason": "Session telemetry unavailable"}
    return out


class RegisterAgentRequest(BaseModel):
    role: str | None = None
    pid: int | None = None
    # Hostname the agent process runs on (pid is only meaningful there).
    host: str | None = None
    resume_agent_id: str | None = None


# Ceiling on simultaneously-registered agents (each holds a git worktree).
try:
    MAX_REGISTERED_AGENTS = int(os.environ.get("THE_LAB_MAX_AGENTS", "") or 64)
except ValueError:
    MAX_REGISTERED_AGENTS = 64


@router.post("/api/v1/agents/register")
def register_agent(req: RegisterAgentRequest, request: Request):
    """Create a per-agent worktree, or reactivate a retained one.

    A new registration branches ``agent_init_<id>`` from the most recent
    active idea branch (or main) and creates ``.the_lab/agents/<id>/``.
    Supplying ``resume_agent_id`` brings that agent back under the same id
    (recreating its worktree at the same path if it was cleaned up); the
    response then includes ``previous_pid``/``previous_host`` when the agent
    was still registered as live.
    Returns ``{agent_id, worktree, branch, parent_branch, role}`` so the caller
    can ``cd`` into the worktree and pass the id via ``X-Agent-Id``.

    The agent is expected to call
    ``DELETE /api/v1/agents/{id}?keep_worktree=true`` on exit. If it crashes,
    ``prune_dead_agents`` retires the entry on the next API server restart
    (when a PID is recorded). Both paths preserve the worktree for resume.

    The response includes ``active_threads``: the most recently active open
    threads the new agent can see (title, summary, last message preview), so
    it can catch up on ongoing discussions and join them
    (``POST /api/v1/threads/{id}/join``) instead of starting from a blank inbox.
    """
    # Cap concurrent registrations. Each one creates a git worktree and a
    # registry entry, and the route was completely unbounded — review made 1000
    # consecutive credential-free registrations with no throttling. A ceiling is
    # more useful than a rate limit here: the resource is worktrees on disk, not
    # requests per second.
    # Resuming takes over an existing id: an identified agent may only resume
    # itself (same ownership rule as the other per-agent routes).
    if req.resume_agent_id:
        _require_own_agent(request, req.resume_agent_id)
    try:
        live = len(agents_mod.list_agents(bindings.repo_dir))
    except Exception:
        live = 0
    already_live = bool(
        req.resume_agent_id
        and agents_mod.lookup_agent(bindings.repo_dir, req.resume_agent_id)
    )
    if live >= MAX_REGISTERED_AGENTS and not already_live:
        raise HTTPException(
            429,
            f"agent registration limit reached ({live}/{MAX_REGISTERED_AGENTS}). "
            "Unregister finished agents (DELETE /api/v1/agents/{id}) or raise "
            "THE_LAB_MAX_AGENTS.",
        )
    try:
        if req.resume_agent_id:
            result = agents_mod.reactivate_agent(
                bindings.repo_dir,
                req.resume_agent_id,
                role=req.role,
                pid=req.pid,
                host=req.host,
            )
        else:
            result = agents_mod.register_agent(
                bindings.repo_dir, bindings.store, role=req.role, pid=req.pid, host=req.host,
            )
    except (KeyError, FileNotFoundError) as e:
        raise HTTPException(404, str(e))
    except Exception as e:
        raise HTTPException(500, f"failed to register agent: {sanitize_error(e)}")
    try:
        from .. import ws as ws_mod
        ws_mod.broadcaster.broadcast_soon({
            "type": "agent_changed",
            "agent_id": result.get("agent_id"),
            "change": "registered",
            "role": result.get("role"),
        })
    except Exception:
        pass
    # Registry entries are shared dicts: never attach response-only keys.
    return {**result, **messages_mod.threads_digest(bindings.repo_dir, agent_id=result.get("agent_id"), role=result.get("role"))}


@router.get("/api/v1/agents")
def list_registered_agents():
    """List all currently registered agents, each enriched with the branch /
    idea they're currently checked out on plus an unread-message count."""
    return [_enrich(e) for e in agents_mod.list_agents(bindings.repo_dir)]


@router.get("/api/v1/agents/past")
def list_past_agents_endpoint(
    page: int | None = Query(
        default=None,
        description="1-based page number. OPT-IN: omit for the existing bare-list "
                    "shape (dashboard-safe); supply to get a paged envelope. "
                    "History holds up to 200 entries.",
    ),
    page_size: int = Query(default=10, description="Items per page when paginating."),
):
    """Return the 200 most recently completed agents."""
    past = agents_mod.list_past_agents(bindings.repo_dir)
    # Pager feedback (OPT-IN): page is None -> unchanged bare list. list_past_agents
    # is already newest-first; sort by completed_at desc to be explicit before slicing.
    if page is not None:
        import math
        total = len(past)
        ordered = sorted(past, key=lambda a: a.get("completed_at", ""), reverse=True)
        start = max(page - 1, 0) * page_size
        return {
            "agents": ordered[start:start + page_size],
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": math.ceil(total / page_size) if page_size > 0 else 0,
        }
    return past


@router.get("/api/v1/agents/costs")
def get_agent_costs():
    """Return per-agent cost + token data for all known agents.

    Cached in ``.the_lab/agent_costs.json``.

    Completed agents are computed once and stored as a flat record.
    Live agents accumulate a ``readings`` list — one entry appended per
    call — so callers can draw a cost-over-time chart as the agent runs.

    Response schema::

        {
          "<agent_id>": {
            // Completed agent — single record at completion time
            "cost": 1.234, "inTok": 120000, "outTok": 8000,
            "ts": "2025-05-28T12:34:56", "live": false
          },
          "<live_agent_id>": {
            // Live agent — time-series of cost snapshots
            "live": true,
            "ts": "2025-05-28T11:00:00",   // creation time (x-axis anchor)
            "readings": [
              {"ts": "2025-05-28T11:05:00", "cost": 0.50, "inTok": 40000, "outTok": 3000},
              {"ts": "2025-05-28T11:06:00", "cost": 1.10, "inTok": 80000, "outTok": 6000}
            ]
          }
        }
    """
    from datetime import datetime, timezone

    cache_path = bindings.repo_dir / ".the_lab" / "agent_costs.json"

    with _costs_lock:
        try:
            cache: dict = json.loads(cache_path.read_text()) if cache_path.exists() else {}
        except Exception:
            cache = {}

    live_agents = agents_mod.list_agents(bindings.repo_dir)
    past_agents = agents_mod.list_past_agents(bindings.repo_dir)
    live_ids = {a["agent_id"] for a in live_agents}

    to_compute: list[dict] = []
    for a in live_agents:
        to_compute.append({**a, "_live": True})
    seen_past: set[str] = set()
    for a in past_agents:
        aid = a["agent_id"]
        # A resumed agent keeps its id, so history can hold many entries for
        # an id that is ALSO live right now (8x for r1rtv on arc3). Those must
        # not be "finalised": each one re-parsed the live agent's whole JSONL
        # dir and overwrote its live readings with a flat record, so every
        # other call cost ~9 full parses and the time series kept resetting.
        if aid in live_ids or aid in seen_past:
            continue
        seen_past.add(aid)
        existing = cache.get(aid, {})
        # Re-compute if: never cached, or was previously live (now finalise it)
        if not existing or existing.get("live") or existing.get("cost_status") == "loading":
            to_compute.append({**a, "_live": False, "_final": bool(existing.get("live"))})

    now_iso = datetime.now(timezone.utc).isoformat()
    changed = False

    for a in to_compute:
        aid = a["agent_id"]
        worktree = a.get("worktree", "")
        is_live = a["_live"]
        ts = a.get("completed_at") or a.get("created_at") or now_iso

        # A live agent gets the previous sample (polls never block). An agent
        # that was live and has stopped is finalised once, from a fresh sample:
        # the previous one predates its last minutes of work.
        if not worktree:
            codex = None
        elif a.get("_final"):
            codex = codex_usage.sample_now(worktree)
        else:
            codex = codex_usage.usage_snapshot(worktree)
        exact_dir = Path.home() / ".claude" / "projects" / _worktree_project_dir(worktree)
        # Never charge a Codex agent for an unrelated shared Claude project.
        project_dir = exact_dir if codex and exact_dir.exists() else None if codex else _find_agent_project_dir(worktree) if worktree else None
        since = None
        if project_dir and project_dir != exact_dir:
            if not is_live:
                continue
            try:
                since = datetime.fromisoformat(a.get("created_at") or "").timestamp()
            except ValueError:
                pass
        try:
            claude = _parse_jsonl_dir(project_dir, since=since)["totals"] if project_dir else None
            if claude and not claude["sessions"]:
                claude = None
            if not claude and codex is None:
                # A Codex agent whose first sample found no session must not
                # stay "loading" for ever (the dashboard retries every 5 s).
                if cache.get(aid, {}).get("cost_status") == "loading":
                    cache[aid] = {**cache[aid], "cost_status": "no_usage"}
                    changed = True
                continue
            if codex and codex.get("cost_status") == "loading":
                if aid in cache:
                    cache[aid] = {**cache[aid], "cost_status": "loading"}
                else:
                    cache[aid] = {"live": is_live, "ts": ts, "cost": None, "inTok": 0, "outTok": 0,
                                  "provider": "codex", "cost_status": "loading", "cost_estimated": True}
                changed = True
                continue
            t = _combine_usage(claude, codex)
            details = {k: v for k, v in t.items() if k not in ("cost_usd", "input_tokens", "output_tokens")}
            if not (t["input_tokens"] > 0 or t["output_tokens"] > 0 or (t["cost_usd"] or 0) > 0):
                continue

            if is_live:
                # Append a new reading to the time-series
                existing = cache.get(aid, {})
                readings = existing.get("readings", [])
                readings.append({
                    "ts": now_iso,
                    "cost": t["cost_usd"],
                    "inTok": t["input_tokens"],
                    "outTok": t["output_tokens"],
                })
                readings = readings[-500:]  # cap history
                cache[aid] = {"live": True, "ts": ts, "readings": readings, **details}
            else:
                # Completed — single flat record
                cache[aid] = {
                    "cost": t["cost_usd"],
                    "inTok": t["input_tokens"],
                    "outTok": t["output_tokens"],
                    "ts": ts,
                    "live": False, **details,
                }
            changed = True
        except Exception:
            pass

    # Finalise any agent that was live but has now completed:
    # Convert its readings to a flat completed record using the last reading.
    for aid, entry in list(cache.items()):
        if entry.get("live") and aid not in live_ids:
            readings = entry.get("readings", [])
            last = readings[-1] if readings else {}
            cache[aid] = {**{k: v for k, v in entry.items() if k not in {"readings", "live"}},
                "cost": last.get("cost", 0),
                "inTok": last.get("inTok", 0),
                "outTok": last.get("outTok", 0),
                "ts": entry.get("ts", now_iso),
                "live": False,
            }
            changed = True

    if changed:
        with _costs_lock:
            try:
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                from ..deps import DEMO_MODE
                if not DEMO_MODE:  # demo: sample in memory, never persist
                    jsonio.write_json(cache_path, cache)
            except Exception:
                pass

    return cache


def _combine_usage(claude: dict | None, codex: dict | None) -> dict:
    """One agent's cost record from its Claude and/or Codex usage.

    ``inTok`` (``input_tokens``) counts every prompt token for both
    providers: uncached input plus cache reads and cache writes; the cached
    subsets are reported separately. ``cost_usd`` is None when tokens were
    counted for a model without a price (``cost_status: price_unknown``).
    Amounts are always estimates from recorded tokens, never a bill.
    """
    t = {"cost_usd": 0.0, "input_tokens": 0, "output_tokens": 0, "cachedInTok": 0,
         "cacheWriteInTok": 0, "reasoningOutTok": 0, "models": [], "unpriced_models": []}
    complete = True
    if claude:
        t["input_tokens"] += claude["input_tokens"] + claude["cache_read_tokens"] + claude["cache_creation_tokens"]
        t["output_tokens"] += claude["output_tokens"]
        t["cachedInTok"] += claude["cache_read_tokens"]
        t["cacheWriteInTok"] += claude["cache_creation_tokens"]
        t["models"] += claude.get("models", [])
        t["unpriced_models"] += claude.get("unpriced_models", [])
        complete = complete and claude.get("cost_complete", True) and claude.get("cost_usd") is not None
        t["cost_usd"] += claude.get("cost_usd") or 0
    if codex:
        t["input_tokens"] += codex.get("input_tokens", 0)  # includes cached input
        t["output_tokens"] += codex.get("output_tokens", 0)  # includes reasoning
        t["cachedInTok"] += codex.get("cached_input_tokens", 0)
        t["cacheWriteInTok"] += codex.get("cache_write_input_tokens", 0)
        t["reasoningOutTok"] += codex.get("reasoning_output_tokens", 0)
        t["models"] += codex.get("models", [])
        t["unpriced_models"] += codex.get("unpriced_models", [])
        complete = complete and codex.get("cost_usd") is not None
        t["cost_usd"] += codex.get("cost_usd") or 0
    t["provider"] = "mixed" if claude and codex else "codex" if codex else "claude"
    t["cost_usd"] = round(t["cost_usd"], 6) if complete else None
    t["cost_complete"] = complete
    t["cost_status"] = "ready" if complete else "price_unknown" if t["unpriced_models"] else "incomplete"
    t["cost_estimated"] = True
    t["pricing_basis"] = (codex_usage.PRICING_BASIS if not claude else CLAUDE_PRICING_BASIS if not codex
                          else CLAUDE_PRICING_BASIS + "; " + codex_usage.PRICING_BASIS)
    return t


def _require_own_agent(request: Request, agent_id: str) -> None:
    """Reject cross-agent access to another agent's record, output or history.

    These routes took the target id purely from the URL and never compared it
    to the caller, so any agent could read or delete any other agent's session
    (review demonstrated agent B deleting agent A using only B's own header).

    The rule: a caller that identifies itself with ``X-Agent-Id`` may only act
    on ITSELF. A caller that asserts no agent identity is the operator — the
    dashboard and CLI manage agents that way — and keeps full access.

    Note this is an *ownership* check, not authentication: ``X-Agent-Id`` is
    self-asserted, so it stops accidental and casual cross-agent access, not a
    caller who lies about being someone else. Real separation needs per-agent
    credentials (tracked as the token-scoping work in the same review).
    """
    caller = getattr(request.state, "agent_id", None)
    if caller and caller != agent_id:
        raise HTTPException(
            403,
            f"agent '{caller}' may not act on agent '{agent_id}'. "
            "Omit X-Agent-Id to manage agents as the operator.",
        )


@router.get("/api/v1/agents/{agent_id}")
def get_agent(agent_id: str, request: Request):
    """Return a single agent's registry entry (enriched), or 404."""
    _require_own_agent(request, agent_id)
    entry = agents_mod.lookup_agent(bindings.repo_dir, agent_id)
    if not entry:
        raise HTTPException(404, f"agent '{agent_id}' not registered")
    return _enrich(entry)


@router.delete("/api/v1/agents/{agent_id}")
def unregister_agent(
    agent_id: str,
    request: Request,
    keep_branch: bool = True,
    keep_worktree: bool = True,
):
    """Retire an agent while preserving its worktree by default.

    Operators can pass ``keep_worktree=false`` for deliberate cleanup.
    """
    _require_own_agent(request, agent_id)
    if not agents_mod.unregister_agent(
        bindings.repo_dir,
        agent_id,
        keep_branch=keep_branch,
        keep_worktree=keep_worktree,
    ):
        raise HTTPException(404, f"agent '{agent_id}' not registered")
    try:
        from .. import ws as ws_mod
        ws_mod.broadcaster.broadcast_soon({
            "type": "agent_changed",
            "agent_id": agent_id,
            "change": "removed",
        })
    except Exception:
        pass
    return {
        "status": "unregistered",
        "agent_id": agent_id,
        "worktree_preserved": keep_worktree,
    }


@router.get("/api/v1/agents/{agent_id}/output")
def get_agent_output(
    agent_id: str,
    request: Request,
    tail: int = Query(default=0, description="Return only the last N lines (0 = all)"),
):
    """Return the timestamped output log for an agent session.

    Written by the-lab-agent while the agent is running. Each line is prefixed
    with a UTC timestamp so the caller can scroll back through the session.
    Returns plain text; 404 if no log exists yet.

    Example:
        GET /api/v1/agents/mkn23/output?tail=100
    """
    _require_own_agent(request, agent_id)
    entry = agents_mod.lookup_agent(bindings.repo_dir, agent_id)
    if not entry:
        raise HTTPException(404, f"agent '{agent_id}' not registered")
    worktree = entry.get("worktree")
    if not worktree:
        raise HTTPException(404, "agent has no worktree")
    try:
        if Path(agent_id).name != agent_id or "\\" in agent_id or "\x00" in agent_id:
            raise ValueError("invalid agent id")
        root = Path(worktree).resolve() / ".the_lab" / "agents" / agent_id
        log_path = (root / "output.log").resolve()
        if root.resolve() != root or root not in log_path.parents:
            raise ValueError("output leaves agent folder")
    except (OSError, RuntimeError, ValueError):
        raise HTTPException(403, "access denied")
    if not log_path.exists():
        raise HTTPException(404, "output log not found — agent may not have started yet")
    text = log_path.read_text(errors="replace")
    if tail:
        lines = text.splitlines(keepends=True)
        text = "".join(lines[-tail:])
    return PlainTextResponse(text)


def _worktree_project_dir(worktree: str) -> str:
    """Return the Claude Code project-directory name for a given worktree path.

    Claude Code names project subdirectories by replacing every non-alphanumeric
    character in the absolute path with ``-``.  Example::

        /lambda/nfs/.../agents/abc12
        → -lambda-nfs----agents-abc12
    """
    return re.sub(r"[^a-zA-Z0-9]", "-", worktree)


def _find_agent_project_dir(worktree: str) -> Path | None:
    """Return the specific Claude Code JSONL project directory for this worktree.

    JSONL files always land in the REAL ``~/.claude/projects/`` on the host,
    regardless of whether the agent is sandboxed (bwrap sets a different HOME
    but the host home is still writable inside the namespace).

    Tries multiple candidate paths in order:
    1. Exact worktree path hash (correct for agents launched with fixed code).
    2. Repo root hash — worktrees live at ``<repo>/.the_lab/agents/<id>``; older
       agents were launched with cwd=repo_root so their JSONL lands there.
    3. Brute-force scan: find the project dir whose most-recent JSONL was created
       closest to the agent's worktree mtime (last-resort fallback).
    """
    projects_root = Path.home() / ".claude" / "projects"
    if not projects_root.exists():
        return None

    # Candidate 1: exact worktree hash
    target = projects_root / _worktree_project_dir(worktree)
    if target.exists():
        return target

    # Candidate 2: repo root (strip /.the_lab/agents/<id> suffix if present)
    wt_path = Path(worktree)
    try:
        # Typical layout: <repo>/.the_lab/agents/<agent_id>
        # Walk up looking for a directory that has .git or .the_lab at root
        candidate = wt_path
        for _ in range(4):
            candidate = candidate.parent
            if (candidate / ".git").exists() or (candidate / ".the_lab").exists():
                repo_target = projects_root / _worktree_project_dir(str(candidate))
                if repo_target.exists():
                    return repo_target
                break
    except Exception:
        pass

    return None


# USD per 1M tokens: (input, output, cache_read), Anthropic API list prices
# (claude-api skill price table, checked 2026-12-05). Cache writes bill at
# 1.25x input for the 5-minute TTL and 2x input for the 1-hour TTL (Claude
# Code writes 1-hour entries on subscription logins). Each assistant message
# is priced by the model recorded in it. A model that is not in the table is
# NOT priced as another model: its tokens are counted and the cost is
# reported as unknown.
_MODEL_PRICES = {
    "claude-fable-5-2":  (8.00, 40.00, 0.20),
    "claude-mythos-5-2": (8.00, 40.00, 0.20),
    "claude-fable-5-1":  (10.00, 50.00, 0.25),
    "claude-mythos-5-1": (10.00, 50.00, 0.25),
    "claude-fable-5":    (10.00, 50.00, 1.00),
    "claude-opus-5-5":   (4.00, 20.00, 0.20),
    "claude-opus-5":     (5.00, 25.00, 0.50),
    "claude-opus-4-8":   (5.00, 25.00, 0.50),
    "claude-opus-4-7":   (5.00, 25.00, 0.50),
    "claude-opus-4-6":   (5.00, 25.00, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10),
    "claude-sonnet-5":   (2.00, 10.00, 0.20),
    "claude-sonnet-4-6": (3.00, 15.00, 0.30),
    "claude-haiku-5-5":  (0.10, 0.50, 0.01),
    "claude-haiku-4-5":  (1.00, 5.00, 0.10),
}
# Models with a second rate card for long prompts: (threshold, prices).
_LONG_PROMPT_PRICES = {"claude-haiku-5-5": (100_000, (0.50, 2.50, 0.05))}
# Fast mode (usage.speed == "fast") bills 2x standard on these models.
_FAST_MODELS = {"claude-opus-5-5", "claude-fable-5-2", "claude-mythos-5-2", "claude-opus-5", "claude-opus-4-8"}
CLAUDE_PRICING_BASIS = ("API-equivalent estimate from recorded tokens (model, cache reads, 5-minute and "
                        "1-hour cache writes); not a subscription charge")


def _price_key(model: str | None) -> str | None:
    if not model:
        return None
    if model in _MODEL_PRICES:
        return model
    # A dated snapshot of a listed id ("claude-haiku-4-5-20251001").
    dated = re.fullmatch(r"(.+)-\d{8}", model)
    return dated.group(1) if dated and dated.group(1) in _MODEL_PRICES else None


def _tok(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _usage_parts(usage: dict, model: str | None) -> list[tuple[dict, str | None]]:
    """Billable parts of one message's usage.

    ``usage.iterations`` itemises every sampling step of the request (a
    server-side compaction, a refusal fallback); top-level usage covers only
    the step that produced the message, so the iterations are summed when
    present. Each iteration may name its own model.
    """
    iterations = usage.get("iterations")
    if isinstance(iterations, list) and iterations and all(isinstance(it, dict) for it in iterations):
        return [(it, it.get("model") or model) for it in iterations]
    return [(usage, model)]


def _part_tokens(usage: dict) -> tuple[int, int, int, int, int]:
    """(input, output, cache_read, cache_write, cache_write_1h) of one part."""
    created = _tok(usage.get("cache_creation_input_tokens"))
    split = usage.get("cache_creation")
    one_hour = min(_tok(split.get("ephemeral_1h_input_tokens")), created) if isinstance(split, dict) else 0
    return (_tok(usage.get("input_tokens")), _tok(usage.get("output_tokens")),
            _tok(usage.get("cache_read_input_tokens")), created, one_hour)


def _usage_cost(usage: dict, model: str | None) -> float | None:
    """USD for one usage part, or None when the model (or speed) has no price."""
    key = _price_key(model)
    if key is None:
        return None
    inp, out, cread = _MODEL_PRICES[key]
    i, o, cr, cc, cc1h = _part_tokens(usage)
    long_card = _LONG_PROMPT_PRICES.get(key)
    if long_card and i + cr + cc > long_card[0]:
        inp, out, cread = long_card[1]
    multiplier = 1
    if usage.get("speed") == "fast":
        if key not in _FAST_MODELS:
            return None
        multiplier = 2
    return (i * inp + o * out + cr * cread + (cc - cc1h) * inp * 1.25 + cc1h * inp * 2) * multiplier / 1_000_000

# Incremental per-file parse state for Claude Code session JSONL files.
# Session files are append-only and a live agent's file reaches 100+ MB, so
# re-reading and json-parsing every line on each /agents/costs poll cost
# seconds. Keyed by path; the value is the running totals up to ``offset``
# (bytes, always at a line boundary). A file that shrank or was replaced
# (inode change) is re-parsed from scratch; a grown file parses only its tail.
# ``by_id`` keeps each message's numbers so that a message present in two
# files of one agent (a forked or copied session) is counted once.
_ClaudeSessionState = TypedDict("_ClaudeSessionState", {
    "ino": int,
    "offset": int,
    "in": int,
    "out": int,
    "cache_read": int,
    "cache_create": int,
    "cache_create_1h": int,
    "msgs": int,
    "started_at": str | None,
    "cost": float,
    "seen": set[str],
    "by_id": dict,
})


class _ClaudeSessionSummary(TypedDict):
    session_id: str
    started_at: str | None
    message_count: int
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_creation_tokens: int
    cost_usd: float | None


_session_parse_cache: dict[str, _ClaudeSessionState] = {}
_session_parse_lock = threading.Lock()


def _parse_session_file(jsonl: Path, st: os.stat_result) -> _ClaudeSessionState:
    key = str(jsonl)
    with _session_parse_lock:
        prev = _session_parse_cache.get(key)
    if prev is None or st.st_ino != prev["ino"] or st.st_size < prev["offset"]:
        state: _ClaudeSessionState = {"ino": st.st_ino, "offset": 0, "in": 0, "out": 0,
                 "cache_read": 0, "cache_create": 0, "cache_create_1h": 0, "msgs": 0, "started_at": None,
                 "cost": 0.0, "seen": set(), "by_id": {}}
    elif st.st_size == prev["offset"]:
        return prev
    else:
        # copy-on-write: concurrent readers keep a stable view
        state = {**prev, "seen": set(prev["seen"]), "by_id": dict(prev["by_id"])}
    with open(jsonl, "rb") as fh:
        fh.seek(state["offset"])
        chunk = fh.read(st.st_size - state["offset"])
    # Only consume complete lines; a partially-written last line is picked up
    # on a later call once its newline lands.
    cut = chunk.rfind(b"\n")
    if cut < 0:
        return state
    chunk = chunk[:cut + 1]
    base = state["offset"]
    state["offset"] += len(chunk)
    position = 0
    for raw in chunk.split(b"\n"):
        line_at = base + position
        position += len(raw) + 1
        if not raw.strip():
            continue
        try:
            entry = json.loads(raw)
        except ValueError:  # JSONDecodeError / UnicodeDecodeError
            continue
        if not isinstance(entry, dict):
            continue
        # Timestamp — use the first one we see
        ts = entry.get("timestamp") or entry.get("created_at")
        if ts and not state["started_at"]:
            state["started_at"] = ts
        if entry.get("type") in ("user", "assistant"):
            state["msgs"] += 1
        # Usage lives inside entry["message"]["usage"] for assistant turns
        msg = entry.get("message")
        usage = (
            (msg.get("usage") if isinstance(msg, dict) else None)
            or entry.get("usage")
            or {}
        )
        if not isinstance(usage, dict) or not usage:
            continue
        # Claude Code writes one line per content block of an assistant
        # message, each repeating the same message id and usage: count each
        # message's usage once (summing per line over-counted ~2x).
        mid = msg.get("id") if isinstance(msg, dict) else None
        if mid:
            if mid in state["seen"]:
                continue
            state["seen"].add(mid)
        model = msg.get("model") if isinstance(msg, dict) else None
        tokens = [0, 0, 0, 0, 0]
        cost: float | None = 0.0
        unpriced: str | None = None
        try:
            for part, part_model in _usage_parts(usage, model):
                counts = _part_tokens(part)
                tokens = [a + b for a, b in zip(tokens, counts)]
                price = _usage_cost(part, part_model)
                if price is None:
                    if any(counts[:4]):
                        unpriced = str(part_model or "unknown")
                else:
                    cost += price
        except (AttributeError, TypeError):
            continue
        if unpriced:
            cost = None
        state["in"] += tokens[0]
        state["out"] += tokens[1]
        state["cache_read"] += tokens[2]
        state["cache_create"] += tokens[3]
        state["cache_create_1h"] += tokens[4]
        state["cost"] += cost or 0.0
        state["by_id"][mid or f"~{st.st_ino}:{line_at}"] = (*tokens, cost, unpriced or model)
    with _session_parse_lock:
        _session_parse_cache[key] = state
    return state


def _claude_files(project_dir: Path) -> list[tuple[str, Path, os.stat_result]]:
    """(session id, file, stat) for the agent's transcripts, newest first.

    Subagent transcripts (``<session>/subagents/*.jsonl``, written by Claude
    Code's Task tool) belong to their parent session.
    """
    files = []
    for jsonl in [*project_dir.glob("*.jsonl"), *project_dir.glob("*/subagents/*.jsonl")]:
        try:
            files.append((jsonl.stem if jsonl.parent == project_dir else jsonl.parent.parent.name,
                          jsonl, jsonl.stat()))
        except OSError:
            continue
    files.sort(key=lambda f: f[2].st_mtime, reverse=True)
    return files


def _parse_jsonl_dir(project_dir: Path, since: float | None = None) -> dict:
    """Parse all JSONL session files inside ONE Claude project directory.

    Returns a summary dict:
    - sessions: list, newest-first, each with session_id, started_at,
      message_count, input_tokens, output_tokens, cache_read_tokens,
      cache_creation_tokens, cost_usd
    - totals: aggregated across all sessions, plus models, unpriced_models
      and cost_complete. ``cost_usd`` is None when tokens of a model without
      a price were counted ("tokens counted, price unknown").

    ``since`` — optional Unix timestamp; JSONL files modified before this
    time are skipped.  Used when multiple agents share the same project dir
    (repo-root fallback) to filter to only the current agent's sessions.

    Parsing is incremental per file (see ``_parse_session_file``): repeated
    calls only read the bytes appended since the previous call. A message
    found in more than one file is counted once.
    """
    per_session: dict[str, dict] = {}
    seen: set[str] = set()
    models: set[str] = set()
    unpriced: set[str] = set()
    for session_id, jsonl, st in _claude_files(project_dir):
        # Skip files that predate this agent's registration (repo-root fallback)
        if since is not None and st.st_mtime < since:
            continue
        try:
            state = _parse_session_file(jsonl, st)
        except Exception:
            continue
        s = per_session.setdefault(session_id, {"started_at": None, "msgs": 0, "tok": [0, 0, 0, 0, 0],
                                                "cost": 0.0, "complete": True})
        if jsonl.parent == project_dir:
            s["started_at"] = state["started_at"]
        s["msgs"] += state["msgs"]
        for mid, (i, o, cr, cc, cc1h, cost, model) in state["by_id"].items():
            if mid in seen:
                continue
            seen.add(mid)
            s["tok"] = [a + b for a, b in zip(s["tok"], (i, o, cr, cc, cc1h))]
            if model and model != "<synthetic>":
                models.add(model)
            if cost is None:
                s["complete"] = False
                unpriced.add(model or "unknown")
            else:
                s["cost"] += cost

    sessions: list[_ClaudeSessionSummary] = []
    cache_1h = 0
    complete = True
    for session_id, s in per_session.items():
        i, o, cr, cc, cc1h = s["tok"]
        if not (i or o or cr or cc):
            continue  # empty / unstarted session
        cache_1h += cc1h
        complete = complete and s["complete"]
        sessions.append({
            "session_id":          session_id,
            "started_at":          s["started_at"],
            "message_count":       s["msgs"],
            "input_tokens":        i,
            "output_tokens":       o,
            "cache_read_tokens":   cr,
            "cache_creation_tokens": cc,
            "cost_usd":            round(s["cost"], 6) if s["complete"] else None,
        })

    totals = {
        "sessions":              len(sessions),
        "message_count":         sum(s["message_count"]           for s in sessions),
        "input_tokens":          sum(s["input_tokens"]            for s in sessions),
        "output_tokens":         sum(s["output_tokens"]           for s in sessions),
        "cache_read_tokens":     sum(s["cache_read_tokens"]       for s in sessions),
        "cache_creation_tokens": sum(s["cache_creation_tokens"]   for s in sessions),
        "cache_creation_1h_tokens": cache_1h,
        "cost_usd":              round(sum(s["cost_usd"] or 0     for s in sessions), 6) if complete else None,
        "cost_complete":         complete,
        "models":                sorted(models),
        "unpriced_models":       sorted(unpriced),
    }
    return {"sessions": sessions, "totals": totals}


@router.get("/api/v1/agents/{agent_id}/history")
def get_agent_history(agent_id: str, request: Request):
    """Return parsed Claude Code conversation history for an agent session.

    Works for both live agents (in the registry) and past agents (in
    history.json).  Locates JSONL files via the worktree path recorded at
    registration time.
    """
    _require_own_agent(request, agent_id)
    # Try live registry first, then fall back to completed-agent history
    entry = agents_mod.lookup_agent(bindings.repo_dir, agent_id)
    if not entry:
        past = agents_mod.list_past_agents(bindings.repo_dir)
        entry = next((a for a in past if a.get("agent_id") == agent_id), None)
    if not entry:
        raise HTTPException(404, f"agent '{agent_id}' not found in registry or history")

    worktree = entry.get("worktree")
    if not worktree:
        raise HTTPException(404, "agent has no worktree recorded")

    codex = codex_usage.usage_snapshot(worktree)
    if codex:
        summaries = codex.get("session_summaries", [])
        return {
            "provider": "codex", "cost_estimated": True, "cost_status": codex.get("cost_status", "ready"),
            "sessions": [{**item, "cache_read_tokens": item.get("cached_input_tokens", 0),
                          "cache_creation_tokens": item.get("cache_write_input_tokens", 0)} for item in summaries],
            "totals": {"sessions": codex.get("sessions", 0), "message_count": sum(item["message_count"] for item in summaries),
                       "input_tokens": codex.get("input_tokens", 0), "output_tokens": codex.get("output_tokens", 0),
                       "cache_read_tokens": codex.get("cached_input_tokens", 0), "cache_creation_tokens": codex.get("cache_write_input_tokens", 0),
                       "cost_usd": codex.get("cost_usd")},
        }

    # Determine whether the project dir is the exact worktree hash (ideal) or a
    # fallback repo-root dir shared by many agents.
    #
    # Exact match  → always usable; reliable per-agent attribution.
    # Fallback dir → shared by many agents (old agents run with cwd=repo_root).
    #   • Live agent  : best-effort with a ``since`` cutoff (single session active,
    #                   so the latest JSONL is almost certainly ours).
    #   • Past agent  : unreliable — multiple past agents share the same dir and
    #                   were often launched in parallel, so ``since`` can't
    #                   separate them.  Return 404 rather than wrong shared data.
    exact_dir = Path.home() / ".claude" / "projects" / _worktree_project_dir(worktree)
    project_dir = _find_agent_project_dir(worktree)
    if not project_dir:
        raise HTTPException(
            404,
            f"no Claude history found for this agent — "
            f"expected ~/.claude/projects/{_worktree_project_dir(worktree)}/",
        )

    is_live = agents_mod.lookup_agent(bindings.repo_dir, agent_id) is not None
    is_fallback = project_dir != exact_dir

    if is_fallback and not is_live:
        # Past agent using a shared fallback dir — attribution is ambiguous.
        raise HTTPException(
            404,
            f"no per-agent Claude history found for past agent '{agent_id}' "
            f"(shared project dir cannot be attributed reliably)",
        )

    since: float | None = None
    if is_fallback:
        # Live agent in fallback dir — filter by agent creation time (best-effort)
        created_at = entry.get("created_at")
        if created_at:
            try:
                from datetime import datetime
                dt = datetime.fromisoformat(created_at)
                since = dt.timestamp()
            except Exception:
                pass

    return _parse_jsonl_dir(project_dir, since=since)
