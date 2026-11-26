"""CLI entrypoint for The Lab API server."""
import argparse
import os
import shutil
import subprocess
import sys
import threading
from collections import deque
from contextvars import ContextVar
from pathlib import Path
from typing import TypedDict

from .sandbox import save_runtime_info
from . import cli_output as ui
from .local_access import is_loopback_host as _is_loopback_host


class _TLSOptions(TypedDict, total=False):
    ssl_certfile: str
    ssl_keyfile: str


# ---------------------------------------------------------------------------
# Color helpers (ANSI, auto-disabled when stdout is not a TTY)
# ---------------------------------------------------------------------------

def _color(text: str, code: str) -> str:
    tone = {"32":"accent", "33":"warning", "34":"accent", "1":"bold", "2":"muted"}.get(code, "accent")
    return ui.styled(text, tone)

def _green(text: str) -> str: return _color(text, "32")
def _yellow(text: str) -> str: return _color(text, "33")
def _blue(text: str) -> str: return _color(text, "34")
def _bold(text: str) -> str: return _color(text, "1")
def _dim(text: str) -> str: return _color(text, "2")

# ---------------------------------------------------------------------------
# Interactive helpers
# ---------------------------------------------------------------------------
_INIT_DEFAULTS = ContextVar("the_lab_init_defaults", default=False)

def _ask_yn(question: str, default: bool = True) -> bool:
    if _INIT_DEFAULTS.get():
        return default
    from . import cli_prompts
    if not cli_prompts.interactive():
        print("Setup needs input; use 'the-lab init --yes --no-input' for the standard setup.", file=sys.stderr)
        raise SystemExit(2)
    suffix = "[Y/n]" if default else "[y/N]"
    try:
        while True:
            answer = input(f"{_blue('?')} {question} {_dim(suffix)} ").strip().lower()
            if not answer:
                return default
            if answer in {"y", "yes", "n", "no"}:
                return answer in {"y", "yes"}
            print("Please answer yes or no.", file=sys.stderr)
    except (EOFError, KeyboardInterrupt):
        cli_prompts.cancel()


def _ask_multiline(first_prompt: str, cont_prompt: str) -> str:
    """Read a possibly multi-line answer.

    Terminates on EOF (Ctrl-D) or two consecutive blank lines, so pasted text
    containing paragraph breaks survives intact. Returns "" if the user gives
    nothing (or interrupts).
    """
    lines: list[str] = []
    blanks = 0
    while True:
        prompt = first_prompt if not lines else cont_prompt
        try:
            line = input(prompt)
        except EOFError:
            print()
            break
        except KeyboardInterrupt:
            from .cli_prompts import cancel
            cancel()
        if not line.strip():
            # First blank line before any content = skip the question entirely.
            if not lines:
                break
            blanks += 1
            if blanks >= 2:
                break
            lines.append("")
            continue
        blanks = 0
        lines.append(line)
    return "\n".join(lines).strip()


# ---------------------------------------------------------------------------
# Spinner — animated progress for long-running steps
# ---------------------------------------------------------------------------

class _Spinner:
    """Braille spinner with elapsed seconds, animated on a daemon thread.

    Falls back to a single static line when stdout is not a TTY.
    """

    _FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

    def __init__(self, message: str):
        self.message = message
        self._stop: threading.Event | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self):
        import time

        if not sys.stdout.isatty() or os.environ.get("TERM") == "dumb":
            print(f"  {self.message}", flush=True)
            return self

        stop = threading.Event()
        self._stop = stop

        def _spin():
            i = 0
            start = time.monotonic()
            while not stop.is_set():
                frame = self._FRAMES[i % len(self._FRAMES)]
                elapsed = int(time.monotonic() - start)
                sys.stdout.write(
                    f"\r  {_blue(frame)} {self.message} {_dim(f'({elapsed}s)')}\033[K"
                )
                sys.stdout.flush()
                i += 1
                stop.wait(0.08)
            sys.stdout.write("\r\033[K")
            sys.stdout.flush()

        self._thread = threading.Thread(target=_spin, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc):
        if self._stop is not None:
            self._stop.set()
            if self._thread is not None:
                self._thread.join()
        return False

# ---------------------------------------------------------------------------
# Template for PROMPT.md
# ---------------------------------------------------------------------------

_PROMPT_TEMPLATE = Path(__file__).parent / "PROMPT_template.md"

