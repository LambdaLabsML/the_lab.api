"""Guided launch flows; choices resolve settings before any process is started."""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

from . import cli_prompts as prompts
from . import launch_config as settings
from . import cli_output as ui
from .sandbox import load_sandbox_config


def sandbox_enabled(args, repo):
    if args.sandbox != "auto":
        return args.sandbox == "on"
    path = repo / ".the_lab" / "sandbox" / "config.json"
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict) or not isinstance(data.get("enabled", False), bool):
            raise ValueError()
        return data.get("enabled", False)
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        raise settings.LaunchConfigError(f"Cannot read the sandbox enabled setting in {path}") from None


def _set(args, key, value):
    if args._launch_sources.get(key) != "flag":
        setattr(args, key, value)
        args._launch_sources[key] = "choice"


def _provider(args, repo):
    installed = [name for name in ("claude", "codex") if shutil.which(name)]
    if not installed:
        raise settings.LaunchConfigError("Neither claude nor codex was found in PATH. Install an agent CLI before launching.")
    selected = prompts.choose("Agent", [(name.title(), name) for name in installed] + [("Back", prompts.BACK)],
                              default=args.agent if args.agent in installed else installed[0]) if len(installed) > 1 else installed[0]
    if selected == prompts.BACK:
        return False
    if selected != args.agent and args._launch_sources.get("model") != "flag":
        config = settings.user_defaults() if getattr(args, "_global_defaults", False) else settings.merged(repo)
        args.model = config.get("agent", {}).get("models", {}).get(selected)
    _set(args, "agent", selected)
    return True


def _roles(repo):
    from .prompts import list_roles
    return [row["role"] for row in list_roles(repo)]


def _edit_agent(args, repo):
    fields = {"agent": "Agent provider", "role": "Role", "model": "Model", "sandbox": "Sandbox",
              "mode": "Single session or loop", "duration": "Loop interval", "no_isolated": "Git worktree isolation",
              "no_skip_permissions": "Approval policy", "url": "Lab connection"}
    changed = False
    while True:
        editable = [(label, key) for key, label in fields.items() if args._launch_sources.get(key) != "flag"]
        field = prompts.choose("Change launch settings", editable + [("Done", prompts.BACK)], default=prompts.BACK)
        if field == prompts.BACK:
            return changed
        changed = True
        if field == "agent":
            _provider(args, repo)
        elif field == "role":
            roles = _roles(repo)
            if roles:
                value = prompts.choose("Role", [(role, role) for role in roles], default=args.role if args.role in roles else roles[0])
                _set(args, field, value)
        elif field == "model":
            model = prompts.choose("Model", [("Use agent CLI default", "default"), ("Set a model name", "custom")], default="custom" if args.model else "default")
            value = (prompts.text("Model name", default=args.model or "") or None) if model == "custom" else None
            _set(args, field, value)
        elif field == "sandbox":
            _set(args, field, prompts.choose("Sandbox", [("Use project setting", "auto"), ("On", "on"), ("Off", "off")], default=args.sandbox))
        elif field == "mode":
            _set(args, field, prompts.choose("Run mode", [("Single session", "single"), ("Continuous loop", "loop")], default=args.mode))
        elif field == "duration":
            value = prompts.text("Loop interval", default=args.duration, validate=lambda value: settings.validate({"agent":{"duration":value}}))
            _set(args, field, value)
        elif field == "no_isolated":
            _set(args, field, not prompts.confirm("Use an isolated git worktree?", default=not args.no_isolated))
        elif field == "no_skip_permissions":
            _set(args, field, prompts.choose("Provider approvals", [("Automatic", False), ("Ask before running commands", True)], default=args.no_skip_permissions))
        elif field == "url":
            value = prompts.text("Lab API URL", default=settings.api_base(args, repo), validate=lambda value: settings.validate({"connection":{"url":value}}))
            _set(args, field, value)


