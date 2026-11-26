"""A bounded, read-only public projection, isolated from the private API.

Only fixed status counters and explicitly selected finite numeric metrics may
leave this module. Repository strings (including labels, IDs, metric names,
errors, prompts, configuration and timestamps) are never serialized. Selecting
a metric for publication is an operator decision, via THE_LAB_PUBLIC_METRICS.
"""
from __future__ import annotations

import base64
import json
import math
import os
import re
import secrets
import stat
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Iterator, TypedDict

from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send


class PublicMetric(TypedDict):
    number: int
    count: int
    points: list[float]
    min: float | None
    max: float | None


class PublicSummary(TypedDict):
    ideas: int
    experiments: int
    statuses: dict[str, int]
    metrics: list[PublicMetric]
    truncated: bool

_STATUSES = ("pending", "queued", "running", "completed", "failed", "cancelled")
_MAX_RECORD_BYTES = 1_048_576
_MAX_RECORDS = 50_000
_MAX_SOURCE_BYTES = 64 * 1024 * 1024
_MAX_ENTRIES = 100_000
_MAX_ID = 2_147_483_647
_MAX_POINTS = 200


def _identifier(name: str) -> bool:
    return bool(re.fullmatch(r"[1-9][0-9]{0,9}", name)) and int(name) <= _MAX_ID


