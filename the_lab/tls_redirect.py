"""Serve TLS and a small plaintext redirect on the same listening sockets.

TLS records stay in the kernel until asyncio takes ownership of the accepted
socket.  Consequently Uvicorn sees the original peer and an ordinary TLS
transport, including for WebSocket connections and trusted-proxy handling.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import sys
from collections.abc import Callable, Sequence
from typing import cast
from urllib.parse import urlsplit

import h11
import uvicorn


logger = logging.getLogger("uvicorn.error")
_HEADER_LIMIT = 16 * 1024
_CONNECTION_TIMEOUT = 10.0
_MAX_PENDING_CONNECTIONS = 256


def https_redirect_target(host_header: str, path: str, https_port: int) -> str:
    """Validate an HTTP authority and origin-form target before redirecting."""
    if (
        not host_header
        or any(ord(char) <= 32 or ord(char) >= 127 or char in '/\\?#@' for char in host_header)
        or not path.startswith("/")
        or path.startswith("//")
        or any(ord(char) <= 32 or ord(char) >= 127 or char in "\\#" for char in path)
        or not 0 < https_port <= 65535
    ):
        raise ValueError("Invalid redirect target")
    parsed = urlsplit("//" + host_header)
    if not parsed.hostname or parsed.netloc != host_header:
        raise ValueError("Invalid redirect host")
    parsed.port  # Validate an incoming port before replacing it.
    hostname = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    port = f":{https_port}" if https_port != 443 else ""
    return f"https://{hostname}{port}{path}"


class _SharedPortListener:
    """The small subset of asyncio.Server that Uvicorn's shutdown uses."""

    def __init__(self, owner: RedirectingTLSServer, sock: socket.socket) -> None:
        self.owner = owner
        self.sockets = (sock,)
        self._closed = False
        self._accept_task = asyncio.create_task(self._accept())

    async def _accept(self) -> None:
        loop = asyncio.get_running_loop()
        while not self._closed:
            try:
                client, _ = await loop.sock_accept(self.sockets[0])
            except asyncio.CancelledError:
                return
            except OSError:
                if self._closed:
                    return
                logger.exception("Error accepting a shared HTTP/HTTPS connection")
                await asyncio.sleep(0.1)
                continue
            if len(self.owner._pending_connections) >= self.owner._pending_limit:
                client.close()
                continue
            task = asyncio.create_task(self.owner._handle_connection(client))
            self.owner._pending_connections.add(task)
            task.add_done_callback(self.owner._pending_connections.discard)

    def close(self) -> None:
        self._closed = True
        self._accept_task.cancel()
        for sock in self.sockets:
            sock.close()

    async def wait_closed(self) -> None:
        await asyncio.gather(self._accept_task, return_exceptions=True)


