"""Select the serving surface before importing private application state.

The public demo deliberately never imports Store, runner, route modules, or
their startup hooks. Keep this decision based on the current environment:
CLI helpers may already have imported ``deps`` before selecting demo mode.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

if os.environ.get("THE_LAB_DEMO", "").strip().lower() in {"1", "true", "yes"}:
    from .public_demo import create_public_demo

    app = create_public_demo(Path(os.environ.get("THE_LAB_REPO", os.getcwd())))
else:
    # Preserve the module identity used by integrations that patch app.store,
    # app.runner, or other private application globals.
    from . import private_app as _private_app

    sys.modules[__name__] = _private_app