def _ensure_dashboard() -> None:
    """Make sure this installation has a compiled dashboard (init step 7).

    Deliberately quiet and non-fatal: `the-lab init` is about setting up a
    project, so a missing dashboard is worth fixing silently but never worth
    aborting setup over.

    Skipped entirely for source checkouts — there the local dashboard/ sources
    are authoritative and the server builds them on startup, so downloading a
    release build would shadow the developer's own work.
    """
    if dashboard_installed():
        print(f"  {_green(chr(10003))} Dashboard already installed")
        return

    if _find_dashboard_dir() is not None:
        # Running from a clone: the server builds dashboard/ on startup.
        print(f"  {_dim('-')} Dashboard not built yet — building from local "
              f"dashboard/ sources on server start")
        print(f"    {_dim('Build it now with:')} ./build-dashboard.sh")
        return

    # Prefer the newest tagged release; fall back to the rolling main build so a
    # repo with no tagged release yet still yields a working UI.
    last_error = "no release found"
    for tag in (None, "main"):
        label = tag or "latest release"
        release, error = _fetch_release(_RELEASE_REPO, tag)
        if release is None:
            last_error = error
            continue
        with _Spinner(f"Fetching dashboard ({release.get('tag_name')})..."):
            ok, message = _install_dashboard_from_release(release)
        if ok:
            print(f"  {_green(chr(10003))} Downloaded prebuilt dashboard ({message})")
            return
        last_error = f"{label}: {message}"

    print(f"  {_yellow('!')} Could not download the prebuilt dashboard "
          f"({last_error})")
    print(f"    {_dim('The API works; only the web UI is missing. Retry later with:')}")
    print(f"    {_dim('  the-lab fetch-dashboard')}")
    if not (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")):
        print(f"    {_dim('Private repo? GITHUB_TOKEN=$(gh auth token) the-lab fetch-dashboard')}")


# ---------------------------------------------------------------------------
# init subcommand
# ---------------------------------------------------------------------------

def _install_project_mcp(repo: Path):
    # 5. MCP bridge ----------------------------------------------------------
    _pkg_skills = Path(__file__).parent / "agent_skills"
    mcp_script_src = _pkg_skills / "skills" / "lab_api_mcp.py"
    mcp_json_src = _pkg_skills / "mcp.json"

    if mcp_script_src.exists():
        import json as _json
        import shutil as _shutil

        mcp_dst = repo / ".claude" / "skills" / "lab_api_mcp.py"
        mcp_json_dst = repo / ".mcp.json"

        # -- Bridge script (.claude/skills/lab_api_mcp.py) --
        if mcp_dst.exists():
            if _ask_yn("  .claude/skills/lab_api_mcp.py exists. Overwrite with latest?", default=False):
                _shutil.copy2(mcp_script_src, mcp_dst)
                print(f"  {_green(chr(10003))} Updated lab_api_mcp.py")
            else:
                print(f"  {_dim('-')} Kept existing lab_api_mcp.py")
        elif _ask_yn("  Install MCP bridge? (lets agents use typed tool calls instead of curl)"):
            mcp_dst.parent.mkdir(parents=True, exist_ok=True)
            _shutil.copy2(mcp_script_src, mcp_dst)
            print(f"  {_green(chr(10003))} Installed .claude/skills/lab_api_mcp.py")
        else:
            print(f"  {_dim('-')} Skipped MCP bridge")

        # -- Claude settings (.claude/settings.json — permissions + MCP registration) --
        settings_src = _pkg_skills / "settings.json"
        settings_dst = repo / ".claude" / "settings.json"
        if settings_src.exists():
            if settings_dst.exists():
                # Merge: add missing mcpServers and permissions
                try:
                    existing_settings = _json.loads(settings_dst.read_text())
                except (ValueError, OSError):
                    existing_settings = {}
                new_settings = _json.loads(settings_src.read_text())
                merged = False
                # Merge mcpServers
                for k, v in new_settings.get("mcpServers", {}).items():
                    if k not in existing_settings.get("mcpServers", {}):
                        existing_settings.setdefault("mcpServers", {})[k] = v
                        merged = True
                # Merge permissions.allow
                existing_allow = set(existing_settings.get("permissions", {}).get("allow", []))
                for perm in new_settings.get("permissions", {}).get("allow", []):
                    if perm not in existing_allow:
                        existing_settings.setdefault("permissions", {}).setdefault("allow", []).append(perm)
                        merged = True
                if merged:
                    settings_dst.write_text(_json.dumps(existing_settings, indent=2) + "\n")
                    print(f"  {_green(chr(10003))} Merged Lab permissions into .claude/settings.json")
                else:
                    print(f"  {_green(chr(10003))} .claude/settings.json already configured")
            else:
                settings_dst.parent.mkdir(parents=True, exist_ok=True)
                _shutil.copy2(settings_src, settings_dst)
                print(f"  {_green(chr(10003))} Created .claude/settings.json")

        # -- MCP config (.mcp.json) --
        if mcp_json_src.exists():
            new_servers = _json.loads(mcp_json_src.read_text()).get("mcpServers", {})
            if mcp_json_dst.exists():
                try:
                    existing_cfg = _json.loads(mcp_json_dst.read_text())
                except (ValueError, OSError):
                    existing_cfg = {}
                existing_servers = existing_cfg.get("mcpServers", {})
                # Check which of our servers are missing
                missing = {k: v for k, v in new_servers.items() if k not in existing_servers}
                if not missing:
                    print(f"  {_green(chr(10003))} .mcp.json already has labapi server")
                elif _ask_yn(f"  .mcp.json exists. Add {', '.join(missing.keys())} server(s) to it?"):
                    existing_servers.update(missing)
                    existing_cfg["mcpServers"] = existing_servers
                    mcp_json_dst.write_text(_json.dumps(existing_cfg, indent=2) + "\n")
                    print(f"  {_green(chr(10003))} Merged {', '.join(missing.keys())} into .mcp.json")
                else:
                    print(f"  {_dim('-')} Kept existing .mcp.json")
            else:
                _shutil.copy2(mcp_json_src, mcp_json_dst)
                print(f"  {_green(chr(10003))} Created .mcp.json")
    else:
        print(f"  {_dim('-')} MCP bridge not found in package (agent_skills/ missing)")



def _assist_project_prompt(repo: Path, prompt_path: Path):
    from contextlib import ExitStack
    from tempfile import TemporaryDirectory
    from . import cli_prompts, init_queue
    providers = [name for name in ("claude", "codex") if shutil.which(name)]
    if not providers:
        print("  No supported agent CLI found; configure the queue and project prompt directly.")
        return
    provider = cli_prompts.choose(
        "Which agent should help with setup?",
        [(name.title(), name) for name in providers] + [("Skip agent assistance", None)],
        default=providers[0],
    )
    if provider is None:
        return
    print("Describe the research goal (optional). Press Enter twice or Ctrl-D when finished.")
    goal = _ask_multiline("  > ", "  | ")
    preferences = init_queue.ask_preferences(repo)
    if not goal and preferences is None:
        return
    with ExitStack() as stack:
        candidate = None
        previous = None
        tasks = []
        allowed = [str(prompt_path)] if goal else []
        if preferences is not None:
            lab_dir = repo / ".the_lab"
            lab_dir.mkdir(parents=True, exist_ok=True)
            folder = Path(stack.enter_context(TemporaryDirectory(prefix="queue-setup-", dir=lab_dir)))
            candidate = folder / "queue.json"
            live = lab_dir / "queue.json"
            previous = live.read_bytes() if live.exists() else None
            allowed.append(str(candidate))
            tasks.append(init_queue.instructions(repo, candidate, preferences))
        if goal:
            tasks.append(f"Then edit {prompt_path} to describe this research goal: {goal}\n"
                "Keep the Goal / Background / Setup structure. Be concrete and concise; "
                "leave [TODO: ...] for unknowns. Describe the configured execution resources in Setup.")
        prompt = ("Help set up a research project for The Lab. Read this repository. "
            "You may edit only these setup files: " + ", ".join(allowed) + ".\n" + "\n".join(tasks) +
            "\nDo not run experiments, submit jobs, start services or change other files.")
        binary = shutil.which(provider)
        command = ([binary, "--dangerously-skip-permissions", "--output-format", "stream-json",
                    "--verbose", "--include-partial-messages", "-p", prompt] if provider == "claude" else
                   [binary, "exec", "--json", "--color", "never",
                    "--dangerously-bypass-approvals-and-sandbox", "--cd", str(repo), prompt])
        from .init_progress import run_agent
        try:
            code = run_agent(command, repo, f"{provider.title()} is preparing project setup")
        except KeyboardInterrupt:
            cli_prompts.cancel()
        except OSError as error:
            print(f"  Could not start {provider.title()}: {error}", file=sys.stderr)
            return
        queue_ok = candidate is None
        if candidate is not None and code == 0:
            try:
                pools, config = init_queue.apply_proposal(repo, candidate, previous)
            except (OSError, ValueError, TypeError, OverflowError) as error:
                ui.notice(f"Queue setup was not applied: {error}", tone="warning")
            else:
                queue_ok = True
                ui.detail("Queue", ".the_lab/queue.json")
                for name, kind, parallelism in pools:
                    ui.detail(name, f"{kind} · up to {parallelism} parallel jobs")
                ui.detail("Scheduling", "Paused — review missing settings above" if config['paused'] else "Ready")
        elif candidate is not None:
            ui.notice("Queue proposal was not applied because the setup agent did not finish.", tone="warning")
        if code == 0 and not queue_ok:
            print("  Queue setup needs attention; review the diagnostics above or rerun init.")
            return
        print("  Project setup prepared; review the queue and prompt before launching agents." if code == 0 else
              f"  Agent exited with code {code}; review the output above and the project prompt.")


def cmd_init(target: str | None = None, *, no_input=False, yes=False, advanced=False, assist=False):
    """Set up a project without treating EOF or Ctrl-C as consent."""
    from . import cli_prompts
    if not cli_prompts.interactive(no_input) and not yes:
        print("Setup needs a terminal. Use 'the-lab init --yes --no-input' to create the standard files without prompts.", file=sys.stderr)
        raise SystemExit(2)
    if assist and not cli_prompts.interactive(no_input):
        print("--assist needs an interactive terminal.", file=sys.stderr)
        raise SystemExit(2)
    token = _INIT_DEFAULTS.set(yes)
    try:
        _init_project(target, advanced=advanced, assist=assist)
        from .launch_config import initialized
        return initialized(Path(target or "."))
    finally:
        _INIT_DEFAULTS.reset(token)


def _init_project(target: str | None = None, *, advanced=False, assist=False):
    """Walk users through setting up a new project for The Lab."""
    repo = Path(target or ".").resolve()
    repo.mkdir(parents=True, exist_ok=True)

    ui.heading(f"Set up project · {repo.name}")
    ui.detail("Project", str(repo))
    print()

    # 1. Git check -----------------------------------------------------------
    if not (repo / ".git").exists():
        if _ask_yn(f"  {repo} is not a git repository. Initialize one?"):
            subprocess.run(["git", "init"], cwd=str(repo), check=True)
            print(f"  {_green(chr(10003))} Initialized git repository")
        else:
            print(f"  {_yellow('!')} Skipping -- The Lab requires a git repository")
            return
    else:
        print(f"  {_green(chr(10003))} Git repository found: {repo}")

    # 2. PROMPT.md ---------------------------------------------------
    # New layout: all prompt files live under .the_lab/ (PROMPT.md for the
    # default role, PROMPT.<role>.md for named roles). Offer to migrate
    # from the legacy <repo>/PROMPT.md location on first init.
    lab_dir = repo / ".the_lab"
    canonical_prompt = lab_dir / "PROMPT.md"
    legacy_prompt = repo / "PROMPT.md"

    if canonical_prompt.exists():
        print(f"  {_green(chr(10003))} .the_lab/PROMPT.md already exists")
    elif legacy_prompt.exists():
        if _ask_yn(
            "  Found PROMPT.md at the repo root. Move it into .the_lab/ "
            "(needed for role-based prompts)?",
            default=True,
        ):
            lab_dir.mkdir(parents=True, exist_ok=True)
            legacy_prompt.rename(canonical_prompt)
            print(f"  {_green(chr(10003))} Moved PROMPT.md -> .the_lab/PROMPT.md")
        else:
            print(f"  {_dim('-')} Kept PROMPT.md at the repo root (legacy fallback still works)")
    else:
        lab_dir.mkdir(parents=True, exist_ok=True)
        canonical_prompt.write_text(_PROMPT_TEMPLATE.read_text())
        print(f"  {_green(chr(10003))} Created .the_lab/PROMPT.md -- edit this with your research problem")

    # 3. preamble.sh ---------------------------------------------------------
    # Sourced at the top of every experiment wrapper script. Projects can
    # customise it freely; the default is a no-op that just exports the shared
    # dir so downstream scripts can locate shared artifacts.
    preamble_dst = lab_dir / "preamble.sh"
    if preamble_dst.exists():
        print(f"  {_green(chr(10003))} .the_lab/preamble.sh already exists")
    else:
        lab_dir.mkdir(parents=True, exist_ok=True)
        preamble_dst.write_text(
            "#!/usr/bin/env bash\n"
            "# .the_lab/preamble.sh — sourced at the start of every experiment script.\n"
            "# Add project-wide setup here: activate virtualenvs, set env vars, etc.\n"
            "# This file is gitignored and safe to edit freely.\n"
            "\n"
            '_the_lab_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"\n'
            'export THE_LAB_SHARED_DIR="${_the_lab_dir}"\n'
        )
        preamble_dst.chmod(0o755)
        print(f"  {_green(chr(10003))} Created .the_lab/preamble.sh -- add project setup here (activate venv, etc.)")

    # 4. pre-commit hook — blocks staged changes to blocked files ---------------
    hooks_dir = repo / ".git" / "hooks"
    hook_path = hooks_dir / "pre-commit"
    hook_body = (
        "#!/usr/bin/env bash\n"
        "# Installed by the-lab init — prevents committing changes to blocked files.\n"
        "blocked='.the_lab/blocked_files.txt'\n"
        "[ -f \"$blocked\" ] || exit 0\n"
        "while IFS= read -r file || [ -n \"$file\" ]; do\n"
        "  # strip comments and blank lines\n"
        "  file=\"${file%%#*}\"\n"
        "  file=\"${file//[[:space:]]/}\"\n"
        "  [ -z \"$file\" ] && continue\n"
        "  if git diff --cached --name-only | grep -qxF \"$file\"; then\n"
        "    echo \"error: commit blocked — '$file' is in .the_lab/blocked_files.txt\" >&2\n"
        "    exit 1\n"
        "  fi\n"
        "done < \"$blocked\"\n"
    )
    if hooks_dir.exists():
        if hook_path.exists():
            print(f"  {_green(chr(10003))} .git/hooks/pre-commit already exists")
        else:
            hook_path.write_text(hook_body)
            hook_path.chmod(0o755)
            print(f"  {_green(chr(10003))} Installed .git/hooks/pre-commit (blocks commits to blocked files)")
    else:
        print(f"  {_dim('-')} Skipped pre-commit hook (.git/hooks/ not found)")

    # Project integration files are optional; launches use the packaged bridge.
    if advanced:
        _install_project_mcp(repo)
    else:
        print(f"  {_green(chr(10003))} Agent MCP integration is configured automatically at launch")

    # 6. .gitignore ----------------------------------------------------------
    gitignore = repo / ".gitignore"
    existing = gitignore.read_text() if gitignore.exists() else ""
    lines = existing.splitlines()

    entries_to_add = []
    # .the_lab.link is the per-worktree symlink to the main .the_lab/ (added by
    # a companion fix) — ignore it for new projects too.
    for entry in [".the_lab/", ".claude/", ".mcp.json", "PROMPT.md", ".the_lab.agentid", ".the_lab.link"]:
        if not any(line.strip() == entry or line.strip() == entry.rstrip("/") for line in lines):
            entries_to_add.append(entry)

    if entries_to_add:
        if _ask_yn(f"  Add {', '.join(entries_to_add)} to .gitignore?"):
            with open(gitignore, "a") as f:
                if existing and not existing.endswith("\n"):
                    f.write("\n")
                f.write("\n# The Lab (generated data)\n")
                for entry in entries_to_add:
                    f.write(entry + "\n")
            print(f"  {_green(chr(10003))} Updated .gitignore")
        else:
            print(f"  {_yellow('!')} Skipped -- remember to gitignore .the_lab/ and .claude/ manually")
    else:
        print(f"  {_green(chr(10003))} .gitignore already includes .the_lab/ and .claude/")

    # 7. Dashboard ------------------------------------------------------------
    # the_lab/static/ is compiled build output and gitignored, so an install
    # from git has no dashboard and the UI would show "Dashboard not built".
    # Fetch the prebuilt bundle now rather than leaving that for the user to
    # discover. Best-effort: setup must not fail because GitHub is unreachable.
    _ensure_dashboard()

    # Optional assistance is a deliberate choice and supports either provider.
    from . import cli_prompts
    if cli_prompts.interactive() and (assist or _ask_yn("  Have an agent help configure execution resources and the project prompt?", default=False)):
        _assist_project_prompt(repo, canonical_prompt if canonical_prompt.exists() else legacy_prompt)

    from .launch_config import save
    defaults_path = save(repo, {})
    print(f"  {_green(chr(10003))} Launch defaults: {defaults_path}")

    if cli_prompts.interactive() and not _INIT_DEFAULTS.get():
        from .launch_ui import configure_login
        if _ask_yn("  Set up or change the dashboard login (username and password)?", default=False):
            configure_login(repo)

    # 9. Next steps ----------------------------------------------------------
    print(f"\n{_bold('Next steps:')}\n")
    prompt_name = '.the_lab/PROMPT.md' if canonical_prompt.exists() else 'PROMPT.md'
    ui.detail("Review", prompt_name)
    ui.detail("Launcher", "the-lab")
    ui.detail("Agent", "the-lab agent")
    from .launch_config import api_base
    from types import SimpleNamespace
    dashboard_url = api_base(SimpleNamespace(), repo).removesuffix('/api/v1')
    ui.detail("Dashboard", dashboard_url)
    print()


# Messages uvicorn logs on the "uvicorn.error" logger that are about a *client*
# doing something malformed, not about this server being unhealthy.
_NOISY_UVICORN_WARNINGS = (
    "Invalid HTTP request received.",   # h11.RemoteProtocolError — usually TLS bytes on a plain-HTTP port
    "Invalid HTTP request received",    # (no trailing period in some versions)
)


def _apply_log_filters() -> None:
    """Optionally drop uvicorn's per-connection "Invalid HTTP request" warnings.

    Uvicorn logs one warning per malformed connection and offers no setting to
    silence just those — the only knob is log_level, which would also hide real
    warnings. Anything speaking non-HTTP at the port triggers it: a browser or
    agent using https:// against the plain-HTTP port, a port scanner, a stale
    HSTS redirect. Harmless, but it can flood the log.

    Off by default (the warnings do point at a misconfigured client). Enable with
    THE_LAB_QUIET_INVALID_HTTP=1.
    """
    if os.environ.get("THE_LAB_QUIET_INVALID_HTTP", "").lower() not in ("1", "true", "yes", "on"):
        return

    import logging

    class _DropInvalidHTTP(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            try:
                msg = record.getMessage()
            except Exception:
                return True
            return not any(msg.startswith(noise) for noise in _NOISY_UVICORN_WARNINGS)

    # The protocol classes fetch this logger by name per connection, so one
    # filter on the shared logger object covers every connection.
    logging.getLogger("uvicorn.error").addFilter(_DropInvalidHTTP())
    print("[log] suppressing uvicorn 'Invalid HTTP request received.' warnings "
          "(THE_LAB_QUIET_INVALID_HTTP)", file=sys.stderr)


def _find_dashboard_dir() -> Path | None:
    """Find the dashboard/ source directory (for Vite dev server)."""
    # Check relative to the package
    pkg_dir = Path(__file__).parent.parent / "dashboard"
    if (pkg_dir / "package.json").exists():
        return pkg_dir
    return None


def _find_node() -> str | None:
    """Find a Node.js binary >= 18, checking nvm paths first."""
    nvm_dir = os.environ.get("NVM_DIR", str(Path.home() / ".nvm"))
    versions_dir = Path(nvm_dir) / "versions" / "node"
    if versions_dir.exists():
        # Sort descending so we pick the newest version
        for d in sorted(versions_dir.iterdir(), reverse=True):
            node_bin = d / "bin" / "node"
            if node_bin.exists():
                try:
                    v = subprocess.run(
                        [str(node_bin), "--version"],
                        capture_output=True, text=True, timeout=5,
                    )
                    major = int(v.stdout.strip().lstrip("v").split(".")[0])
                    if major >= 18:
                        return str(node_bin)
                except Exception:
                    continue
    # Fall back to system node
    system_node = shutil.which("node")
    if system_node:
        try:
            v = subprocess.run(
                [system_node, "--version"],
                capture_output=True, text=True, timeout=5,
            )
            major = int(v.stdout.strip().lstrip("v").split(".")[0])
            if major >= 18:
                return system_node
        except Exception:
            pass
    return None


def _build_dashboard(dashboard_dir: Path) -> bool:
    """Run `npx vite build` if dashboard sources are newer than the build."""
    static_dir = Path(__file__).parent / "static"
    index_html = static_dir / "index.html"

    # Check if build is needed: no index.html, or any source file newer than it
    needs_build = not index_html.exists()
    if not needs_build:
        build_mtime = index_html.stat().st_mtime
        src_dir = dashboard_dir / "src"
        if src_dir.exists():
            for f in src_dir.rglob("*"):
                if f.is_file() and f.stat().st_mtime > build_mtime:
                    needs_build = True
                    break

    if not needs_build:
        return True

    node = _find_node()
    if not node:
        ui.notice("Node.js >= 18 not found; dashboard build skipped", tone="warning")
        return False

    vite_js = dashboard_dir / "node_modules" / "vite" / "bin" / "vite.js"
    if not vite_js.exists():
        ui.notice("Vite not installed; dashboard build skipped", tone="warning")
        return False

    ui.notice("Building dashboard…")
    result = subprocess.run(
        [node, str(vite_js), "build"],
        cwd=str(dashboard_dir),
        capture_output=True, text=True, timeout=60,
    )
    if result.returncode == 0:
        ui.notice("Dashboard built", tone="accent")
        return True
    else:
        ui.notice(f"Dashboard build failed\n{result.stderr[:500]}", tone="error")
        return False


def _start_vite(dashboard_dir: Path, api_port: int) -> subprocess.Popen | None:
    """Start the Vite dev server if node_modules exists."""
    if not (dashboard_dir / "node_modules").exists():
        ui.notice(f"Dashboard dependencies missing; run 'npm install' in {dashboard_dir}", tone="warning")
        print("  Falling back to API-only mode (no HMR)\n")
        return None

    vite_js = dashboard_dir / "node_modules" / "vite" / "bin" / "vite.js"
    if not vite_js.exists():
        ui.notice("Vite not installed; dashboard hot reload disabled", tone="warning")
        return None

    node = _find_node()
    if not node:
        ui.notice("Node.js >= 18 not found; dashboard hot reload disabled", tone="warning")
        print("  Install via nvm: nvm install 24\n")
        return None

    cmd = [node, str(vite_js), "--clearScreen", "false", "--host", "127.0.0.1"]
    env = {**os.environ, "VITE_API_PORT": str(api_port)}
    proc = subprocess.Popen(
        cmd,
        cwd=str(dashboard_dir),
        env=env,
    )
    print(f"  vite:     http://localhost:5173 (HMR)")
    return proc


def _https_redirect_target(host_header: str, path: str, https_port: int) -> str:
    """Construct a redirect authority safely, including bracketed IPv6."""
    from urllib.parse import urlsplit
    if (not host_header or any(char.isspace() or char in '/\\?#@' for char in host_header)
            or not path.startswith('/') or path.startswith('//')
            or any(char in path for char in ('\r', '\n'))):
        raise ValueError("Invalid redirect target")
    parsed = urlsplit('//' + host_header)
    if not parsed.hostname or parsed.netloc != host_header:
        raise ValueError("Invalid redirect host")
    parsed.port  # Validate an incoming port before replacing it.
    hostname = f'[{parsed.hostname}]' if ':' in parsed.hostname else parsed.hostname
    port = f':{https_port}' if https_port != 443 else ''
    return f'https://{hostname}{port}{path}'


def _start_http_redirect(host: str, http_port: int, https_port: int):
    """Run a tiny plain-HTTP server (daemon thread) that 308-redirects every
    request to the HTTPS port. Lets people/agents that hit http:// get bounced
    to https:// instead of a confusing TLS connection error. Returns the server
    (kept alive for the process lifetime) or None if the port couldn't bind.
    """
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    class _Redirect(BaseHTTPRequestHandler):
        def _do(self):
            try:
                target = _https_redirect_target(self.headers.get("Host", ""), self.path, https_port)
            except ValueError:
                self.send_error(400, "Invalid redirect target")
                return
            self.send_response(308)
            self.send_header("Location", target)
            self.send_header("Content-Length", "0")
            self.end_headers()

        # All methods redirect; 308 preserves method + body for API clients.
        do_GET = do_HEAD = do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _do

        def log_message(self, *args):  # silence per-request logging
            pass

    try:
        srv = ThreadingHTTPServer((host, http_port), _Redirect)
    except OSError as e:
        print(f"[https] could not start HTTP→HTTPS redirect on :{http_port}: {e}", file=sys.stderr)
        return None
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _ensure_self_signed_cert(repo_dir: Path) -> tuple[str, str]:
    """Generate a self-signed TLS cert if one doesn't exist. Returns (certfile, keyfile)."""
    cert_dir = repo_dir / ".the_lab" / "tls"
    cert_dir.mkdir(parents=True, exist_ok=True)
    cert_file = cert_dir / "cert.pem"
    key_file = cert_dir / "key.pem"

    if cert_file.exists() and key_file.exists():
        return str(cert_file), str(key_file)

    import subprocess as _sp
    _sp.run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048",
        "-keyout", str(key_file), "-out", str(cert_file),
        "-days", "365", "-nodes",
        "-subj", "/CN=the-lab-local",
        "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1,IP:0.0.0.0",
    ], check=True, capture_output=True)
    print(f"  generated self-signed cert: {cert_file}")
    return str(cert_file), str(key_file)


