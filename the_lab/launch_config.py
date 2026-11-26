"""Shared, non-secret launch defaults and connection discovery.

CLI flags > environment > project defaults > user defaults > discovery.
Resolved values carry their source so menus never overwrite explicit flags.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, TypedDict
from urllib.parse import urlsplit, urlunsplit

from . import jsonio


class LaunchSettings(TypedDict):
    version: int
    connection: dict[str, Any]
    agent: dict[str, Any]
    server: dict[str, Any]


class LaunchConfigError(ValueError):
    pass


AGENT_DEFAULTS = {"agent": "claude", "model": None, "role": None,
                  "sandbox": "auto", "duration": "15m", "no_isolated": False,
                  "no_skip_permissions": False, "mode": "single"}
SERVER_DEFAULTS = {"host": "127.0.0.1", "port": 8000, "https": False,
                   "serve_git": False, "dev": False, "http_redirect_port": None}
_AGENT_KEYS = {"provider", "model", "models", "role", "sandbox", "duration", "isolated", "permissions", "mode"}
_SERVER_KEYS = set(SERVER_DEFAULTS)
_RANK = {"default": 0, "discovered": 1, "user": 2, "project": 3, "environment": 4, "choice": 5, "session": 5, "flag": 6}


def project_root(path: Path) -> Path:
    path = path.resolve()
    match = re.search(r"[/\\]\.the_lab[/\\]agents[/\\][^/\\]+", str(path))
    if match:
        return Path(str(path)[:match.start()])
    for candidate in (path, *path.parents):
        if (candidate / ".git").exists():
            return candidate
    return path


def user_config_path() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "the-lab" / "launch.json"


def runtime_defaults(repo: Path) -> dict:
    path = project_root(repo) / ".the_lab" / "sandbox" / "runtime.json"
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict):
            raise ValueError()
        port = data.get("api_port", 8000)
        if isinstance(port, bool) or not str(port).isdigit() or not 1 <= int(port) <= 65535:
            raise ValueError()
        if data.get("api_scheme", "http") not in {"http", "https"}:
            raise ValueError()
        return {**data, "api_port":int(port)}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise LaunchConfigError(f"Cannot read server runtime settings at {path}; expected an HTTP(S) scheme and valid port") from None


def project_config_path(repo: Path) -> Path:
    return project_root(repo) / ".the_lab" / "launch.json"


def initialized(repo: Path) -> bool:
    repo = project_root(repo)
    # Merely running a server creates .the_lab; its existence is not setup.
    return (any((repo / name).is_file() for name in (".the_lab/PROMPT.md", "PROMPT.md"))
            or any((repo / ".the_lab").glob("PROMPT.*.md")))


def _url(value):
    if not isinstance(value, str):
        raise LaunchConfigError("connection.url must be an HTTP(S) URL")
    parsed = urlsplit(value)
    try:
        port = parsed.port
    except ValueError:
        raise LaunchConfigError("connection.url has an invalid port") from None
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username
            or parsed.password or parsed.query or parsed.fragment or port == 0):
        raise LaunchConfigError("connection.url must be HTTP(S), without credentials, query parameters or fragments; credentials belong in .the_lab/env")


def validate(config: dict) -> dict:
    if not isinstance(config, dict):
        raise LaunchConfigError("Launch configuration must be a JSON object")
    if set(config) - {"version", "connection", "agent", "server"}:
        raise LaunchConfigError("Unknown launch configuration section; use connection, agent or server")
    if type(config.get("version", 1)) is not int or config.get("version", 1) != 1:
        raise LaunchConfigError("Unsupported launch configuration version")
    for section, allowed in (("connection", {"url"}), ("agent", _AGENT_KEYS), ("server", _SERVER_KEYS)):
        values = config.get(section, {})
        if not isinstance(values, dict) or set(values) - allowed:
            raise LaunchConfigError(f"Invalid {section} launch settings; allowed keys: {', '.join(sorted(allowed))}")
    connection, agent, server = (config.get(key, {}) for key in ("connection", "agent", "server"))
    if "url" in connection:
        _url(connection["url"])
    for key, choices in (("provider", {"claude", "codex"}), ("sandbox", {"auto", "on", "off"}),
                         ("mode", {"single", "loop"}), ("permissions", {"automatic", "ask"})):
        if key in agent and (not isinstance(agent[key], str) or agent[key] not in choices):
            raise LaunchConfigError(f"agent.{key} must be one of {', '.join(sorted(choices))}")
    if "role" in agent and (not isinstance(agent["role"], str) or not re.fullmatch(r"[a-z0-9_-]{1,32}", agent["role"])):
        raise LaunchConfigError("agent.role must be a role name (lowercase letters, numbers, underscores or hyphens)")
    if "duration" in agent and (not isinstance(agent["duration"], str) or not re.fullmatch(r"[1-9][0-9]*[smhd]", agent["duration"])):
        raise LaunchConfigError("agent.duration must be an interval such as 30s, 15m or 2h")
    if agent.get("model") is not None and (not isinstance(agent["model"], str) or not agent["model"].strip()):
        raise LaunchConfigError("agent.model must be a non-empty model name")
    models = agent.get("models", {})
    if not isinstance(models, dict) or set(models) - {"claude", "codex"} or any(v is not None and (not isinstance(v, str) or not v.strip()) for v in models.values()):
        raise LaunchConfigError("agent.models must map claude/codex to model names")
    for values, key in ((agent, "isolated"), (server, "https"), (server, "serve_git"), (server, "dev")):
        if key in values and not isinstance(values[key], bool):
            raise LaunchConfigError(f"{key} must be true or false")
    for key in ("port", "http_redirect_port"):
        if key in server and (type(server[key]) is not int or not (0 if key == "http_redirect_port" else 1) <= server[key] <= 65535):
            raise LaunchConfigError(f"server.{key} must be a valid port number")
    if "host" in server and (not isinstance(server["host"], str) or not server["host"].strip()):
        raise LaunchConfigError("server.host must be a host name or address")
    return config


def _read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise LaunchConfigError(f"Cannot read launch settings at {path}; expected valid JSON") from None
    try:
        return validate(data)
    except LaunchConfigError as error:
        raise LaunchConfigError(f"{path}: {error}") from None


def layers(repo: Path, *, include_project=True):
    result = [("user", _read(user_config_path()))]
    if include_project:
        result.append(("project", _read(project_config_path(repo))))
    return result


def merged(repo: Path) -> LaunchSettings:
    result: LaunchSettings = {"version": 1, "connection": {}, "agent": {}, "server": {}}
    for _, layer in layers(repo):
        for section, target in (("connection", result["connection"]), ("agent", result["agent"]), ("server", result["server"])):
            values = layer.get(section, {})
            if section == "agent" and "models" in values:
                target["models"] = {**target.get("models", {}), **values["models"]}
                values = {k: v for k, v in values.items() if k != "models"}
            target.update(values)
    return result


def save(repo: Path, changes: dict, *, global_defaults: bool = False) -> Path:
    validate(changes)
    path = user_config_path() if global_defaults else project_config_path(repo)
    data = _read(path)
    data["version"] = 1
    for section in ("connection", "agent", "server"):
        if section in changes:
            values = dict(changes[section])
            if "models" in values:
                values["models"] = {**data.get(section, {}).get("models", {}), **values["models"]}
            data[section] = {**data.get(section, {}), **values}
    validate(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    jsonio.write_json(path, data)
    return path


def _boolean(value: str, name: str) -> bool:
    if value.lower() not in {"1", "true", "yes", "on", "0", "false", "no", "off"}:
        raise LaunchConfigError(f"{name} must be true or false")
    return value.lower() in {"1", "true", "yes", "on"}


def apply(args, kind: str, repo: Path, *, include_project=True):
    """Fill absent parser values, preserving explicit false and their source."""
    defaults = AGENT_DEFAULTS if kind == "agent" else SERVER_DEFAULTS
    candidates = {key: (value, "default") for key, value in defaults.items()}
    if kind == "server":
        runtime = runtime_defaults(repo)
        if runtime:
            candidates.update(port=(runtime["api_port"], "discovered"),
                              https=(runtime.get("api_scheme") == "https", "discovered"))
    candidates.update(url=(None, "default"))
    if kind == "agent":
        candidates.update(port=(None, "default"), https=(None, "default"))
    maps = {"provider": "agent", "isolated": "no_isolated", "permissions": "no_skip_permissions"}
    model_layers = []
    for source, config in layers(repo, include_project=include_project):
        for key, value in config.get(kind, {}).items():
            if key in {"model", "models"}:
                continue
            key = maps.get(key, key)
            if key == "no_isolated":
                value = not value
            if key == "no_skip_permissions":
                value = value == "ask"
            candidates[key] = value, source
        if "url" in config.get("connection", {}):
            candidates["url"] = config["connection"]["url"], source
        model_layers.append((source, config.get("agent", {})))
    variables = {"url": "THE_LAB_API_URL", "port": "THE_LAB_PORT", "https": "THE_LAB_HTTPS"}
    variables.update({"agent": "THE_LAB_AGENT", "model": "THE_LAB_MODEL", "role": "THE_LAB_ROLE",
                      "sandbox": "THE_LAB_SANDBOX", "duration": "THE_LAB_INTERVAL"} if kind == "agent" else {"host": "THE_LAB_HOST"})
    for key, name in variables.items():
        value = os.environ.get(name, "").strip()
        if not value:
            continue
        if key == "port":
            if not value.isdigit() or not 1 <= int(value) <= 65535:
                raise LaunchConfigError(f"{name} must be a port between 1 and 65535")
            value = int(value)
        elif key == "https":
            value = _boolean(value, name)
        candidates[key] = value, "environment"
    sources = {}
    for key, (value, source) in candidates.items():
        explicit = getattr(args, key, None)
        if explicit is not None:
            sources[key] = "flag"
        else:
            setattr(args, key, value)
            sources[key] = source
    if kind == "agent" and getattr(args, "model", None) is None:
        for source, values in model_layers:
            if args.agent in values.get("models", {}):
                model = values["models"][args.agent]
            elif "model" in values and values.get("provider", args.agent) == args.agent:
                model = values["model"]
            else:
                continue
            if sources["model"] not in {"flag", "environment"}:
                args.model, sources["model"] = model, source
    if kind == "agent":
        validate({"agent": {"provider": args.agent, "sandbox": args.sandbox,
                             "duration": args.duration, "mode": args.mode}})
    else:
        validate({"server": {key: getattr(args, key) for key in SERVER_DEFAULTS if getattr(args, key, None) is not None}})
    args._launch_sources = sources
    return args


def user_defaults():
    return _read(user_config_path())


def api_base(args, repo: Path | None) -> str:
    """Resolve connection components for agents, messages, wait and launch UI."""
    runtime = runtime_defaults(repo) if repo else {}
    config = merged(repo) if repo else {"version": 1, "connection": {}, "agent": {}, "server": {}}
    sources = getattr(args, "_launch_sources", {})
    url = getattr(args, "url", None)
    url_source = sources.get("url", "flag" if url else "default")
    if not url:
        url = os.environ.get("THE_LAB_API_URL", "").strip()
        url_source = "environment" if url else "default"
    if not url:
        url = config.get("connection", {}).get("url")
        url_source = "project" if url else "default"
    if not url:
        saved_server = config.get("server", {})
        scheme = runtime.get("api_scheme") or ("https" if saved_server.get("https") else "http")
        port = runtime.get("api_port") or saved_server.get("port", 8000)
        url = f"{scheme}://localhost:{port}/api/v1"
    _url(url)
    parsed = urlsplit(url)
    scheme, hostname, port = parsed.scheme, parsed.hostname, parsed.port
    for key in ("port", "https"):
        value = getattr(args, key, None)
        source = sources.get(key, "flag" if value else "default")
        if value is None or (key == "https" and not sources and not value):
            continue
        if _RANK[source] >= _RANK[url_source] and url_source != "flag":
            if key == "https":
                scheme = "https" if value else "http"
            else:
                port = value
    if not hostname or scheme not in {"http", "https"}:
        raise LaunchConfigError("The Lab API URL must use HTTP or HTTPS and include a host")
    host = f"[{hostname}]" if ":" in hostname else hostname
    authority = host + (f":{port}" if port is not None else "")
    path = parsed.path.rstrip("/")
    if not path.endswith("/api/v1"):
        path += "/api/v1"
    return urlunsplit((scheme, authority, path, "", ""))
