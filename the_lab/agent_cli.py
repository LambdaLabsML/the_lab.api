"""CLI to launch a supported coding agent in loop mode from a prompt file."""

import argparse
import os
import shutil
import socket
import sys
import time
from pathlib import Path
from typing import NoReturn

from .agent_sessions import SessionSummary

from .sandbox import build_sandbox_command, load_sandbox_config, sandbox_capabilities
from . import cli_output as ui

# PROMPT_api.md ships with the_lab package
_PROMPT_API = Path(__file__).parent / "PROMPT_api.md"


def _find_repo_root(*paths: Path) -> Path | None:
    for path in paths:
        cur = path.resolve()
        if cur.is_file():
            cur = cur.parent
        for candidate in (cur, *cur.parents):
            if (candidate / ".git").exists():
                return candidate
    return None


def _resolve_api(args, repo_root: "Path | None"):
    """Resolve the Lab API base URL and an SSL context for the agent's calls.

    Precedence for the scheme: --url override > --https flag > the api_scheme the
    server records in runtime.json (the same source sandbox_guest reads) > http.
    HTTPS to a localhost self-signed cert can't be verified, so for a local
    https endpoint we return an unverified context; remote https keeps normal
    verification. Returns (api_base, ssl_ctx, insecure).
    """
    import ssl as _ssl
    import urllib.parse as _uparse

    from .launch_config import api_base
    base = api_base(args, repo_root)
    scheme = _uparse.urlparse(base).scheme

    host = _uparse.urlparse(base).hostname or "localhost"
    insecure = scheme == "https" and host in ("localhost", "127.0.0.1", "0.0.0.0")
    ctx = None
    if insecure:
        ctx = _ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = _ssl.CERT_NONE
    return base, ctx, insecure


def _agent_binary(agent: str) -> str:
    name = "claude" if agent == "claude" else "codex"
    # Resolve to absolute path so the binary is reachable inside the sandbox
    # where PATH may differ from the host environment.
    return shutil.which(name) or name


def _api_curl_command(api_base: str, insecure: bool) -> str:
    """Return a shell-safe API fallback command for the generated prompt."""
    curl = "curl -k" if insecure else "curl"
    # Do not interpolate credentials into the prompt: the agent process already
    # inherits them when Basic Auth is configured, and quoted expansion safely
    # preserves special characters in the password.
    user = os.environ.get("THE_LAB_USER", "").strip()
    password = os.environ.get("THE_LAB_PASSWORD", "").strip()
    auth = ' -u "$THE_LAB_USER:$THE_LAB_PASSWORD"' if user and password else ""
    return f"{curl}{auth} {api_base}/orient"


def _build_launch_command(
    agent: str,
    agent_bin: str,
    loop_prompt: str,
    model: str | None,
    no_skip_permissions: bool,
    mcp_config: str | None = None,
    mcp_path: str | None = None,
    sandboxed: bool = False,
    extra_agent_args: list[str] | None = None,
    resume_session_id: str | None = None,
    resume_cwd: str | None = None,
) -> list[str]:
    """Build the agent launch command.

    mcp_config: raw JSON content — written to mcp_path (or a temp file if
                mcp_path is None) and passed via --mcp-config for Claude.
                Codex receives equivalent launch-scoped ``-c`` overrides.
    mcp_path:   destination path for the MCP config file.  Caller is
                responsible for ensuring this path is visible inside the
                sandbox (write it there, or inject it via bwrap --file).
    sandboxed:  (unused — kept for API compat) sandbox_guest now creates a nested
                user namespace so getuid() returns non-zero and
                --dangerously-skip-permissions is accepted.
    extra_agent_args: additional flags forwarded verbatim to the agent binary,
                inserted before the ``--`` / prompt separator so they are
                parsed by the agent itself.  Example: ``['--resume', '<id>']``.
    resume_session_id: Codex session id to resume using its native ``resume``
                subcommand. Claude continues to receive resume flags through
                ``extra_agent_args``.
    resume_cwd: explicit working root for a resumed Codex session. This avoids
                an old, removed worktree in the saved session metadata.
    """
    if agent == "claude":
        cmd = [agent_bin]
        if not no_skip_permissions:
            cmd.append("--dangerously-skip-permissions")
        if model:
            cmd.extend(["--model", model])
        if extra_agent_args:
            cmd.extend(extra_agent_args)
        if mcp_config:
            if mcp_path is None:
                mcp_path = str(_write_mcp_config(mcp_config))
            cmd.extend(["--mcp-config", mcp_path, "--"])
        cmd.append(loop_prompt)
        return cmd

    # Codex does not understand Claude's JSON --mcp-config flag.  Its CLI
    # accepts TOML overrides instead, which keeps this registration scoped to
    # the launched session without modifying ~/.codex or the worktree.
    cmd = [agent_bin]
    if mcp_config:
        cmd.extend(_codex_mcp_config_overrides(mcp_config))
    if resume_session_id:
        cmd.append("resume")
    if no_skip_permissions:
        cmd.extend(["--ask-for-approval", "on-request", "--sandbox", "workspace-write"])
    else:
        cmd.append("--yolo")
    if model:
        cmd.extend(["--model", model])
    if resume_cwd:
        cmd.extend(["--cd", resume_cwd])
    if extra_agent_args:
        cmd.extend(extra_agent_args)
    if resume_session_id:
        cmd.append(resume_session_id)
    cmd.append(loop_prompt)
    return cmd


def _write_mcp_config(mcp_config: str, *, mode: int = 0o600) -> Path:
    """Write this launch's MCP config to its own temp file.

    The config names the lab API URL and credentials, so it must never be a
    shared path: agents of different labs on one machine used to overwrite a
    common /tmp/the-lab-mcp.json and end up talking to each other's server.
    Owner-only by default (it holds the lab password); removed at exit.
    """
    import atexit
    import tempfile

    fd, name = tempfile.mkstemp(prefix="the-lab-mcp-", suffix=".json")
    with os.fdopen(fd, "w") as fh:
        fh.write(mcp_config)
    os.chmod(name, mode)
    atexit.register(lambda: Path(name).unlink(missing_ok=True))
    return Path(name)


def _codex_mcp_config_overrides(mcp_config: str) -> list[str]:
    """Translate Claude-style MCP JSON into Codex launch-time TOML overrides.

    Codex configures stdio servers under ``mcp_servers.<name>``.  We use
    ``env_vars`` rather than embedding the bridge environment as TOML values:
    API credentials therefore remain in the launched process environment and
    never end up in a command argument, global config, or tracked worktree.
    ``THE_LAB_AGENT_ID`` is inherited after isolated-worktree registration.
    """
    import json
    import re

    try:
        servers = json.loads(mcp_config).get("mcpServers", {})
    except (TypeError, ValueError):
        return []
    if not isinstance(servers, dict):
        return []

    overrides: list[str] = []
    for name, server in servers.items():
        # Lab owns this generated config, but retaining this validation keeps
        # a malformed local config from producing an invalid dotted TOML path.
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            continue
        if not isinstance(server, dict):
            continue
        command = server.get("command")
        args = server.get("args", [])
        bridge_env = server.get("env", {})
        if not isinstance(command, str) or not command:
            continue
        if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
            continue
        if not isinstance(bridge_env, dict):
            continue

        # Only pass explicitly configured string variables.  Codex reads their
        # values from its own environment when it starts the MCP subprocess.
        env_vars = [key for key, value in bridge_env.items()
                    if isinstance(key, str) and isinstance(value, str)]
        if "THE_LAB_AGENT_ID" not in env_vars:
            env_vars.append("THE_LAB_AGENT_ID")

        prefix = f"mcp_servers.{name}"
        overrides.extend([
            "-c", f"{prefix}.command={json.dumps(command)}",
            "-c", f"{prefix}.args={json.dumps(args)}",
            "-c", f"{prefix}.env_vars={json.dumps(env_vars)}",
        ])
    return overrides


# ---------------------------------------------------------------------------
# list subcommand — resumable Claude Code and Codex sessions
# ---------------------------------------------------------------------------

# Claude Code writes one JSONL per session under a per-cwd project directory,
# named by replacing every non-alphanumeric character of the absolute path with
# "-". The file stem IS the session id that --resume takes. That encoding is
# lossy (dashes are ambiguous), so the real path is read from the "cwd" field
# inside the session instead of decoded from the directory name.
# Reuse the CLI's TTY-aware colour helpers rather than duplicating them
# (cli.py has no server deps and does not import this module).
def _bold(text): return ui.styled(text, "bold")
def _dim(text): return ui.styled(text, "muted")

_SESSION_ROOT = Path.home() / ".claude" / "projects"

# Agent worktrees live at <repo>/.the_lab/agents/<agent_id>.
_AGENT_WT_RE = __import__("re").compile(r"[/\\]\.the_lab[/\\]agents[/\\]([^/\\]+)")


def _agent_id_from_cwd(cwd: str | None) -> str | None:
    if not cwd:
        return None
    match = _AGENT_WT_RE.search(cwd)
    return match.group(1) if match else None


def _codex_session_root(codex_home: Path | None = None) -> Path:
    home = codex_home or Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
    return home / "sessions"