def _detect_api_scheme(start: Path) -> str:
    """Read the api_scheme the server recorded in runtime.json, found by walking
    up from `start` to the repo root. Falls back to http."""
    try:
        from .sandbox import load_runtime_info
        cur = start.resolve()
        for cand in (cur, *cur.parents):
            if (cand / ".git").exists():
                return load_runtime_info(cand).get("api_scheme", "http")
    except Exception:
        pass
    return "http"


def _client_api(args):
    """Resolve (api_base, ssl_ctx) for the lightweight CLI clients (wait/messages).

    URL precedence: --url > THE_LAB_API_URL > --https/local runtime discovery.
    Scheme precedence: --url/THE_LAB_API_URL > --https > THE_LAB_API_INSECURE env (set by the
    agent launcher for a self-signed localhost server) > api_scheme in the
    server's runtime.json (walked up from CWD) > http. A localhost self-signed
    https endpoint gets an unverified SSL context; remote https keeps normal
    verification (ssl_ctx stays None).
    """
    import ssl as _ssl, urllib.parse as _uparse

    insecure_env = os.environ.get("THE_LAB_API_INSECURE", "").strip() in ("1", "true", "yes")
    # Agent launchers already export the full API URL.  Respect it here as well
    # so `the-lab messages` and `the-lab wait` don't accidentally talk to a
    # localhost server from inside a remote/isolated worktree.  An explicit
    # command-line URL remains the deliberate override.
    url = getattr(args, "url", None) or os.environ.get("THE_LAB_API_URL", "").strip()
    if url:
        base = url.rstrip("/")
        # Foot-gun guard: a base URL without the /api/v1 prefix (e.g. the
        # dashboard root) lands on the SPA and returns HTML, which surfaces as a
        # cryptic "Expecting value: line 1 column 1" JSON error.
        if not base.endswith("/api/v1"):
            base += "/api/v1"
        scheme = "https" if base.startswith("https://") else "http"
    else:
        from .launch_config import api_base, project_root
        from types import SimpleNamespace
        values = dict(vars(args))
        if insecure_env and values.get("https") is None:
            values["https"] = True
        if values.get("https") is not None:
            values['_launch_sources'] = {**values.get('_launch_sources', {}), 'https': 'flag'}
        base = api_base(SimpleNamespace(**values), project_root(Path(args.repo) if getattr(args, 'repo', None) else Path.cwd()))
        scheme = _uparse.urlparse(base).scheme

    host = _uparse.urlparse(base).hostname or "localhost"
    # THE_LAB_API_INSECURE is an agent-launcher convention for our local
    # self-signed server.  Do not let an inherited value silently turn off TLS
    # verification for a remote endpoint.
    is_local = host in ("localhost", "127.0.0.1", "0.0.0.0", "::1")
    insecure = scheme == "https" and is_local and (insecure_env or is_local)
    ctx = None
    if insecure:
        ctx = _ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = _ssl.CERT_NONE
    return base, ctx


