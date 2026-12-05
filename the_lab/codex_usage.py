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
# https://developers.openai.com/api/docs/pricing, checked 2026-10-22; the
# GPT-6.2 and GPT-6.1 Terra rows were added from the same page on 2026-12-05.
PRICES = {"gpt-6.2-sol": (2., .1, 10.), "gpt-6.2-astra": (8., .4, 40.),
          "gpt-6.1-sol": (2., .1, 10.), "gpt-6.1-terra": (1., .05, 5.), "gpt-6-astra": (10., 1., 50.),
          "gpt-6-luna": (.1, .01, .5), "gpt-6-sol": (2., .2, 10.), "gpt-5.6-sol": (4., .4, 20.), "gpt-5.6": (4., .4, 20.),
          "gpt-5.3-codex": (1.75, .175, 14.)}
# Models with a published long-context card (requests above 272K input
# tokens): input and cached input x2, output x1.5 (the listed rows).
LONG_CONTEXT = {"gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.1-sol", "gpt-6.1-terra", "gpt-6-sol", "gpt-6-astra",
                "gpt-6-luna", "gpt-5.6-sol", "gpt-5.6"}
_LONG_PROMPT = 272_000
_TIERS = {"default": 1, "standard": 1, "priority": 2, "fast": 2, "flex": .5, "batch": .5, "ultrafast": 6}
PRICING_BASIS = ("API-equivalent estimate from recorded tokens (model, cached input, context length "
                 "and recorded tier); not a subscription charge")
LEDGER_NAME = "codex_usage.json"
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
        rows = rollout_sessions(codex_home(), str(root))
    with _lock:
        _discovery[key] = (time.monotonic(), rows)
    return rows


_meta_cache: dict[str, tuple[int, dict | None]] = {}


def _session_meta(path: Path) -> dict | None:
    """``session_meta`` payload of a rollout (its first line), cached per inode.

    The first line carries the base instructions and can be far larger than
    64 KiB, so read up to 4 MiB; only ``id``, ``cwd`` and ``model`` are kept.
    """
    try:
        inode = path.stat().st_ino
    except OSError:
        return None
    cached = _meta_cache.get(str(path))
    if cached and cached[0] == inode:
        return cached[1]
    meta = None
    try:
        with path.open("rb") as file:
            line = file.readline(4 * 1024 * 1024)
        if line.endswith(b"\n"):
            record = json.loads(line)
            payload = record.get("payload") if isinstance(record, dict) else None
            if record.get("type") == "session_meta" and isinstance(payload, dict):
                meta = {key: payload.get(key) for key in ("id", "cwd", "model")}
    except (OSError, ValueError, AttributeError):
        return None  # not cached: a first line still being written is retried
    with _lock:
        _meta_cache[str(path)] = (inode, meta)
    return meta


def rollout_sessions(home: Path, worktree: str, since: float | None = None) -> list[dict]:
    """Rollouts under ``home/sessions`` whose recorded cwd is in ``worktree``.

    ``since`` skips rollouts last written before it: a sandboxed Codex's home
    is a copy of ``~/.codex`` whose older sessions keep their mtimes.
    """
    root = Path(worktree).resolve()
    rows = []
    for path in (Path(home) / "sessions").glob("**/rollout-*.jsonl"):
        try:
            if since is not None and path.stat().st_mtime < since - 5:
                continue
        except OSError:
            continue
        meta = _session_meta(path)
        if not meta or not isinstance(meta.get("cwd"), str):
            continue
        try:
            inside = Path(meta["cwd"]).resolve().is_relative_to(root)
        except (OSError, ValueError):
            inside = False
        if inside:
            rows.append({"id": meta.get("id") or path.stem, "path": str(path), "model": meta.get("model")})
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
                # Whether the model has a long-context card is decided when
                # pricing, so a price-table update also fixes old records.
                long_context = prompt_tokens > _LONG_PROMPT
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


def session_record(session_id: str, state: SessionUsage) -> dict:
    """Numbers-only, JSON-safe summary of one parsed session (no text)."""
    return {"session_id": session_id, "started_at": state["started_at"], "responses": state["responses"],
            "totals": dict(state["totals"]),
            "by_model": [{"model": model, "tier": tier, "long_context": long_context, **usage}
                         for (model, tier, long_context), usage in state["by_model"].items()]}


