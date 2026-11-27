# CLI commands and guided launches

`the-lab init --assist` chooses Claude or Codex, then asks what the research goal
is, followed by how experiments should run: locally, on Slurm (local or through SSH), or on
other/mixed resources. Describe hosts, partitions/accounts, CPU/GPU limits and
paths in plain text. The same agent proposes the queue configuration first and
then prepares the research prompt, with a live activity tail. The CLI validates
the proposal before atomically publishing `.the_lab/queue.json`; failed or invalid
proposals do not replace it. Existing queues can be kept. Missing essential
settings leave scheduling paused. Plain SSH-only execution is currently unsupported.
`--yes --no-input` continues to use standard files without launching a model.
Interactive init also offers a dashboard login after project setup. Enter a
username and a masked password, then confirm the password. `--yes` keeps the
existing login without asking or creating credentials.

`the-lab --help` is the command directory. Use `the-lab <command> --help` for
focused options. `the-lab agent …` and `the-lab-agent …` use the same parser,
settings and launch behavior; choose whichever is more comfortable.

| Task | Command |
| --- | --- |
| Set up a project | `the-lab init` |
| Start the server | `the-lab serve` |
| Launch an agent | `the-lab agent new` |
| Resume an agent | `the-lab agent resume <name or ID>` |
| Browse sessions | `the-lab agent list` |
| Browse prompt roles | `the-lab agent roles` |
| Edit saved defaults | `the-lab config` |
| Watch messages | `the-lab messages` |
| Wait for an experiment | `the-lab wait <label>` |
| Inspect API identity | `the-lab whoami` |

Put options after the command. `--repo PATH` selects a project for setup, server
launches, agents, session/role lists and configuration. For `messages`, `wait`
and `whoami`, it selects the project used for API discovery. Existing positional
project paths still work for `init` and server launches. For dashboard downloads,
`--github-repo OWNER/REPO` selects the GitHub source instead.

Run `the-lab` in a terminal to open the project launcher. If the project has no
prompt files, setup creates its prompt, preamble, gitignore entries and launch
settings. An existing server offers **Open dashboard**, **Launch an agent**,
**Settings**, and **Exit**. Otherwise the launcher offers to start the server
using its saved host, port and HTTPS settings. It never stops an existing server.

Run `the-lab-agent` to choose a recent resumable agent or **Start a new agent**.
The searchable picker scopes sessions to the current project and hides internal
Codex subagents and locally running sessions. It shows the agent name, provider,
role and last activity. Only a bounded part of each transcript is read for the
picker; complete Claude usage remains available in `list --json`.

New launches ask for the provider when both are installed and no preference was
supplied, then ask for a role when there are multiple roles and none was chosen.
The preview shows the model, endpoint, sandbox setting and worktree isolation.
**Change settings** exposes model, single/loop mode, interval, sandbox,
isolation and connection. Explicit flags cannot be overridden by those menus.
Choose **Save project defaults and launch** to reuse these choices next time.

**Back** returns to the launcher. Ctrl-C cancels with exit code 130. No agent
is registered until selection is complete. If a configured sandbox cannot run,
launch fails before creating an agent worktree rather than falling back silently.

## Commands

```bash
the-lab                         # guided project launcher
the-lab serve                   # start server directly
the-lab . --port 9009 --https    # existing syntax still works
the-lab-agent                   # new/resume menu
the-lab-agent new               # guided new-agent flow
the-lab-agent resume            # searchable session picker
the-lab-agent resume calm_owl   # resolve an agent's session
the-lab-agent resume <session-id>
the-lab-agent list --limit 20
the-lab-agent resume <session-id> --mode loop
the-lab agent                   # alias of the-lab-agent
the-lab agents --json           # alias of the-lab-agent list --json
the-lab agent roles --json      # configured prompts without launching
```

Public listeners require `--tls-cert` and `--tls-key` for a certificate valid
for the public hostname. `--https` alone creates a local development certificate.
By default a plain HTTP request on the HTTPS port receives a 308 redirect to the same host, port, path and query over HTTPS. Set `--http-redirect-port 0` for TLS only, or specify a different port for a dedicated redirect listener.
For a loopback backend behind a trusted TLS proxy, use `--https-only --hsts`.
See [public deployment](public-deployment.md) for certificate, HTTP redirect,
proxy trust and HSTS setup.

## Consistent launch options

| Preferred option | Meaning | Older spellings (still accepted) |
| --- | --- | --- |
| `--provider claude\|codex` | Select agent CLI | `--agent` |
| `--interval 15m` | Loop interval | `--duration`, `-d` |
| `--worktree` / `--no-worktree` | Isolated git worktree or main repository | `--isolated` / `--no-isolated` |
| `--permissions automatic\|ask` | Provider approval policy | `--skip-permissions` / `--no-skip-permissions` |

`--sandbox auto|on|off` controls the Lab network sandbox, separately from worktree
isolation and provider approvals. `--url`, `--port` and `--https` / `--no-https`
have the same names across the API clients. Local connections are discovered
automatically; an explicit full URL wins over port/scheme options.

Use `--interactive` to open the launcher, `--no-input` for scripts, and
`--dry-run` to inspect a launch plan as JSON. `--verbose` expands agent setup
details and server access logs. Session lists show a compact table by default;
`list --verbose` includes full session IDs, paths and native resume commands.

Native provider flags go after `--`, so they cannot be mistaken for Lab options:

```bash
the-lab agent new --provider codex -- --add-dir /path/to/data
```

Human output uses neutral headings, one cyan accent, muted details, and
yellow/red for warnings/errors. Color is disabled in pipes, with `TERM=dumb`,
or when `NO_COLOR` is set. Launch summaries go to stderr; JSON/JSONL commands
keep stdout free of styling and launch chatter.

An exact session ID with an explicit provider follows the existing native resume
path. An agent name or ID prefix is resolved within the current project; if it
matches multiple sessions, a terminal offers a choice and a script receives an
actionable error. Resuming infers the provider and available saved role/model,
retains the agent's identity and worktree, and refuses cross-project ownership.
Provider defaults apply when the saved model is unknown. Explicit flags can
override the role/model. `loop --resume ...` and `resume ... --mode loop` retain
the loop workflow; otherwise resume defaults to a single session.

## Saved defaults

Project defaults live at `.the_lab/launch.json`. User defaults live at
`$XDG_CONFIG_HOME/the-lab/launch.json`, or `~/.config/the-lab/launch.json`.
The project file belongs to the owning Lab even when the CLI runs in a nested
directory or an agent worktree.

```json
{
  "version": 1,
  "agent": {
    "provider": "codex",
    "role": "worker",
    "models": {"codex": "gpt-6-luna", "claude": null},
    "sandbox": "auto",
    "isolated": true,
    "mode": "single",
    "duration": "15m",
    "permissions": "automatic"
  },
  "server": {
    "host": "127.0.0.1",
    "port": 9009,
    "https": true,
    "serve_git": false
  }
}
```

`models` keeps provider-specific defaults separate; `null` means use the
provider CLI's own default. `sandbox: auto` uses the project's existing sandbox
configuration. `duration` is the loop interval. `permissions: ask` corresponds
to `--permissions ask`; Codex then uses approval prompts and its
workspace-write sandbox. Lab sandbox settings are separate from that native
provider sandbox.

Use `connection: {"url": "https://host:9009/api/v1"}` for a deliberate API
endpoint override. Set or change a project's login with `the-lab config` →
**Login / password**, also available inside **Server**. Blank passwords keep the
current password; new passwords require confirmation. Credentials stay in the
gitignored, owner-only (0600) `.the_lab/env` file or credential environment variables.
They never appear in `config --json`, user defaults, or agent setup prompts.
URLs in configuration cannot embed
passwords or query tokens.
Restart the server to apply a login change. Explicit `THE_LAB_USER` /
`THE_LAB_PASSWORD` environment values (including values loaded from `.env`)
take precedence over the saved login. A local server retains its project login
when changing port or HTTPS; clients still discover credentials only for the
matching local endpoint. `the-lab serve --no-auth`
explicitly disables authentication for that launch; existing public-bind rules
still apply.

Settings stay open after each edit and display updated values. Choose **Done**
to return to the category list, then **Done** again to leave settings. The server
launcher's settings return to its launch menu when finished.

```bash
the-lab config                      # edit project defaults
the-lab config --global             # edit personal defaults
the-lab config --json               # inspect merged saved defaults
the-lab config --repo /path/to/lab --json
the-lab-agent config                # same configuration editor
```

Values resolve from explicit flags, environment, project settings, user settings,
server runtime discovery, and built-in defaults. Interactive answers fill/change values not fixed by flags.
The API connection also uses the server's runtime metadata when no endpoint was
configured. An explicit `--url` wins over component flags such as `--port`.
Direct server starts also reuse the discovered port and HTTPS scheme when no
saved or explicit values override them. The listen address stays loopback by
default; public binding remains an explicit server setting.
Environment options are `THE_LAB_API_URL`, `THE_LAB_PORT`, `THE_LAB_HTTPS`,
`THE_LAB_HOST`, `THE_LAB_AGENT`, `THE_LAB_MODEL`, `THE_LAB_ROLE`,
`THE_LAB_SANDBOX`, and `THE_LAB_INTERVAL`.

## Scripts, setup, and inspection

Menus require an interactive stdin and stderr. Bare commands in a pipe fail
with usage guidance. Explicit invocations keep working without menus; use
`--no-input` to disable all launch prompts even from a terminal.

```bash
the-lab init --yes --no-input
the-lab serve --no-input --port 9009
the-lab-agent new --provider codex --role worker --no-input
the-lab-agent resume calm_owl --no-input
the-lab-agent --mode single --no-input
the-lab serve --dry-run
the-lab-agent --provider codex --dry-run
```

Dry runs print the resolved plan and value sources without initializing a
project, creating credentials, registering an agent or starting a process.
The CLI still supports native provider options forwarded as before.

Standard setup uses the packaged MCP bridge, configured at agent launch, and
preserves existing prompts. `the-lab init --advanced` additionally offers the
older project-local MCP integration files. `--assist` deliberately launches an
installed provider to help write the project prompt; it requires a terminal.
Assisted setup always asks which installed agent to use, with an option to skip.
While it works, a live view shows the latest six lines of messages, commands and
file activity, plus elapsed time. Ctrl-C stops the agent and its subprocesses.
Errors appear in the same view. Redirected output uses ordinary text lines.
Already configured projects can run `init` again without overwriting prompts.

Questionary supplies arrow-key/search menus. A numbered, text-search fallback
is used for `TERM=dumb` or an installation without Questionary.