def _extract_codex_resume_request(args, extra_agent_args: list[str]) -> tuple[str | None, list[str]]:
    """Return a Codex resume id and agent flags after accepting both spellings.

    ``argparse`` deliberately leaves unknown options alone, but its two broad
    positional arguments consume ``resume <id>`` before that happens.  Handle
    that native Codex spelling after parsing, alongside the older launcher
    spelling ``loop --resume <id>``.
    """
    if args.agent != "codex":
        return None, extra_agent_args

    if args.command == "resume":
        # With no id, prompt_file is argparse's default rather than a supplied
        # positional value.  Let main issue a useful error instead of resuming
        # a session named PROMPT.md.
        if args.prompt_file == "PROMPT.md":
            return "", extra_agent_args
        native_session_id = args.prompt_file
        args.command = None
        args.prompt_file = "PROMPT.md"
        return native_session_id, extra_agent_args

    explicit_resume = getattr(args, "resume", None)
    if explicit_resume:
        return explicit_resume, extra_agent_args

    normalized: list[str] = []
    session_id: str | None = None
    i = 0
    while i < len(extra_agent_args):
        value = extra_agent_args[i]
        if value == "--resume" and i + 1 < len(extra_agent_args):
            session_id = extra_agent_args[i + 1]
            i += 2
            continue
        if value.startswith("--resume="):
            session_id = value.partition("=")[2]
            i += 1
            continue
        normalized.append(value)
        i += 1
    return session_id, normalized


def _read_codex_session_meta(session_id: str, codex_home: Path | None = None) -> dict | None:
    """Read the initial, compact Codex ``session_meta`` entry for a session.

    Codex keeps rollouts globally under CODEX_HOME; they must never be moved to
    a worktree.  The metadata is the first JSONL entry, so one bounded read is
    enough to recover its original cwd for agent-registry matching.
    """
    import json

    sessions = _codex_session_root(codex_home)
    if not sessions.is_dir():
        return None
    # Codex rollout names end in the UUID, but use a suffix glob so timestamp
    # formatting changes do not make a session unresumable.
    for rollout in sessions.glob(f"**/*{session_id}.jsonl"):
        try:
            with rollout.open("r", encoding="utf-8", errors="replace") as fh:
                line = fh.readline(1_048_576)
            entry = json.loads(line)
        except (OSError, ValueError):
            continue
        if not isinstance(entry, dict):
            continue
        payload = entry.get("payload")
        if (entry.get("type") == "session_meta" and isinstance(payload, dict)
                and payload.get("id", payload.get("session_id")) == session_id
                and isinstance(payload.get("cwd"), str) and payload["cwd"]):
            return payload
    return None