def _worktree_agent_id(start: Path | None = None) -> str:
    """Read the worktree-local identity marker, if this cwd has one."""
    cur = (start or Path.cwd()).resolve()
    for candidate in (cur, *cur.parents):
        marker = candidate / ".the_lab.agentid"
        try:
            value = marker.read_text().strip()
        except OSError:
            continue
        if value:
            return value
    return ""


def _effective_agent_id(explicit: str | None = None) -> tuple[str, str, str]:
    """Return (id, source, local_marker), without ever exposing credentials."""
    marker = _worktree_agent_id()
    if explicit and explicit.strip():
        return explicit.strip(), "explicit", marker
    env_id = os.environ.get("THE_LAB_AGENT_ID", "").strip()
    if env_id:
        return env_id, "environment", marker
    if marker:
        return marker, "worktree marker", marker
    return "", "none", marker


class _MessageDeduper:
    """Bounded stable-ID deduplication for replayed WS snapshots."""

    def __init__(self, limit: int = 2048):
        self.limit = limit
        self._seen: set[str] = set()
        self._order: deque[str] = deque()

    def fresh(self, messages: list) -> list:
        result = []
        for message in messages:
            mid = message.get("id") if isinstance(message, dict) else None
            key = str(mid) if mid is not None else None
            if key is not None and key in self._seen:
                continue
            result.append(message)
            if key is not None:
                self._seen.add(key)
                self._order.append(key)
                if len(self._order) > self.limit:
                    self._seen.discard(self._order.popleft())
        return result


# ---------------------------------------------------------------------------
# Messages cursor state — remembers the last delivered message id per agent
# so a reconnect (new process or new socket) resumes with ?since=<id>
# instead of re-fetching/re-delivering its whole unread backlog. One file,
# keyed by agent id (not by repo/worktree — the identity is what matters).
# THE_LAB_STATE_DIR overrides the location (used by tests to avoid touching
# the real home directory).
# ---------------------------------------------------------------------------

def _cursor_state_path() -> Path:
    base = os.environ.get("THE_LAB_STATE_DIR", "").strip()
    d = Path(base).expanduser() if base else (Path.home() / ".the_lab")
    d.mkdir(parents=True, exist_ok=True)
    return d / "messages_cursor.json"


def _load_cursor(agent_id: str | None) -> int | None:
    if not agent_id:
        return None
    try:
        import json as _json
        data = _json.loads(_cursor_state_path().read_text())
    except (OSError, ValueError):
        return None
    value = data.get(agent_id) if isinstance(data, dict) else None
    return value if isinstance(value, int) else None


def _save_cursor(agent_id: str | None, last_id: int) -> None:
    if not agent_id or last_id is None:
        return
    import json as _json
    path = _cursor_state_path()
    try:
        data = _json.loads(path.read_text())
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    if last_id <= (data.get(agent_id) or -1):
        return  # never move the cursor backwards
    data[agent_id] = last_id
    try:
        path.write_text(_json.dumps(data))
    except OSError:
        pass  # best-effort — a failed save just means the next connect re-peeks


def _print_ndjson(obj) -> None:
    """Write one NDJSON line to stdout and flush immediately.

    stdout may be a pipe held open by a background watcher (``the-lab
    messages ... &``, or a supervising process reading line-by-line) — an
    unflushed write can sit in a buffer for the lifetime of the connection,
    which once cost an agent an hour of missed messages. Every line this
    CLI prints goes through here for exactly that reason.
    """
    import json as _json
    sys.stdout.write(_json.dumps(obj) + "\n")
    sys.stdout.flush()


def _api_get_json(url: str, headers: dict, ctx, timeout: float = 15):
    """GET `url` and parse JSON, with a clear error when the body isn't JSON —
    HTML from the dashboard SPA (base URL missing /api/v1), an empty body, etc.
    — instead of a bare 'Expecting value: line 1 column 1'."""
    import urllib.request as _u, json as _j
    req = _u.Request(url, headers=headers)
    with _u.urlopen(req, timeout=timeout, context=ctx) as r:
        raw = r.read()
        ctype = (r.headers.get("Content-Type") or "")
    try:
        return _j.loads(raw)
    except _j.JSONDecodeError:
        body = raw[:160].decode("utf-8", "replace").replace("\n", " ").strip()
        if raw[:1] == b"<" or "html" in ctype.lower():
            hint = "got the dashboard HTML — the API base URL is probably missing the /api/v1 prefix"
        elif not raw:
            hint = "empty response body"
        else:
            hint = "response was not JSON"
        raise RuntimeError(f"{hint} (url={url}, content-type={ctype or '?'}, body[:160]={body!r})")


def cmd_wait(argv=None):
    """the-lab wait <experiment_label> [--port N] [--timeout N] [--url URL]

    Long-poll until an experiment finishes, then print a compact JSON result
    and exit with code 0 (completed) or 1 (failed/timeout).

    Designed to be run in the background by Claude Code:

        Bash("the-lab wait 3.15 --port 9009", run_in_background=True)

    Claude Code is notified automatically when the command exits, then reads
    the printed JSON to get the final status and metrics.
    """
    import json as _json, urllib.request as _urlreq, urllib.error as _urlerr

    p = ui.Parser(prog="the-lab wait", description="Wait for an experiment; print its result as JSON.",
                  epilog="Exit codes: 0 completed · 1 failed/cancelled/error · 2 still running.")
    p.add_argument("label", help="Experiment label (e.g. '3.15') or ID")
    p.add_argument("--repo", metavar="PATH", help="Project for local API discovery")
    p.add_argument("--timeout", type=float, default=3600, help="Max seconds to wait (default 3600)")
    ui.connection_options(p)
    args = p.parse_args(sys.argv[2:] if argv is None else argv)

    api_base, _ssl_ctx = _client_api(args)

    # Build headers the same way the MCP bridge does — pick up agent ID and
    # Basic auth from environment so auth-gated servers work transparently.
    import base64 as _b64
    headers: dict[str, str] = {}
    agent_id = os.environ.get("THE_LAB_AGENT_ID", "").strip()
    if agent_id:
        headers["X-Agent-Id"] = agent_id
    _user = os.environ.get("THE_LAB_USER", "").strip()
    _pw   = os.environ.get("THE_LAB_PASSWORD", "").strip()
    if _user and _pw:
        headers["Authorization"] = "Basic " + _b64.b64encode(
            f"{_user}:{_pw}".encode()
        ).decode()

    def _get(url: str, timeout: float = 15) -> dict:
        return _api_get_json(url, headers, _ssl_ctx, timeout)

    # Resolve the experiment label → global ID via the API
    try:
        exp = _get(f"{api_base}/experiments/{args.label}")
        exp_id = exp.get("id") or args.label
    except Exception:
        exp_id = args.label  # pass label directly to /wait

    url = f"{api_base}/wait?experiment_id={exp_id}&timeout={int(args.timeout)}"
    try:
        result = _get(url, timeout=args.timeout + 30)
    except _urlerr.URLError as e:
        print(_json.dumps({"status": "error", "error": str(e)}))
        sys.exit(1)
    except Exception as e:
        print(_json.dumps({"status": "error", "error": str(e)}))
        sys.exit(1)

    exp = result.get("experiment") or {}
    status = exp.get("status") or result.get("status") or result.get("event", "unknown")
    terminal = status in ("completed", "failed", "cancelled")
    out = {
        "status": status,
        "label":  exp.get("label") or exp.get("id") or exp_id,
        # Explicit so a retry loop never has to infer terminality from prose.
        "done":   terminal,
    }
    # Null-valued keys are omitted. An always-present '"error": null' made naive
    # matchers loop forever: a retry wrapper globbing the payload for *error*
    # matched every successful result, so its wait never exited and one shell
    # per experiment accumulated for days.
    for key, value in (
        ("metrics", exp.get("metrics")),
        ("error", exp.get("error")),
        ("runtime", exp.get("runtime")),
        ("finished_at", exp.get("finished_at")),
    ):
        if value is not None:
            out[key] = value
    if status == "message":
        out["messages"] = len(result.get("messages") or [])
    print(_json.dumps(out))
    # Exit codes are the contract for retry loops — do not parse the text:
    #   0 = completed             (terminal, success)
    #   1 = failed / cancelled    (terminal, no point retrying)
    #   2 = not finished yet      (timeout or messages arrived — wait again)
    # Previously timeout also exited 1, indistinguishable from a real failure,
    # which is what pushed callers into substring-matching the JSON.
    sys.exit(0 if status == "completed" else (1 if terminal else 2))


# ---------------------------------------------------------------------------
# Raw WebSocket client (stdlib only)
#
# Just enough of RFC 6455 for `the-lab messages` to hold the server's
# agent-scoped listener socket open. Mirrors the technique in
# agent_skills/skills/lab_api_mcp.py (do not import from there — it's a
# standalone MCP bridge). Read-mostly: server→client frames are never masked;
# our few client→server frames (pong) are masked as the spec requires.
# ---------------------------------------------------------------------------

