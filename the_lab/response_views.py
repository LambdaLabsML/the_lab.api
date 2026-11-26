"""Shared field discovery, nested projections, and conditional JSON responses."""
from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable

from .client_views import client_data

from fastapi import HTTPException, Request, Response

FIELDS_HELP = "Comma-separated fields, including dotted paths (e.g. label,status,metrics.score). 'list' discovers keys; 'all' preserves the full response."


def field_names(fields: str | None) -> list[str] | None:
    if fields is None or fields.strip() in {"all", "*"}:
        return None
    names = list(dict.fromkeys(part.strip() for part in fields.split(",") if part.strip()))
    if not names or len(names) > 64 or any(len(name) > 256 or any(not part for part in name.split(".")) for name in names):
        raise HTTPException(400, "fields must contain 1–64 comma-separated field paths")
    if "list" in names and names != ["list"]:
        raise HTTPException(400, "use fields=list by itself to discover keys")
    return names


def project(data, names: list[str]):
    """Retain the original structure; literal dotted keys take precedence."""
    if isinstance(data, list):
        return [project(item, names) for item in data]
    if not isinstance(data, dict):
        return data
    children: dict[str, list[str]] = {}
    whole = set()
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
    return {key: data[key] if key in whole else project(data[key], children[key])
            for key in data if key in whole or key in children}


def select(data: dict, fields: str | None, *, known: Iterable[str] = ()) -> dict:
    data = client_data(data)
    names = field_names(fields)
    if names is None:
        return data
    unknown = [name for name in names if name.split(".")[0] not in set(data) | set(known)]
    if unknown:
        raise HTTPException(400, {"unknown_fields": unknown, "hint": "Use fields=list or the /list endpoint to discover available keys."})
    return project(data, names)


def key_catalog(rows: Iterable[dict], *, known: Iterable[str] = (), prefix: str = "", views: dict | None = None) -> dict:
    keys = set(known)
    truncated = False
    def walk(value, path="", depth=0):
        nonlocal truncated
        if depth > 4:
            return
        if isinstance(value, list):
            for child in value[:3]:
                walk(child, path, depth + 1)
            return
        if not isinstance(value, dict):
            return
        for key, child in value.items():
            name = f"{path}.{key}" if path else str(key)
            if not prefix or name.startswith(prefix) or prefix.startswith(name + "."):
                keys.add(name)
                if len(keys) >= 2000:
                    truncated = True
                    return
                walk(child, name, depth + 1)
    for row in rows:
        walk(client_data(row))
        if truncated:
            break
    result = {"keys": sorted(key for key in keys if key.startswith(prefix)), "truncated": truncated,
              "max_depth": 4, "array_sample_size": 3,
              "usage": "?fields=key1,key2 or dotted paths; fields=all returns the full response"}
    if views:
        result["views"] = views
    return result


def json_bytes(data) -> bytes:
    def clean(value):
        if isinstance(value, float) and not math.isfinite(value):
            return None
        if isinstance(value, dict):
            return {key: clean(child) for key, child in value.items()}
        if isinstance(value, (list, tuple)):
            return [clean(child) for child in value]
        return value
    try:
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str, allow_nan=False).encode()
    except ValueError:
        return json.dumps(clean(data), ensure_ascii=False, separators=(",", ":"), default=str, allow_nan=False).encode()


def conditional_json(request: Request | None, data: dict):
    data = client_data(data)
    if request is None:
        return data  # Keep direct Python callers compatible.
    raw = json_bytes(data)
    etag = 'W/"' + hashlib.blake2b(raw, digest_size=16).hexdigest() + '"'
    headers = {"ETag": etag, "Cache-Control": "private, no-cache", "Vary": "Authorization, X-Agent-Id"}
    incoming = request.headers.get("if-none-match", "")
    if any(tag.strip().removeprefix("W/") in {etag.removeprefix("W/"), "*"} for tag in incoming.split(",")):
        if getattr(request.state, "agent_id", None):
            # Keep the normal notification middleware active on an unchanged
            # entity. A permanent stream of 304s must not hide direct questions.
            headers.pop("ETag")
            return Response(content=json.dumps({"unchanged": True, "version": etag}),
                            media_type="application/json", headers=headers)
        return Response(status_code=304, headers=headers)
    return Response(content=raw, media_type="application/json", headers=headers)
