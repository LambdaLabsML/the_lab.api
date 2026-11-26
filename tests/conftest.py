"""Choose disposable application state before collection imports the server.

Tests that need a particular configuration provide their own temporary project.
No application state or user configuration is taken from the developer's lab.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

_ISOLATED_KEYS = {
    "HOME", "XDG_CONFIG_HOME", "CODEX_HOME", "CLAUDE_CONFIG_DIR",
    "PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX",
}
_ORIGINAL_ENV = {key: value for key, value in os.environ.items()
                 if key.startswith("THE_LAB_") or key in _ISOLATED_KEYS}
_ORIGINAL_BYTECODE = (sys.dont_write_bytecode, sys.pycache_prefix)
_SESSION = TemporaryDirectory(prefix="the-lab-pytest-")
_ROOT = Path(_SESSION.name)

for key in tuple(os.environ):
    if key.startswith("THE_LAB_"):
        os.environ.pop(key)
for folder in ("repo", "home", "config", "state"):
    (_ROOT / folder).mkdir()
os.environ.update(
    THE_LAB_REPO=str(_ROOT / "repo"),
    THE_LAB_STATE_DIR=str(_ROOT / "state"),
    HOME=str(_ROOT / "home"),
    XDG_CONFIG_HOME=str(_ROOT / "config"),
    CODEX_HOME=str(_ROOT / "home" / ".codex"),
    CLAUDE_CONFIG_DIR=str(_ROOT / "home" / ".claude"),
    PYTHONDONTWRITEBYTECODE="1",
    PYTHONPYCACHEPREFIX=str(_ROOT / "bytecode"),
)
sys.dont_write_bytecode = True
sys.pycache_prefix = str(_ROOT / "bytecode")


def pytest_unconfigure() -> None:
    for key in tuple(os.environ):
        if key.startswith("THE_LAB_") or key in _ISOLATED_KEYS:
            os.environ.pop(key)
    os.environ.update(_ORIGINAL_ENV)
    sys.dont_write_bytecode, sys.pycache_prefix = _ORIGINAL_BYTECODE
    _SESSION.cleanup()