def save_agent(args, repo):
    agent = {"provider": args.agent, "sandbox": args.sandbox, "mode": args.mode,
             "duration": args.duration, "isolated": not args.no_isolated,
             "permissions": "ask" if args.no_skip_permissions else "automatic"}
    if args.role:
        agent["role"] = args.role
    agent["models"] = {args.agent: args.model}
    changes = {"agent": agent}
    if args.url:
        changes["connection"] = {"url": args.url}
    return settings.save(repo, changes)


def _summary(args, repo):
    sandbox = "on" if sandbox_enabled(args, repo) else "off"
    source = "project setting" if args.sandbox == "auto" else args._launch_sources.get("sandbox", "flag")
    ui.summary(f"Launch preview · {repo.name}", [
        ("Agent", f"{args.agent.title()} · {args.model or 'provider default'} · {args.role or 'default'}"),
        ("Lab", settings.api_base(args, repo)),
        ("Session", f"loop · every {args.duration}" if args.mode == 'loop' else 'single'),
        ("Isolation", f"sandbox {sandbox} ({source}) · {'main repository' if args.no_isolated else 'git worktree'}"),
    ])


def prepare_agent(args, repo, parser, argv, *, sessions, resolve_session):
    while True:
        result = _prepare_agent(args, repo, parser, argv, sessions=sessions, resolve_session=resolve_session)
        if result != prompts.BACK:
            return result
        args.command, args.resume, args.prompt_file = None, None, "PROMPT.md"
        argv = []


