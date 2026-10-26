"""Streaming API telemetry: count payload/wire bytes without buffering bodies."""
import re
import time
import secrets

from .stats import normalize_path


def _tracked(scope):
    return scope.get("type") == "http" and (scope.get("path", "").startswith("/api/v1/") or scope.get("path") == "/openapi.json") and not scope.get("path", "").startswith("/api/v1/stats")


class ApiBodySizeMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if not _tracked(scope):
            return await self.app(scope, receive, send)
        scope["lab_payload_bytes"] = 0
        override = None
        async def count(message):
            nonlocal override
            if message["type"] == "http.response.start":
                headers = dict(message.get("headers", []))
                try:
                    override = int(headers[b"x-the-lab-uncompressed-bytes"])
                except (KeyError, ValueError):
                    pass
                if scope.get("method") == "HEAD":
                    override = 0
            elif message["type"] == "http.response.body":
                scope["lab_payload_bytes"] += len(message.get("body", b""))
                if override is not None:
                    scope["lab_payload_bytes"] = override
            await send(message)
        await self.app(scope, receive, count)


class ApiTelemetryMiddleware:
    def __init__(self, app, stats, perf=None):
        self.app, self.stats, self.perf = app, stats, perf
        self.instance = secrets.token_hex(8).encode()

    async def __call__(self, scope, receive, send):
        if not _tracked(scope):
            return await self.app(scope, receive, send)
        started = time.perf_counter()
        status, wire, header_ms = 500, 0, None
        headers = {key.decode().lower(): value.decode(errors="replace") for key, value in scope.get("headers", [])}
        source = "internal" if headers.get("x-the-lab-source") == "mcp-internal" else (
            "dashboard" if headers.get("x-the-lab-source") == "dashboard" or "Mozilla/" in headers.get("user-agent", "") else
            "mcp" if headers.get("x-mcp-proxy") == "true" else "agent")
        async def count(message):
            nonlocal status, wire, header_ms
            if message["type"] == "http.response.start":
                status = message["status"]
                header_ms = (time.perf_counter() - started) * 1000
                message = {**message, "headers": [*message.get("headers", []), (b"x-the-lab-instance", self.instance)]}
            elif message["type"] == "http.response.body":
                wire += len(message.get("body", b""))
            await send(message)
        try:
            await self.app(scope, receive, count)
        finally:
            path = scope["path"]
            route = getattr(scope.get("route"), "path", path)
            canonical = re.sub(r"\{[^{}]+\}", "{id}", route) if route.startswith("/api/v1/") or route == "/openapi.json" else normalize_path(path)
            elapsed = (time.perf_counter() - started) * 1000
            payload = scope.get("lab_payload_bytes", wire)
            state = scope.get("state") or {}
            client = str(state.get("agent_id") or headers.get("x-the-lab-client") or (scope.get("client") or ("",))[0])[:128]
            self.stats.observe(scope["method"], canonical, source=source, status=status,
                               payload_bytes=payload, wire_bytes=wire, elapsed_ms=elapsed,
                               header_ms=header_ms or elapsed)
            if source != "dashboard":
                self.stats.record(scope["method"], canonical, client_ip=client,
                    query=scope.get("query_string", b"").decode(errors="replace"),
                    body_preview=scope.get("lab_body_preview", ""), status_code=status, mcp=source == "mcp",
                    actual_path=path, source=source)
            if source == "mcp" and status < 400:
                self.stats.record_response_size(scope["method"], canonical, payload)
            if self.perf and self.perf.enabled():
                self.perf.log_request(method=scope["method"], path=path, normalized_path=canonical,
                    status=status, duration_ms=elapsed, source=source,
                    query=scope.get("query_string", b"").decode(errors="replace"),
                    body_bytes=scope.get("lab_body_bytes", 0), response_bytes=payload,
                    client_ip=str((scope.get("client") or ("",))[0]))
