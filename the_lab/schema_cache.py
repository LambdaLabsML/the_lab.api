"""A serialized, compressed and conditionally revalidated OpenAPI document."""
import gzip
import hashlib
import json
import threading

from fastapi import FastAPI, Request, Response
from typing import Any, TypedDict


class _CachedSchema(TypedDict):
    document: dict[str, Any]
    raw: bytes
    gzip: bytes
    etag: str


def install_schema_cache(app: FastAPI) -> None:
    path = app.openapi_url
    if not path:
        return
    app.router.routes[:] = [route for route in app.router.routes if getattr(route, "path", None) != path]
    lock = threading.Lock()
    cached: _CachedSchema | None = None

    def schema(request: Request) -> Response:
        nonlocal cached
        with lock:
            document = app.openapi()
            if cached is None or cached["document"] is not document:
                raw = json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode()
                cached = {"document": document, "raw": raw,
                          "gzip": gzip.compress(raw, compresslevel=6, mtime=0),
                          "etag": 'W/"schema-' + hashlib.blake2b(raw, digest_size=16).hexdigest() + '"'}
            etag, raw, compressed = cached["etag"], cached["raw"], cached["gzip"]
        headers = {"ETag": etag, "Cache-Control": "private, no-cache", "Vary": "Accept-Encoding, Authorization"}
        if any(tag.strip().removeprefix("W/") in {etag.removeprefix("W/"), "*"}
               for tag in request.headers.get("if-none-match", "").split(",")):
            return Response(status_code=304, headers=headers)
        accepted = False
        for entry in request.headers.get("accept-encoding", "").lower().split(","):
            parts = [part.strip() for part in entry.split(";")]
            if parts[0] == "gzip":
                try:
                    accepted = all(float(part[2:]) > 0 for part in parts[1:] if part.startswith("q="))
                except ValueError:
                    pass
                break
        if accepted:
            headers["Content-Encoding"] = "gzip"
        headers["X-The-Lab-Uncompressed-Bytes"] = str(len(raw))
        body = compressed if accepted else raw
        headers["Content-Length"] = str(len(body))
        return Response(content=b"" if request.method == "HEAD" else body, media_type="application/json", headers=headers)

    app.add_api_route(path, schema, methods=["GET", "HEAD"], include_in_schema=False)
