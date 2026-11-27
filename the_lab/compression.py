"""Global compression leaves the dashboard's negotiated encodings intact."""
from starlette.middleware.gzip import GZipMiddleware
from starlette.types import Receive, Scope, Send


class NegotiatedGZipMiddleware(GZipMiddleware):
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # This endpoint caches Brotli/gzip/identity and respects their qvalues.
        # Starlette's ordinary gzip middleware only checks for the substring
        # "gzip", so it would recompress identity even for gzip;q=0.
        if scope["type"] == "http" and scope["path"] == "/api/v1/dashboard/research-data":
            await self.app(scope, receive, send)
        else:
            await super().__call__(scope, receive, send)
