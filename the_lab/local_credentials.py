"""Owner-only credentials for agents launched beside a local Lab server."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values


def is_local_credential_file(repo: Path, path: Path) -> bool:
    resolved = path.resolve()
    return (resolved in {(repo / ".env").resolve(), (repo / ".the_lab" / "env").resolve()}
            or (resolved.parent == (repo / ".the_lab").resolve() and resolved.name.startswith(".env-")))


def read_local_credentials(repo: Path) -> tuple[str, str]:
    """Read saved values for editing, without changing the process environment."""
    saved = repo / ".the_lab" / "env"
    values = dotenv_values(saved if saved.exists() else repo / ".env", interpolate=False)
    return values.get("THE_LAB_USER") or "", values.get("THE_LAB_PASSWORD") or ""


def save_local_credentials(repo: Path, *, scheme: str, port: int,
                           user: str | None = None, password: str | None = None) -> None:
    target = repo / ".the_lab" / "env"
    user = os.environ.get("THE_LAB_USER", "") if user is None else user
    password = os.environ.get("THE_LAB_PASSWORD", "") if password is None else password
    if not user.strip() or not password.strip():
        target.unlink(missing_ok=True)
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".env-", dir=target.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            for key, value in {"THE_LAB_API_URL": f"{scheme}://localhost:{port}/api/v1",
                               "THE_LAB_USER": user, "THE_LAB_PASSWORD": password}.items():
                stream.write(f"{key}={json.dumps(value, ensure_ascii=False)}\n")
        os.replace(name, target)
    finally:
        Path(name).unlink(missing_ok=True)


def load_local_credentials(repo: Path, api_base: str, *, explicit_url: bool = False,
                           for_server: bool = False) -> bool:
    """Use a matching local server's credentials; explicit environment wins.

    Parse dotenv values as data, without shell execution or ${...} expansion.
    Clients never send a discovered password to another host or server port.
    A local server may retain its project login when changing scheme or port.
    """
    if os.environ.get("THE_LAB_USER") or os.environ.get("THE_LAB_PASSWORD"):
        return False
    destination = urlsplit(api_base)
    if destination.hostname not in {"localhost", "127.0.0.1", "::1"}:
        return False
    port = destination.port or (443 if destination.scheme == "https" else 80)
    saved = repo / ".the_lab" / "env"
    try:
        if saved.is_file():
            values = dotenv_values(saved, interpolate=False)
            source = urlsplit(values.get("THE_LAB_API_URL") or "")
            if not for_server and (source.scheme != destination.scheme or source.port != port):
                return False
        else:
            # Existing servers predate .the_lab/env; use their project .env.
            from .sandbox import sandbox_runtime_path
            runtime = sandbox_runtime_path(repo)
            if runtime.is_file():
                from .sandbox import load_runtime_info
                info = load_runtime_info(repo)
                if not for_server and (info["api_port"] != port or info["api_scheme"] != destination.scheme):
                    return False
            elif explicit_url and not for_server:
                return False
            values = dotenv_values(repo / ".env", interpolate=False)
    except (OSError, ValueError):
        return False
    user, password = values.get("THE_LAB_USER"), values.get("THE_LAB_PASSWORD")
    if not user or not password:
        return False
    os.environ.update(THE_LAB_USER=user, THE_LAB_PASSWORD=password)
    return True
