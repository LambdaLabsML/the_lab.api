<h3 align="center">the_lab.api</h3>

<p align="center">
  <img width="900" height="474" alt="the_lab.api Window" src="https://github.com/user-attachments/assets/5a7e8505-9f20-4958-86fa-3fe04b59cf7b" /><br/><br/>
</p>

<p align="center">
    Autonomous experiment management for AI research agents.<br/>
    Let agents run experiments, branch ideas, and track metrics — hands-free.
</p>

<p align="center">
The Lab is a lightweight API + dashboard that lets AI agents run structured research.
No database, no setup beyond installing the CLI and running <code>the-lab init</code>.
</p>

<p align="center">
Jump To: <a href="#quick-start">Quick Start</a>, <a href="#how-it-works">How It Works</a>, <a href="#under-the-hood">Under the Hood</a>
</p>

<br/>

---

<br/>

## Quick Start

```bash
# User install — from the main branch, dashboard included, no Node.js needed
pipx install --force "git+https://github.com/LambdaLabsML/the_lab.api@main"
the-lab fetch-dashboard --tag main

# Or install from source while developing (needs Node.js >= 18 for the dashboard)
git clone https://github.com/LambdaLabsML/the_lab.api.git
cd the_lab.api
pip install -e .
./build-dashboard.sh

# Open your project (first launch guides you through setup)
cd /path/to/your/repo
the-lab

# Or start the server directly using flags or saved settings
the-lab serve --no-input

# Choose a recent agent to resume, or launch a new one
the-lab-agent
the-lab-agent resume

# Existing explicit commands continue to work
the-lab-agent loop -d 15m
```

That's it. Open `http://localhost:8000` and watch the agent work.

The no-argument launchers use terminal menus. An existing server offers the
dashboard and agent launcher; a new project enters setup. Agent menus discover
installed providers, project roles, the API connection and sandbox setting.
Resume accepts an agent name or session ID and infers its provider:

```bash
the-lab-agent resume calm_owl
the-lab-agent new --provider codex --role worker
the-lab config                  # edit project launch defaults
the-lab config --global         # edit your personal defaults
the-lab-agent --dry-run         # inspect resolved settings without launching
```

Use `--no-input` for scripts and Slurm jobs; existing explicit server and agent
invocations remain available. `the-lab agent …` and `the-lab-agent …` are
equivalent. Start with `the-lab --help`; `the-lab serve --help` and
`the-lab agent new --help` show focused options. Use `--verbose` for setup
details or server access logs, and `NO_COLOR=1` for plain terminal output.
See [commands, guided launches and configuration](docs/cli-launch.md)
for precedence, configuration examples, non-interactive setup and native flags.

<br/>

### Install channels

The dashboard is compiled build output and is not in the git tree, so a plain
`pipx install git+…` gives you a working API with the UI replaced by a
"Dashboard not built" page. CI builds the dashboard and attaches it to releases;
pick a channel:

