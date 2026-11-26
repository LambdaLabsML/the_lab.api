"""Bounded session discovery shared by listings and the interactive launcher."""
from __future__ import annotations

import json
import os
import re
import socket
from pathlib import Path
from typing import Callable, TypedDict


class _SessionCore(TypedDict):
    provider: str
    session_id: str
    project_dir: str
    cwd: str | None
    started_in: str | None
    agent_id: str | None
    turns: int
    input_tokens: int | None
    output_tokens: int | None
    started_at: str | None
    last_at: str | None
    resumes: int
    size_bytes: int
    modified: float


class SessionSummary(_SessionCore, total=False):
    age: str
    is_subagent: bool
    preview: str
    worktree_exists: bool
    usage_scope: str
    path: str | Path
    lab: str | None
    role: str | None
    model: str | None
    running: bool


_CACHE: dict[tuple[str, int, int, int], SessionSummary] = {}
_AGENT = re.compile(r"[/\\]\.the_lab[/\\]agents[/\\]([^/\\]+)")


def _records(path: Path, size: int):
    with path.open("rb") as stream:
        head = stream.read(128 * 1024)
        if size > len(head):
            head = head.rpartition(b"\n")[0]
            stream.seek(max(len(head), size - 512 * 1024))
            tail = stream.read(512 * 1024)
            tail = tail.partition(b"\n")[2]
        else:
            tail = b""
    for line in (head + b"\n" + tail).splitlines():
        try:
            record = json.loads(line)
            if isinstance(record, dict):
                yield record
        except (ValueError, UnicodeError):
            continue


def claude_summary(path: Path) -> SessionSummary:
    stat = path.stat()
    row: SessionSummary = {"provider": "claude", "session_id": path.stem, "project_dir": path.parent.name,
           "cwd": None, "started_in": None, "agent_id": None, "turns": 0, "input_tokens": None,
           "output_tokens": None, "started_at": None, "last_at": None, "resumes": 0,
           "size_bytes": stat.st_size, "modified": stat.st_mtime, "is_subagent": False}
    preview = ""
    for item in _records(path, stat.st_size):
        if isinstance(item.get("cwd"), str) and item["cwd"]:
            row["started_in"] = row["started_in"] or item["cwd"]
            row["resumes"] += int(bool(row["cwd"] and row["cwd"] != item["cwd"]))
            row["cwd"] = item["cwd"]
        timestamp = item.get("timestamp") or item.get("created_at")
        if timestamp:
            row["started_at"] = row["started_at"] or timestamp
            row["last_at"] = timestamp
        if item.get("type") in ("user", "assistant"):
            row["turns"] += 1
        if item.get("type") == "user":
            message = item.get("message")
            content = message.get("content", "") if isinstance(message, dict) else ""
            if isinstance(content, str):
                preview = " ".join(content.split())[:90]
    match = _AGENT.search(row["cwd"] or "")
    row["agent_id"] = match.group(1) if match else None
    row["preview"] = preview
    cwd = row["cwd"]
    row["worktree_exists"] = bool(cwd and Path(cwd).exists())
    row["usage_scope"] = "not collected by session picker"
    return row


def _json(path: Path, default):
    try:
        if path.stat().st_size > 8 * 1024 * 1024:
            return default
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def agent_metadata(repo: Path) -> dict:
    root = repo / ".the_lab" / "agents"
    history = _json(root / "history.json", [])
    result = {entry["agent_id"]: {**entry, "registered":False} for entry in history if isinstance(entry, dict) and entry.get("agent_id")} if isinstance(history, list) else {}
    live = _json(root / "registry.json", {})
    if isinstance(live, dict):
        result.update({key: {**result.get(key, {}), **entry, "registered":True} for key, entry in live.items() if isinstance(entry, dict)})
    return result


def local_process_running(entry: dict) -> bool:
    if not entry.get("registered") or not entry.get("pid") or entry.get("host") != socket.gethostname():
        return False
    try:
        pid = int(entry["pid"])
        if pid <= 0:
            return False
        os.kill(pid, 0)
        return True
    except (OSError, ValueError, TypeError):
        return False


def discover(claude_root: Path, codex_root: Path, read_codex: Callable[[Path], SessionSummary], *, repo: Path | None = None,
             provider: str = "all", include_all: bool = False, all_labs: bool = False,
             limit: int | None = None) -> list[SessionSummary]:
    paths = []
    for name, root, pattern in (("claude", claude_root, "*/*.jsonl"), ("codex", codex_root, "**/*.jsonl")):
        if provider not in ("all", name):
            continue
        for path in root.glob(pattern):
            try:
                stat = path.stat()
                paths.append((stat.st_mtime, name, path, stat))
            except OSError:
                continue
    rows = []
    metadata = agent_metadata(repo) if repo else {}
    for _, name, path, stat in sorted(paths, key=lambda entry: entry[0], reverse=True):
        # Exclude other labs before parsing tails or Claude's historical logs.
        # Ownership cannot move between labs through the supported resume path.
        try:
            with path.open("rb") as stream:
                first = json.loads(stream.readline(128 * 1024))
            initial = (first.get("payload") or {}).get("cwd") if name == "codex" else first.get("cwd")
            initial = initial if isinstance(initial, str) else ""
            owner = _AGENT.search(initial)
            if owner and repo and not all_labs and Path(initial[:owner.start()]).resolve() != repo.resolve():
                continue
            if name == "codex" and isinstance((first.get("payload") or {}).get("source"), dict) and not include_all:
                continue
        except (OSError, ValueError, AttributeError):
            pass
        key = (str(path), stat.st_ino, stat.st_size, stat.st_mtime_ns)
        try:
            row = _CACHE.get(key)
            if row is None:
                row = read_codex(path) if name == "codex" else claude_summary(path)
                if len(_CACHE) >= 512:
                    _CACHE.clear()
                _CACHE[key] = row.copy()
            row = row.copy()
        except OSError:
            continue
        cwd = row.get("cwd") or ""
        owner = _AGENT.search(cwd)
        row["path"] = str(path)
        row["lab"] = str(Path(cwd[:owner.start()])) if owner else None
        if not include_all and (not row.get("agent_id") or row.get("is_subagent")):
            continue
        if repo and not all_labs and row["lab"] and Path(row["lab"]).resolve() != repo.resolve():
            continue
        entry = metadata.get(row.get("agent_id"), {})
        row["role"] = entry.get("role")
        row["model"] = entry.get("model") or row.get("model")
        row["running"] = local_process_running(entry)
        rows.append(row)
        if limit and len(rows) >= limit:
            break
    return rows
