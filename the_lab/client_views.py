"""Credential-free representations for research data and diagnostic text."""
from __future__ import annotations

import inspect
import json
import re
from functools import lru_cache, wraps
from pathlib import Path
from typing import Any, Callable, Coroutine

from starlette.requests import Request
from starlette.websockets import WebSocket

from fastapi.routing import APIRoute
from starlette.responses import Response


@lru_cache(maxsize=4096)
def is_credential_key(key: str) -> bool:
    # Normalize environment-variable, CLI, dotted and camelCase spellings.
    normalized = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(key))
    normalized = re.sub(r"[^a-z0-9]+", "_", normalized.lower()).strip("_")
    if normalized in {"token_count", "token_budget", "token_limit", "token_usage", "max_token_count", "context_token_budget"}:
        return False
    if normalized in {"auth", "authentication", "tokens", "cookie", "cookies"}:
        return True
    if normalized.endswith("_tokens") and set(normalized.split("_")) & {"auth", "api", "access", "refresh", "session", "run", "bearer"}:
        return True
    return (any(word in normalized for word in ("password", "passwd", "secret", "credential", "authorization", "private_key", "access_key", "signing_key", "api_key", "apikey"))
            or "token" in normalized.split("_"))


# Keep usage counts such as input_tokens, token_count and token budgets. They
# describe computation rather than authentication.
def _secret_assignment(match: re.Match[str]) -> str:
    key = match.group("key")
    if not is_credential_key(key):
        return match.group(0)
    prefix = match.group("prefix")
    value = match.group(0)[len(prefix):]
    quote = value[0] if value[:1] in {"\"", "'"} else ""
    return prefix + quote + "[REDACTED]" + quote


_ASSIGNMENT = re.compile(
    r'''(?<![A-Za-z0-9_.-])(?P<prefix>(?:--)?(?:["']?)(?P<key>[A-Za-z_][A-Za-z0-9_.-]{0,127})(?:["']?)\s*(?:=|:)\s*)(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;}<]+)''',
    re.IGNORECASE,
)
_CLI = re.compile(r'''(?P<prefix>--(?P<key>[A-Za-z][A-Za-z0-9_-]*)\s+)(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s;]+)''')
_AUTH = re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9+/_.=~-]+", re.IGNORECASE)
_URL_LOGIN = re.compile(r"(https?://)[^\s/@:]+:[^\s/@]+@", re.IGNORECASE)
_REDACTION_MARKERS = ("password", "passwd", "secret", "credential", "auth", "cookie", "key", "token", "bearer", "basic", "://")


def _has_redaction_marker(value: str) -> bool:
    # Auth schemes may use any whitespace, including tabs and newlines.
    lower = value.lower()
    return any(marker in lower for marker in _REDACTION_MARKERS)


def redact_text(value: str) -> str:
    # Most descriptions and result text contain none of these markers. Avoid
    # repeatedly scanning every assignment in large, ordinary result blobs.
    if not _has_redaction_marker(value):
        return value
    value = _AUTH.sub(r"\1 [REDACTED]", value)
    value = _ASSIGNMENT.sub(_secret_assignment, value)
    value = _CLI.sub(_secret_assignment, value)
    return _URL_LOGIN.sub(r"\1[REDACTED]@", value)


def redacted_excerpt(value: str, limit: int) -> str:
    """Redact complete patterns before truncation can cut off their delimiters."""
    if limit >= 0:
        prefix = value[:limit]
        # Replacements start after an opening marker. A marker extending past
        # this prefix cannot change it, so ordinary previews need no full scan.
        if not prefix or not _has_redaction_marker(prefix):
            return prefix
    return redact_text(value)[:limit]


_QUOTED_VALUE = re.compile(r"\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'", re.DOTALL)
_OPEN_URL_AUTHORITY = re.compile(r"https?://[^\s/@]*\Z", re.IGNORECASE)


def redacted_file_preview(value: str, *, truncated: bool) -> str:
    """Omit ambiguous credential spans at a bounded file read's cutoff.

    A missing closing quote or URL ``@`` may be beyond the bytes we read.
    Keep the preceding text instead of treating that cutoff as source EOF.
    Complete sources and fully contained values use the usual redaction.
    """
    if truncated and _has_redaction_marker(value):
        end = len(value)
        for pattern in (_ASSIGNMENT, _CLI):
            for match in pattern.finditer(value):
                start = match.start() + len(match.group("prefix"))
                if (is_credential_key(match.group("key"))
                        and value[start:start + 1] in {'"', "'"}
                        and _QUOTED_VALUE.match(value, start) is None):
                    end = min(end, match.start())
        # Even an ordinary-looking final host may become userinfo if an @
        # follows the read boundary; a complete URL token is unaffected.
        url = _OPEN_URL_AUTHORITY.search(value)
        if url is not None:
            end = min(end, url.start())
        value = value[:end]
    return redact_text(value)


