"""Shared field discovery, nested projections, and conditional JSON responses."""
from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable
from typing import Any, TypedDict, overload

from .client_views import _PublishedJSONResponse, client_data, is_credential_key, redact_text

from fastapi import HTTPException, Request, Response

FIELDS_HELP = "Comma-separated fields, including dotted paths (e.g. label,status,metrics.score). 'list' discovers keys; 'all' preserves the full response."


class _CatalogFields(TypedDict):
    keys: list[str]
    truncated: bool
    max_depth: int
    array_sample_size: int
    usage: str


class KeyCatalog(_CatalogFields, total=False):
    """Bounded field-discovery metadata, with optional named views."""

    views: dict[str, str]


def field_names(fields: str | None) -> list[str] | None:
    if fields is None or fields.strip() in {"all", "*"}:
        return None
    names = list(dict.fromkeys(part.strip() for part in fields.split(",") if part.strip()))
    if not names or len(names) > 64 or any(len(name) > 256 or any(not part for part in name.split(".")) for name in names):
        raise HTTPException(400, "fields must contain 1–64 comma-separated field paths")
    if "list" in names and names != ["list"]:
        raise HTTPException(400, "use fields=list by itself to discover keys")
    return names


@overload
def project(data: dict[str, Any], names: list[str]) -> dict[str, Any]: ...


@overload
def project(data: list[Any], names: list[str]) -> list[Any]: ...


@overload
def project(data: tuple[Any, ...], names: list[str]) -> list[Any]: ...


@overload
def project(data: object, names: list[str]) -> object: ...


def project(data: object, names: list[str]) -> object:
    """Retain dict/list structure, nulls and scalars; prefer literal dotted keys.

    Missing descendants produce empty objects. This structural helper does not
    redact data; use select or conditional_json before publishing it.
    """
    return _project(data, names, public=False)


def _project(data: object, names: list[str], *, public: bool) -> object:
    if isinstance(data, (list, tuple)):
        return [_project(item, names, public=public) for item in data]
    if not isinstance(data, dict):
        return data
    if public:
        # Ignore private literal keys before resolving dotted paths, just as
        # projecting an already-sanitized record would. Only visited objects
        # need this shallow filter; unselected subtrees remain untouched.
        data = {key: child for key, child in data.items() if not is_credential_key(str(key))}
    children: dict[str, list[str]] = {}
    whole: set[str] = set()
    for name in names:
        if name in data:
            whole.add(name)
            continue
        parts = name.split(".")
        for end in range(len(parts) - 1, 0, -1):
            key = ".".join(parts[:end])
            if key not in data:
                continue
            children.setdefault(key, []).append(".".join(parts[end:]))
            break
    return {key: data[key] if key in whole else _project(data[key], children[key], public=public)
            for key in data if key in whole or key in children}


def select(data: dict[str, Any], fields: str | None, *, known: Iterable[str] = ()) -> dict[str, Any]:
    """Validate top-level names and publish only the requested safe values."""
    names = field_names(fields)
    if names is None:
        safe: dict[str, Any] = client_data(data)
        return safe
    available = {key for key in data if not is_credential_key(key)} | set(known)
    unknown = []
    for name in names:
        parts = name.split(".")
        if not any(".".join(parts[:end]) in available for end in range(len(parts), 0, -1)):
            unknown.append(name)
    if unknown:
        raise HTTPException(400, {"unknown_fields": unknown, "hint": "Use fields=list or the /list endpoint to discover available keys."})
    selected: dict[str, Any] = client_data(_project(data, names, public=True))
    return selected


def key_catalog(rows: Iterable[dict[str, Any]], *, known: Iterable[str] = (), prefix: str = "", views: dict[str, str] | None = None) -> KeyCatalog:
    """Discover bounded safe paths without copying/redacting unsampled values."""
    keys: set[str] = set()
    truncated = False

    def add(name: str) -> None:
        nonlocal truncated
        if name in keys:
            return
        if len(keys) >= 2000:
            truncated = True
            return
        keys.add(name)

    for name in known:
        if any(is_credential_key(part) for part in name.split(".")):
            continue
        add(name)
        if truncated:
            break

    def walk(value: object, path: str = "", depth: int = 0) -> None:
        if truncated or depth > 4:
            return
        if isinstance(value, (list, tuple)):
            for child in value[:3]:
                walk(child, path, depth + 1)
            return
        if not isinstance(value, dict):
            return
        for key, child in value.items():
            if is_credential_key(str(key)):
                continue
            name = f"{path}.{key}" if path else str(key)
            if not prefix or name.startswith(prefix) or prefix.startswith(name + "."):
                add(name)
                if truncated:
                    return
                walk(child, name, depth + 1)
                if truncated:
                    return
    for row in rows:
        walk(row)
        if truncated:
            break
    result: KeyCatalog = {"keys": sorted(key for key in keys if key.startswith(prefix)), "truncated": truncated,
              "max_depth": 4, "array_sample_size": 3,
              "usage": "?fields=key1,key2 or dotted paths; fields=all returns the full response"}
    if views:
        result["views"] = views
    return result


def json_bytes(data: object) -> bytes:
    """Encode compact JSON, keeping legacy string conversion and finite floats.

    Fallback object strings need the same text redaction as ordinary strings.
    Credential-key removal belongs to the publication helpers, not this encoder.
    """
    def clean(value: object) -> object:
        if isinstance(value, float) and not math.isfinite(value):
            return None
        if isinstance(value, dict):
            return {key: clean(child) for key, child in value.items()}
        if isinstance(value, (list, tuple)):
            return [clean(child) for child in value]
        return value

    def stringify(value: object) -> str:
        return redact_text(str(value))

    try:
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=stringify, allow_nan=False).encode()
    except ValueError:
        return json.dumps(clean(data), ensure_ascii=False, separators=(",", ":"), default=stringify, allow_nan=False).encode()


@overload
def conditional_json(request: None, data: dict[str, Any]) -> dict[str, Any]: ...


@overload
def conditional_json(request: Request, data: dict[str, Any]) -> Response: ...


def conditional_json(request: Request | None, data: dict[str, Any]) -> dict[str, Any] | Response:
    """Publish a safe dict directly, or one serialized HTTP entity with an ETag."""
    safe: dict[str, Any] = client_data(data)
    if request is None:
        return safe  # Keep direct Python callers compatible.
    raw = json_bytes(safe)
    etag = 'W/"' + hashlib.blake2b(raw, digest_size=16).hexdigest() + '"'
    headers = {"ETag": etag, "Cache-Control": "private, no-cache", "Vary": "Authorization, X-Agent-Id"}
    incoming = request.headers.get("if-none-match", "")
    if any(tag.strip().removeprefix("W/") in {etag.removeprefix("W/"), "*"} for tag in incoming.split(",")):
        if getattr(request.state, "agent_id", None):
            # Keep the normal notification middleware active on an unchanged
            # entity. A permanent stream of 304s must not hide direct questions.
            headers.pop("ETag")
            return _PublishedJSONResponse(content=json_bytes({"unchanged": True, "version": etag}),
                            media_type="application/json", headers=headers)
        return Response(status_code=304, headers=headers)
    return _PublishedJSONResponse(content=raw, media_type="application/json", headers=headers)
