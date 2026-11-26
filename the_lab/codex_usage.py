"""Read-only Codex session telemetry. Usage scans run off the HTTP request path.

Local rollout/SQLite schemas are optional implementation details: missing or
unrecognised telemetry yields unknown, never a fabricated zero-dollar bill.
"""
from __future__ import annotations
import concurrent.futures
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
import shutil
import tempfile
import threading
import time
from datetime import datetime, timezone
from typing import TypedDict


class SessionUsage(TypedDict):
    inode: int
    offset: int
    model: str | None
    tier: str | None
    started_at: str | None
    responses: int
    totals: dict[str, int]
    by_model: dict[tuple[str, str, bool], dict[str, int]]
    seen: set[str]
    foreign_usage: bool


class GoalState(TypedDict, total=False):
    status: str
    updated_at: float

# Standard API-equivalent estimates, USD per million (input, cached, output).
# https://developers.openai.com/api/docs/pricing, checked 2026-10-22.
PRICES = {"gpt-6.1-sol": (2., .1, 10.), "gpt-6-astra": (10., 1., 50.),
          "gpt-6-luna": (.1, .01, .5), "gpt-6-sol": (2., .2, 10.), "gpt-5.6-sol": (4., .4, 20.), "gpt-5.6": (4., .4, 20.),
          "gpt-5.3-codex": (1.75, .175, 14.)}
_FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens", "cache_write_input_tokens")
_lock = threading.RLock()
_files: dict[str, SessionUsage] = {}
_samples: dict[str, dict] = {}
_discovery: dict[str, tuple[float, list[dict]]] = {}
_executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="codex-usage")


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def _database(name: str) -> Path | None:
    paths = list(codex_home().glob(name + "_*.sqlite"))
    return max(paths, key=lambda p: int(p.stem.rsplit("_", 1)[-1]) if p.stem.rsplit("_", 1)[-1].isdigit() else 0, default=None)


def _connect(path: Path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.2)


@contextmanager
def _snapshot(path: Path):
    """Query a private local DB/WAL snapshot, avoiding cross-host SQLite locks.

    Source files are only read. Changed file identities/sizes/mtimes reject a
    copy; SQLite validates committed WAL frames locally. Scratch files are
    private to this user and removed after the read.
    """
    def fingerprint():
        values: list[tuple[int, int, int] | None] = []
        for source in (path, Path(str(path) + "-wal")):
            try:
                stat = source.stat()
                if stat.st_size > 64 * 1024 * 1024:
                    raise OSError("Codex metadata database exceeds snapshot budget")
                values.append((stat.st_ino, stat.st_size, stat.st_mtime_ns))
            except FileNotFoundError:
                values.append(None)
        return values
    for attempt in range(2):
        with tempfile.TemporaryDirectory(prefix="the-lab-codex-index-") as directory:
            before = fingerprint()
            target = Path(directory) / path.name
            try:
                shutil.copyfile(path, target)
                wal = Path(str(path) + "-wal")
                if before[1]:
                    shutil.copyfile(wal, Path(str(target) + "-wal"))
                if before != fingerprint():
                    continue
                with closing(_connect(target)) as connection:
                    yield connection
                return
            except FileNotFoundError:
                if attempt:
                    raise
    raise OSError("Codex metadata changed during snapshot")


def sessions_for(worktree: str) -> list[dict]:
    """Attribute sessions by their recorded cwd, never by coincidental mtime."""
    if not worktree:
        return []
    root = Path(worktree).resolve()
    key = str(codex_home()) + ":" + str(root)
    with _lock:
        cached = _discovery.get(key)
        if cached and time.monotonic() - cached[0] < 15:
            return cached[1]
    rows = []
    indexed = False
    db = _database("state")
    try:
        if db:
            with _snapshot(db) as connection:
                # Parameterised exact/prefix matching; % and _ in paths are literal.
                escaped = str(root).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                result = connection.execute("SELECT id,rollout_path,model FROM threads WHERE cwd=? OR cwd LIKE ? ESCAPE '\\'", (str(root), escaped + "/%"))
                rows = [{"id": r[0], "path": r[1], "model": r[2]} for r in result]
                indexed = True
    except (sqlite3.Error, OSError):
        pass
    if not indexed:
        for path in (codex_home() / "sessions").glob("**/*.jsonl"):
            try:
                with path.open() as file:
                    record = json.loads(file.readline(65536))
                meta = record.get("payload") or {}
                if record.get("type") == "session_meta" and Path(meta.get("cwd", "/")).resolve().is_relative_to(root):
                    rows.append({"id": meta.get("id", path.stem), "path": str(path), "model": meta.get("model")})
            except (ValueError, OSError):
                continue
    with _lock:
        _discovery[key] = (time.monotonic(), rows)
    return rows