class _BufferedWebSocket:
    """Socket facade retaining bytes read with an HTTP upgrade response."""

    def __init__(self, sock, initial: bytes = b""):
        self._sock = sock
        self._initial = bytearray(initial)
        self._ws_buffer = bytearray()

    def recv(self, size: int) -> bytes:
        if self._initial:
            chunk = bytes(self._initial[:size])
            del self._initial[:size]
            return chunk
        return self._sock.recv(size)

    def __getattr__(self, name):
        return getattr(self._sock, name)


def _ws_handshake(host, port, path_qs, use_ssl, ctx, extra_headers=None):
    """Open a raw TCP (or TLS) socket and complete the WebSocket handshake.

    Returns the connected socket with the upgrade confirmed, or raises on error.
    ``extra_headers`` is a dict of additional request headers (X-Agent-Id,
    Authorization) sent during the handshake.
    """
    import base64 as _b64, hashlib as _hashlib, os as _os
    import socket as _socket, ssl as _ssl

    key = _b64.b64encode(_os.urandom(16)).decode()
    accept_expected = _b64.b64encode(
        _hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
    ).decode()

    sock = _socket.create_connection((host, port), timeout=10)
    if use_ssl:
        sctx = ctx or _ssl.create_default_context()
        sock = sctx.wrap_socket(sock, server_hostname=host)
    sock.settimeout(None)

    lines = [
        f"GET {path_qs} HTTP/1.1",
        f"Host: {host}:{port}",
        "Upgrade: websocket",
        "Connection: Upgrade",
        f"Sec-WebSocket-Key: {key}",
        "Sec-WebSocket-Version: 13",
    ]
    for k, v in (extra_headers or {}).items():
        lines.append(f"{k}: {v}")
    req = "\r\n".join(lines) + "\r\n\r\n"
    sock.sendall(req.encode())

    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            raise RuntimeError("server closed connection during WS handshake")
        buf += chunk
    raw_head, remainder = buf.split(b"\r\n\r\n", 1)
    head = raw_head.decode(errors="replace")
    if "101 Switching Protocols" not in head:
        raise RuntimeError(f"WS upgrade rejected: {head[:120]}")
    if accept_expected not in head:
        raise RuntimeError("WS handshake: Sec-WebSocket-Accept mismatch")
    # Servers may coalesce the first WS frame into the final handshake recv.
    # Preserve those bytes rather than dropping the initial message snapshot.
    return _BufferedWebSocket(sock, remainder)


def _ws_recv_frame(sock):
    """Read one WebSocket frame. Returns (opcode, payload_bytes)."""
    import struct as _struct

    # Do not remove bytes until a complete frame is available. This retains a
    # partially-read frame across a socket timeout, instead of corrupting the
    # next reconnect/read cycle.
    buffer = getattr(sock, "_ws_buffer", None)
    if buffer is None:
        buffer = bytearray()
        setattr(sock, "_ws_buffer", buffer)

    def _ensure(n):
        while len(buffer) < n:
            chunk = sock.recv(n - len(buffer))
            if not chunk:
                raise ConnectionResetError("WebSocket closed by server")
            buffer.extend(chunk)

    _ensure(2)
    opcode = buffer[0] & 0x0F
    length = buffer[1] & 0x7F
    header_len = 2
    if length == 126:
        _ensure(4)
        length = _struct.unpack("!H", bytes(buffer[2:4]))[0]
        header_len = 4
    elif length == 127:
        _ensure(10)
        length = _struct.unpack("!Q", bytes(buffer[2:10]))[0]
        header_len = 10
    _ensure(header_len + length)
    payload = bytes(buffer[header_len:header_len + length])
    del buffer[:header_len + length]
    return opcode, payload


def _ws_send_pong(sock, payload=b""):
    """Send a masked pong frame (client→server frames must be masked)."""
    import os as _os
    mask = _os.urandom(4)
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    frame = bytes([0x8A, 0x80 | len(payload)]) + mask + masked
    sock.sendall(frame)


def cmd_messages(argv=None):
    """the-lab messages [--port N] [--timeout N] [--url URL] [--once] [--no-notifications]

    PERSISTENT BACKGROUND LISTENER. Connects to the server's agent-scoped
    WebSocket (``/api/v1/messages/ws``) and stays connected, printing each
    incoming inter-agent message and notification as one NDJSON line as it
    arrives, until --timeout elapses or it's interrupted. Meant to be run in the
    background:

        Bash("the-lab messages --port 9009", run_in_background=True)

    Messages use explicit delivery acknowledgements: the server may replay an
    unacknowledged message after a disconnect, and this client deduplicates its
    stable ID before writing stdout. Reading remains a separate user action.

    Output: one JSON object per line (NDJSON). Each line is one of::

        {"messages": [...]}          # unread messages addressed to this agent
        {"notifications": [...]}     # non-message notifications (failures, ...)
        {"experiment": {...}}        # experiment lifecycle event (M3 fold-in)

    the first line is the initial snapshot of current unread + notifications.

    Flags:
      --once             restore the old behavior: print the first batch of
                         unread/notifications, then exit (for callers that rely
                         on exit-to-notify).
      --peek             show messages but leave them unread (don't mark them
                         read — delivery is tracked separately from read state;
                         neither --once nor the default marks anything read).
      --no-notifications ignore the notifications stream (messages only).
      --timeout N        max seconds to stay connected (default 300).
      --poll N           polling interval used ONLY by the HTTP fallback.
      --since ID         resume cursor: only messages with id > ID are ever
                         delivered. Defaults to the id this agent last saw
                         (remembered in a small per-agent state file — see
                         THE_LAB_STATE_DIR); pass 0 to force a full backlog
                         scan. Without a cursor, a fresh connect gets a
                         bounded recent slice (~20 messages) plus a one-line
                         {"backlog": {...}} note instead of the whole unread
                         backlog — older messages stay available via
                         `the-lab messages --peek` or GET /messages?unread=1.
      --jsonl            no-op: output is always newline-delimited JSON
                         (NDJSON), one object per line, flushed immediately —
                         this flag just documents/asserts that contract.

    If the WebSocket connect fails (older server without the endpoint, handshake
    error), falls back to the legacy HTTP polling loop so it still works. Uses
    THE_LAB_AGENT_ID, THE_LAB_USER, THE_LAB_PASSWORD from the environment.
    """
    import json as _json, time as _time
    import urllib.parse as _uparse, base64 as _b64
    import socket as _socket_mod
    _socket_timeout = getattr(_socket_mod, "timeout", TimeoutError)

    # Defensive: every write below already flushes explicitly, but force
    # line-buffering too so nothing printed through a plain print() ever
    # sits unflushed in a pipe (the original report: a background watcher
    # saw zero output for 30 minutes because of exactly this).
    try:
        getattr(sys.stdout, "reconfigure")(line_buffering=True)
    except (AttributeError, ValueError, OSError):
        pass

    p = ui.Parser(prog="the-lab messages", description="Watch messages and notifications; emit one JSON object per line.",
                  epilog="Use --once for one batch, --peek to leave messages unread. Ctrl-C stops watching.")
    p.add_argument("--repo", metavar="PATH", help="Project for local API discovery")
    p.add_argument("--timeout", type=float, default=300, help="Max seconds to stay connected (default 300)")
    p.add_argument("--poll", type=float, default=3, help="Polling interval for the HTTP fallback (default 3)")
    p.add_argument("--agent-id", default=None,
                   help="Identity to receive as (overrides THE_LAB_AGENT_ID and worktree marker).")
    ui.connection_options(p)
    p.add_argument("--peek", action="store_true",
                   help="Show the messages but leave them unread (don't mark them read).")
    p.add_argument("--once", action="store_true",
                   help="Print the first batch of unread/notifications, then exit (legacy exit-to-notify mode).")
    p.add_argument("--no-notifications", dest="notifications", action="store_false",
                   help="Ignore the notifications stream; surface inter-agent messages only.")
    p.add_argument("--since", type=int, default=None,
                   help="Resume cursor (message id): only deliver messages newer than this. "
                        "Defaults to the last id remembered for this agent; pass 0 for a full scan.")
    p.add_argument("--jsonl", action="store_true",
                   help="No-op: output is already one JSON object per line, flushed immediately.")
    args = p.parse_args(sys.argv[2:] if argv is None else argv)

    api_base, _ssl_ctx = _client_api(args)

    agent_id, _identity_source, _marker = _effective_agent_id(args.agent_id)
    _user = os.environ.get("THE_LAB_USER", "").strip()
    _pw   = os.environ.get("THE_LAB_PASSWORD", "").strip()
    _basic = ""
    if _user and _pw:
        _basic = _b64.b64encode(f"{_user}:{_pw}".encode()).decode()

    headers: dict[str, str] = {}
    if agent_id:
        headers["X-Agent-Id"] = agent_id
    if _basic:
        headers["Authorization"] = "Basic " + _basic

    # ── Try the WebSocket listener first ────────────────────────────────────
    # Derive scheme/host/port from the resolved api base.
    parsed = _uparse.urlparse(api_base)  # api_base ends in /api/v1
    use_ssl = parsed.scheme == "https"
    host = parsed.hostname or "localhost"
    port = parsed.port or (443 if use_ssl else 80)

    _emit = _print_ndjson

    # A reconnect can replay its initial snapshot.  IDs are stable server-side,
    # so retain a small rolling set for the lifetime of this invocation.
    deduper = _MessageDeduper()

    # Resume cursor: explicit --since, else the last id remembered for this
    # agent (see _cursor_state_path). Advances as frames arrive; persisted
    # (unless --peek) so the NEXT invocation also skips the backlog.
    cursor: int | None = args.since if args.since is not None else _load_cursor(agent_id)

    def _advance_cursor(messages) -> None:
        nonlocal cursor
        ids = [mid for m in messages if isinstance(m, dict) and isinstance(mid := m.get("id"), int)]
        if not ids:
            return
        cursor = max([cursor or 0, *ids])
        if not args.peek:
            _save_cursor(agent_id, cursor)

    def _status(message: str) -> None:
        print(f"the-lab messages: {message}", file=sys.stderr, flush=True)

    def _ack_delivered(messages) -> None:
        """Acknowledge printed (or replay-deduplicated) messages, best effort."""
        if args.peek or not agent_id:
            return
        import urllib.request as _urlreq
        for message in messages:
            if not isinstance(message, dict) or "id" not in message:
                continue
            try:
                req = _urlreq.Request(f"{api_base}/messages/{message['id']}/delivered",
                                      data=b"", method="POST", headers=headers)
                with _urlreq.urlopen(req, timeout=10, context=_ssl_ctx) as response:
                    response.read()
            except Exception:
                # It remains eligible for replay; stable ID dedup prevents a
                # repeated stdout record and this retries the acknowledgement.
                pass

    def _run_ws() -> bool:
        """Connect and stream. Returns True on success (do not fall back),
        False if the connection could not be established (fall back to poll)."""
        nonlocal cursor
        # Credentials belong only in the handshake header, never in URLs.
        hs_headers = dict(headers)

        def _path_qs() -> str:
            # Rebuilt on every (re)connect attempt so a cursor learned from an
            # earlier frame is carried into the next handshake's ?since=.
            qs: dict[str, str | int] = {}
            if agent_id:
                qs["agent_id"] = agent_id
            if not args.peek:
                qs["ack"] = "1"
            if args.peek:
                qs["peek"] = "1"
            if cursor is not None:
                qs["since"] = cursor
            # Preserve any reverse-proxy API prefix selected by --url/env,
            # rather than silently reconnecting to a different root-level
            # endpoint.
            path_qs = parsed.path.rstrip("/") + "/messages/ws"
            if qs:
                path_qs += "?" + _uparse.urlencode(qs)
            return path_qs

        deadline = _time.monotonic() + args.timeout
        connected_once = False
        attempts = 0
        while _time.monotonic() < deadline:
            sock = None
            try:
                sock = _ws_handshake(host, port, _path_qs(), use_ssl, _ssl_ctx, hs_headers)
                connected_once = True
                attempts = 0
                _status("WebSocket connected")
            except Exception as exc:
                if not connected_once:
                    return False  # no WS support / cannot establish → poll fallback
                attempts += 1
                delay = min(5.0, 0.25 * (2 ** min(attempts, 4)))
                _status(f"WebSocket reconnect failed; retrying in {delay:g}s")
                _time.sleep(min(delay, max(0, deadline - _time.monotonic())))
                continue
            try:
                fragmented: list[bytes] = []
                disconnected = False
                while True:
                    remaining = deadline - _time.monotonic()
                    if remaining <= 0:
                        return True
                    sock.settimeout(min(5.0, max(0.1, remaining)))
                    try:
                        opcode, payload = _ws_recv_frame(sock)
                    except (TimeoutError, _socket_timeout):
                        continue
                    except (ConnectionResetError, OSError):
                        disconnected = True
                        break

                    if opcode == 0x9:      # ping
                        _ws_send_pong(sock, payload)
                        _status("WebSocket heartbeat received")
                        continue
                    if opcode == 0x8:      # close
                        disconnected = True
                        break
                    if opcode in (0x1, 0x2):
                        fragmented = [payload]
                    elif opcode == 0x0:
                        fragmented.append(payload)
                    else:
                        continue

                    try:
                        event = _json.loads(b"".join(fragmented).decode())
                    except (ValueError, UnicodeDecodeError):
                        continue

                    etype = event.get("type")
                    if etype == "ping":
                        _status("WebSocket heartbeat received")
                        continue

                    # init frame: emit the initial snapshot (messages + notifications).
                    if etype == "init":
                        received = event.get("messages") or []
                        msgs = deduper.fresh(received)
                        notifs = event.get("notifications") or []
                        backlog = event.get("backlog")
                        if msgs:
                            _emit({"messages": msgs})
                        if notifs and args.notifications:
                            _emit({"notifications": notifs})
                        if backlog:
                            _emit({"backlog": backlog})
                        _ack_delivered(received)
                        if isinstance(event.get("cursor"), int):
                            cursor = max(cursor or 0, event["cursor"])
                            if not args.peek:
                                _save_cursor(agent_id, cursor)
                        _advance_cursor(received)
                        if args.once:
                            # Legacy exit-to-notify: emit combined batch and stop.
                            if not (msgs or (notifs and args.notifications)):
                                _emit({"messages": [], "notifications": []})
                            return True
                        continue

                    if etype == "message":
                        received = event.get("messages") or []
                        msgs = deduper.fresh(received)
                        if msgs:
                            _emit({"messages": msgs})
                        _ack_delivered(received)
                        _advance_cursor(received)
                        continue

                    if etype == "notifications":
                        if args.notifications:
                            notifs = event.get("notifications") or []
                            if notifs:
                                _emit({"notifications": notifs})
                        continue

                    # M3 fold-in: experiment lifecycle frames. Emit the payload
                    # (minus the frame envelope) as its own NDJSON line. These are a
                    # distinct stream, so --no-notifications does not suppress them.
                    if etype == "experiment":
                        _emit({"experiment": {
                        k: v for k, v in event.items() if k != "type"
                        }})
                        continue

                    # Unknown frame type — ignore it (forward-compat, don't choke).
                    continue
                if disconnected:
                    attempts += 1
                    delay = min(5.0, 0.25 * (2 ** min(attempts, 4)))
                    _status(f"WebSocket disconnected; reconnecting in {delay:g}s")
                    _time.sleep(min(delay, max(0, deadline - _time.monotonic())))
            finally:
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
        return True

    try:
        if _run_ws():
            sys.exit(0)
    except KeyboardInterrupt:
        sys.exit(0)
    except Exception:
        pass  # fall through to the HTTP polling fallback

    # ── HTTP polling fallback (older server / no WS endpoint) ────────────────
    _cmd_messages_poll(args, api_base, _ssl_ctx, agent_id, headers, deduper=deduper)


