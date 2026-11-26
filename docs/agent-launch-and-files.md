# Local agent launches and experiment files

The no-argument server/agent commands now provide guided launch and resume
menus. See [CLI launch settings](cli-launch.md) for saved defaults, resume by
agent name, `--no-input`, and read-only `--dry-run` plans.

`the-lab-agent` discovers the local server's scheme and port from its runtime
metadata when `--url` / `--port` are omitted. Explicit flags retain precedence.

An authenticated `the-lab` server saves its launch credentials to
`.the_lab/env` using an atomic, owner-only (0600) write. Local agent launches
read this file without executing shell code or expanding dotenv variables.
Existing servers can use the project's `.env` until their next restart.
Credentials are discovered only for the matching local host, scheme and port;
explicit credential environment variables win. Starting without authentication
removes the saved credentials. Credential files cannot be served by the file API.

New agent IDs use `adjective_animal`, such as `calm_otter`. Existing IDs and
resume sessions retain their names. Allocation checks collisions against the
registry and never renames an existing agent.

## Message spacing

Message and thread-opening requests accept either the existing string `tldr`
or an array of words:

```json
{"thread_id": 42, "text": "Full answer", "tldr": ["Checked", "exp/12.3", "and", "answered", "thread", "42"]}
```

The server joins summary entries with spaces before applying the existing
500-character soft limit. Bodies (`text`) also accept word arrays. An explicit
newline entry inserts a line break without extra spaces; a code chunk retains
its existing newlines and indentation:

```json
{"thread_id": 42, "text": ["Checked", "thread", "42.", "\n\n", "-", "Score:", "0.85", "\n\n", "```python\nfor x in [1, 2]:\n    print(x)\n```"], "tldr": ["Checked", "thread", "42."]}
```

Stored messages still contain strings. Codex MCP tools expose word arrays for
both fields. The bridge recognizes Codex's initialize handshake; on Linux it
also recognizes a Codex parent after an older bridge self-reloads. New launches
explicitly set `THE_LAB_SUMMARY_WORDS=1` and `THE_LAB_TEXT_WORDS=1`.
Setting either switch to `0` disables that field's Codex override. Other clients
retain string and array input. The bridge converts arrays before HTTP, so this
works with a server predating body arrays too.

The earlier summary workaround only affected newly launched agents carrying
its environment flag. The affected long-running sessions had neither the flag
nor body word input. Inspection of their tool-call source found missing spaces
already present before transport; 76 matched stored bodies and summaries were
unchanged by the Lab. A fresh low-cost Codex test preserved strings through MCP,
HTTP and storage. This is a generation issue, rather than evidence of a renderer
or JSON transport removing spaces.

Clients that cache MCP schemas and ignore `tools/list_changed` need to reconnect
or relaunch to see the new types. Existing string calls remain valid. No
heuristic rewrites of identifiers, code, URLs or historical messages are made.

## Dashboard

Replies has persistent **All / Unread** buttons. Unread filtering happens on
the server before pagination and search results are returned, so older unread
replies are not hidden behind pages of read replies.

Each experiment's **Browse files** button opens its script folder in a lightbox.
It starts with a file listing, supports subfolders and a selector, and previews
Markdown, text/JSON/logs, images, sandboxed HTML, PDFs and media. Text previews
read at most 512 kB; Download retrieves the complete file. The file browser has
a reloadable `/ideas/<id>/experiments/<label>/files` URL. It is read-only and
rejects path traversal and symlinks outside the experiment's published files.

## Published files and private runtime data

The file API publishes only `.the_lab/experiments`, `.the_lab/artifacts`, and
legacy `.the_lab/scripts` files. A path and its resolved symlink target must
both stay in the same approved tree. Dotfiles, private key files, frozen
`experiment.json` payloads, worktrees and virtual environments are excluded.
The existing shared-filesystem Slurm result links and explicitly configured
content-addressed PNG image database remain supported; links into source,
configuration or arbitrary external viewer bundles are refused. Copy a static
viewer export into the experiment's result folder when needed.

Normal experiment, idea, leaderboard and filter responses remove credential
fields recursively, including nested settings. Token usage counts remain
visible. Log, script and output text redact credential assignments, CLI flags,
HTTP authorization and URL passwords. Diagnostic file downloads stream with a
512,000-character line limit; longer individual lines are omitted. Bounded text
previews retain their 512,000-byte limit. Credential-bearing JSON/JSONL
experiment files are refused, using a bounded scan cached against file identity
and timestamps; ordinary large result files retain file and range responses.

The artifacts tree is an explicit operator publishing surface: files placed
there are intended to be downloadable by authenticated project users. Its raw
JSON artifacts are not a secrets store. Keep credentials outside all published
trees and avoid printing them in program output. Text redaction recognizes
credential syntax; it cannot identify every arbitrary secret string. Stored
runtime credentials are retained privately for the runner; response filtering
does not revoke credentials that were previously disclosed.