def _number(value) -> int:
    return max(0, value) if isinstance(value, int) and not isinstance(value, bool) else 0


def parse_session(session: dict) -> SessionUsage:
    """Incremental cumulative-counter deltas avoid native/token_count duplication.

    Both event formats describe the same running totals. Repeated counters and
    replayed response records add nothing. Cached input is included in input;
    reasoning is included in output, and is never charged a second time.
    """
    path = Path(session["path"])
    stat = path.stat()
    previous = _files.get(str(path))
    if not previous or previous["inode"] != stat.st_ino or stat.st_size < previous["offset"]:
        state: SessionUsage = {"inode": stat.st_ino, "offset": 0, "model": session.get("model"), "tier": None,
                 "started_at": None, "responses": 0, "totals": dict.fromkeys(_FIELDS, 0), "by_model": {}, "seen": set(), "foreign_usage": False}
    else:
        state = {**previous, "totals": dict(previous["totals"]),
                 "by_model": {k: dict(v) for k, v in previous["by_model"].items()}, "seen": set(previous["seen"])}
    with path.open("rb") as file:
        file.seek(state["offset"])
        while file.tell() < stat.st_size:
            position = file.tell()
            line = file.readline()
            if not line.endswith(b"\n"):
                file.seek(position)
                break
            state["offset"] = file.tell()
            # Tool output can be megabytes. Avoid decoding irrelevant bodies.
            head = line[:220]
            if not any(tag in head for tag in (b'"session_meta"', b'"turn_context"', b'"token_usage_record"', b'"token_count"')):
                continue
            try:
                entry = json.loads(line)
                payload = entry.get("payload") or {}
                if state["started_at"] is None:
                    state["started_at"] = entry.get("timestamp") or payload.get("timestamp")
                if entry.get("type") == "turn_context":
                    state["model"] = payload.get("model") or state["model"]
                    state["tier"] = payload.get("service_tier")
                    continue
                if entry.get("type") == "token_usage_record":
                    if payload.get("thread_id") and payload["thread_id"] != session["id"]:
                        state["foreign_usage"] = True
                        continue  # inherited parent history in a forked rollout
                    state["foreign_usage"] = False
                    rid = payload.get("response_id")
                    if rid and rid in state["seen"]:
                        continue
                    if rid:
                        state["seen"].add(rid)
                    usage = payload.get("thread_token_usage") or {field: state["totals"][field] + _number((payload.get("usage") or {}).get(field)) for field in _FIELDS}
                elif payload.get("type") == "token_count":
                    if state.get("foreign_usage"):
                        continue
                    usage = (payload.get("info") or {}).get("total_token_usage") or {}
                else:
                    continue
                counters = {field: _number(usage.get(field)) for field in _FIELDS}
                if counters["input_tokens"] + counters["output_tokens"] <= state["totals"]["input_tokens"] + state["totals"]["output_tokens"]:
                    continue
                state["responses"] += 1
                response_usage = payload.get("usage") if entry.get("type") == "token_usage_record" else (payload.get("info") or {}).get("last_token_usage")
                prompt_tokens = _number((response_usage or {}).get("input_tokens")) or max(0, counters["input_tokens"] - state["totals"]["input_tokens"])
                long_context = prompt_tokens > 272_000 and state["model"] in {"gpt-6-sol", "gpt-6.1-sol", "gpt-6-astra", "gpt-5.6-sol", "gpt-5.6"}
                model_key = (state["model"] or "unknown", state["tier"] or "default", long_context)
                bucket = state["by_model"].setdefault(model_key, dict.fromkeys(_FIELDS, 0))
                for field in _FIELDS:
                    delta = max(0, counters[field] - state["totals"][field])
                    bucket[field] += delta
                    state["totals"][field] = max(counters[field], state["totals"][field])
            except (ValueError, TypeError, AttributeError):
                continue
    _files[str(path)] = state
    return state