def _cmd_messages_poll(args, api_base, _ssl_ctx, agent_id, headers, *, deduper=None):
    """HTTP fallback: fetch undelivered messages, print, then acknowledge.

    Delivery is deliberately distinct from read state, matching the WebSocket
    client and preventing a failed print/read from silently consuming content.
    Uses the same ``since`` resume cursor as the WebSocket path (remembered
    per agent — see ``_cursor_state_path``) so a long-lived or
    frequently-restarted poller doesn't re-drain its whole historical
    backlog a page at a time; a fresh (cursorless) first fetch instead gets
    a one-line ``{"backlog": {...}}`` note when more unread exist.
    """
    import json as _json, time as _time
    import urllib.request as _urlreq

    deduper = deduper or _MessageDeduper()

    def _get(url: str) -> dict:
        return _api_get_json(url, headers, _ssl_ctx)

    def _ack_delivered(ids: list) -> None:
        if args.peek or not agent_id:
            return
        for mid in ids:
            try:
                req = _urlreq.Request(f"{api_base}/messages/{mid}/delivered",
                                      data=b"", method="POST", headers=headers)
                with _urlreq.urlopen(req, timeout=10, context=_ssl_ctx) as r:
                    r.read()
            except Exception:
                pass

    cursor = getattr(args, "since", None)
    if cursor is None and agent_id:
        cursor = _load_cursor(agent_id)

    def _advance_cursor(ids: list) -> None:
        nonlocal cursor
        if not ids:
            return
        cursor = max([cursor or 0, *ids])
        if agent_id and not args.peek:
            _save_cursor(agent_id, cursor)

    first_fetch = True
    deadline = _time.monotonic() + args.timeout
    while True:
        try:
            # Delivery and read state are separate. Fetch undelivered messages
            # without mutation, print them, then acknowledge delivery only.
            qs = "limit=50&for_me=1&undelivered=1&peek=1" if agent_id else "limit=50"
            if agent_id and cursor is not None:
                qs += f"&since={cursor}"
            data = _get(f"{api_base}/messages?{qs}")
            msgs = data.get("messages", [])
            if agent_id:
                unread = msgs
                total = data.get("total", len(msgs))
                if first_fetch and cursor is None and total > len(msgs):
                    _print_ndjson({"backlog": {
                        "older_unread": total - len(msgs),
                        "hint": "GET /api/v1/messages?unread=1&peek=1&offset="
                                f"{len(msgs)} to review the rest without consuming them.",
                    }})
            else:
                unread = [m for m in msgs if not m.get("read_by")]
            first_fetch = False

            notifs: list[dict] = []
            if args.notifications:
                try:
                    ndata = _get(f"{api_base}/notifications")
                    notifs = ndata.get("notifications", []) or []
                except Exception:
                    notifs = []

            fresh = deduper.fresh(unread)
            if fresh or notifs:
                # stdout is an NDJSON transport: make the record visible to a
                # supervising process before acknowledging delivery.  Ack all
                # received rows, including replay-deduplicated ones, so a lost
                # prior ACK cannot keep a message pending forever.
                _print_ndjson({"messages": fresh, "notifications": notifs})
                if args.once:
                    ids = [m["id"] for m in unread if isinstance(m, dict) and "id" in m]
                    _ack_delivered(ids)
                    _advance_cursor(ids)
                    sys.exit(0)
            # A replay may have been deduplicated above, but it was previously
            # flushed; retry its ACK without writing a duplicate stdout line.
            if unread:
                ids = [m["id"] for m in unread if isinstance(m, dict) and "id" in m]
                _ack_delivered(ids)
                _advance_cursor(ids)
        except Exception as e:
            # Polling is the resilience path; a transient outage should not
            # turn a background listener into a dead process.  Keep stdout
            # JSON-only and leave diagnostics on stderr.
            print(f"the-lab messages: polling error; retrying: {e}", file=sys.stderr, flush=True)

        if _time.monotonic() >= deadline:
            if args.once:
                _print_ndjson({"messages": [], "notifications": []})
            sys.exit(0)

        _time.sleep(min(args.poll, max(0, deadline - _time.monotonic())))


# ---------------------------------------------------------------------------
# fetch-dashboard subcommand
# ---------------------------------------------------------------------------

# Override for forks: THE_LAB_RELEASE_REPO=owner/name
_RELEASE_REPO = os.environ.get("THE_LAB_RELEASE_REPO", "LambdaLabsML/the_lab.api")
_DASHBOARD_ASSET = "dashboard-static.tar.gz"


def _github_request(url: str, accept: str):
    """Open a GitHub API/asset URL, using a token when one is in the environment
    (required for private repos)."""
    import urllib.request as _req

    headers = {"Accept": accept, "User-Agent": "the-lab-cli"}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return _req.urlopen(_req.Request(url, headers=headers), timeout=60)


def _safe_extract(tar, dest: Path) -> None:
    """Extract a tar archive, rejecting members that would escape *dest*.

    tarfile's ``filter="data"`` only exists on newer Pythons, so validate by
    hand: no absolute paths, no ``..`` traversal, no links.
    """
    dest = dest.resolve()
    for member in tar.getmembers():
        if member.issym() or member.islnk():
            raise ValueError(f"refusing to extract link member: {member.name}")
        target = (dest / member.name).resolve()
        if target != dest and dest not in target.parents:
            raise ValueError(f"refusing to extract outside destination: {member.name}")
    tar.extractall(dest)


def dashboard_installed() -> bool:
    """True when a compiled dashboard is present in this installation."""
    return (Path(__file__).parent / "static" / "index.html").exists()


