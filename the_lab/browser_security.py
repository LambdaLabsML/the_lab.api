"""Browser boundaries shared by the operator dashboard and public snapshots."""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import time
from urllib.parse import urlsplit
from ipaddress import ip_address

from fastapi import FastAPI
from starlette.requests import Request
from starlette.websockets import WebSocket
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from starlette.datastructures import Headers, MutableHeaders
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import HTMLResponse, RedirectResponse, Response


DEFAULT_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self'; "
    "frame-src 'self' blob:; frame-ancestors 'self'; object-src 'none'; "
    "base-uri 'self'; form-action 'self'"
)
FILE_CSP = (
    "sandbox; default-src 'none'; script-src 'none'; "
    "style-src 'unsafe-inline'; img-src data: blob:; font-src data:; "
    "frame-ancestors 'self'; base-uri 'none'; form-action 'none'"
)


def documentation_response(response: HTMLResponse) -> HTMLResponse:
    """Nonce FastAPI's trusted documentation templates, including CDN tags."""
    from starlette.responses import HTMLResponse
    nonce = secrets.token_urlsafe(24)
    html = bytes(response.body).decode('utf-8').replace('<script', f'<script nonce="{nonce}"')
    csp = DEFAULT_CSP.replace("script-src 'self'", f"script-src 'nonce-{nonce}'")
    csp = csp.replace("style-src 'self' 'unsafe-inline'", "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net")
    return HTMLResponse(html, headers={
        'Content-Security-Policy': csp + "; worker-src blob:",
        'Cache-Control': 'no-store',
    })


def _valid_origin_host(host: str) -> bool:
    # Never interpolate URL-parser-only authorities into CSP. Serialized
    # browser origins use DNS labels (ASCII/punycode) or IP literals.
    if '%' in host:
        return False
    try:
        ip_address(host)
        return True
    except ValueError:
        labels = host.removesuffix('.').split('.')
        return (len(host) <= 253 and all(
            re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label)
            for label in labels
        ))


def canonical_origin(value: str) -> str | None:
    """Accept only serialized HTTP origins, never wildcards or URL paths."""
    if any(character.isspace() or character in {"\\", "*"} for character in value):
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.scheme not in ('http', 'https') or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.path or parsed.query or parsed.fragment):
            return None
        port = parsed.port
    except ValueError:
        return None
    host = parsed.hostname.lower()
    if not _valid_origin_host(host):
        return None
    if ':' in host:
        host = f'[{host}]'
    suffix = f':{port}' if port is not None and port != (443 if parsed.scheme == 'https' else 80) else ''
    return f'{parsed.scheme}://{host}{suffix}'


def configured_origins() -> list[str]:
    values = [v.strip() for v in os.environ.get('THE_LAB_CORS_ORIGINS', '').split(',') if v.strip()]
    origins: list[str] = []
    for value in values:
        origin = canonical_origin(value)
        if origin is None:
            raise ValueError('THE_LAB_CORS_ORIGINS must contain explicit http(s) origins without paths or wildcards')
        origins.append(origin)
    return origins


def same_origin(scope: Scope) -> bool:
    headers = Headers(scope=scope)
    origins = headers.getlist('origin')
    if len(origins) != 1:
        return False
    scheme = 'https' if scope.get('scheme') in ('https', 'wss') else 'http'
    expected = canonical_origin(f'{scheme}://{headers.get("host", "")}')
    return bool(expected and canonical_origin(origins[0]) == expected)


class BrowserSessions:
    """Short browser-only WS sessions, independent of reusable Basic credentials.

    HTTP still requires Basic auth. The opaque cookie is only accepted on a
    same-origin WebSocket handshake, expires in one hour, and dies on restart.
    """
    cookie = 'the_lab_ws_session'
    lifetime = 3600

    def __init__(self) -> None:
        self._key = secrets.token_bytes(32)

    def issue(self) -> str:
        payload = f'{int(time.time())}.{secrets.token_urlsafe(24)}'
        signature = hmac.new(self._key, payload.encode(), hashlib.sha256).hexdigest()
        return f'{payload}.{signature}'

    def valid(self, token: str) -> bool:
        try:
            if len(token) > 256:
                return False
            issued, nonce, signature = token.split('.')
            age = time.time() - int(issued)
            expected = hmac.new(self._key, f'{issued}.{nonce}'.encode(), hashlib.sha256).hexdigest()
            return 0 <= age < self.lifetime and hmac.compare_digest(signature, expected)
        except (ValueError, TypeError):
            return False

    def set_cookie(self, response: Response, request: Request) -> None:
        response.set_cookie(self.cookie, self.issue(), max_age=self.lifetime,
                            httponly=True, secure=request.url.scheme == 'https',
                            samesite='strict', path='/api/v1')

    def websocket_allowed(self, websocket: WebSocket, *, auth_enabled: bool, expected: str) -> bool:
        headers = websocket.headers
        # Reject browser handshakes from every foreign origin, including those
        # carrying cached Basic credentials. Native CLI clients omit Origin.
        origin = headers.get('origin')
        if origin is not None and not same_origin(websocket.scope):
            return False
        if not auth_enabled:
            from .local_access import is_local_operator
            return is_local_operator(websocket.scope)
        authorization = headers.get('authorization', '')
        if authorization.startswith('Basic ') and authorization[6:].strip().isascii() and hmac.compare_digest(authorization[6:].strip(), expected):
            return True
        return bool(origin is not None and self.valid(websocket.cookies.get(self.cookie, '')))