def _bucket_cost(bucket: dict) -> float | None:
    """API-equivalent USD for one (model, tier, context) bucket; None if unpriced."""
    model, tier = bucket.get("model"), bucket.get("tier") or "default"
    rates = PRICES.get(model)
    multiplier = _TIERS.get(tier)
    if rates is None or multiplier is None or (tier == "ultrafast" and model != "gpt-6.1-sol"):
        return None
    long_context = bool(bucket.get("long_context")) and model in LONG_CONTEXT
    inp = _number(bucket.get("input_tokens"))
    cached = min(_number(bucket.get("cached_input_tokens")), inp)
    writes = min(_number(bucket.get("cache_write_input_tokens")), max(0, inp - cached))
    return (((inp - cached - writes) * rates[0] + cached * rates[1] + writes * rates[0] * 1.25) * (2 if long_context else 1)
            + _number(bucket.get("output_tokens")) * rates[2] * (1.5 if long_context else 1)) * multiplier / 1_000_000


def _record_tokens(record: dict) -> int:
    totals = record.get("totals") or {}
    return _number(totals.get("input_tokens")) + _number(totals.get("output_tokens"))


def read_ledgers(worktree: str) -> list[dict]:
    """Session records the launcher saved for sandboxed Codex agents.

    A sandboxed Codex writes its rollouts into a private copy of ``~/.codex``
    that disappears with the sandbox; the launcher copies the token counters
    (numbers only) to ``<worktree>/.the_lab/agents/<id>/codex_usage.json``.
    """
    records = []
    for path in sorted(Path(worktree).glob(".the_lab/agents/*/" + LEDGER_NAME)):
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        sessions = data.get("sessions") if isinstance(data, dict) else None
        if isinstance(sessions, dict):
            records.extend(record for record in sessions.values()
                           if isinstance(record, dict) and isinstance(record.get("totals"), dict))
    return records


def _sample(worktree: str) -> dict:
    totals = dict.fromkeys(_FIELDS, 0)
    cost = 0.; complete = True; models = set(); unpriced = set()
    records: dict[str, dict] = {}
    sources = {"host": 0, "sandbox": 0}
    # A DB migration can expose the same rollout via more than one row.
    seen_paths = set()
    for session in sessions_for(worktree):
        if session["path"] in seen_paths:
            continue
        seen_paths.add(session["path"])
        try:
            state = parse_session(session)
        except (OSError, ValueError):
            complete = False
            continue
        records[session["id"]] = session_record(session["id"], state)
        sources["host"] += 1
    # Sandboxed sessions: the launcher's saved counters. The same session can
    # be on both sides only if someone copied it; keep the larger reading.
    for record in read_ledgers(worktree):
        sid = str(record.get("session_id"))
        if sid not in records or _record_tokens(record) > _record_tokens(records[sid]):
            sources["sandbox"] += sid not in records
            records[sid] = record
    summaries = []
    for sid, record in records.items():
        for field in _FIELDS:
            totals[field] += _number(record["totals"].get(field))
        session_cost = 0.; session_complete = True
        for bucket in record.get("by_model") or []:
            if not isinstance(bucket, dict):
                continue
            models.add(bucket.get("model") or "unknown")
            price = _bucket_cost(bucket)
            if price is None:
                if _number(bucket.get("input_tokens")) or _number(bucket.get("output_tokens")):
                    unpriced.add(f"{bucket.get('model') or 'unknown'}"
                                 + ("" if (bucket.get("tier") or "default") in ("default", "standard") else f" ({bucket.get('tier')})"))
                    session_complete = False
                continue
            session_cost += price
        complete = complete and session_complete
        cost += session_cost
        summaries.append({"session_id": sid, "started_at": record.get("started_at"),
                          "message_count": _number(record.get("responses")),
                          **{field: _number(record["totals"].get(field)) for field in _FIELDS},
                          "cost_usd": round(session_cost, 6) if session_complete else None})
    count = len(records)
    return {**totals, "cost_usd": round(cost, 6) if complete and count else None,
            "cost_complete": complete and count > 0, "sessions": count, "models": sorted(models),
            "unpriced_models": sorted(unpriced), "sources": sources,
            # price_unknown: tokens counted, but a model or tier has no price.
            "cost_status": "price_unknown" if unpriced else "ready" if complete or not count else "incomplete",
            "provider": "codex", "cost_estimated": True, "pricing_basis": PRICING_BASIS,
            "sampled_at": datetime.now(timezone.utc).isoformat(), "session_summaries": summaries}