class RedirectingTLSServer(uvicorn.Server):
    """Uvicorn with HTTP-to-HTTPS redirects on its TLS port.

    Only listener creation differs from Uvicorn.  Its normal ASGI protocol,
    lifespan, request limits, signal handling, and graceful shutdown remain in
    charge after a TLS handshake.  Pending classification/handshake operations
    are bounded separately because they precede Uvicorn's connection tracking.
    """

    def __init__(self, config: uvicorn.Config) -> None:
        super().__init__(config)
        self._pending_connections: set[asyncio.Task[None]] = set()
        self._pending_limit = min(config.limit_concurrency or _MAX_PENDING_CONNECTIONS, _MAX_PENDING_CONNECTIONS)

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        if not self.config.ssl:
            raise ValueError("The shared HTTP/HTTPS listener requires TLS")
        if self.config.fd is not None or self.config.uds is not None:
            raise ValueError("The shared HTTP/HTTPS listener requires TCP sockets")
        await self.lifespan.startup()
        if self.lifespan.should_exit:
            self.should_exit = True
            return

        config = self.config
        loop = asyncio.get_running_loop()
        bound_servers: list[asyncio.base_events.Server] = []
        listeners: list[socket.socket] = []
        try:
            # Let asyncio perform its usual address resolution, IPv6 binding,
            # reuse-address setup and supplied-socket handling.  No protocol is
            # installed and nothing accepts until the duplicated sockets below.
            factory = self._create_protocol
            if sockets is not None:
                for sock in sockets:
                    if sys.platform == "win32" and config.workers > 1:
                        sock = socket.fromshare(sock.share(os.getpid()))  # type: ignore[attr-defined]
                    bound_servers.append(await loop.create_server(factory, sock=sock, start_serving=False))
            else:
                bound_servers.append(await loop.create_server(
                    factory, host=config.host, port=config.port, start_serving=False,
                ))
            for bound_server in bound_servers:
                for bound_socket in bound_server.sockets or ():
                    listeners.append(bound_socket.dup())
            for bound_server in bound_servers:
                bound_server.close()
                await bound_server.wait_closed()
            for listener in listeners:
                listener.setblocking(False)
                listener.listen(config.backlog)
            # Uvicorn only calls close()/wait_closed() on its listener objects.
            self.servers = cast(list[asyncio.base_events.Server], [
                _SharedPortListener(self, listener) for listener in listeners
            ])
        except BaseException as exc:
            for bound_server in bound_servers:
                bound_server.close()
            for listener in listeners:
                listener.close()
            await self.lifespan.shutdown()
            if isinstance(exc, OSError):
                logger.error(exc)
                raise SystemExit(1) from exc
            raise
        if sockets is None:
            self._log_started_message(cast(Sequence[socket.SocketType], listeners))
        self.started = True

    def _create_protocol(self) -> asyncio.Protocol:
        protocol_class = cast(Callable[..., asyncio.Protocol], self.config.http_protocol_class)
        return protocol_class(
            config=self.config,
            server_state=self.server_state,
            app_state=self.lifespan.state,
            _loop=asyncio.get_running_loop(),
        )

    async def _handle_connection(self, client: socket.socket) -> None:
        transferred = False
        try:
            transferred = await asyncio.wait_for(self._dispatch(client), timeout=_CONNECTION_TIMEOUT)
        except (asyncio.TimeoutError, OSError, h11.RemoteProtocolError, ValueError):
            pass
        finally:
            if not transferred:
                client.close()

    async def _dispatch(self, client: socket.socket) -> bool:
        loop = asyncio.get_running_loop()
        # MSG_PEEK preserves every TLS byte for asyncio's SSL transport.  An
        # event-loop reader also works when a client sends its first byte late.
        while True:
            try:
                first_byte = client.recv(1, socket.MSG_PEEK)
                break
            except BlockingIOError:
                ready: asyncio.Future[None] = loop.create_future()

                def readable() -> None:
                    if not ready.done():
                        ready.set_result(None)

                try:
                    loop.add_reader(client.fileno(), readable)
                except NotImplementedError:
                    # Windows ProactorEventLoop has no readiness callbacks.
                    # Keep its fallback bounded by the same connection deadline.
                    await asyncio.sleep(0.01)
                    continue
                try:
                    await ready
                finally:
                    loop.remove_reader(client.fileno())
        if not first_byte:
            return False
        if first_byte == b"\x16":
            await loop.connect_accepted_socket(
                self._create_protocol, client, ssl=self.config.ssl,
                ssl_handshake_timeout=_CONNECTION_TIMEOUT,
            )
            return True
        await self._redirect(client)
        return False

    async def _redirect(self, client: socket.socket) -> None:
        connection = h11.Connection(h11.SERVER, max_incomplete_event_size=_HEADER_LIMIT)
        loop = asyncio.get_running_loop()
        received = 0
        target = None
        try:
            while received < _HEADER_LIMIT:
                chunk = await loop.sock_recv(client, min(4096, _HEADER_LIMIT - received))
                if not chunk:
                    return
                received += len(chunk)
                connection.receive_data(chunk)
                request = connection.next_event()
                if request is h11.NEED_DATA:
                    continue
                if not isinstance(request, h11.Request):
                    break
                host = next((value for name, value in request.headers if name == b"host"), b"")
                address = client.getsockname()
                port = address[1] if client.family in (socket.AF_INET, socket.AF_INET6) else self.config.port
                target = https_redirect_target(host.decode("ascii"), request.target.decode("ascii"), port)
                break
        except (h11.RemoteProtocolError, UnicodeDecodeError, ValueError):
            pass
        if target is None:
            response = b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        else:
            response = (
                "HTTP/1.1 308 Permanent Redirect\r\n"
                f"Location: {target}\r\n"
                "Content-Length: 0\r\nConnection: close\r\n\r\n"
            ).encode("ascii")
        await loop.sock_sendall(client, response)

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        for server in self.servers:
            server.close()
        pending = list(self._pending_connections)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        await super().shutdown(sockets=sockets)
