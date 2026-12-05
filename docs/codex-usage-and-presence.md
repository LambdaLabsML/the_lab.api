# Codex usage and agent presence

## Usage extraction

The existing `/api/v1/agents/costs` endpoint includes Codex alongside Claude.
Codex sessions are attributed by their recorded working directory, using the
read-only `state_*.sqlite` index under `CODEX_HOME` (default `~/.codex`). Database
and WAL files are copied to a private temporary directory and checked for
concurrent changes before querying locally, avoiding cross-host SQLite locking
on shared filesystems. The source databases are never opened for writing. A bounded
metadata read of rollout files is the fallback when the index is unavailable.
Unrelated sessions in a shared repository are not assigned by modification time.

**Sandboxed agents.** The sandbox guest gives Codex a private copy of `~/.codex` in a
temporary home inside the sandbox, so its rollouts are invisible to the lab server and are gone
when the sandbox ends. The launcher (`the-lab-agent --sandbox on`) therefore runs a small
recorder thread: it finds the private home through `/proc/<pid>/root` with the goal loop's
`SandboxCodexHome` locator, parses the agent's rollouts (same parser as below) every 15 s and
once more at shutdown, and saves the token counters - numbers, model names and session ids only -
to `<worktree>/.the_lab/agents/<id>/codex_usage.json`. Sessions from earlier launches stay in that
file and a reading never goes backwards, so totals survive a stop, a resume and a server restart.
The server merges these records with any sessions it can see itself (by session id) and prices
them; the price table therefore lives only on the server. Up to one interval of usage at the very
end of a run can be missed if the sandbox is gone before the last reading.

Rollout usage parsing runs on one background worker. The first request returns
`cost_status: loading`; later requests return the last completed sample while a
refresh is queued. The dashboard retries loading samples every five seconds.
An agent that was live and has stopped is finalised once, from a sample taken
synchronously at that moment, so its final cost includes its last minutes.
Append-only files are parsed incrementally. File replacement and truncation reset
the parser, and partial final lines are retried after they are complete.

Native `token_usage_record` and legacy `token_count` events can repeat the same
cumulative counters. Only counter increases are counted; repeated response IDs
are ignored. Foreign parent-thread native records in forked logs are skipped.
`inTok` includes cached input, and `outTok` includes reasoning output. Neither
cached input nor reasoning is added a second time. `cachedInTok` and
`reasoningOutTok` expose these subsets separately.

USD amounts are **API-equivalent estimates, not subscription charges or invoices**.
The checked-in rates come from [OpenAI API pricing](https://developers.openai.com/api/docs/pricing)
(2026-10-22), with separate input, cached-input, and output rates, attributed to
the model recorded in each turn. Known service tiers apply their listed rate
multipliers. For models with published long-context pricing, requests above
272,000 input tokens use the input/cache and output uplifts from their model
pages. Cache writes, when recorded, use the 30-minute write rate. Estimates do
not reconstruct negotiated discounts, tool fees, regional charges, or an
unrecorded service tier or cache-retention policy.
Unknown models or tiers preserve token counts and report `cost: null` with
`cost_complete: false` and `cost_status: price_unknown` (the models are listed in
`unpriced_models`), rather than assigning another model's price. Claude transcripts follow the
same rule; they are priced per message model, with 1-hour cache writes at 2x input and 5-minute
writes at 1.25x, subagent transcripts (`<session>/subagents/*.jsonl`) included, `usage.iterations`
summed, and a message found in two transcript files counted once. For both providers `inTok`
counts all prompt tokens (uncached + cache reads + cache writes). The UI marks
estimates and leaves unpriced costs out of the cost chart. Claude extraction
remains available, including mixed-provider agents with exact session attribution.

`/api/v1/agents/{id}/history` also exposes Codex session token and cost summaries;
the response identifies its provider. Codex's message count in this view means
usage-bearing responses, rather than individual text/tool blocks.

## Working, waiting, paused, and idle

Registered agents carry an `activity` object in `/api/v1/agents`:

- `state`: `working`, `waiting`, `idle`, `paused`, `blocked`, `limited`,
  `complete`, `offline`, or `unknown`.
- `working`, `goal_status`, `last_activity_at`, `idle_since`, `idle_seconds`.
- `reason`, `source`, and `observed_at`, so the UI can explain its conclusion.
- `idle_candidate`, as evidence for a future nudge policy.

Codex goal status comes from a read-only query of `goals_*.sqlite`, with rollout
goal events as a fallback. Turn-start/turn-complete/abort events and recent
session output distinguish work from a paused goal or a completed turn. A
currently running turn takes precedence while a paused goal is winding down.
Goals in paused, blocked, completed, or limited states remain distinct. Resuming
a goal resets the inactivity grace period.

Presence reads at most 256 KiB from each session tail and caches unchanged tails.
These probes also run in the background: roster requests return the last sample
or `unknown` while checking. Samples older than 90 seconds become unknown and
lose their idle-candidate flag. Neither metadata discovery nor full usage scans
run on a roster request. Claude session tails use
turn completion evidence where available. Recent non-polling lab actions provide
another work signal. Process death is checked only when the recorded host is this
host; a remote PID cannot prove that an agent is dead or idle.

Experiment heartbeats do not prove that the model is working. A PID's existence,
an active goal, or silence alone also does not prove work or idleness. Stale open
turns and unavailable telemetry produce `unknown` rather than an idle candidate.

After a positively observed turn completion, five minutes without work makes an
agent an idle candidate. An external message listener can remain `waiting` while
qualifying for this flag. Explicitly paused/blocked/limited/completed goals and
unknown/offline agents are excluded. The sidebar retains registered quiet agents
and shows their state instead of treating a running experiment as model activity.

**No nudges, messages, goal resumes, or process changes are sent by this feature.**
The later nudge policy can use these fields to choose its delay and exclusions.
Telemetry schemas are local Codex implementation details; unsupported data must
remain unknown when Codex changes its storage format.

## Loading changes

Messages and the monitor use `/api/v1/reference-index` for short idea labels and
experiment handles. Full graph/chart data loads when Overview or Database is
visible. Experiment links fetch individual preview details on hover or focus.
Preserved hidden sections pause live refresh and refresh once shown again.
Concurrent roster consumers share requests, and the artifact editor and admin
screens load as separate JavaScript chunks. Content-hashed static assets use
private immutable caching; the authenticated HTML entry point is not cached.
