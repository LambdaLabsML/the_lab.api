"""Evidence for agent working/idle state. This module never sends nudges."""
from __future__ import annotations
from datetime import datetime, timezone
import json
import concurrent.futures
import os
from pathlib import Path
import socket
import threading
import time
from typing import TypedDict

from . import codex_usage


class Observation(TypedDict):
    last: float
    started: float
    ended: float
    goal: codex_usage.GoalState | None
    provider: str


class PresenceSnapshot(TypedDict):
    future: concurrent.futures.Future[dict] | None
    value: dict | None
    at: float


_tail_cache: dict[str, tuple[tuple[int, int, int], Observation]] = {}
_lock = threading.Lock()
_recent_work: dict[tuple[str, str], float] = {}
IDLE_SECONDS = 300
FRESH_SECONDS = 120


def note_work(repo_dir, agent_id: str, now: float | None = None):
    with _lock:
        _recent_work[(str(repo_dir), agent_id)] = now or time.time()


def _timestamp(value) -> float:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError, OverflowError):
        return 0.


def _tail(path: Path, provider: str) -> Observation:
    stat = path.stat()
    key = str(path)
    fingerprint = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
    with _lock:
        cached = _tail_cache.get(key)
        if cached and cached[0] == fingerprint:
            return cached[1]
    with path.open("rb") as file:
        # Bounded read: roster requests never parse an entire rollout.
        offset = max(0, stat.st_size - 262144)
        file.seek(offset)
        if offset:
            file.readline()
        lines = file.read(262144).splitlines()
    latest = 0.; started = 0.; ended = 0.
    source_goal: codex_usage.GoalState | None = None
    for line in lines:
        try:
            entry = json.loads(line)
            payload = entry.get("payload") or {}
            timestamp = _timestamp(entry.get("timestamp") or entry.get("created_at"))
            if provider == "codex":
                kind = payload.get("type")
                if entry.get("type") == "event_msg" and kind == "task_started":
                    started = max(started, timestamp)
                elif entry.get("type") == "event_msg" and kind in {"task_complete", "turn_aborted"}:
                    ended = max(ended, timestamp)
                elif kind == "thread_goal_updated":
                    goal = payload.get("goal") or payload
                    if isinstance(goal, dict) and goal.get("status"):
                        source_goal = {"status": goal["status"], "updated_at": timestamp}
                if entry.get("type") in {"response_item", "token_usage_record", "turn_context"} or kind in {"token_count", "task_started", "task_complete", "turn_aborted"}:
                    latest = max(latest, timestamp)
            else:
                message = entry.get("message") or {}
                if entry.get("type") in {"assistant", "user"}:
                    latest = max(latest, timestamp)
                    if entry.get("type") == "assistant" and message.get("stop_reason") in {"end_turn", "stop_sequence"}:
                        ended = max(ended, timestamp)
                    else:
                        started = max(started, timestamp)
        except (ValueError, TypeError, AttributeError):
            continue
    result: Observation = {"last": latest, "started": started, "ended": ended, "goal": source_goal, "provider": provider}
    with _lock:
        if len(_tail_cache) > 512:
            _tail_cache.clear()
        _tail_cache[key] = (fingerprint, result)
    return result


