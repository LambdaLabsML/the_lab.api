# Compact API reads and field discovery

Existing HTTP response defaults remain available. MCP tools request compact
views automatically; callers can override them with `view=full` or `fields=all`.

## Discover, then select

```text
GET /api/v1/experiments/list
GET /api/v1/experiments/list?prefix=metrics
GET /api/v1/experiments/12.3/list
GET /api/v1/experiments?fields=label,status,metrics.score
GET /api/v1/experiments/12.3?fields=label,status,metrics.score,meta.learning_rate

GET /api/v1/orient/list
GET /api/v1/orient?fields=status,recommendation,experiments_running

GET /api/v1/experiments/12.3/progress/list
GET /api/v1/experiments/12.3/progress?fields=status,progress.score,progress.pct_complete
```

`fields=list` is an equivalent discovery option on these read endpoints. Select
up to 64 comma-separated paths; whitespace is ignored. Bulk experiment reads
retain their pagination wrapper and project each experiment. Dotted selections
preserve the original object structure, including literal dotted metric keys.
Optional unavailable fields are omitted; unknown top-level fields return 400.
Progress fields may omit the `progress.` prefix (`fields=score,pct_complete`).

Discovery returns names without values. It is bounded to 2,000 keys and four
nested levels, samples three array entries, and reports its limits. Use `prefix`
on `/list` to narrow a catalogue. Internal experiment meta keys stay hidden.

## Views and conditional reads

- Experiment `view=status`: identity, status and timing; no configuration.
- Experiment `view=result`: metrics and outcome; no configuration.
- Experiment `view=summary`: short description and up to 16 scalar metrics.
  `metric=score` focuses the summary on that metric.
- Orientation `view=summary`: recommendations/counters and three short suggested
  ideas; metric discovery stays explicit.
- Progress `view=summary`: heartbeat and up to 24 scalar progress fields.
- `view=full` / `fields=all`: existing complete response. Explicit field
  selection takes precedence over view defaults.

Experiment, orientation, progress and instruction reads support ETags. The MCP
bridge converts an HTTP 304 into `{unchanged: true, version: ...}`. Registered
agents receive that compact result as HTTP 200 so ordinary notification
injection still runs: unchanged experiment data must not hide a new question.
Notification/delivery/read/claim semantics are otherwise unchanged.

## Messaging and instructions

- `POST /messages?view=ack` and thread creation/update `view=ack` return compact
  identifiers/status, retaining warnings and hints, without echoing full text.
- `GET /messages?fields=tldr` and message search return previews and references.
  Thread reads also accept `fields=tldr`. Fetch `/messages/{id}` or explicitly
  request full fields before answering a question whose details matter.
- `GET /messages?after_id=N` pages forward, oldest unseen first; return
  `next_after_id` on each page and continue while `has_more` is true. This avoids
  skipping older arrivals when a burst exceeds the page size. Existing `since`
  remains newest-first and is unchanged; do not combine the two cursors.
- `POST /messages/ack {ids: [...], delivered: true}` acknowledges delivery only.
  `read: true` explicitly marks read. Up to 200 ids; all permissions are checked
  before the batch is written. Message claims remain separate and optional for
  general discussions.
- `GET /instructions?section=project` refreshes project instructions alone;
  `section=api` retrieves the API guide. Initial instruction loading still
  includes both, preserving the targeted-answer claiming rules.

## MCP schema caching

The bridge requests gzip and caches the schema's ETag and derived tool set.
Idle refresh is every five minutes (`LAB_MCP_REFRESH_S` overrides it), with no
extra health request. An API instance header triggers an earlier refresh after
server restarts. Unchanged schemas return 304 and skip rebuilding tools.

## Usage telemetry

`GET /stats?since_hours=24` now includes a `traffic` section with per-source
counts, statuses, uncompressed payload bytes, transmitted body bytes, header
latency and total latency. `source=mcp|agent|dashboard|internal` filters this
section. Schema downloads, thread reads and failures are covered. The counters
stream through bodies rather than buffering them. Latency percentiles are
histogram upper bounds; long-poll waiting is included and must be interpreted
separately from ordinary reads.

Legacy counters and MCP response tables remain for compatibility. Comprehensive
telemetry starts at `traffic.measured_since`; it cannot reconstruct missing
historical measurements. Source counts use the requested hourly window rather
than the recent-call ring buffer. New traffic uses route templates to separate
literal routes such as `/experiments/clone` from experiment IDs, and sequence
tracking uses agent/bridge identity where available instead of sharing an IP
window across agents. Existing historical patterns retain their original scope.