def _prepare_agent(args, repo, parser, argv, *, sessions, resolve_session):
    """Select new/resume and fill missing choices, leaving existing flags alone."""
    can_prompt = prompts.interactive(args.no_input) and not args.dry_run
    sources = args._launch_sources
    selector = args.resume
    native_resume = args.command == "resume"
    if native_resume:
        selector = args.prompt_file if args.prompt_file != "PROMPT.md" else None
    guided = can_prompt and (not argv or args.interactive or args.command in {"new", "resume"})
    row = None
    if guided and not selector and not native_resume and args.command != "new":
        while True:
            rows = sessions(limit=12)
            choices: list[tuple[str, str | int]] = [("Start a new agent", "new")]
            choices += [(f"Resume {r['agent_id']} · {r['provider']} · {r.get('role') or 'default'} · {r.get('age', '')}"
                         + (" · already running" if r.get("running") else ""), i) for i, r in enumerate(rows) if not r.get("running")]
            action = prompts.choose("Choose an agent", choices + [("Settings", "settings"), ("Exit", "exit")], default="new", search=True)
            if action == "exit":
                return False
            if action == "settings":
                _edit_agent(args, repo)
                continue
            if action != "new":
                row = rows[action]
                selector = row["session_id"]
            break
    if native_resume or selector:
        explicit_provider = sources.get("agent") == "flag"
        exact_id = bool(selector and re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", selector))
        resume_loop = args.command == "loop" or (sources.get("mode") == "flag" and args.mode == "loop")
        # Keep existing native ID+provider spellings on their established path.
        if exact_id and explicit_provider:
            args.mode = "loop" if resume_loop else "single"
            if resume_loop:
                args.command, args.resume = "loop", selector
                if native_resume:
                    args.prompt_file = "PROMPT.md"
            if args.agent == "claude" and native_resume:
                args.command, args.resume, args.prompt_file = "loop" if resume_loop else None, selector, "PROMPT.md"
            return True
        if row is None and exact_id:
            providers = [args.agent] if explicit_provider else ["claude", "codex"]
            found = [r for provider in providers if (r := resolve_session(provider, selector)) is not None]
            if len(found) == 1:
                row = found[0]
        if row is None:
            rows = sessions(provider=args.agent if explicit_provider else "all")
            if selector and selector != "__pick__":
                rows = [r for r in rows if r["agent_id"] == selector or r["session_id"].startswith(selector)]
            if len(rows) == 1:
                row = rows[0]
            elif not can_prompt:
                parser.error("Resume needs one matching session. Use 'the-lab-agent list' and supply a session ID or agent name.")
            elif not rows:
                parser.error("No matching resumable sessions in this project. Use 'the-lab-agent list --all-labs' to find its owning project.")
            else:
                value = prompts.choose("Resume a session (type to search)",
                    [(f"{r['agent_id']} · {r['provider']} · {r.get('role') or 'default'} · {r.get('age', '')} · {r['session_id'][:8]}", i)
                     for i, r in enumerate(rows) if not r.get("running")] + [("Back", prompts.BACK)], search=True)
                if value == prompts.BACK:
                    return prompts.BACK
                row = rows[value]
        if row is None:
            parser.error("No resumable session was selected.")
            return False
        if row.get("running"):
            parser.error("That agent already has a running process. Select another session.")
        owner = row.get("lab")
        if owner and Path(owner).resolve() != repo.resolve():
            parser.error(f"That session belongs to {owner}; resume it from that project.")
        args.agent, args.resume = row["provider"], row["session_id"]
        if sources.get("agent") != "flag":
            sources["agent"] = "session"
        args.mode = "loop" if resume_loop else "single"
        args.command, args.prompt_file = "loop" if resume_loop else None, "PROMPT.md"
        for key in ("role", "model"):
            if sources.get(key) != "flag":
                setattr(args, key, row.get(key))
                sources[key] = "session"
        if sources.get("no_isolated") != "flag":
            args.no_isolated = False
            sources["no_isolated"] = "session"
        args._resume_row = row
        if can_prompt:
            _summary(args, repo)
        return True
    if args.command == "new":
        args.command = None
    if can_prompt:
        if not settings.initialized(repo):
            from .cli import cmd_init
            if not cmd_init(str(repo)):
                return False
        needs_provider = sources.get("agent") == "default" or (sources.get("agent") != "flag" and not shutil.which(args.agent))
        if needs_provider and not _provider(args, repo):
            return prompts.BACK
        roles = _roles(repo)
        if not args.role and len(roles) > 1:
            args.role = prompts.choose("Role", [(role, role) for role in roles], default=roles[0])
            sources["role"] = "choice"
        if guided:
            while True:
                _summary(args, repo)
                action = prompts.choose("Ready", [("Launch", "launch"), ("Change settings", "edit"),
                    ("Save project defaults and launch", "save"), ("Back", prompts.BACK)], default="launch")
                if action == prompts.BACK:
                    return prompts.BACK
                if action == "edit":
                    _edit_agent(args, repo)
                    continue
                if action == "save":
                    path = save_agent(args, repo)
                    print(f"Saved defaults to {path}", file=sys.stderr)
                break
    if args.command is None and args.mode == "loop":
        args.command = "loop"
    return True


def reachable(api_url):
    import ssl
    from urllib.parse import urlsplit
    parsed = urlsplit(api_url)
    context = ssl._create_unverified_context() if parsed.hostname in {"localhost", "127.0.0.1", "::1"} and parsed.scheme == "https" else None
    try:
        request = urllib.request.Request(api_url.rstrip("/") + "/health", headers={"X-The-Lab-Source":"dashboard"})
        with urllib.request.urlopen(request, timeout=2, context=context) as response:
            data = json.load(response)
        return isinstance(data, dict) and data.get("status") == "ok"
    except (OSError, ValueError):
        return False


def server_start(args, repo):
    from .cli import cmd_init
    if not settings.initialized(repo):
        if not cmd_init(str(repo)):
            return False
    while True:
        base = settings.api_base(SimpleNamespace(url=args.url,
            port=args.port if args._launch_sources.get("port") == "flag" else None,
            https=args.https if args._launch_sources.get("https") == "flag" else None,
            _launch_sources=args._launch_sources), repo)
        running = reachable(base)
        ui.summary(f"The Lab · {repo.name}", [("Server", 'connected' if running else 'not running'), ("URL", base.removesuffix('/api/v1'))])
        if running:
            choices = [("Open dashboard", "open"), ("Launch an agent", "agent"), ("Settings", "settings"), ("Exit", "exit")]
        else:
            choices = [(f"Start server · {'https' if args.https else 'http'}://{args.host}:{args.port}", "start"),
                       ("Retry connection", "retry"), ("Settings", "settings"), ("Exit", "exit")]
        action = prompts.choose("The Lab", choices, default=choices[0][1])
        if action == "start":
            return True
        if action == "exit":
            return False
        if action == "open":
            import webbrowser
            webbrowser.open(base.removesuffix("/api/v1"))
            print(base.removesuffix("/api/v1"), file=sys.stderr)
            return False
        if action == "agent":
            from .agent_cli import main
            main(["--repo", str(repo), "--interactive"])
            return False
        if action == "settings":
            configure(repo, section="server")
            for key, source in args._launch_sources.items():
                if source != "flag":
                    setattr(args, key, None)
            settings.apply(args, "server", repo)


def configure_login(repo):
    """Collect a complete login before saving; passwords never enter launch JSON."""
    from .local_credentials import read_local_credentials, save_local_credentials
    try:
        saved_user, saved_password = read_local_credentials(repo)
    except (OSError, ValueError):
        raise settings.LaunchConfigError("Cannot read the project's saved login") from None
    current_user = saved_user or os.environ.get("THE_LAB_USER", "")
    current_password = saved_password or os.environ.get("THE_LAB_PASSWORD", "")

    def valid_user(value):
        if not value or ':' in value or any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError("Enter a username without colons or control characters")

    username = prompts.text("Username", default=current_user or "admin", validate=valid_user)
    while True:
        entered = prompts.text("Password (leave blank to keep current)" if current_password else "Password", password=True)
        if not entered:
            if current_password:
                password = current_password
                break
            ui.notice("Enter a password to set up the login.")
            continue
        if prompts.text("Confirm password", password=True) == entered:
            password = entered
            break
        ui.notice("Passwords did not match. Try again.")

    args = settings.apply(SimpleNamespace(), "server", repo)
    try:
        # Settings also work before init; keep the secret ignored in that case.
        ignore = repo / ".gitignore"
        content = ignore.read_text() if ignore.exists() else ""
        if not any(line.strip() in {".the_lab/", "/.the_lab/", ".the_lab", "/.the_lab",
                                    ".the_lab/env", "/.the_lab/env"} for line in content.splitlines()):
            with ignore.open("a") as stream:
                stream.write(("\n" if content and not content.endswith("\n") else "") + "/.the_lab/env\n")
        save_local_credentials(repo, scheme="https" if args.https else "http", port=args.port,
                               user=username, password=password)
    except OSError:
        raise settings.LaunchConfigError("Could not save the project login to .the_lab/env") from None
    ui.notice("Login saved to .the_lab/env. Restart the server to apply it.")
    if os.environ.get("THE_LAB_USER") or os.environ.get("THE_LAB_PASSWORD"):
        ui.notice("THE_LAB_USER / THE_LAB_PASSWORD environment values take precedence over the saved login.")


def _edit_server(repo, *, global_defaults=False):
    while True:
        args = settings.apply(SimpleNamespace(), "server", repo, include_project=not global_defaults)
        choices = [(f"Port · {args.port}", "port"), (f"Host · {args.host}", "host"),
                   (f"HTTPS · {'on' if args.https else 'off'}", "https"),
                   (f"Serve git · {'on' if args.serve_git else 'off'}", "serve_git")]
        if not global_defaults:
            choices.append(("Login / password", "login"))
        field = prompts.choose("Server defaults", choices + [("Done", prompts.BACK)], default=prompts.BACK)
        if field == prompts.BACK:
            return
        if field == "login":
            configure_login(repo)
            continue
        if field in {"https", "serve_git"}:
            value = prompts.confirm(field.replace("_", " ").capitalize() + "?", default=getattr(args, field))
        else:
            def valid(value):
                if field == "port" and not value.isdigit():
                    raise ValueError("Port must be a number between 1 and 65535")
                settings.validate({"server": {field:int(value) if field == "port" else value}})
            value = prompts.text(field.capitalize(), default=str(getattr(args, field)), validate=valid)
            if field == "port":
                value = int(value)
        path = settings.save(repo, {"server": {field:value}}, global_defaults=global_defaults)
        ui.notice(f"Saved defaults to {path}")


def _edit_connection(repo, *, global_defaults=False):
    while True:
        config = settings.user_defaults() if global_defaults else settings.merged(repo)
        current = config.get("connection", {}).get("url") or settings.api_base(SimpleNamespace(), None if global_defaults else repo)
        field = prompts.choose("Connection defaults", [(f"Lab API URL · {current}", "url"),
                               ("Done", prompts.BACK)], default=prompts.BACK)
        if field == prompts.BACK:
            return
        value = prompts.text("Lab API URL", default=current,
                             validate=lambda value:settings.validate({"connection":{"url":value}}))
        path = settings.save(repo, {"connection": {"url":value}}, global_defaults=global_defaults)
        ui.notice(f"Saved defaults to {path}")


def configure(repo, *, section=None, global_defaults=False):
    while True:
        groups = [("Agent", "agent"), ("Server", "server"), ("Connection", "connection")]
        if not global_defaults:
            groups.append(("Login / password", "login"))
        group = section or prompts.choose("Defaults", groups + [("Done", prompts.BACK)])
        if group == prompts.BACK:
            return
        if group == "server":
            _edit_server(repo, global_defaults=global_defaults)
            if section:
                return
            continue
        if group == "connection":
            _edit_connection(repo, global_defaults=global_defaults)
            if section:
                return
            continue
        if group == "login":
            configure_login(repo)
            if section:
                return
            continue
        if group == "agent":
            args = SimpleNamespace()
            settings.apply(args, "agent", repo, include_project=not global_defaults)
            args._global_defaults = global_defaults
            if not _edit_agent(args, repo):
                if section:
                    return
                continue
            agent = {"provider":args.agent, "mode":args.mode, "duration":args.duration, "sandbox":args.sandbox, "isolated":not args.no_isolated,
                     "permissions":"ask" if args.no_skip_permissions else "automatic"}
            if args.role:
                agent["role"] = args.role
            agent["models"] = {args.agent:args.model}
            changes = {"agent":agent}
            if args._launch_sources.get("url") == "choice":
                changes["connection"] = {"url":args.url}
        path = settings.save(repo, changes, global_defaults=global_defaults)
        print(f"Saved defaults to {path}", file=sys.stderr)
        if section:
            return


def config_command(argv, repo, *, prog="the-lab config"):
    parser = ui.Parser(prog=prog, description="Edit launch defaults and the project login; JSON output omits credentials")
    parser.add_argument("--global", dest="global_defaults", action="store_true", help="Edit user defaults instead of this project")
    parser.add_argument("--json", action="store_true", help="Print saved effective defaults")
    parser.add_argument("--no-input", action="store_true", help="Print defaults without prompting")
    parser.add_argument("--repo", type=Path, metavar="PATH", help="Project whose defaults to view or edit")
    args = parser.parse_args(argv)
    if args.repo:
        repo = settings.project_root(args.repo)
    if args.json or not prompts.interactive(args.no_input):
        print(json.dumps(settings.user_defaults() if args.global_defaults else settings.merged(repo), indent=2))
    else:
        configure(repo, global_defaults=args.global_defaults)