def _fetch_release(repo: str, tag: str | None) -> tuple[dict | None, str]:
    """Look up a release. Returns (release, error_message)."""
    import json as _json
    import urllib.error as _urlerr

    api = (f"https://api.github.com/repos/{repo}/releases/tags/{tag}" if tag else
           f"https://api.github.com/repos/{repo}/releases/latest")
    try:
        with _github_request(api, "application/vnd.github+json") as resp:
            return _json.loads(resp.read().decode()), ""
    except _urlerr.HTTPError as e:
        hint = ""
        if e.code == 404:
            hint = (f"no release '{tag or 'latest'}' in {repo}"
                    " (private repo? export GITHUB_TOKEN)")
        elif e.code in (401, 403):
            hint = "authentication failed or rate-limited (export GITHUB_TOKEN)"
        return None, f"{e.code} {e.reason}{f' — {hint}' if hint else ''}"
    except Exception as e:
        return None, f"could not reach GitHub: {e}"


def _install_dashboard_from_release(release: dict) -> tuple[bool, str]:
    """Download the dashboard asset from *release* and swap it into the package.

    Returns (ok, message). Never raises — callers decide how loud to be.
    """
    import io
    import shutil as _shutil
    import tarfile
    import tempfile

    asset = next((a for a in release.get("assets", [])
                  if a.get("name") == _DASHBOARD_ASSET), None)
    if asset is None:
        names = ", ".join(a.get("name", "?") for a in release.get("assets", [])) or "none"
        return False, (f"release {release.get('tag_name')} has no {_DASHBOARD_ASSET} "
                       f"(assets: {names})")

    # Private-repo downloads need the API asset URL + octet-stream, which also
    # works for public repos, so use it unconditionally.
    try:
        with _github_request(asset["url"], "application/octet-stream") as resp:
            blob = resp.read()
    except Exception as e:
        return False, f"download failed: {e}"

    pkg_dir = Path(__file__).parent
    static_dir = pkg_dir / "static"

    # Extract to a temp dir first, then swap — a failure part-way through must
    # not leave a half-written dashboard behind.
    try:
        with tempfile.TemporaryDirectory(dir=str(pkg_dir)) as tmp:
            tmp_path = Path(tmp)
            try:
                with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
                    _safe_extract(tar, tmp_path)
            except Exception as e:
                return False, f"could not unpack {_DASHBOARD_ASSET}: {e}"

            new_static = tmp_path / "static"
            if not (new_static / "index.html").exists():
                return False, "archive has no static/index.html — wrong asset?"

            backup = pkg_dir / "static.previous"
            try:
                _shutil.rmtree(backup, ignore_errors=True)  # stale backup from a prior run
                if static_dir.exists():
                    static_dir.rename(backup)
                new_static.rename(static_dir)
            except PermissionError:
                return False, f"no write permission for {pkg_dir}"
            finally:
                _shutil.rmtree(backup, ignore_errors=True)
    except OSError as e:
        return False, f"could not write to {pkg_dir}: {e}"

    files = sum(1 for p in static_dir.rglob("*") if p.is_file())
    return True, f"{files} files from {release.get('tag_name')}"


def cmd_fetch_dashboard(argv: list[str]) -> None:
    """Download the prebuilt dashboard from a GitHub release.

    Installing from git (``pipx install git+…``) yields a package with no
    dashboard, because the_lab/static/ is build output and gitignored. Rather
    than requiring Node.js to fix that, pull the compiled bundle that CI
    attached to a release.
    """
    parser = ui.Parser(
        prog="the-lab fetch-dashboard",
        description="Download the prebuilt dashboard from a GitHub release into "
                    "this installation (no Node.js required).",
        epilog="Default is the latest tagged release. Pair '--tag main' with an "
               "install from the main branch: the rolling 'main' prerelease "
               "always carries a dashboard built from main's HEAD.",
    )
    parser.add_argument("--tag", default=None,
                        help="Release tag to fetch, e.g. v0.1.1, or 'main' for the "
                             "rolling build of the main branch (default: latest "
                             "tagged release, which excludes prereleases)")
    repo_option = parser.add_argument("--github-repo", "--repo", dest="repo", default=_RELEASE_REPO,
                        help=f"GitHub source (default: {_RELEASE_REPO})")
    setattr(repo_option, "hidden_aliases", {"--repo"})
    args = parser.parse_args(argv)

    print(f"\n{_bold('The Lab')} -- fetch dashboard\n")
    print(f"  {_dim('repo:')}    {args.repo}")
    print(f"  {_dim('release:')} {args.tag or 'latest'}")

    release, error = _fetch_release(args.repo, args.tag)
    if release is None:
        print(f"\n  {_yellow('!')} Could not read the release ({error}).")
        print(f"    {_dim('For a private repo:')}")
        print(f"    {_dim('  GITHUB_TOKEN=$(gh auth token) the-lab fetch-dashboard')}")
        sys.exit(1)

    ok, message = False, ""
    with _Spinner(f"Downloading dashboard from {release.get('tag_name')}..."):
        ok, message = _install_dashboard_from_release(release)

    if not ok:
        print(f"  {_yellow('!')} {message}")
        sys.exit(1)

    static_dir = Path(__file__).parent / "static"
    print(f"  {_green(chr(10003))} Installed dashboard to {static_dir} ({message})")
    print(f"\n  {_dim('Restart the server to pick it up:')} {_green('the-lab .')}\n")