def record_sandbox_usage(home: Path, worktree: str, since: float | None, ledger: Path) -> dict:
    """Copy the token counters of a sandboxed Codex's sessions into ``ledger``.

    Called by the launcher, which can read the sandbox's private ``~/.codex``
    through ``/proc/<pid>/root``. Only numbers, model names and session ids
    are written. Sessions from earlier launches of the same agent stay in the
    ledger, and a reading never goes backwards, so totals survive a stop, a
    resume and a lab-server restart.
    """
    try:
        data = json.loads(ledger.read_text())
        sessions = data.get("sessions") if isinstance(data, dict) else None
        sessions = sessions if isinstance(sessions, dict) else {}
    except (OSError, ValueError):
        sessions = {}
    changed = False
    for session in rollout_sessions(home, worktree, since):
        try:
            state = parse_session(session)
        except (OSError, ValueError):
            continue
        record = session_record(session["id"], state)
        old = sessions.get(session["id"])
        if old is None or _record_tokens(record) > _record_tokens(old):
            sessions[session["id"]] = {**record, "updated_at": datetime.now(timezone.utc).isoformat()}
            changed = True
    if changed:
        from .jsonio import write_json
        write_json(ledger, {"version": 1, "provider": "codex", "sessions": sessions})
    return sessions


class SandboxUsageRecorder(threading.Thread):
    """Launcher-side thread: keep a sandboxed Codex's token counters on disk.

    ``locate`` returns the sandbox's ``~/.codex`` as seen from the host (for
    example :class:`the_lab.codex_goal_loop.SandboxCodexHome`) or None.
    """

    def __init__(self, *, locate, worktree: str, since: float, ledger: Path,
                 interval: float = 15.0, log=None):
        super().__init__(daemon=True, name="codex-usage-recorder")
        self.locate, self.worktree, self.since, self.ledger = locate, worktree, since, Path(ledger)
        self.interval, self.log = interval, log or (lambda _msg: None)
        self._stop_event = threading.Event()
        self._announced: Path | None = None
        self._last_error: str | None = None
        self.sessions: dict = {}

    def record_once(self) -> bool:
        try:
            home = self.locate()
            if home is None:
                return False
            self.sessions = record_sandbox_usage(home, self.worktree, self.since, self.ledger)
            if home != self._announced:
                self._announced = home
                self.log(f"usage: recording Codex token counts from {home} to {self.ledger}")
            self._last_error = None
            return True
        except Exception as exc:  # never take the launcher down
            message = f"{type(exc).__name__}: {exc}"
            if message != self._last_error:
                self._last_error = message
                self.log(f"usage: cannot record Codex token counts: {message}")
            return False

    def run(self) -> None:
        while not self._stop_event.is_set():
            self.record_once()
            self._stop_event.wait(self.interval)

    def stop(self) -> None:
        """Stop, after one last reading if the sandbox is still readable."""
        self._stop_event.set()
        if self.is_alive():
            self.join(timeout=5)
        self.record_once()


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


def sample_now(worktree: str) -> dict | None:
    """Sample now, in the caller's thread, and keep it as the cached value.

    For finalising a stopped agent once: ``usage_snapshot`` would return the
    sample of an earlier poll and miss the agent's last minutes. A reading
    never goes backwards (a deleted worktree takes the sandbox ledger with it).
    """
    if not worktree:
        return None
    with _lock:  # also find a session that started in the last 15 s
        _discovery.pop(str(codex_home()) + ":" + str(Path(worktree).resolve()), None)
    try:
        value = _sample(worktree)
    except Exception:
        return usage_snapshot(worktree)
    with _lock:
        item = _samples.setdefault(str(Path(worktree).resolve()), {"value": None, "future": None, "at": 0.})
        previous = item["value"] or {}
        if previous.get("input_tokens", 0) + previous.get("output_tokens", 0) > value["input_tokens"] + value["output_tokens"]:
            value = previous
        # Drop an in-flight refresh: it started earlier and must not replace this.
        item.update(value=value, future=None, at=time.monotonic())
    return None if value.get("sessions") == 0 else value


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