def _sample(worktree: str) -> dict:
    totals = dict.fromkeys(_FIELDS, 0)
    cost = 0.; complete = True; models = set(); count = 0
    # A DB migration can expose the same rollout via more than one row.
    seen_paths = set()
    summaries = []
    for session in sessions_for(worktree):
        if session["path"] in seen_paths:
            continue
        seen_paths.add(session["path"])
        try:
            state = parse_session(session)
        except (OSError, ValueError):
            complete = False
            continue
        count += 1
        summaries.append({"session_id": session["id"], "started_at": state["started_at"],
                          "message_count": state["responses"], **state["totals"]})
        for field in _FIELDS:
            totals[field] += state["totals"][field]
        session_cost = cost
        session_complete = True
        for (model, tier, long_context), usage in state["by_model"].items():
            models.add(model)
            rates = PRICES.get(model)
            multiplier = {"default": 1, "standard": 1, "priority": 2, "fast": 2, "flex": .5, "batch": .5, "ultrafast": 6}.get(tier)
            if rates is None or multiplier is None or (tier == "ultrafast" and model != "gpt-6.1-sol"):
                complete = False
                session_complete = False
                continue
            cached = min(usage["cached_input_tokens"], usage["input_tokens"])
            writes = min(usage["cache_write_input_tokens"], max(0, usage["input_tokens"] - cached))
            cost += (((usage["input_tokens"] - cached - writes) * rates[0] + cached * rates[1] + writes * rates[0] * 1.25) * (2 if long_context else 1) + usage["output_tokens"] * rates[2] * (1.5 if long_context else 1)) * multiplier / 1_000_000
        summaries[-1]["cost_usd"] = round(cost - session_cost, 6) if session_complete else None
    return {**totals, "cost_usd": round(cost, 6) if complete and count else None,
            "cost_complete": complete and count > 0, "sessions": count, "models": sorted(models),
            "provider": "codex", "cost_estimated": True, "pricing_basis": "API-equivalent estimate (model, cache, context length and recorded tier)",
            "sampled_at": datetime.now(timezone.utc).isoformat(), "session_summaries": summaries}


def usage_snapshot(worktree: str) -> dict | None:
    """Return the previous completed sample; queue at most one refresh per agent."""
    if not worktree:
        return None
    key = str(Path(worktree).resolve())
    with _lock:
        item = _samples.setdefault(key, {"value": None, "future": None, "at": 0.})
        future = item["future"]
        if future and future.done():
            try:
                item["value"] = future.result()
            except Exception:
                pass
            item["future"] = None
        if item["future"] is None and time.monotonic() - item["at"] >= 20:
            item["future"] = _executor.submit(_sample, worktree)
            item["at"] = time.monotonic()
        if item["value"] and item["value"].get("sessions") == 0:
            return None
        return item["value"] or {"provider": "codex", "cost_status": "loading", "cost_usd": None,
                                  "input_tokens": 0, "output_tokens": 0, "cost_estimated": True}


def goal_states(thread_ids: list[str]) -> dict[str, GoalState]:
    path = _database("goals")
    if not path or not thread_ids:
        return {}
    try:
        with _snapshot(path) as connection:
            rows = connection.execute("SELECT thread_id,status,updated_at_ms FROM thread_goals WHERE thread_id IN (" + ",".join("?" for _ in thread_ids) + ")", thread_ids)
            return {r[0]: {"status": r[1], "updated_at": r[2] / 1000} for r in rows}
    except (sqlite3.Error, OSError):
        return {}
