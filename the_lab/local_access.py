"""Trust direct loopback connections for private labs without a configured login."""
from ipaddress import ip_address
from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.types import Scope


def is_loopback_host(host: str | None) -> bool:
    if host is None:
        return False
    host = host.strip("[]").lower()
    if host in {"localhost", "localhost.localdomain"}:
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def is_local_operator(scope: Scope) -> bool:
    client = scope.get("client")
    if not client or not is_loopback_host(client[0]):
        return False
    headers = Headers(scope=scope)
    if any(key == "forwarded" or key.startswith("x-forwarded-") or key == "x-real-ip" for key in headers):
        return False
    hosts = headers.getlist("host")
    if len(hosts) != 1:
        return False
    try:
        authority = urlsplit("//" + hosts[0])
        if (authority.netloc != hosts[0] or authority.username is not None
                or not is_loopback_host(authority.hostname)):
            return False
        # Browsers send Origin for unsafe requests and WebSocket upgrades.
        origins = headers.getlist("origin")
        if not origins:
            return True
        scheme = {"ws": "http", "wss": "https"}.get(scope["scheme"], scope["scheme"])
        return origins == [f"{scheme}://{hosts[0]}"]
    except ValueError:
        return False