class BrowserSecurityMiddleware:
    """Apply security headers even to denials, snapshots and streaming files."""
    def __init__(self, app: ASGIApp, *, https_only: bool | None = None, hsts: bool | None = None) -> None:
        self.app = app
        self.https_only = os.environ.get('THE_LAB_HTTPS_ONLY') == '1' if https_only is None else https_only
        self.hsts = os.environ.get('THE_LAB_HSTS') == '1' if hsts is None else hsts

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] == 'websocket' and self.https_only and scope.get('scheme') != 'wss':
            await send({'type': 'websocket.close', 'code': 1008})
            return
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)

        async def secured_send(message: Message) -> None:
            if message['type'] == 'http.response.start':
                headers = MutableHeaders(scope=message)
                csp = DEFAULT_CSP
                scheme = 'https' if scope.get('scheme') == 'https' else 'http'
                origin = canonical_origin(f'{scheme}://{Headers(scope=scope).get("host", "")}')
                if origin:
                    # Explicit WS sources preserve same-origin upgrades in
                    # browsers that do not include WebSockets in CSP 'self'.
                    socket_origin = origin.replace('https://', 'wss://', 1).replace('http://', 'ws://', 1)
                    csp = csp.replace("connect-src 'self'", f"connect-src 'self' {socket_origin}")
                defaults = {
                    'Cache-Control': 'private, no-cache',
                    'X-Content-Type-Options': 'nosniff',
                    'X-Frame-Options': 'SAMEORIGIN',
                    'Referrer-Policy': 'no-referrer',
                    'Permissions-Policy': 'geolocation=(), microphone=(), camera=()',
                    'Content-Security-Policy': csp,
                }
                for key, value in defaults.items():
                    if key not in headers:
                        headers[key] = value
                content_type = headers.get('content-type', '').split(';')[0].lower()
                if scope.get('path', '').startswith('/api/v1/files/') and content_type in ('text/html', 'image/svg+xml', 'application/xhtml+xml'):
                    headers['Content-Security-Policy'] = FILE_CSP
                if self.hsts and scope.get('scheme') == 'https':
                    headers['Strict-Transport-Security'] = 'max-age=15552000'
            await send(message)

        if self.https_only and scope.get('scheme') != 'https':
            from starlette.datastructures import URL
            url = URL(scope=scope).replace(scheme='https')
            return await RedirectResponse(str(url), status_code=308)(scope, receive, secured_send)
        # CORS governs response readability; independently refuse browser
        # mutations from foreign origins (cached HTTP Basic is ambient auth).
        if scope.get('method') not in ('GET', 'HEAD', 'OPTIONS') and Headers(scope=scope).get('origin') is not None and not same_origin(scope):
            return await Response('Forbidden origin', status_code=403)(scope, receive, secured_send)
        await self.app(scope, receive, secured_send)


def wrap_browser_security(app: ASGIApp) -> ASGIApp:
    """Wrap a raw ASGI application; cross-origin access is opt-in, read-only."""
    app = CORSMiddleware(app, allow_origins=configured_origins(), allow_credentials=False,
                         allow_methods=['GET', 'HEAD', 'OPTIONS'],
                         allow_headers=['Authorization', 'Content-Type'])
    return BrowserSecurityMiddleware(app)


def install_browser_security(app: FastAPI) -> None:
    app.add_middleware(CORSMiddleware, allow_origins=configured_origins(),
                       allow_credentials=False, allow_methods=['GET', 'HEAD', 'OPTIONS'],
                       allow_headers=['Authorization', 'Content-Type'])
    app.add_middleware(BrowserSecurityMiddleware)