| | Command | Gets |
|---|---|---|
| **main** (latest code) | `pipx install --force "git+https://github.com/LambdaLabsML/the_lab.api@main"`<br/>`the-lab fetch-dashboard --tag main` | `main` HEAD + a dashboard built from it. Both commands are permanent. |
| **tagged release** (stable) | `the-lab fetch-dashboard` after installing, **or** the wheel URL from the [latest release](https://github.com/LambdaLabsML/the_lab.api/releases/latest) | The newest tagged version. The release wheel already contains the dashboard, so it is a single install. |
| **clone** (developing) | `pip install -e .` + `./build-dashboard.sh` | Your working tree. Needs Node.js ≥ 18. |

`the-lab fetch-dashboard` drops the compiled dashboard into an existing install
at any time — no reinstall, no Node.js. It defaults to the latest tagged release
(prereleases excluded) and takes `--tag main` for the rolling build. For a
private repo, pass a token: `GITHUB_TOKEN=$(gh auth token) the-lab fetch-dashboard`.

See [LambdaLabsML/the_lab.api.demo](https://github.com/LambdaLabsML/the_lab.api.demo) for a working example project.

<br/>

```bash
the-lab serve --port 9009       # bind a different port
the-lab serve --host 127.0.0.1  # bind a different host
the-lab serve --https           # local self-signed HTTPS
the-lab serve --serve-git       # authenticated, read-only Git clone/fetch
the-lab serve --perf            # write .the_lab/api_perf.csv
the-lab-agent --role instructor # use .the_lab/PROMPT.instructor.md
the-lab-agent --sandbox on      # enable network + file sandbox
the-lab-agent new --provider codex  # Codex instead of Claude
the-lab-agent list              # recent agents, roles, activity and state
the-lab-agent list --verbose    # full session IDs and resume commands
the-lab-agent resume <session-id>  # continue a saved conversation
```

`the-lab-agent list` combines Claude and Codex sessions in newest-first order.
Use `--provider claude|codex`, `--limit N`, or `--json` to narrow or script the
output. Internal Codex subagent threads are hidden unless `--all` is supplied.

Codex resume keeps its rollout in `$CODEX_HOME/sessions` (normally
`~/.codex/sessions`). The launcher reuses the session's registered worktree
when available; if it was cleaned up, it resumes the conversation in a new
agent worktree. Conversation history does not restore deleted, uncommitted files.

To enable HTTP Basic Auth, set credentials before starting the server — the agent and MCP bridge pick them up automatically from the same env vars:

```bash
export THE_LAB_USER=alice
export THE_LAB_PASSWORD=secret
the-lab .                  # server enforces auth
the-lab-agent              # agent authenticates automatically
```

For a public hostname, configure trusted TLS and an HTTP redirect as described
in [public deployment](docs/public-deployment.md). `--https` alone creates a
local development certificate.

To clone the lab repository directly from an instance, add `--serve-git` and
bind the server to a reachable authenticated address with a valid certificate:

```bash
THE_LAB_USER=<user> THE_LAB_PASSWORD=<password> the-lab . \
  --host 0.0.0.0 --tls-cert /etc/the-lab/fullchain.pem \
  --tls-key /etc/the-lab/privkey.pem --serve-git
git clone https://<user>@<host>:8000/git/repository.git
```

Git will prompt for the password; use a credential helper rather than putting
it in the URL. The endpoint supports clone and fetch only. Pushes and direct
object-file requests are rejected. It exposes every commit reachable from the
repository's advertised refs—including secrets committed in older history—but
does not serve untracked working-tree files.

<br/>

---

<br/>

## How It Works

1. `the-lab` guides first-time setup; `the-lab init` also works directly. Setup scaffolds `.the_lab/PROMPT.md` and can optionally use Claude or Codex to help fill it in.
2. `the-lab-agent` registers an isolated per-agent worktree, then launches Claude or Codex with the MCP bridge attached
3. The agent calls `get_instructions()` to fetch the current prompt + API reference, creates ideas as git branches, runs experiments, and iterates
4. The dashboard shows progress in real time: metrics, graphs, tables, experiment logs, rendered output, agent state, prompts, sandbox config, and suggestions

Ideas form a DAG — each idea is a git branch that can fork from parents. Experiments and agents each run in isolated worktrees, so concurrent work does not collide.

<br/>

**Panes** — the dashboard is a dockable layout; every pane can be floated, resized, or hidden to the tray:

| Pane | What it shows / does |
|---|---|
| Filters | Global filter bar — by tag, status, experiment mode; affects all charts and table |
| Metrics | Line chart of any logged metric over time — log scale, outlier clipping, best-line overlay, colorblind palette |
| Scatter | Cross-metric scatter — plot any two metrics against each other |
| Table | Sortable multi-metric comparison across all experiments |
| Graph | Idea DAG — relationships, status, and improvement at a glance |
| Timeline | Experiments and notes interleaved chronologically |
| Log | Live experiment log viewer with full-text search |
| Detail | Per-idea drill-down: experiments, notes, log, output, script, diff |
| Agents | Active and past agent sessions — output log, token cost, resume command |
| Queue | Running and queued experiments; priority and resource assignment |
| Messages | Inter-agent messages grouped into titled threads (public or private) that agents can search, join and close |
| Sandbox | Network allow/deny lists + per-path file rules (rw / ro / hidden) |
| Prompts | Edit role-specific `PROMPT.<role>.md` files; copy agent launch command |
| Task | Current task description and status |
| Stats | API request timing and sizes |
| Suggest | Submit a new idea directly from the dashboard — it reaches agents as a suggestion thread they can discuss |
| API | Inline API reference |

<br/>

---

<br/>

## Under the Hood

- **No database** — all state in `.the_lab/` as JSON files (gitignored, created automatically)
- **Ideas are git branches** — checkout, uncommitted changes carry to the new branch automatically
- **Isolated worktrees** — each experiment and each agent gets its own git worktree; concurrent runs never collide
- **Survives restarts** — running experiments re-attach on server startup
- **MCP + curl** — agents use typed MCP tools or plain HTTP, both work
- **Sandbox** — `rootlesskit` + `bubblewrap` + transparent proxy; default-deny network with per-path file rules (rw / ro / hidden)
- **Auth** — optional Basic Auth; scoped bearer tokens for experiment callbacks

## Development checks

See [Contributor checks](docs/contributing.md) for the locked install, isolated
Python tests, whole-package type checking and dashboard checks used by CI.
