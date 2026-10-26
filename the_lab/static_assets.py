"""Long-lived private caching for Vite's content-addressed assets."""
import re
from fastapi.staticfiles import StaticFiles


class DashboardAssets(StaticFiles):
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        if response.status_code in (200, 304) and re.search(r"-[A-Za-z0-9_-]{8}\.[a-z0-9]+$", path):
            response.headers["Cache-Control"] = "private, max-age=31536000, immutable"
        return response