def client_data(value: Any) -> Any:
    """Copy client data, dropping credential fields recursively.

    Never mutate Store records: runners still need their private credentials.
    """
    if isinstance(value, dict):
        return {key: client_data(child) for key, child in value.items() if not is_credential_key(str(key))}
    if isinstance(value, (list, tuple)):
        return [client_data(child) for child in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


async def send_client_json(websocket: WebSocket, payload: Any) -> None:
    """Publish a private-client frame without changing internal event records."""
    await websocket.send_json(client_data(payload))


class _PublishedJSONResponse(Response):
    """Buffered JSON already sanitized and serialized by response_views.

    This in-process type lets the route boundary preserve the bytes used for
    conditional validators without another parse, recursive copy and encoding.
    """


def _client_result(result: Any) -> Any:
    if not isinstance(result, Response):
        return client_data(result)
    if isinstance(result, _PublishedJSONResponse):
        return result
    # Only buffered responses: leave streaming/file/range responses intact.
    body = getattr(result, "body", None)
    content_type = result.headers.get("content-type", "")
    if not body or result.headers.get("content-encoding"):
        return result
    if "application/json" in content_type:
        safe = client_data(json.loads(body))
        updated = json.dumps(safe, ensure_ascii=False, separators=(",", ":")).encode()
    elif content_type.startswith("text/plain"):
        updated = redact_text(body.decode("utf-8", errors="replace")).encode()
    else:
        return result
    if updated != body:
        result.body = updated
        result.headers["content-length"] = str(len(updated))
        # Validators supplied for the original bytes no longer describe this
        # representation. conditional_json computes its validator after redaction.
        for header in ("etag", "content-md5", "digest", "content-digest", "repr-digest"):
            if header in result.headers:
                del result.headers[header]
    return result


class ClientViewRoute(APIRoute):
    """Sanitize endpoint results before FastAPI serializes them.

    Streaming responses retain their streaming behavior. Explicit buffered
    JSON responses share the same boundary as ordinary dict return values.
    """
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        call = self.dependant.call
        if call is not None and not getattr(call, "_client_view", False):
            if inspect.iscoroutinefunction(call):
                @wraps(call)
                async def async_wrapped(*args: Any, **kwargs: Any) -> Any:
                    return _client_result(await call(*args, **kwargs))
                wrapped: Callable[..., Any] = async_wrapped
            else:
                @wraps(call)
                def sync_wrapped(*args: Any, **kwargs: Any) -> Any:
                    return _client_result(call(*args, **kwargs))
                wrapped = sync_wrapped
            setattr(wrapped, "_client_view", True)
            self.dependant.call = wrapped
        return super().get_route_handler()


@lru_cache(maxsize=128)
def _json_file_contains_credentials(path: str, mtime_ns: int, ctime_ns: int, size: int, inode: int) -> bool:
    """Inspect JSON string keys with bounded memory, retaining no file contents.

    This lexical scan also handles escaped key names, strings crossing read
    boundaries and arbitrary whitespace before a colon. A very long JSON key
    is refused conservatively; long string *values* remain supported.
    """
    in_string = False
    escaped = False
    candidate = bytearray()
    too_long = False
    pending_key = None
    string_special = re.compile(rb'["\\]')
    with open(path, "rb") as stream:
        while chunk := stream.read(64 * 1024):
            index = 0
            while index < len(chunk):
                if in_string and not escaped:
                    special = string_special.search(chunk, index)
                    end = special.start() if special else len(chunk)
                    room = 4096 - len(candidate)
                    candidate.extend(chunk[index:min(end, index + room)])
                    too_long = too_long or end - index > room
                    index = end
                    if special is None:
                        break
                char = chunk[index]
                index += 1
                if in_string:
                    if not escaped and char == 34:
                        in_string = False
                        pending_key = None if too_long else bytes(candidate)
                        continue
                    if len(candidate) < 4096:
                        candidate.append(char)
                    else:
                        too_long = True
                    if escaped:
                        escaped = False
                    elif char == 92:
                        escaped = True
                elif char not in (9, 10, 13, 32):
                    if char == 58:
                        if pending_key is None:
                            return True
                        try:
                            key = json.loads(b'"' + pending_key + b'"')
                        except (ValueError, UnicodeDecodeError):
                            return True
                        if is_credential_key(key):
                            return True
                    pending_key = None
                    if char == 34:
                        in_string = True
                        escaped = False
                        too_long = False
                        candidate.clear()
    return in_string


def json_file_contains_credentials(path: Path) -> bool:
    stat = path.stat()
    return _json_file_contains_credentials(str(path), stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino)