def _read_record(path: Path, budget: list[int]) -> dict[str, Any] | None:
    """Read only a bounded regular file; never follow a file symlink."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_RECORD_BYTES:
                return None
            if info.st_size > budget[0]:
                budget[0] = 0
                return None
            raw = stream.read(_MAX_RECORD_BYTES + 1)
            budget[0] = max(0, budget[0] - len(raw))
        if len(raw) > _MAX_RECORD_BYTES:
            return None
        record = json.loads(raw)
        return record if isinstance(record, dict) else None
    except (OSError, ValueError, RecursionError):
        return None


def _children(path: Path) -> Iterator[os.DirEntry[str]]:
    try:
        # scandir remains bounded in memory even for an oversized directory.
        with os.scandir(path) as entries:
            for entry in entries:
                if not entry.is_symlink():
                    yield entry
    except OSError:
        return


def _finite_number(value: Any) -> float | None:
    if type(value) not in (int, float):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    return number if math.isfinite(number) and abs(number) <= 1e100 else None


def _projection(repo: Path, metric_keys: tuple[str, ...]) -> PublicSummary:
    counts = {status: 0 for status in _STATUSES}
    counts["other"] = 0
    values: list[list[float]] = [[] for _ in metric_keys]
    ideas = experiments = 0
    scanned = 0
    budget = [_MAX_SOURCE_BYTES]
    truncated = False
    root = repo / ".the_lab" / "experiments"
    # Reject static symlinked storage roots as well as symlinked records.
    entries: Iterable[os.DirEntry[str]]
    if (repo / ".the_lab").is_symlink() or root.is_symlink():
        entries = ()
    else:
        entries = _children(root)
    for idea in entries:
        scanned += 1
        if scanned > _MAX_ENTRIES or budget[0] <= 0:
            truncated = True
            break
        if not _identifier(idea.name) or not idea.is_dir(follow_symlinks=False):
            continue
        idea_path = Path(idea.path)
        if _read_record(idea_path / "idea.json", budget) is not None:
            ideas += 1
        seen: set[str] = set()
        for entry in _children(idea_path):
            scanned += 1
            if scanned > _MAX_ENTRIES or budget[0] <= 0:
                truncated = True
                break
            seq = entry.name if entry.is_dir(follow_symlinks=False) else entry.name.removesuffix(".json")
            if not _identifier(seq) or seq in seen:
                continue
            if entry.is_dir(follow_symlinks=False):
                path = Path(entry.path) / "experiment.json"
            elif entry.name == seq + ".json" and entry.is_file(follow_symlinks=False):
                # The older storage layout is also a reviewed data source.
                path = Path(entry.path)
            else:
                continue
            record = _read_record(path, budget)
            if record is None:
                continue
            seen.add(seq)
            if experiments >= _MAX_RECORDS:
                truncated = True
                break
            experiments += 1
            status = record.get("status")
            counts[status if isinstance(status, str) and status in _STATUSES else "other"] += 1
            metrics = record.get("metrics")
            if isinstance(metrics, dict):
                for index, key in enumerate(metric_keys):
                    number = _finite_number(metrics.get(key))
                    if number is not None:
                        values[index].append(number)
        if truncated:
            break
    series: list[PublicMetric] = []
    for index, numbers in enumerate(values):
        # Sort by value to avoid exposing private execution chronology. Each
        # point is a numeric quantile, with a fixed maximum response size.
        numbers.sort()
        length = len(numbers)
        points = [numbers[round(i * (length - 1) / max(1, min(length, _MAX_POINTS) - 1))]
                  for i in range(min(length, _MAX_POINTS))]
        series.append({"number": index + 1, "count": length, "points": points,
                       "min": numbers[0] if numbers else None,
                       "max": numbers[-1] if numbers else None})
    return {"ideas": ideas, "experiments": experiments, "statuses": counts,
            "metrics": series, "truncated": truncated}


class PublicDemo:
    """Exact ASGI route table with no fallback to the private application."""

    def __init__(self, repo: Path, metric_keys: tuple[str, ...], username: str, password: str) -> None:
        self.repo = repo
        self.metric_keys = metric_keys
        self._auth = base64.b64encode(f"{username}:{password}".encode()) if username and password else None
        self._partial_auth = bool(username) != bool(password)
        self._cache: PublicSummary | None = None
        self._cache_at = 0.0
        self._lock = threading.Lock()
        self._page = Path(__file__).with_name("public_demo.html").read_text(encoding="utf-8")

    def summary(self) -> PublicSummary:
        with self._lock:
            now = time.monotonic()
            if self._cache is None or now - self._cache_at >= 15:
                self._cache = _projection(self.repo, self.metric_keys)
                self._cache_at = now
            return self._cache

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            while True:
                event = await receive()
                if event["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif event["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http":
            return
        headers = dict(scope.get("headers", ()))
        auth = headers.get(b"authorization", b"")
        scheme, _, credential = auth.partition(b" ")
        response: Response
        if self._partial_auth:
            response = JSONResponse({"detail": "Authentication is not configured completely"}, status_code=503)
        elif self._auth and not (scheme.lower() == b"basic" and secrets.compare_digest(credential, self._auth)):
            response = JSONResponse({"detail": "Authentication required"}, status_code=401,
                                    headers={"WWW-Authenticate": 'Basic realm="The Lab demo"'})
        elif scope.get("method") not in {"GET", "HEAD"}:
            response = JSONResponse({"detail": "Read-only demo"}, status_code=405, headers={"Allow": "GET, HEAD"})
        elif scope.get("path") in {"/", "/overview"}:
            nonce = secrets.token_urlsafe(24)
            response = HTMLResponse(self._page.replace("__CSP_NONCE__", nonce))
            response.headers["Content-Security-Policy"] = (
                f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
                "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
            )
        elif scope.get("path") == "/api/v1/public/summary":
            import asyncio
            try:
                response = JSONResponse(await asyncio.to_thread(self.summary))
            except (OSError, ValueError, RecursionError):
                response = JSONResponse({"detail": "Overview unavailable"}, status_code=503)
        elif scope.get("path") == "/health":
            response = JSONResponse({"status": "ok", "mode": "public-demo"})
        else:
            response = JSONResponse({"detail": "Not found"}, status_code=404)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers.setdefault("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'; base-uri 'none'")
        if scope.get("method") == "HEAD":
            response.body = b""
        await response(scope, receive, send)


def create_public_demo(repo: Path) -> ASGIApp:
    # Source metric names stay private; the UI uses generated Metric 1 labels.
    keys = tuple(dict.fromkeys(key.strip() for key in os.environ.get("THE_LAB_PUBLIC_METRICS", "").split(",")
                              if re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,63}", key.strip())))[:8]
    app = PublicDemo(repo.resolve(), keys, os.environ.get("THE_LAB_USER", "").strip(),
                     os.environ.get("THE_LAB_PASSWORD", "").strip())
    from .browser_security import wrap_browser_security
    return wrap_browser_security(app)