def observe(repo_dir: Path, entry: dict, *, claude_dir: Path | None = None, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    sessions = codex_usage.sessions_for(entry.get("worktree", ""))
    goals = codex_usage.goal_states([session["id"] for session in sessions])
    observations: list[Observation] = []
    for session in sessions:
        try:
            observation = _tail(Path(session["path"]), "codex").copy()
            observation["goal"] = goals.get(session["id"]) or observation.get("goal")
            observations.append(observation)
        except OSError:
            pass
    if claude_dir and claude_dir.exists():
        for path in claude_dir.glob("*.jsonl"):
            try:
                observations.append(_tail(path, "claude"))
            except OSError:
                continue
    with _lock:
        api_at = _recent_work.get((str(repo_dir), entry["agent_id"]), 0.)
    last = max([api_at, *[item["last"] for item in observations]], default=0.)
    # Prefer a presently working session over an older paused session. A recent
    # completion in a different conversation cannot hide a concurrent turn.
    working = [item for item in observations if item["started"] > item["ended"] and now - max(item["last"], item["started"]) < 900]
    latest = max(observations, key=lambda item: max(item["last"], (item["goal"] or {}).get("updated_at", 0)), default=None)
    observed_goals = [goal for item in observations if (goal := item["goal"])]
    goal = max(observed_goals, key=lambda goal: goal.get("updated_at", 0), default=codex_usage.GoalState())
    goal_status = goal.get("status")
    state = "unknown"; reason = "No reliable process or session activity evidence"
    pid = entry.get("pid"); host = entry.get("host")
    if pid and host and host in {socket.gethostname(), socket.getfqdn(), "localhost"}:
        try:
            os.kill(int(pid), 0)
        except ProcessLookupError:
            state, reason = "offline", "Registered process is no longer running on this host"
        except (OSError, ValueError):
            pass
    if state != "offline":
        if working:
            state, reason = "working", "Session has a recent started turn without a completion"
        elif goal_status in {"paused", "blocked", "complete", "budget_limited", "usage_limited"}:
            state = {"budget_limited": "limited", "usage_limited": "limited"}.get(goal_status, goal_status)
            reason = f"Codex goal is {goal_status.replace('_', ' ')}"
        elif now - api_at < FRESH_SECONDS and api_at > max((item["ended"] for item in observations), default=0.):
            state, reason = "working", "Recent non-polling lab action"
        elif entry.get("listening"):
            state, reason = "waiting", "Listening for messages; no active turn observed"
        elif observations and not any(item["started"] > item["ended"] for item in observations) and latest is not None and latest["ended"] >= latest["started"] and latest["ended"] > 0:
            if now - max(last, goal.get("updated_at", 0)) >= IDLE_SECONDS:
                state, reason = "idle", "Turn completed and no work observed for five minutes"
            else:
                state, reason = "waiting", "Turn completed recently"
        elif last and now - last < FRESH_SECONDS:
            state, reason = "working", "Recent session output"
    ended = max((item["ended"] for item in observations), default=0.)
    idle_since = max(last, goal.get("updated_at", 0)) if state in {"idle", "paused", "blocked", "complete", "limited"} or (state == "waiting" and ended) else 0
    idle_seconds = max(0, int(now - idle_since)) if idle_since else None
    candidate = state in {"idle", "waiting"} and idle_seconds is not None and idle_seconds >= IDLE_SECONDS and ended > 0
    return {"state": state, "working": state == "working", "goal_status": goal_status,
            "last_activity_at": datetime.fromtimestamp(last, timezone.utc).isoformat() if last else None,
            "idle_since": datetime.fromtimestamp(idle_since, timezone.utc).isoformat() if idle_since else None,
            "idle_seconds": idle_seconds,
            "idle_candidate": candidate, "reason": reason,
            "source": latest["provider"] if latest else "lab" if api_at else "unknown",
            "observed_at": datetime.fromtimestamp(now, timezone.utc).isoformat()}


_presence_pool = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="agent-presence")
_snapshots: dict[tuple, PresenceSnapshot] = {}


def snapshot(repo_dir: Path, entry: dict, *, claude_dir: Path | None = None) -> dict:
    """Roster requests never wait for filesystem or SQLite telemetry reads."""
    key = (str(repo_dir), entry["agent_id"], entry.get("worktree"), entry.get("pid"), entry.get("created_at"))
    now = time.time()
    with _lock:
        item = _snapshots.setdefault(key, {"future": None, "value": None, "at": 0.})
        future = item["future"]
        if future and future.done():
            try:
                item["value"] = future.result()
            except Exception:
                pass
            item["future"] = None
        if item["future"] is None and now - item["at"] >= 10:
            pending = _presence_pool.submit(observe, repo_dir, dict(entry), claude_dir=claude_dir)
            item["future"] = pending
            item["at"] = now
            def completed(future):
                try:
                    result = future.result()
                except Exception:
                    return
                with _lock:
                    previous = item["value"] or {}
                    item["value"] = result
                    item["future"] = None
                    changed = any(previous.get(field) != result.get(field) for field in ("state", "goal_status", "idle_candidate"))
                if changed:
                    try:
                        from . import ws
                        ws.broadcaster.broadcast_soon({"type": "agent_changed", "agent_id": entry["agent_id"], "change": "activity"})
                    except Exception:
                        pass
            pending.add_done_callback(completed)
        value = item["value"]
        if value and now - _timestamp(value.get("observed_at")) < 90:
            return value
        return {"state": "unknown", "working": False, "idle_candidate": False,
                "reason": "Checking session telemetry" if not value else "Session telemetry is stale",
                "source": "unknown", "observed_at": datetime.fromtimestamp(now, timezone.utc).isoformat()}