def _read_session(jsonl: Path) -> SessionSummary:
    """Summarise one session JSONL: id, cwd, agent, activity, turns, tokens."""
    import json as _json
    import re as _re

    info: SessionSummary = {
        "provider": "claude",
        "session_id": jsonl.stem,
        "project_dir": jsonl.parent.name,
        "cwd": None,          # most recent cwd — where the session lives now
        "started_in": None,   # first cwd — a resumed session moves worktrees
        "resumes": 0,         # number of worktree transitions seen
        "agent_id": None,
        "started_at": None,
        "last_at": None,
        "turns": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "size_bytes": 0,
        "modified": 0.0,
    }
    try:
        st = jsonl.stat()
        info["size_bytes"], info["modified"] = st.st_size, st.st_mtime
    except OSError:
        return info

    try:
        with open(jsonl, "r", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = _json.loads(line)
                except ValueError:
                    continue
                # A resumed session continues in a NEW worktree, so its
                # transcript carries several cwds. The LAST one is where it
                # lives now (and what --resume will reuse); the first is only
                # where it originally started.
                cwd = entry.get("cwd")
                if cwd:
                    if not info["started_in"]:
                        info["started_in"] = cwd
                    if cwd != info["cwd"]:
                        if info["cwd"]:
                            info["resumes"] += 1
                        info["cwd"] = cwd
                ts = entry.get("timestamp") or entry.get("created_at")
                if ts:
                    if not info["started_at"]:
                        info["started_at"] = ts
                    info["last_at"] = ts
                msg = entry.get("message")
                usage = (msg.get("usage") if isinstance(msg, dict) else None) or entry.get("usage") or {}
                info["input_tokens"] = (info["input_tokens"] or 0) + (usage.get("input_tokens", 0) or 0)
                info["output_tokens"] = (info["output_tokens"] or 0) + (usage.get("output_tokens", 0) or 0)
                if entry.get("type") in ("user", "assistant"):
                    info["turns"] += 1
    except OSError:
        pass

    # Agent id from the real cwd, else from the project-dir name suffix.
    if info["cwd"]:
        m = _AGENT_WT_RE.search(info["cwd"])
        if m:
            info["agent_id"] = m.group(1)
    if not info["agent_id"]:
        m = _re.search(r"the-lab-agents-([A-Za-z0-9]+)$", info["project_dir"])
        if m:
            info["agent_id"] = m.group(1)
    cwd = info["cwd"]
    info["worktree_exists"] = bool(cwd and Path(cwd).exists())
    return info


def _find_recent_agent_cwd(value) -> str | None:
    """Return the newest lab-agent cwd found while walking a JSON value."""
    if isinstance(value, dict):
        cwd = value.get("cwd")
        if isinstance(cwd, str) and _agent_id_from_cwd(cwd):
            return cwd.removeprefix("file://")
        for child in reversed(list(value.values())):
            found = _find_recent_agent_cwd(child)
            if found:
                return found
    elif isinstance(value, list):
        for child in reversed(value):
            found = _find_recent_agent_cwd(child)
            if found:
                return found
    return None


def _read_codex_listing_session(jsonl: Path, tail_bytes: int = 2 * 1024 * 1024) -> SessionSummary:
    """Read enough of a Codex rollout to list it without scanning huge files.

    Session metadata is the first line.  The most recently used agent worktree
    is recovered from a bounded tail scan, which also handles resumed sessions
    whose original ``session_meta.cwd`` names an older agent.
    """
    import json as _json
    import re as _re

    info: SessionSummary = {
        "provider": "codex",
        "session_id": jsonl.stem,
        "project_dir": str(jsonl.parent),
        "cwd": None,
        "started_in": None,
        "resumes": 0,
        "agent_id": None,
        "started_at": None,
        "last_at": None,
        "turns": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "size_bytes": 0,
        "modified": 0.0,
        "is_subagent": False,
    }
    try:
        stat = jsonl.stat()
        info["size_bytes"], info["modified"] = stat.st_size, stat.st_mtime
        with jsonl.open("rb") as handle:
            first = handle.readline(1_048_576)
    except OSError:
        return info

    try:
        entry = _json.loads(first)
        payload = entry.get("payload") if isinstance(entry, dict) else None
        if entry.get("type") == "session_meta" and isinstance(payload, dict):
            info["session_id"] = payload.get("id", payload.get("session_id")) or info["session_id"]
            original_cwd = payload.get("cwd")
            if isinstance(original_cwd, str):
                info["started_in"] = original_cwd.removeprefix("file://")
                info["cwd"] = info["started_in"]
            info["started_at"] = entry.get("timestamp")
            info["is_subagent"] = isinstance(payload.get("source"), dict)
    except (ValueError, AttributeError):
        pass

    # Only lab-agent sessions need their resumed cwd resolved.  Reading an
    # exact byte window avoids ``readline`` accidentally consuming a single
    # enormous JSONL record from a multi-gigabyte rollout.
    if _agent_id_from_cwd(info["cwd"]):
        try:
            with jsonl.open("rb") as handle:
                offset = max(0, info["size_bytes"] - tail_bytes)
                handle.seek(offset)
                raw = handle.read(tail_bytes)
            if offset:
                raw = raw.partition(b"\n")[2]
            tail = raw.decode("utf-8", errors="replace")
        except OSError:
            tail = ""
        for line in reversed(tail.splitlines()):
            try:
                entry = _json.loads(line)
            except ValueError:
                continue
            if not info["last_at"] and isinstance(entry, dict) and entry.get("timestamp"):
                info["last_at"] = entry["timestamp"]
            recent_cwd = _find_recent_agent_cwd(entry)
            if recent_cwd:
                info["cwd"] = recent_cwd
                break

    info["agent_id"] = _agent_id_from_cwd(info["cwd"])
    if not info["agent_id"]:
        # Rollout names end in a UUID even when session metadata is damaged.
        match = _re.search(r"([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$", jsonl.stem, _re.I)
        if match:
            info["session_id"] = match.group(1)
    cwd = info["cwd"]
    info["worktree_exists"] = bool(cwd and Path(cwd).exists())
    return info


def _resume_command(row: dict) -> str:
    import shlex
    session_id = shlex.quote(str(row["session_id"]))
    if row.get("provider") == "codex":
        return f"the-lab-agent --agent codex resume {session_id}"
    return f"the-lab-agent --agent claude loop --resume {session_id}"


def _lab_of_cwd(cwd: str | None) -> Path | None:
    """The lab repository an agent worktree path belongs to."""
    if not cwd:
        return None
    marker = _AGENT_WT_RE.search(cwd)
    return Path(cwd[: marker.start()]) if marker else None


def _lab_root(path: "Path | None") -> "Path | None":
    """The lab a path belongs to: its repo root, or for an agent worktree the
    lab that owns it."""
    if path is None:
        return None
    return _lab_of_cwd(str(path)) or path


def _resolve_resume_session(agent: str, session_id: str) -> SessionSummary | None:
    """Locate a resumable session and summarise it (agent id, latest cwd).

    Claude transcripts live under ~/.claude/projects/<encoded cwd>/; Codex
    rollouts under CODEX_HOME. Returns the listing row plus ``path`` (the
    transcript file), or None when no such session exists.
    """
    if agent == "codex":
        root = _codex_session_root()
        found = next(iter(root.glob(f"**/*{session_id}.jsonl")), None) if root.is_dir() else None
        row = _read_codex_listing_session(found) if found else None
    else:
        found = next(iter(_SESSION_ROOT.glob(f"*/{session_id}.jsonl")), None) if _SESSION_ROOT.is_dir() else None
        row = _read_session(found) if found else None
    if row is None or found is None:
        return None
    row["path"] = found
    return row


def _fmt_age(epoch: float) -> str:
    import time
    if not epoch:
        return "?"
    secs = max(0, time.time() - epoch)
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= n:
            return f"{int(secs // n)}{unit} ago"
    return "just now"


def _fmt_tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1000:
        return f"{n / 1000:.0f}k"
    return str(n)


def cmd_list_sessions(argv: list[str], *, prog="the-lab-agent list") -> None:
    """List recent Claude Code and Codex sessions that can be resumed."""
    import json as _json

    parser = ui.Parser(
        prog=prog,
        description="List recently used lab agents and their resumable sessions.",
    )
    parser.add_argument("--all", action="store_true",
                        help="Include sessions outside lab agent worktrees, and empty ones")
    parser.add_argument("--limit", type=ui.positive_int, default=20, help="Max rows (default 20)")
    parser.add_argument("--provider", "--agent", choices=("all", "claude", "codex"), default="all",
                        help="Only show one agent CLI (default: all)")
    parser.add_argument("--json", action="store_true", dest="as_json",
                        help="Emit raw JSON instead of a table")
    parser.add_argument("--all-labs", action="store_true",
                        help="Include sessions of other labs (default inside a lab: only this one; "
                             "a session resumes only from its own lab)")
    parser.add_argument("--repo", type=Path, metavar="PATH", help="Lab project (default: current project)")
    parser.add_argument("--verbose", action="store_true", help="Show full session IDs, paths and resume commands")
    args = parser.parse_args(argv)
    from .launch_config import project_root
    here = project_root(args.repo) if args.repo else _lab_root(_find_repo_root(Path.cwd()))
    if here is not None and not (here / ".the_lab").is_dir():
        here = None  # not inside a lab: nothing to scope to

    codex_root = _codex_session_root()
    rows = _session_rows(repo=here, provider=args.provider, include_all=args.all, all_labs=args.all_labs)
    shown, total = rows[: args.limit], len(rows)
    for row in shown:
        row["resume_command"] = _resume_command(row)

    if args.as_json:
        # Preserve the existing complete usage fields for machine consumers.
        # The interactive picker/list never needs to scan an entire transcript.
        for row in shown:
            if row["provider"] == "claude":
                usage = _read_session(Path(row["path"]))
                for key in ("turns", "input_tokens", "output_tokens", "resumes"):
                    row[key] = usage[key]
                row["usage_scope"] = "complete transcript"
        print(_json.dumps({"sessions": shown, "total": total,
                           "session_roots": {
                               "claude": str(_SESSION_ROOT),
                               "codex": str(codex_root),
                           }}, indent=2))
        return

    if not shown:
        print("No resumable lab-agent sessions found.")
        print("  (use --all to include non-agent and empty sessions)")
        return

    ui.heading(f"Recent agents · {len(shown)} of {total}")
    ui.table(["AGENT", "PROVIDER", "ROLE", "ACTIVITY", "STATE"], [
        [r['agent_id'] or r['session_id'][:8], r['provider'], r.get('role') or 'default',
         _fmt_age(r['modified']), 'running' if r.get('running') else 'saved' if r['worktree_exists'] else 'worktree missing']
        for r in shown])
    for r in shown:
        if args.all_labs and r.get("lab") and (not here or Path(r["lab"]).resolve() != here.resolve()):
            print(f"    {_dim('lab:   ')} {r['lab']}")
        if args.verbose:
            ui.detail(r['agent_id'] or 'session', r['session_id'])
            ui.detail('directory', r.get('cwd') or 'unknown')
            ui.detail('resume', r['resume_command'])
    if total > len(shown):
        print(f"\n  {_dim(f'... {total - len(shown)} more (use --limit)')}")
    print(f"\n  {_dim('Resume: the-lab-agent resume <name or ID> · Full IDs: list --verbose')}\n")


def cmd_roles(argv, *, prog="the-lab-agent roles"):
    from .launch_config import project_root
    from .prompts import list_roles
    import json
    parser = ui.Parser(prog=prog, description="List this project's prompt roles.")
    parser.add_argument("--repo", type=Path, metavar="PATH", help="Lab project (default: current project)")
    parser.add_argument("--json", action="store_true", help="Print roles as JSON")
    args = parser.parse_args(argv)
    repo = project_root(args.repo or Path.cwd())
    rows = list_roles(repo)
    if args.json:
        print(json.dumps(rows, indent=2))
        return
    if not rows:
        print("No prompt roles configured. Run 'the-lab init' first.")
        return
    ui.heading(f"Prompt roles · {repo.name}")
    ui.table(["ROLE", "UPDATED", "BYTES"], [[r['role'], r['updated_at'][:16].replace('T', ' '), r['size']] for r in rows])

def _session_rows(*, repo=None, provider="all", include_all=False, all_labs=False, limit=None):
    from .agent_sessions import discover
    rows = discover(_SESSION_ROOT, _codex_session_root(), _read_codex_listing_session,
                    repo=repo, provider=provider, include_all=include_all, all_labs=all_labs, limit=limit)
    for row in rows:
        row["age"] = _fmt_age(row["modified"])
    return rows


def main(argv=None, *, prog="the-lab-agent"):
    from .launch_config import LaunchConfigError
    try:
        return _main(argv, prog=prog)
    except LaunchConfigError as error:
        print(f"Invalid launch settings: {error}", file=sys.stderr)
        raise SystemExit(2)


def _main(argv=None, *, prog="the-lab-agent"):
    # Dispatch standalone commands first; the launch parser also preserves
    # legacy positional prompt files and native provider invocations.
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "help":
        argv = argv[1:] + ["--help"]
    if argv and argv[0] in ("list", "sessions"):
        cmd_list_sessions(argv[1:], prog=f"{prog} list")
        return
    if argv and argv[0] in ("config", "settings"):
        from .launch_ui import config_command
        from .launch_config import project_root
        config_command(argv[1:], project_root(Path.cwd()), prog=f"{prog} config")
        return
    if argv and argv[0] == "roles":
        cmd_roles(argv[1:], prog=f"{prog} roles")
        return

    command = argv[0] if argv and argv[0] in {"new", "resume", "loop"} else None
    command_prog = prog + (f" {command}" if command else "")
    parser = ui.Parser(prog=command_prog, usage="%(prog)s " + ("[OPTIONS] [NAME_OR_ID]" if command == "resume" else "[OPTIONS] [PROMPT]" if command else "[COMMAND] [OPTIONS]") + " [-- PROVIDER_OPTIONS]",
        description="Launch or resume an agent in this Lab. No arguments opens the launcher.",
        epilog="Commands:\n  new          Start an agent\n  resume       Resume by name or session ID\n  list         Browse recent sessions\n  roles        List project prompt roles\n  config       View or edit launch defaults\n\nExamples:\n  the-lab-agent new --provider codex --role worker\n  the-lab-agent resume calm_owl\n  the-lab agent list\n\nUse '--' before native provider options. Legacy option names remain accepted.")
    parser.add_argument(
        "command",
        nargs="?",
        default=None,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "prompt_file",
        nargs="?",
        default="PROMPT.md",
        help=argparse.SUPPRESS,
    )
    launch = parser.add_argument_group("Agent")
    launch.add_argument("--provider", "--agent", dest="agent", choices=["claude", "codex"], help="Agent CLI (saved default or interactive choice)")
    launch.add_argument("--model", metavar="MODEL", help="Model for this provider")
    launch.add_argument("--role", metavar="ROLE", help="Prompt role; see 'the-lab-agent roles'")
    launch.add_argument("--mode", choices=["single", "loop"], help="One session or a continuous loop")
    launch.add_argument("--interval", "--duration", "-d", dest="duration", metavar="TIME", help="Loop interval, e.g. 30s, 15m, 2h (default: 15m)")
    launch.add_argument("--resume", nargs="?", const="__pick__", metavar="NAME_OR_ID", help=argparse.SUPPRESS)
    project = parser.add_argument_group("Project and isolation")
    project.add_argument("--repo", metavar="PATH", help="Lab project (auto-detected from current directory)")
    project.add_argument("--sandbox", nargs="?", const="on", choices=["auto", "on", "off"], help="Network sandbox (default: project setting)")
    project.add_argument("--worktree", "--isolated", dest="no_isolated", action="store_false", default=None, help="Use an isolated git worktree (default)")
    project.add_argument("--no-worktree", "--no-isolated", dest="no_isolated", action="store_true", default=None, help="Work in the main repository")
    project.add_argument("--permissions", dest="no_skip_permissions", type=ui.permissions, metavar="{automatic,ask}", default=None, help="Provider approval policy (default: automatic)")
    project.add_argument("--no-skip-permissions", dest="no_skip_permissions", action="store_true", default=None, help=argparse.SUPPRESS)
    project.add_argument("--skip-permissions", dest="no_skip_permissions", action="store_false", default=None, help=argparse.SUPPRESS)
    project.add_argument("--list-roles", action="store_true", default=None, help=argparse.SUPPRESS)
    ui.connection_options(parser)
    ui.interaction_options(parser, dry_run="Print resolved settings as JSON; do not launch")
    parser.add_argument("--verbose", action="store_true", help="Show prompt and MCP setup details")
    parse_argv = argv
    provider_args = []
    if "--" in argv:
        split = argv.index("--")
        parse_argv, provider_args = argv[:split], argv[split + 1:]
    args, extra_agent_args = parser.parse_known_args(parse_argv)
    extra_agent_args.extend(provider_args)
    from . import launch_config
    from . import cli_prompts
    from .launch_ui import prepare_agent
    _launch_repo = launch_config.project_root(Path(args.repo) if args.repo else Path.cwd())
    if not argv and not cli_prompts.interactive():
        parser.error("Use 'the-lab-agent new --no-input' with saved settings, or provide --provider and other launch options. The no-argument menu needs a terminal.")
    if args.interactive and args.no_input:
        parser.error("--interactive and --no-input cannot be combined")
    try:
        launch_config.apply(args, "agent", _launch_repo)
        if args.command == "loop":
            if args._launch_sources.get("mode") == "flag" and args.mode == "single":
                parser.error("'loop' and --mode single conflict")
            args.mode = "loop"
            args._launch_sources["mode"] = "flag"
        if not args.list_roles and not prepare_agent(args, _launch_repo, parser, argv,
                sessions=lambda **kw: _session_rows(repo=_launch_repo, **kw), resolve_session=_resolve_resume_session):
            return
    except launch_config.LaunchConfigError as error:
        parser.error(str(error))
    codex_resume_id, extra_agent_args = _extract_codex_resume_request(
        args, extra_agent_args,
    )
    if codex_resume_id == "":
        parser.error("codex resume requires a SESSION_ID")
    if args.agent == "claude" and args.resume:
        # Keep the established Claude invocation untouched while parsing the
        # compatibility alias explicitly (so its value cannot become a broad
        # positional argument).
        extra_agent_args.extend(["--resume", args.resume])

    if args.dry_run:
        from .launch_ui import sandbox_enabled
        import json
        print(json.dumps({"repo":str(_launch_repo), "agent":args.agent, "role":args.role or "default",
            "model":args.model, "mode":"loop" if args.command == "loop" else args.mode,
            "interval":args.duration, "api_url":launch_config.api_base(args, _launch_repo),
            "sandbox":"on" if sandbox_enabled(args, _launch_repo) else "off",
            "isolated":not args.no_isolated, "resume_session":codex_resume_id or args.resume,
            "sources":args._launch_sources}, indent=2))
        return

    # --list-roles: handle and exit before any agent setup.
    if args.list_roles:
        cmd_roles(["--repo", str(_launch_repo)])
        sys.exit(0)

    # Handle 'loop' subcommand: "the-lab-agent loop [file]" vs "the-lab-agent [file|string]"
    use_loop = False
    inline_prompt = None
    if args.command == "loop":
        use_loop = True
    elif args.command is not None:
        # First positional arg wasn't "loop" — treat it as prompt file or inline string
        if args.prompt_file != "PROMPT.md":
            # Two positional args, first wasn't "loop" — join as inline prompt
            inline_prompt = args.command + " " + args.prompt_file
        elif Path(args.command).is_file():
            args.prompt_file = args.command
        else:
            # Not a file — treat as inline prompt string
            inline_prompt = args.command

    import tempfile as _tempfile

    project_dir = _launch_repo
    # Resolve the API base + TLS context once (scheme auto-detected from the
    # server's runtime.json, so the agent works against an --https server too).
    _api_repo = _launch_repo
    api_base, _api_ssl_ctx, _api_insecure = _resolve_api(args, _api_repo)
    from .local_credentials import load_local_credentials
    load_local_credentials(_api_repo, api_base, explicit_url=bool(args.url))
    api_content = _PROMPT_API.read_text().strip() if _PROMPT_API.exists() else ""
    _curl = _api_curl_command(api_base, _api_insecure)
    api_root = api_base.removesuffix("/api/v1").removesuffix("/api/v1/")
    api_header = (
        f"**Lab API base URL:** `{api_base}`\n\n"
        f"API endpoints below are relative to this base URL. Use `{_curl}` to get started. "
        f"The OpenAPI spec and Swagger docs are server-root routes: `{api_root}/openapi.json` and `{api_root}/docs` "
        f"(not under `/api/v1`).\n\n"
    )
    api_header += ('Use typed references in messages: `msg/<id>` or `msg/<thread>/<id>`, '
                   '`thread/<id>`, `idea/<id>`, and `exp/<idea>.<run>`. Message IDs are Lab-global. '
                   'Use `list_message_requests` to find pending responses; ordinary discussion stays open.\n\n')
    if args.agent == "codex":
        api_header += ('For thread/message bodies and summaries, send `text` and `tldr` as JSON arrays '
                       'with one entry per prose word or number, such as '
                       '`["Checked", "exp/12.3", "and", "answered", "thread/42"]`. '
                       'The Lab inserts spaces between words. Use `"\\n"` or `"\\n\\n"` entries for '
                       'line/paragraph breaks; keep fenced code as a single verbatim entry with its '
                       'newlines and indentation. Keep identifiers, paths and URLs intact.\n\n')

    # Resolve role → concrete prompt content.
    # Look under <repo>/.the_lab/PROMPT.<role>.md; fall back to the default
    # (<repo>/.the_lab/PROMPT.md, then repo-root PROMPT.md for legacy projects).
    repo_root_for_prompts = _launch_repo
    from .prompts import DEFAULT_ROLE, read_prompt
    effective_role = DEFAULT_ROLE
    problem_content = ""
    if args.role:
        role_content = read_prompt(repo_root_for_prompts, args.role)
        if role_content is not None:
            effective_role = args.role
            problem_content = role_content.strip()
        else:
            ui.notice(f"Role '{args.role}' not found; using the default prompt", tone="warning")
            default_content = read_prompt(repo_root_for_prompts, DEFAULT_ROLE)
            if default_content is not None:
                problem_content = default_content.strip()
    else:
        default_content = read_prompt(repo_root_for_prompts, DEFAULT_ROLE)
        if default_content is not None:
            problem_content = default_content.strip()

    # Legacy single-file path used by the "prompt file" positional arg below.
    problem_path = project_dir / "PROMPT.md"

    if inline_prompt:
        # Inline mode: question first, then background (PROMPT.md + API docs)
        parts = [f"**User Question:** {inline_prompt}\n\n---\n\n**Background information below:**"]
        if problem_content:
            parts.append(problem_content)
        parts.append(api_header + api_content)
        generated = "\n\n".join(parts) + "\n"
        fd, tmp_path = _tempfile.mkstemp(prefix="the-lab-prompt-", suffix=".md")
        os.write(fd, generated.encode())
        os.close(fd)
        prompt_path = Path(tmp_path)
        if args.verbose:
            ui.notice(f"Using inline prompt · {api_base}")
    else:
        explicit_prompt = args.prompt_file != "PROMPT.md" or (
            args.command not in (None, "loop") and Path(args.command).is_file())
        prompt_path = Path(args.prompt_file) if explicit_prompt else _launch_repo / args.prompt_file
        if explicit_prompt and prompt_path.is_file():
            project_dir = prompt_path.parent
            problem_content = prompt_path.read_text().strip()
        elif not problem_content and prompt_path.is_file():
            problem_content = prompt_path.read_text().strip()

        if problem_content:
            generated = problem_content + "\n\n" + api_header + api_content + "\n"
            fd, tmp_path = _tempfile.mkstemp(prefix="the-lab-prompt-", suffix=".md")
            os.write(fd, generated.encode())
            os.close(fd)
            prompt_path = Path(tmp_path)
            if args.verbose:
                ui.notice(f"Generated prompt · {prompt_path}")
        elif not prompt_path.exists():
            print(f"Error: neither PROMPT.md nor {prompt_path} found", file=sys.stderr)
            sys.exit(1)

    agent_bin = _agent_binary(args.agent)
    if not os.path.isfile(agent_bin):
        print(f"Error: '{agent_bin}' not found in PATH.", file=sys.stderr)
        sys.exit(1)

    # Build MCP config if the bridge script exists. The packaged bridge is
    # the source of truth — local copies under ``<project>/.claude/skills/``
    # silently rot (they predate X-Agent-Id, the anyOf flatten fix, etc.) and
    # break agent isolation when picked up by accident. Set
    # THE_LAB_LOCAL_MCP=1 to opt back into the local copy.
    import json as _json
    mcp_config = None
    bridge_env: dict[str, str] = {}
    mcp_script = Path(__file__).parent / "agent_skills" / "skills" / "lab_api_mcp.py"
    if os.environ.get("THE_LAB_LOCAL_MCP") == "1":
        local = project_dir / ".claude" / "skills" / "lab_api_mcp.py"
        if local.exists():
            mcp_script = local
            print(f"MCP bridge: using local copy at {local} (THE_LAB_LOCAL_MCP=1)", file=sys.stderr)
    if mcp_script.exists():
        # Thread auth credentials through to the bridge so it can attach
        # Authorization headers when the API has Basic Auth enabled.
        bridge_env = {"PYTHONUNBUFFERED": "1", "THE_LAB_API_URL": api_base}
        if args.agent == "codex":
            bridge_env["THE_LAB_SUMMARY_WORDS"] = "1"
            bridge_env["THE_LAB_TEXT_WORDS"] = "1"
        # Self-signed localhost https → tell the bridge to skip cert verification.
        if _api_insecure:
            bridge_env["THE_LAB_API_INSECURE"] = "1"
        for _k in ("THE_LAB_USER", "THE_LAB_PASSWORD"):
            _v = os.environ.get(_k, "").strip()
            if _v:
                bridge_env[_k] = _v
        mcp_config = _json.dumps({"mcpServers": {"labapi": {
            "command": "python3",
            "args": [str(mcp_script.resolve())],
            "env": bridge_env,
        }}})
        if args.verbose:
            ui.notice(f"MCP bridge · {mcp_script} → {api_base}")

    # Build the prompt argument for Claude
    role_arg = f"role='{effective_role}'" if effective_role != "default" else ""
    # Codex ignores /loop.  Its loop is a thread goal that the launcher
    # re-activates every interval (the_lab/codex_goal_loop.py).
    goal_loop = None
    if use_loop and args.agent == "codex":
        from . import codex_goal_loop as _cgl
        tool_call = f"get_instructions(role='{effective_role}')" if role_arg else "get_instructions()"
        _objective = _cgl.goal_objective(args.duration, tool_call)
        goal_loop = _cgl.LoopConfig(interval=_cgl.parse_interval(args.duration), objective=_objective)
        agent_prompt = _cgl.initial_prompt(_objective)
        # No start-up modal may sit between the launcher and the composer:
        # the update prompt's default answer is "Update now".
        extra_agent_args = ["-c", "check_for_update_on_startup=false", *(extra_agent_args or [])]
    elif use_loop:
        # Loop mode:
        #   - First turn: read instructions once, then start optimising.
        #   - Subsequent turns (/loop re-invocations): continue from where we
        #     left off. Only re-read instructions if genuinely lost (e.g. after
        #     a crash/restart or when unsure what to do next).
        tool_call = f"get_instructions(role='{effective_role}')" if role_arg else "get_instructions()"
        agent_prompt = (
            f"/loop {args.duration} "
            f"Start by calling {tool_call} to load the project instructions and API reference. "
            f"Then enter a continuous optimisation loop: propose and run experiments, "
            f"analyse results, and keep improving. "
            f"Only call {tool_call} again if you have lost context and are unsure what to do — "
            f"otherwise trust your current context and keep working."
        )
    else:
        # Prepend a directive to call get_instructions first if MCP is available
        if mcp_config:
            call = f"get_instructions({role_arg})" if role_arg else "get_instructions()"
            preamble = f"Please start by calling {call} to load the current task and API reference, then proceed to work on the problem.\n\n"
            # Write a new temp file with the preamble + original prompt content
            original_content = prompt_path.read_text()
            fd2, tmp2 = _tempfile.mkstemp(prefix="the-lab-prompt-", suffix=".md")
            os.write(fd2, (preamble + original_content).encode())
            os.close(fd2)
            prompt_path = Path(tmp2)
        agent_prompt = str(prompt_path.resolve())

    # Resolve sandbox mode and repo_root early so we can pass mcp_dir to
    # _build_launch_command (the sandbox replaces /tmp with a fresh tmpfs,
    # so the MCP config must live inside the repo's bound sandbox dir instead).
    sandbox_mode = args.sandbox
    if sandbox_mode == "auto":
        _auto_root = _launch_repo
        if _auto_root and (_auto_root / ".git").exists():
            sandbox_mode = "on" if load_sandbox_config(_auto_root).get("enabled", False) else None
        else:
            sandbox_mode = None
    if sandbox_mode in ("on", "off"):
        sandbox_mode = sandbox_mode == "on"
    elif sandbox_mode is not None:
        sandbox_mode = bool(sandbox_mode)

    _sandbox_capabilities = sandbox_capabilities() if sandbox_mode else None
    if _sandbox_capabilities is not None and not _sandbox_capabilities.get("available"):
        print("Cannot start: the project sandbox is unavailable.\n" + (_sandbox_capabilities.get("details") or "Check sandbox settings."), file=sys.stderr)
        raise SystemExit(2)

    # Determine repo_root now (needed for sandbox + mcp_dir).
    repo_root: Path | None = None
    if sandbox_mode:
        if args.repo:
            repo_root = Path(args.repo).resolve()
            if not (repo_root / ".git").exists():
                print(f"Error: {repo_root} is not a git repository", file=sys.stderr)
                sys.exit(1)
        else:
            repo_root = _find_repo_root(Path.cwd(), prompt_path.parent)
        if repo_root is None:
            print(
                "Error: could not find the repo root for the sandboxed agent launch. "
                "Run from your git repo.",
                file=sys.stderr,
            )
            sys.exit(1)

    # When sandboxed, NFS paths are inaccessible to the sandbox's mapped
    # sub-UID (user namespace UID remapping). Write the MCP config to a local
    # (non-NFS) temp file and bind it into the sandbox's tmpfs via --ro-bind,
    # which is added after --tmpfs /tmp so bwrap creates the mount point.
    mcp_path_in_sandbox: str | None = None
    extra_bwrap: list[str] = []

    if sandbox_mode:
        # --ro-bind comes after --tmpfs /tmp in bwrap_args; bwrap creates the
        # mount point inside the fresh tmpfs before binding the host file.
        # Bind the prompt file so it's accessible at the same path inside the sandbox.
        if str(agent_prompt).startswith("/tmp/"):
            extra_bwrap = ["--ro-bind", agent_prompt, agent_prompt]

        if mcp_config:
            # Unique host file (see _write_mcp_config); inside the sandbox's
            # private /tmp the fixed name is fine. Owner-only: it carries the
            # lab login, and the sandboxed agent's nested user namespace maps
            # its uid back to this (owning) host uid, so 0600 is readable there.
            host_mcp = _write_mcp_config(mcp_config)
            mcp_path_in_sandbox = "/tmp/the-lab-mcp.json"
            extra_bwrap.extend(["--ro-bind", str(host_mcp), mcp_path_in_sandbox])

    env = dict(os.environ)
    # Codex's MCP registration refers to these by name (env_vars), so pass the
    # bridge's connection details to the launched Codex process.  Claude reads
    # the same values from its generated --mcp-config file.
    env.update(bridge_env)
    # Let `the-lab messages`/`wait` (and anything else the child agent runs)
    # reach a self-signed https server: surface the skip-verify hint so they
    # talk HTTPS and don't choke on the cert.
    if _api_insecure:
        env["THE_LAB_API_INSECURE"] = "1"

    # Isolated mode (default): register a per-agent worktree with the API
    # server and run the agent inside it. The X-Agent-Id is propagated to
    # the MCP bridge via env so every API call routes to this worktree.
    agent_id: str | None = None
    agent_worktree: Path | None = None
    if not args.no_isolated:
        import urllib.request as _urlreq
        import urllib.error as _urlerr
        import json as _json
        import re as _re

        api_base_for_register = api_base

        _lab_user = os.environ.get("THE_LAB_USER", "").strip()
        _lab_pw   = os.environ.get("THE_LAB_PASSWORD", "").strip()
        _reg_headers: dict[str, str] = {"Content-Type": "application/json"}
        if _lab_user and _lab_pw:
            import base64 as _b64
            _reg_headers["Authorization"] = "Basic " + _b64.b64encode(
                f"{_lab_user}:{_lab_pw}".encode()
            ).decode()

        # If --resume <session_id> is given, bring back the agent that owns
        # that session under the SAME id (its worktree is recreated by the
        # server if it was cleaned up). Any failure here is fatal and
        # explained: silently registering a fresh agent would start a brand-new
        # conversation under a new id, which is never what --resume means.
        _resume_id: str | None = codex_resume_id
        if not _resume_id:
            for _i, _a in enumerate(extra_agent_args or []):
                if _a == "--resume" and _i + 1 < len(extra_agent_args):
                    _resume_id = extra_agent_args[_i + 1]
                    break

        def _resume_fail(msg: str) -> NoReturn:
            ui.notice(f"Cannot resume: {msg}", tone="error")
            sys.exit(1)

        _resumed_from_old = False
        _projects_root = _SESSION_ROOT
        _stale_proj: "Path | None" = None
        _stale_agent_id: "str | None" = None
        if _resume_id:
            _session = _resolve_resume_session(args.agent, _resume_id)
            if _session is None:
                _resume_fail(
                    f"no {args.agent} session '{_resume_id}' found. "
                    "`the-lab-agent list` shows resumable sessions."
                )
            _owner = _session.get("agent_id")
            _owner_lab = _lab_of_cwd(_session.get("cwd"))
            # The lab this launch talks to (repo_root is only set when sandboxed).
            _this_lab = _lab_root(
                Path(args.repo).resolve() if args.repo else _find_repo_root(Path.cwd())
            )
            if not _owner or _owner_lab is None:
                # Not started in an agent worktree: adopt it into a new agent.
                print(f"  session {_resume_id[:8]}… was not started by a lab agent"
                      " — registering a new agent for it", file=sys.stderr)
                _stale_proj = Path(_session["path"]).parent if args.agent == "claude" else None
            elif _this_lab and _owner_lab.resolve() != _this_lab.resolve():
                _resume_fail(
                    f"session {_resume_id[:8]}… belongs to agent {_owner} of the lab at "
                    f"{_owner_lab}, not {_this_lab}. Run the resume from that lab."
                )
            else:
                # Refuse to run two processes on one agent: same worktree,
                # same transcript.
                try:
                    _req = _urlreq.Request(f"{api_base_for_register}/agents", headers=_reg_headers)
                    with _urlreq.urlopen(_req, timeout=30, context=_api_ssl_ctx) as _r:
                        _live = {e.get("agent_id"): e for e in _json.loads(_r.read().decode())}
                except Exception:
                    _live = {}
                _cur = _live.get(_owner) or {}
                if (_cur.get("pid") and _cur.get("host") == socket.gethostname()
                        and _cur["pid"] != os.getpid()):
                    try:
                        os.kill(int(_cur["pid"]), 0)
                        _resume_fail(
                            f"agent {_owner} is still running here (pid {_cur['pid']}). "
                            "Stop it first, then resume."
                        )
                    except ProcessLookupError:
                        pass
                    except PermissionError:
                        _resume_fail(f"agent {_owner} is still running (pid {_cur['pid']}).")
                _payload = _json.dumps({
                    "role": args.role,
                    "pid": os.getpid(),
                    "host": socket.gethostname(),
                    "resume_agent_id": _owner,
                }).encode()
                _reactivated = None
                for _attempt in range(3):
                    try:
                        _req = _urlreq.Request(
                            f"{api_base_for_register}/agents/register",
                            data=_payload, method="POST", headers=_reg_headers,
                        )
                        # Generous timeout: a just-restarted server can be busy,
                        # and giving up here used to mean a new agent id.
                        with _urlreq.urlopen(_req, timeout=60, context=_api_ssl_ctx) as _resp:
                            _reactivated = _json.loads(_resp.read().decode())
                        break
                    except _urlerr.HTTPError as _e:
                        _detail = _e.read().decode(errors="replace")[:300]
                        _resume_fail(f"the lab refused to resume agent {_owner} "
                                     f"(HTTP {_e.code}): {_detail}")
                    except Exception as _e:  # network trouble: retry, then explain
                        if _attempt == 2:
                            _resume_fail(f"could not reach the lab to resume agent {_owner}: {_e}")
                        time.sleep(2 * (_attempt + 1))
                if not isinstance(_reactivated, dict):
                    _resume_fail("the lab returned no registration after retrying")
                agent_id = _reactivated["agent_id"]
                agent_worktree = Path(_reactivated["worktree"]).resolve()
                env["THE_LAB_AGENT_ID"] = agent_id
                env["THE_LAB_AGENT_WORKTREE"] = str(agent_worktree)
                _resumed_from_old = True
                if _reactivated.get("worktree_recreated"):
                    ui.notice("Recreated the session's worktree")
                # Claude finds a transcript only under the project directory of
                # its cwd; move it there if it lives elsewhere.
                if args.agent == "claude":
                    _src = Path(_session["path"])
                    _dst_dir = _projects_root / _re.sub(r"[^a-zA-Z0-9]", "-", str(agent_worktree))
                    _dst = _dst_dir / _src.name
                    if _src.resolve() != _dst.resolve() and not _dst.exists():
                        import shutil as _shutil
                        _dst_dir.mkdir(parents=True, exist_ok=True)
                        _shutil.move(str(_src), _dst)
                        print("  session transcript moved next to the worktree", file=sys.stderr)

        if not _resumed_from_old:
            try:
                payload = _json.dumps({
                    "role": args.role,
                    "pid": os.getpid(),
                    "host": socket.gethostname(),
                }).encode()
                req_obj = _urlreq.Request(
                    f"{api_base_for_register}/agents/register",
                    data=payload, method="POST",
                    headers=_reg_headers,
                )
                with _urlreq.urlopen(req_obj, timeout=10, context=_api_ssl_ctx) as resp:
                    reg = _json.loads(resp.read().decode())
                agent_id = reg["agent_id"]
                agent_worktree = Path(reg["worktree"]).resolve()
                if args.verbose:
                    ui.notice(f"Registered {agent_id} · {reg['branch']} from {reg['parent_branch']}")
                env["THE_LAB_AGENT_ID"] = agent_id
                env["THE_LAB_AGENT_WORKTREE"] = str(agent_worktree)
                # Move session JSONL to new project dir (not copy — a copy would
                # double-count cost since both agents would have the same session).
                # Remove the old agent's entry from agent_costs.json so it gets
                # recalculated to $0 on next poll (no JSONL → no cost).
                if _resume_id and _stale_proj:
                    import shutil as _shutil, json as _jsc
                    _src = _stale_proj / f"{_resume_id}.jsonl"
                    _new_proj = _projects_root / _re.sub(r"[^a-zA-Z0-9]", "-", str(agent_worktree))
                    _new_proj.mkdir(parents=True, exist_ok=True)
                    _dst = _new_proj / f"{_resume_id}.jsonl"
                    if _src.exists() and not _dst.exists():
                        _shutil.move(str(_src), _dst)
                        print(f"  session moved to new project dir", file=sys.stderr)
                    # Clear stale agent's cost cache entry so it won't double-count
                    if _stale_agent_id and repo_root:
                        _costs_path = repo_root / ".the_lab" / "agent_costs.json"
                        try:
                            if _costs_path.exists():
                                _costs = _jsc.loads(_costs_path.read_text())
                                if _stale_agent_id in _costs:
                                    del _costs[_stale_agent_id]
                                    _costs_path.write_text(_jsc.dumps(_costs, indent=2))
                                    print(f"  cleared cost cache for old agent {_stale_agent_id}", file=sys.stderr)
                        except Exception:
                            pass
            except Exception as e:
                if args.no_input or not cli_prompts.interactive():
                    print(f"Agent registration failed: {e}\nCheck that the Lab API is running at {api_base}. Use --no-worktree only to deliberately run in the main repository.", file=sys.stderr)
                    raise SystemExit(2)
                while True:
                    ui.notice(f"Agent registration failed: {e}", tone="warning")
                    ui.notice(f"Check the Lab API at {api_base}")
                    choice = cli_prompts.choose("Registration", [
                        ("Retry", "r"), ("Continue in main repository", "c"), ("Quit", "q")], default="r")
                    if choice == "r":
                        try:
                            payload2 = _json.dumps({
                                "role": args.role,
                                "pid": os.getpid(),
                                "host": socket.gethostname(),
                            }).encode()
                            req_obj2 = _urlreq.Request(
                                f"{api_base_for_register}/agents/register",
                                data=payload2, method="POST",
                                headers=_reg_headers,
                            )
                            with _urlreq.urlopen(req_obj2, timeout=10, context=_api_ssl_ctx) as resp2:
                                reg = _json.loads(resp2.read().decode())
                            agent_id = reg["agent_id"]
                            agent_worktree = Path(reg["worktree"]).resolve()
                            env["THE_LAB_AGENT_ID"] = agent_id
                            env["THE_LAB_AGENT_WORKTREE"] = str(agent_worktree)
                            break
                        except Exception as e2:
                            e = e2
                            continue  # show the prompt again with the new error
                    elif choice == "c":
                        ui.notice("Continuing in the main repository; use --no-worktree next time")
                        break
                    else:
                        ui.notice("Aborted.")
                        sys.exit(1)

    if goal_loop is not None and agent_worktree:
        # A fresh worktree is an untrusted folder to Codex, and its trust
        # prompt would hold the loop until someone presses Enter.  Trust just
        # this worktree for this process (nothing is written to ~/.codex).
        extra_agent_args = [*extra_agent_args, "-c",
                            f"projects={{{_json.dumps(str(agent_worktree))}={{trust_level=\"trusted\"}}}}"]

    # Registration may have selected (or recreated) the session's worktree.
    # Pass it explicitly to Codex resume: its saved cwd can point at a
    # cleaned-up worktree, and --cd takes precedence over that stored cwd.
    cmd = _build_launch_command(
        args.agent,
        agent_bin,
        agent_prompt,
        args.model,
        args.no_skip_permissions,
        mcp_config=mcp_config,
        mcp_path=mcp_path_in_sandbox,  # None when not sandboxed → writes to /tmp itself
        sandboxed=bool(sandbox_mode),
        extra_agent_args=extra_agent_args or None,
        resume_session_id=codex_resume_id,
        resume_cwd=str(agent_worktree) if codex_resume_id and agent_worktree else None,
    )

    if sandbox_mode:
        # Capabilities check deferred to here so it only runs when needed.
        assert _sandbox_capabilities is not None
        assert repo_root is not None
        capabilities = _sandbox_capabilities
        if not capabilities.get("available"):
            # details is a multi-line explanation (what each missing program does,
            # how to install it) — print it as its own block, not squashed onto
            # one "Error:" line.
            details = capabilities.get("details") or "sandbox runtime unavailable"
            ui.notice("Cannot start: the sandbox is unavailable.", tone="error")
            print(details, file=sys.stderr)
            ui.notice("To disable the network sandbox, use 'the-lab-agent --sandbox off …'")
            sys.exit(1)
        # Driver loaded but no device nodes in this namespace: CUDA will fail and
        # it is not fixable from inside. Warn at launch instead of letting the
        # agent discover it as an opaque "Failed to infer device type" later.
        _gpu_warning = (capabilities.get("gpu") or {}).get("warning")
        if _gpu_warning:
            ui.notice(f"No GPU available to this container.\n{_gpu_warning}", tone="warning")
        cmd = build_sandbox_command(
            repo_root, args.agent, prompt_path.name, cmd,
            cwd=str(agent_worktree) if agent_worktree else str(_launch_repo) if args.repo else os.getcwd(),
            extra_bwrap_args=extra_bwrap or None,
        )

    # Pick the cwd for the agent process: its worktree if isolated, else
    # whatever cwd we were launched from.
    run_cwd = str(agent_worktree) if agent_worktree else None

    ui.summary(f"{'Resume' if args.resume or codex_resume_id else 'Start'} {agent_id or 'agent'}", [
        ("Agent", f"{args.agent.title()} · {args.model or 'provider default'} · {effective_role}"),
        ("Lab", api_base),
        ("Session", (f"loop · every {args.duration}" + (" · Codex goal, resumed by the launcher" if goal_loop else ""))
                    if use_loop else "single"),
        ("Workspace", str(agent_worktree or _launch_repo)),
        ("Isolation", f"sandbox {'on' if sandbox_mode else 'off'} · approvals {'ask' if args.no_skip_permissions else 'automatic'}"),
    ])

    # In isolated mode we need to outlive the agent process so we can retire
    # its live registry entry while retaining the worktree for resume. Use
    # Popen + signal forwarding
    # instead of execvpe.  A Codex goal loop also needs this parent: it types
    # /goal resume into the agent's terminal.
    if agent_id or goal_loop is not None:
        import signal as _signal
        import subprocess as _sp
        import threading as _threading
        import datetime as _dt

        # Write timestamped output to .the_lab/agents/<id>/output.log.
        # We use a PTY (pseudo-terminal) so the agent process gets a real TTY
        # for its interactive UI, while we intercept bytes on the master side
        # to tee them to the log file with timestamps.
        import pty as _pty
        import select as _select
        import re as _re
        import datetime as _dt
        import fcntl as _fcntl
        import termios as _termios
        import struct as _struct

        _log_path: Path | None = None
        _log_file = None
        if agent_worktree:
            _log_dir = agent_worktree / ".the_lab" / "agents" / agent_id
            _log_dir.mkdir(parents=True, exist_ok=True)
            _log_path = _log_dir / "output.log"
            _log_file = open(_log_path, "w", encoding="utf-8")
            # Write header immediately so the file is non-empty from the start
            _ts0 = _dt.datetime.now(_dt.timezone.utc).strftime("%H:%M:%S")
            _log_file.write(
                f"[{_ts0}] ── session started · agent {agent_id} ──\n"
            )
            _log_file.flush()

        # Create a PTY pair — slave becomes the agent's stdin/stdout/stderr,
        # master is our read end for logging.
        _master_fd, _slave_fd = _pty.openpty()

        # ── Window size: inherit from current terminal ───────────────────────
        # openpty() creates a PTY with size 0×0 by default.  The subprocess
        # reads the size via TIOCGWINSZ; if it sees 0×0 it renders poorly or
        # not at all.  Copy the real terminal size (or use a sensible default).
        import os as _os
        try:
            _ws = _fcntl.ioctl(sys.stdin.fileno(), _termios.TIOCGWINSZ, b"\x00" * 8)
            _ws_rows, _ws_cols, _ws_xpix, _ws_ypix = _struct.unpack("HHHH", _ws)
            if _ws_rows < 4 or _ws_cols < 8:
                raise ValueError("degenerate size")
        except Exception:
            _ws_rows, _ws_cols, _ws_xpix, _ws_ypix = 50, 220, 0, 0

        _ws_packed = _struct.pack("HHHH", _ws_rows, _ws_cols, _ws_xpix, _ws_ypix)
        try:
            _fcntl.ioctl(_master_fd, _termios.TIOCSWINSZ, _ws_packed)
        except Exception:
            pass

        _launched_at = time.time()
        proc = _sp.Popen(
            cmd, env=env, cwd=run_cwd,
            stdin=_slave_fd, stdout=_slave_fd, stderr=_slave_fd,
        )
        _os.close(_slave_fd)  # parent doesn't need the slave end

        # Operator keystrokes and the goal loop both write to the PTY master.
        _write_lock = _threading.Lock()

        def _pty_write(data: bytes) -> None:
            with _write_lock:
                _os.write(_master_fd, data)

        _screen_ref: dict = {}
        _goal_inputs = None
        if goal_loop is not None:
            from . import codex_goal_loop as _cgl
            _goal_inputs = _cgl.InputTracker()

        # ── Virtual terminal approach ────────────────────────────────────────
        # Claude Code's TUI uses absolute cursor positioning (CUP/CHA/etc.) to
        # build a full-screen interface, not just \r overwrites.  Stripping
        # ANSI codes from the raw byte stream produces garbled fragments like
        # "ragl", "Wn201", "60ought for 1s)" because text from different cursor
        # positions on the same visual row gets concatenated.
        #
        # Instead we feed all PTY bytes into a pyte virtual screen (a proper
        # VT100/xterm emulator).  A background timer samples the screen every
        # second: any row whose visible text changed since the last sample and
        # passes content filters gets logged with its current content.
        #
        # Fallback: if pyte is not installed we log nothing (raw PTY is still
        # forwarded to stdout for interactive use).
        try:
            import pyte as _pyte
            _PYTE_AVAILABLE = True
        except ImportError:
            _PYTE_AVAILABLE = False

        # UI-noise filter: suppress spinner/progress/chrome rows.
        _UI_NOISE_RE = _re.compile(
            r"^[✢✶✻✽·⠂⠐⠠⠄⠁⠈⠊⠘⠸⢀⡀⣀⠿◐◓◑◒]"    # spinner prefix chars
            r"|^[▐▝▘▜▛▟▙█▌▍▎▏]"                  # block-element header bars
            r"|^[⏵❯]"                              # permission / prompt indicators
            r"|^\s*◐"                              # effort indicator (◐medium·/effort)
            r"|^\s*\(\d+s\s*[·•·]"               # "(Xs · thinking…)" fragment
            r"|^\s*\d+s\s*[·•·]"                  # "10s · ↑ 268 tokens" fragment
            r"|^\s*↓\s*\d"                         # "↓ N tokens…"
            r"|^\s*↑\s*\d"                         # "↑ N ·…"
            r"|·\s*thinking\s+with"                # mid-line thinking status
            r"|thought\s+for\s+\d+s"               # "thought for Xs"
            r"|bypass\s+permissions"               # permission prompt text
            r"|shift\+tab\s+to\s+cycle"            # keybinding hint
        )
        # Box-drawing-only rows
        _BOX_RE = _re.compile(r"^[─━═╌┄┈╴╸╼╾│┃╎╏┊┋╷╹╻ ]+$")

        def _should_log_row(text: str) -> bool:
            t = text.strip()
            if not t or len(t) < 4:
                return False
            if _BOX_RE.match(t):
                return False
            if _UI_NOISE_RE.search(t):
                return False
            return True

        def _pty_relay():
            """Read PTY master bytes; forward raw to terminal; log via pyte screen."""
            if not _log_file:
                # No log target — just drain so the process doesn't block.
                while True:
                    try:
                        r, _, _ = _select.select([_master_fd], [], [], 0.1)
                    except (ValueError, OSError):
                        break
                    if not r:
                        if proc.poll() is not None:
                            break
                        continue
                    try:
                        chunk = _os.read(_master_fd, 4096)
                    except OSError:
                        break
                    if not chunk:
                        break
                    try:
                        sys.stdout.buffer.write(chunk)
                        sys.stdout.buffer.flush()
                    except Exception:
                        pass
                return

            if not _PYTE_AVAILABLE:
                # pyte not installed — forward to terminal only, no log content.
                while True:
                    try:
                        r, _, _ = _select.select([_master_fd], [], [], 0.1)
                    except (ValueError, OSError):
                        break
                    if not r:
                        if proc.poll() is not None:
                            break
                        continue
                    try:
                        chunk = _os.read(_master_fd, 4096)
                    except OSError:
                        break
                    if not chunk:
                        break
                    try:
                        sys.stdout.buffer.write(chunk)
                        sys.stdout.buffer.flush()
                    except Exception:
                        pass
                return

            # ── pyte virtual screen ──────────────────────────────────────────
            # Match the pyte screen to the actual PTY dimensions so that cursor
            # positions in the escape sequences land on the right rows/cols.
            _ROWS, _COLS = _ws_rows, _ws_cols
            _screen = _pyte.Screen(_COLS, _ROWS)
            _stream = _pyte.ByteStream(_screen)
            # Let the goal loop look for modals before it types.
            _screen_ref["display"] = lambda: "\n".join(_safe_display())
            # prev_rows: last-seen text per row index (for change detection)
            _prev: dict[int, str] = {}
            # Content-based dedup: text → epoch of last log write.
            # Prevents the same line being re-logged when the screen is
            # cleared and redrawn (e.g. \x1b[2J followed by the same content).
            _logged_at: dict[str, float] = {}
            _DEDUP_WINDOW = 30.0   # seconds before we allow re-logging the same text
            _last_sample = _dt.datetime.now(_dt.timezone.utc)
            _SAMPLE_INTERVAL = 1.0  # seconds between screen samples

            def _safe_display():
                """`_screen.display`, tolerant of pyte's empty wide-char stub cells.

                pyte's renderer runs ``wcwidth(char[0])`` on every cell and raises
                ``IndexError: string index out of range`` when a cell's data is the
                empty string (the stub that trails a wide CJK/emoji glyph, if it
                isn't skipped). That used to kill this whole sampler thread. On
                failure, render manually and drop the empty stubs so spacing holds.
                """
                try:
                    return _screen.display
                except Exception:
                    buf = _screen.buffer
                    return [
                        "".join(d for d in (buf[y][x].data for x in range(_screen.columns)) if d)
                        for y in range(_screen.lines)
                    ]

            def _sample_screen():
                """Diff the virtual screen against prev state; log changed rows."""
                nonlocal _last_sample
                now = _dt.datetime.now(_dt.timezone.utc)
                _last_sample = now
                ts = now.strftime("%H:%M:%S")
                epoch = now.timestamp()
                for idx, row in enumerate(_safe_display()):
                    text = row.rstrip()
                    if not text:
                        # Row cleared — drop from prev so it's fresh if content returns
                        _prev.pop(idx, None)
                        continue
                    if text == _prev.get(idx):
                        continue  # row unchanged since last sample
                    _prev[idx] = text
                    if not _should_log_row(text):
                        continue
                    # Content-based dedup: skip if same text was logged recently
                    last = _logged_at.get(text, 0.0)
                    if epoch - last < _DEDUP_WINDOW:
                        continue
                    _logged_at[text] = epoch
                    # Periodically purge stale dedup entries to bound memory
                    if len(_logged_at) > 2000:
                        cutoff = epoch - _DEDUP_WINDOW
                        for k in [k for k, v in _logged_at.items() if v < cutoff]:
                            del _logged_at[k]
                    try:
                        _log_file.write(f"[{ts}] {text}\n")
                        _log_file.flush()
                    except Exception:
                        pass

            while True:
                try:
                    r, _, _ = _select.select([_master_fd], [], [], 0.1)
                except (ValueError, OSError):
                    break
                if not r:
                    if proc.poll() is not None:
                        break
                    # Idle tick — sample if interval elapsed
                    now = _dt.datetime.now(_dt.timezone.utc)
                    if (now - _last_sample).total_seconds() >= _SAMPLE_INTERVAL:
                        _sample_screen()
                    continue
                try:
                    chunk = _os.read(_master_fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                # Forward raw bytes to terminal (preserves colours/UI)
                try:
                    sys.stdout.buffer.write(chunk)
                    sys.stdout.buffer.flush()
                except Exception:
                    pass
                # Feed bytes to virtual screen
                try:
                    _stream.feed(chunk)
                except Exception:
                    pass
                # Sample on interval
                now = _dt.datetime.now(_dt.timezone.utc)
                if (now - _last_sample).total_seconds() >= _SAMPLE_INTERVAL:
                    _sample_screen()
            # Final sample after process exits
            _sample_screen()

        _t_relay = _threading.Thread(target=_pty_relay, daemon=True)
        _t_relay.start()

        # ── stdin → PTY master relay ──────────────────────────────────────
        # Without this, the subprocess never receives keyboard input.
        # We set stdin to raw mode so every keypress (arrows, ctrl-*, etc.)
        # is forwarded immediately rather than line-buffered.
        import tty as _tty
        _old_tty: list | None = None
        try:
            if sys.stdin.isatty():
                _old_tty = _termios.tcgetattr(sys.stdin.fileno())
                _tty.setraw(sys.stdin.fileno(), _termios.TCSANOW)
        except Exception:
            _old_tty = None

        def _restore_tty():
            if _old_tty is not None:
                try:
                    _termios.tcsetattr(
                        sys.stdin.fileno(), _termios.TCSADRAIN, _old_tty
                    )
                except Exception:
                    pass

        def _stdin_relay():
            """Forward raw stdin keystrokes to the PTY master."""
            try:
                while proc.poll() is None:
                    try:
                        r, _, _ = _select.select([sys.stdin.fileno()], [], [], 0.1)
                    except (ValueError, OSError):
                        break
                    if not r:
                        continue
                    try:
                        data = _os.read(sys.stdin.fileno(), 256)
                    except OSError:
                        break
                    if not data:
                        break
                    if _goal_inputs is not None:
                        _goal_inputs.saw(data)
                    try:
                        _pty_write(data)
                    except OSError:
                        break
            finally:
                pass  # TTY restored in the main finally block

        _t_stdin = _threading.Thread(target=_stdin_relay, daemon=True)
        _t_stdin.start()

        _goal_supervisor = None
        if goal_loop is not None:
            _goal_log_path = (_log_path.parent / "goal-loop.log") if _log_path else None

            def _goal_log(msg: str) -> None:
                stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                if _goal_log_path is not None:
                    try:
                        with open(_goal_log_path, "a", encoding="utf-8") as fh:
                            fh.write(f"{stamp} {msg}\n")
                    except OSError:
                        pass
                if _log_file:
                    try:
                        _log_file.write(f"[{stamp[11:19]}] goal loop: {msg}\n")
                        _log_file.flush()
                    except Exception:
                        pass

            # Sandboxed Codex keeps its state in the guest's private copy of
            # ~/.codex (a tmpfs inside the sandbox); read it through /proc.
            _codex_home = None
            if sandbox_mode:
                _codex_home = _cgl.SandboxCodexHome(
                    proc.pid,
                    breadcrumb=(_log_path.parent / "claude_home") if _log_path else None)
            _goal_supervisor = _cgl.GoalLoopSupervisor(
                watcher=_cgl.CodexGoalWatcher(
                    cwd=Path(run_cwd or os.getcwd()), started_at=_launched_at,
                    thread_id=codex_resume_id or None, home=_codex_home),
                config=goal_loop, write=_pty_write, alive=lambda: proc.poll() is None,
                inputs=_goal_inputs,
                screen=lambda: _screen_ref["display"]() if "display" in _screen_ref else "",
                log=_goal_log,
            )
            _goal_supervisor.start()

        # Cost accounting for a sandboxed Codex: its session files live in the
        # sandbox's private ~/.codex copy, which the lab server cannot see and
        # which is gone when the sandbox ends. Copy their token counters
        # (numbers only) next to output.log; the server prices them.
        _usage_recorder = None
        if args.agent == "codex" and sandbox_mode and _log_path is not None:
            from . import codex_goal_loop as _cgl_usage, codex_usage as _codex_usage

            def _usage_log(msg: str) -> None:
                if _log_file:
                    try:
                        stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%H:%M:%S")
                        _log_file.write(f"[{stamp}] {msg}\n")
                        _log_file.flush()
                    except Exception:
                        pass

            _usage_recorder = _codex_usage.SandboxUsageRecorder(
                locate=_cgl_usage.SandboxCodexHome(proc.pid, breadcrumb=_log_path.parent / "claude_home"),
                worktree=str(run_cwd or os.getcwd()), since=_launched_at,
                ledger=_log_path.parent / _codex_usage.LEDGER_NAME, log=_usage_log)
            _usage_recorder.start()

        forwarded = {"sig": None}

        def _forward(signum, _frame):
            forwarded["sig"] = signum
            try:
                proc.send_signal(signum)
            except Exception:
                pass

        def _handle_winch(_signum, _frame):
            """Resize the PTY and pyte screen to match the new terminal size."""
            try:
                ws = _fcntl.ioctl(sys.stdin.fileno(), _termios.TIOCGWINSZ, b"\x00" * 8)
                rows, cols, xpix, ypix = _struct.unpack("HHHH", ws)
                if rows < 4 or cols < 8:
                    return
                packed = _struct.pack("HHHH", rows, cols, xpix, ypix)
                _fcntl.ioctl(_master_fd, _termios.TIOCSWINSZ, packed)
            except Exception:
                pass
            try:
                proc.send_signal(_signal.SIGWINCH)
            except Exception:
                pass

        for s in (_signal.SIGINT, _signal.SIGTERM, _signal.SIGHUP):
            try:
                _signal.signal(s, _forward)
            except (ValueError, OSError):
                pass
        try:
            _signal.signal(_signal.SIGWINCH, _handle_winch)
        except (ValueError, OSError, AttributeError):
            pass

        try:
            rc = proc.wait()
            _t_relay.join(timeout=3)
        finally:
            if _goal_supervisor is not None:
                _goal_supervisor.stop()
            if _usage_recorder is not None:
                _usage_recorder.stop()
            # Restore terminal before anything else — must happen even on error
            _restore_tty()
            try:
                _os.close(_master_fd)
            except OSError:
                pass
            if _log_file:
                _log_file.close()
            # Unregister — 404 is fine (agent may have already been unregistered
            # manually from the dashboard; not an error worth reporting).
            try:
                if not agent_id:
                    raise LookupError("not registered")
                import urllib.request as _urlreq, base64 as _b64
                _del_headers: dict[str, str] = {}
                _lu = os.environ.get("THE_LAB_USER", "").strip()
                _lp = os.environ.get("THE_LAB_PASSWORD", "").strip()
                if _lu and _lp:
                    _del_headers["Authorization"] = "Basic " + _b64.b64encode(
                        f"{_lu}:{_lp}".encode()
                    ).decode()
                _resp = _urlreq.urlopen(
                    _urlreq.Request(
                        f"{api_base}/agents/{agent_id}?keep_worktree=true",
                        method="DELETE", headers=_del_headers,
                    ),
                    timeout=10,
                    context=_api_ssl_ctx,
                )
                _resp.read()
            except Exception as e:
                # Suppress 404 — already unregistered is not an error
                _err_str = str(e)
                if "404" not in _err_str and "not registered" not in _err_str:
                    print(f"Warning: failed to unregister agent {agent_id}: {e}",
                          file=sys.stderr)
        sys.exit(rc)

    # Honor an explicit project selection in main-repository mode too.
    if args.repo:
        os.chdir(_launch_repo)
    # Legacy / --no-worktree path: replace this process with the agent.
    os.execvpe(cmd[0], cmd, env)


if __name__ == "__main__":
    main()