def cmd_whoami(argv=None):
    """Show the identity this CLI will attach to agent-scoped API calls."""
    import base64 as _b64, json as _json

    p = ui.Parser(prog="the-lab whoami", description="Inspect your API identity; print JSON (also works offline).")
    p.add_argument("--repo", metavar="PATH", help="Project for local API discovery")
    ui.connection_options(p)
    p.add_argument("--agent-id", default=None,
                   help="Identity to inspect (overrides environment and worktree marker).")
    args = p.parse_args(sys.argv[2:] if argv is None else argv)
    endpoint, ctx = _client_api(args)
    agent_id, source, marker = _effective_agent_id(args.agent_id)
    headers: dict[str, str] = {}
    if agent_id:
        headers["X-Agent-Id"] = agent_id
    user = os.environ.get("THE_LAB_USER", "").strip()
    password = os.environ.get("THE_LAB_PASSWORD", "").strip()
    if user and password:
        headers["Authorization"] = "Basic " + _b64.b64encode(
            f"{user}:{password}".encode()
        ).decode()

    registry = None
    if agent_id:
        try:
            agents = _api_get_json(f"{endpoint}/agents", headers, ctx)
            entry = next((item for item in agents if item.get("agent_id") == agent_id), None)
            if entry:
                registry = {key: entry[key] for key in ("role", "current_idea", "current_branch") if key in entry}
        except Exception:
            # whoami remains useful offline; never print headers or credentials.
            pass
    print(_json.dumps({
        "endpoint": endpoint,
        "effective_agent_id": agent_id or None,
        "identity_source": source,
        "local_marker": marker or None,
        "registry": registry,
    }))


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "help":
        argv = argv[1:] + ["--help"]
    from . import cli_prompts
    from . import launch_config
    # Handle subcommands before argparse (server mode)
    if argv and argv[0] in {"agent", "agents"}:
        from .agent_cli import main as agent_main
        agent_main((["list"] if argv[0] == "agents" else []) + argv[1:], prog="the-lab agent")
        return
    if argv and argv[0] in {"config", "settings"}:
        from .launch_ui import config_command
        try:
            config_command(argv[1:], launch_config.project_root(Path.cwd()))
        except launch_config.LaunchConfigError as error:
            print(f"Invalid launch settings: {error}", file=sys.stderr)
            raise SystemExit(2)
        return
    if argv and argv[0] == "fetch-dashboard":
        cmd_fetch_dashboard(argv[1:])
        return
    if argv and argv[0] == "init":
        init_parser = ui.Parser(prog="the-lab init", usage="%(prog)s [OPTIONS] [PATH]", description="Set up a Lab project; preserve existing prompts.")
        init_parser.add_argument("repo", nargs="?", metavar="PATH", help="Project directory (default: current directory)")
        init_parser.add_argument("--repo", dest="repo_option", metavar="PATH", help="Project directory (same as positional PATH)")
        init_parser.add_argument("--yes", action="store_true", help="Create standard files using recommended defaults")
        init_parser.add_argument("--no-input", action="store_true", help="Never prompt; requires --yes")
        init_parser.add_argument("--advanced", action="store_true", help="Also configure project-local MCP integration files")
        init_parser.add_argument("--assist", action="store_true", help="Ask a chosen agent to configure execution resources and the project prompt")
        setup = init_parser.parse_args(argv[1:])
        cmd_init(ui.resolve_repo(init_parser, setup.repo, setup.repo_option), no_input=setup.no_input, yes=setup.yes, advanced=setup.advanced, assist=setup.assist)
        return

    if argv and argv[0] == "wait":
        cmd_wait(argv[1:])
        return

    if argv and argv[0] == "messages":
        cmd_messages(argv[1:])
        return

    if argv and argv[0] == "whoami":
        cmd_whoami(argv[1:])
        return

    direct_serve = bool(argv and argv[0] == "serve")
    if direct_serve:
        argv = argv[1:]

    commands = ("The Lab · experiments, agents and conversations\n\n"
        "Project:\n  init              Set up a project\n  config            View or edit launch defaults\n\n"
        "Run:\n  serve             Start the server\n  agent             Launch or resume an agent\n  agent list        Browse agent sessions\n  agent roles       List project prompt roles\n\n"
        "Follow:\n  messages          Watch messages and notifications (JSONL)\n  wait LABEL        Wait for an experiment (JSON)\n  whoami            Inspect API identity (JSON)\n\n"
        "Maintain:\n  fetch-dashboard   Install the dashboard from a release")
    parser = ui.Parser(prog="the-lab serve" if direct_serve else "the-lab",
        usage="%(prog)s [OPTIONS] [PATH]" if direct_serve else "%(prog)s [COMMAND] [OPTIONS]",
        description="Start the Lab server using flags and saved defaults." if direct_serve else commands,
        epilog=("Examples:\n  the-lab serve --port 9009 --https\n  the-lab serve --repo /path/to/project\n  the-lab serve --dry-run" if direct_serve else
            "No command opens the project launcher.\nUse 'the-lab COMMAND --help' for options.\n\nExamples:\n  the-lab init\n  the-lab agent new --provider codex\n  the-lab agent resume calm_owl\n\nExisting 'the-lab PATH --port …' syntax still works; see 'the-lab serve --help'."))
    server = parser.add_argument_group("Server")
    def server_help(text):
        return text if direct_serve else argparse.SUPPRESS
    parser.add_argument(
        "repo",
        nargs="?",
        default=None,
        metavar="PATH", help="Project directory (default: current directory)" if direct_serve else argparse.SUPPRESS,
    )
    parser.add_argument("--repo", dest="repo_option", metavar="PATH", help="Lab project (default: current directory)")
    # Loopback by default: this server runs agent-submitted shell scripts, moves
    # git branches and (with a Slurm resource) SSHes to a cluster. Binding it to
    # every interface out of the box meant an unauthenticated box on a shared or
    # cloud-reachable network exposed all of that. Widening is now explicit.
    server.add_argument("--host", metavar="HOST", help=server_help("Listen address (default: 127.0.0.1); public binds require auth"))
    server.add_argument("--insecure-public", action="store_true", help=server_help("Deprecated compatibility flag. Use --demo for a public overview"))
    server.add_argument("--no-auth", action="store_true", help=server_help("Disable auth instead of restoring saved credentials"))
    server.add_argument("--port", type=ui.port_number, metavar="PORT", help=server_help("Listen port (saved setting or 8000)"))
    server.add_argument("--dev", action=argparse.BooleanOptionalAction, default=None, help=server_help("Reload backend and dashboard on changes"))
    server.add_argument("--demo", action="store_true", help=server_help("Serve a public read-only overview of experiment counts and selected numeric metrics"))
    server.add_argument("--https", action=argparse.BooleanOptionalAction, default=None, help=server_help("Enable HTTPS with a self-signed certificate"))
    server.add_argument("--tls-cert", metavar="PATH", help=server_help("PEM certificate chain for the public hostname (enables HTTPS)"))
    server.add_argument("--tls-key", metavar="PATH", help=server_help("PEM private key paired with --tls-cert"))
    server.add_argument("--https-only", action="store_true", help=server_help("Redirect HTTP to HTTPS behind a trusted TLS reverse proxy"))
    server.add_argument("--hsts", action=argparse.BooleanOptionalAction, default=None, help=server_help("Send HSTS over HTTPS (default: on with --tls-cert)"))
    server.add_argument(
        "--serve-git",
        action=argparse.BooleanOptionalAction, default=None,
        help=server_help("Enable authenticated, read-only git clone/fetch"),
    )
    server.add_argument(
        "--http-redirect-port",
        type=int,
        default=None,
        metavar="PORT",
        help=server_help("HTTP → HTTPS redirect port (default: port+1; 0 disables)"),
    )
    server.add_argument(
        "--perf",
        nargs="?",
        const="",
        default=None,
        metavar="PATH",
        help=server_help("Record API timings as CSV (default: .the_lab/api_perf.csv)"),
    )
    ui.interaction_options(parser, dry_run="Print resolved settings as JSON; do not start the server")
    parser.add_argument("--verbose", action="store_true", help="Show server connection details and HTTP access logs")
    args = parser.parse_args(argv)
    args.repo = ui.resolve_repo(parser, args.repo, args.repo_option)
    if args.interactive and args.no_input:
        parser.error("--interactive and --no-input cannot be combined")

    repo_path = launch_config.project_root(Path(args.repo) if args.repo else Path.cwd())
    from dotenv import load_dotenv
    load_dotenv(repo_path / ".env")
    load_dotenv(Path(__file__).parent.parent / ".env")
    args.demo = args.demo or os.environ.get("THE_LAB_DEMO", "").strip().lower() in {"1", "true", "yes"}
    try:
        launch_config.apply(args, "server", repo_path)
        if bool(args.tls_cert) != bool(args.tls_key):
            parser.error("--tls-cert and --tls-key must be provided together")
        if args.tls_cert:
            if "--no-https" in argv:
                parser.error("--no-https cannot be combined with --tls-cert")
            args.https = True
        if args.dry_run:
            import json
            print(json.dumps({"repo":str(repo_path), "host":args.host, "port":args.port,
                "https":args.https, "serve_git":args.serve_git, "dev":args.dev,
                "initialized":launch_config.initialized(repo_path), "sources":args._launch_sources}, indent=2))
            return
        if not args.demo and cli_prompts.interactive(args.no_input) and ((not argv and not direct_serve) or args.interactive):
            from .launch_ui import server_start
            if not server_start(args, repo_path):
                return
        elif not args.demo and not argv and not direct_serve:
            parser.error("The no-argument launcher needs a terminal. Use 'the-lab serve --no-input' with saved settings to start from a script.")
    except launch_config.LaunchConfigError as error:
        parser.error(str(error))
    if not (repo_path / ".git").exists():
        print(f"Error: {repo_path} is not a git repository", file=sys.stderr)
        sys.exit(1)

    os.environ["THE_LAB_REPO"] = str(repo_path)
    if args.no_auth:
        os.environ.pop("THE_LAB_USER", None)
        os.environ.pop("THE_LAB_PASSWORD", None)
    else:
        from .local_credentials import load_local_credentials
        local_api = f"{'https' if args.https else 'http'}://localhost:{args.port}/api/v1"
        load_local_credentials(repo_path, local_api, explicit_url=True, for_server=True)
    if args.dev and (args.demo or not _is_loopback_host(args.host)):
        parser.error("Development servers require a private loopback address and normal mode")
    if args.demo and (args.serve_git or args.perf is not None):
        parser.error("Git serving and performance recording are unavailable in demo mode")
    if args.demo and args.https and not args.tls_cert:
        parser.error("For a read-only HTTPS demo, provide --tls-cert and --tls-key or terminate TLS at a reverse proxy")
    if args.demo:
        os.environ["THE_LAB_DEMO"] = "1"

    # Announce auth status so operators know whether the UI is open.
    _auth_user = os.environ.get("THE_LAB_USER", "").strip()
    _auth_pass = os.environ.get("THE_LAB_PASSWORD", "").strip()
    _auth_on = bool(_auth_user and _auth_pass)

    if args.serve_git and not _auth_on:
        print(
            "[git] refusing to serve the repository without THE_LAB_USER and "
            "THE_LAB_PASSWORD",
            file=sys.stderr,
        )
        sys.exit(2)
    if args.serve_git:
        os.environ["THE_LAB_SERVE_GIT"] = "1"

    if bool(_auth_user) != bool(_auth_pass):
        parser.error("Set both THE_LAB_USER and THE_LAB_PASSWORD to configure authentication")
    if not _is_loopback_host(args.host) and not _auth_on and not args.demo:
        parser.error("A public operator server requires a login. Set credentials with the-lab config "
                     "or use --demo for the public read-only view.")

    if args.perf is not None:
        perf_path = Path(args.perf).resolve() if args.perf else (repo_path / ".the_lab" / "api_perf.csv")
        perf_path.parent.mkdir(parents=True, exist_ok=True)
        os.environ["THE_LAB_PERF_LOG"] = str(perf_path)

    if not _is_loopback_host(args.host) and not args.tls_cert:
        parser.error("Public binds require --tls-cert and --tls-key for a trusted public hostname. "
                     "Alternatively bind to loopback behind a trusted HTTPS reverse proxy.")
    if args.https_only:
        os.environ["THE_LAB_HTTPS_ONLY"] = "1"
    if args.hsts is not None or args.tls_cert:
        if args.hsts is not False:
            os.environ["THE_LAB_HSTS"] = "1"
        else:
            os.environ.pop("THE_LAB_HSTS", None)

    ssl_kwargs: _TLSOptions = {}
    redirect_url = None
    if args.https:
        if args.tls_cert:
            import ssl
            cert_file = str(Path(args.tls_cert).expanduser().resolve())
            key_file = str(Path(args.tls_key).expanduser().resolve())
            try:
                ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cert_file, key_file)
            except (OSError, ssl.SSLError) as error:
                parser.error(f"Cannot load TLS certificate and key: {error}")
        else:
            cert_file, key_file = _ensure_self_signed_cert(repo_path)
        ssl_kwargs = {"ssl_certfile": cert_file, "ssl_keyfile": key_file}
        scheme = "https"
        # Plain-HTTP → HTTPS redirect on a sibling port (default: <port>+1).
        redirect_port = args.http_redirect_port if args.http_redirect_port is not None else args.port + 1
        if not 0 <= redirect_port <= 65535:
            parser.error("HTTP redirect port must be between 0 and 65535")
        if redirect_port and redirect_port != args.port:
            if _start_http_redirect(args.host, redirect_port, args.port):
                redirect_url = f"http://{args.host}:{redirect_port}"
    else:
        scheme = "http"

    if not args.demo:  # demo never writes into the inspected repo
        from .local_credentials import save_local_credentials
        save_local_credentials(repo_path, scheme=scheme, port=args.port)
        save_runtime_info(
            repo_path,
            {
                "api_scheme": scheme,
                "api_host": args.host,
                "api_port": args.port,
            },
        )

    display_host = 'localhost' if args.host in {'0.0.0.0', '::', '127.0.0.1'} else args.host
    if ':' in display_host:
        display_host = f'[{display_host}]'
    dashboard_url = f"{scheme}://{display_host}:{args.port}"
    rows = [("Dashboard", dashboard_url), ("Project", str(repo_path)),
            ("Mode", 'read-only demo' if args.demo else 'development' if args.dev else 'normal'),
            ("Auth", f'enabled · {_auth_user}' if _auth_on else 'off')]
    if redirect_url:
        rows.append(("Redirect", f"{redirect_url} → HTTPS"))
    if args.serve_git:
        rows.append(("Git", f"{dashboard_url}/git/repository.git"))
    if args.perf is not None:
        rows.append(("API timings", str(perf_path)))
    if args.verbose:
        rows.append(("Listen", f"{args.host}:{args.port}"))
    ui.summary(f"Starting server · {repo_path.name}", rows)

    # Auto-build dashboard if sources changed
    dashboard_dir = None if args.demo else _find_dashboard_dir()
    if dashboard_dir:
        _build_dashboard(dashboard_dir)

    _apply_log_filters()

    if args.dev:
        import asyncio
        import uvicorn
        from .dev_proxy import DevProxy

        watch_dir = Path(__file__).parent
        proxy = DevProxy(
            repo_dir=str(repo_path),
            host=args.host,
            port=args.port,
            watch_dir=watch_dir,
        )

        # Start Vite dev server alongside the backend if dashboard/ exists
        vite_proc = None
        if dashboard_dir:
            vite_proc = _start_vite(dashboard_dir, proxy.internal_port)

        async def run_dev():
            await proxy.run()
            config = uvicorn.Config(
                proxy.asgi_app(),
                host=args.host,
                port=args.port,
                log_level="info" if args.verbose else "warning",
                access_log=args.verbose, use_colors=ui.color_enabled(sys.stderr),
                **ssl_kwargs,
            )
            server = uvicorn.Server(config)
            await server.serve()

        try:
            asyncio.run(run_dev())
        finally:
            if vite_proc and vite_proc.poll() is None:
                vite_proc.terminate()
                vite_proc.wait(timeout=5)
    else:
        import uvicorn
        uvicorn.run("the_lab.app:app", host=args.host, port=args.port,
                    log_level="info" if args.verbose else "warning",
                    access_log=args.verbose, use_colors=ui.color_enabled(sys.stderr), **ssl_kwargs)


if __name__ == "__main__":
    main()
