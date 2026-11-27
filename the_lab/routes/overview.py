"""Overview endpoints: leaderboard, digest, wait, backlog, orient, graph, chart-data."""
from __future__ import annotations

import hashlib
import gzip
import json
import re
import secrets
import threading
from dataclasses import dataclass
from typing import Annotated, Literal, get_args

import brotli

from ..client_views import ClientViewRoute, _PublishedJSONResponse, client_data, redact_text, redacted_excerpt

from fastapi import APIRouter, HTTPException, Query, Request, Response
from starlette.concurrency import run_in_threadpool

from ..cache import cached_response, store_generation_token
from ..response_views import FIELDS_HELP, field_names, select, key_catalog, conditional_json
from ..deps import (
    bindings,
    experiment_selection,
    FILTER_QUERY_DOC,
    WHERE_QUERY_DOC,
    with_progress_views,
    with_run_pct,
    metric_direction,
    _read_metric_directions,
    _idea_context,
    _agents_on_idea,
    _agents_by_branch,
    _branch_diff_summary,
    _description_short,
    _read_task,
    project_fields,
    resolve_metric,
)
from ..git_ops import get_current_branch

router = APIRouter(route_class=ClientViewRoute, prefix="/api/v1")


# key_insights are returned as short EXCERPTS to keep the leaderboard/digest
# cheap on tokens. The previous _description_short cut mid-word; this cuts on a
# word boundary and, when clipped, points at the dedicated notes endpoint for
# the full text instead of inlining the whole (potentially huge) note.
_INSIGHT_EXCERPT_CHARS = 200


def _insight_excerpt(text: str | None, idea_id: int) -> dict:
    full = redact_text(text or "").strip()
    if len(full) <= _INSIGHT_EXCERPT_CHARS:
        return {"text": full}
    head = full[:_INSIGHT_EXCERPT_CHARS]
    cut = head.rfind(" ")
    excerpt = (head[:cut] if cut > 0 else head).rstrip() + "…"
    return {
        "text": excerpt,
        "truncated": True,
        "full_text_via": f"GET /api/v1/ideas/{idea_id}/notes",
    }


# --- Leaderboard helper (used only by leaderboard + digest) ---

def _build_leaderboard_response(
    metric: str, top: int, recent: int, tags: str | None, include_details: bool,
    descending: bool = True, max_open_ideas: int = 20, max_progression: int = 10,
    selection=None,
) -> dict:
    """Shared implementation for /leaderboard and /digest endpoints.
    ``selection``: a predicate from experiment_selection (filter / where)."""
    all_ideas = bindings.store.list_ideas()
    all_exps = bindings.store.list_all_experiments()
    if selection is not None:
        all_exps = [e for e in all_exps if selection(e)]

    idea_by_id: dict[int, dict] = {idea["id"]: idea for idea in all_ideas}
    exps_by_idea: dict[int, list[dict]] = {}
    for exp in all_exps:
        exps_by_idea.setdefault(exp["idea_id"], []).append(exp)

    def _idea_desc(idea_id: int) -> str | None:
        idea = idea_by_id.get(idea_id)
        return _description_short(idea["description"]) if idea else None

    def _public_meta(exp: dict) -> dict:
        return client_data({
            k: v for k, v in (exp.get("meta") or {}).items()
            if k not in ("git_branch", "git_commit", "worktree")
        })

    def _last_activity(idea_exps: list[dict]) -> str | None:
        stamps = (e.get("finished_at") or e.get("started_at") or e.get("created_at") for e in idea_exps)
        return max((stamp for stamp in stamps if isinstance(stamp, str) and stamp), default=None)

    open_ideas = []
    for idea in all_ideas:
        if idea.get("status") != "active":
            continue
        idea_exps = exps_by_idea.get(idea["id"], [])
        open_ideas.append({
            "id": idea["id"],
            "description": _description_short(idea["description"]),
            "source": idea.get("source", "agent"),
            "priority": idea.get("priority", "normal"),
            "running_experiments": sum(1 for e in idea_exps if e.get("status") == "running"),
            "pending_experiments": sum(1 for e in idea_exps if e.get("status") == "pending"),
            "last_activity": _last_activity(idea_exps),
        })
    # Cap to the N most recently active — sorting puts ideas with current
    # work at the top so older inactive-but-still-"active" ideas don't bloat
    # the response.
    open_ideas_total = len(open_ideas)
    open_ideas.sort(key=lambda i: i.get("last_activity") or "", reverse=True)
    if open_ideas_total > max_open_ideas:
        open_ideas = open_ideas[:max_open_ideas]

    running_experiments = []
    for exp in all_exps:
        if exp.get("status") != "running":
            continue
        running_experiments.append({
            "experiment_id": exp["id"],
            "label": exp.get("label"),
            "idea_id": exp["idea_id"],
            "idea_description": _idea_desc(exp["idea_id"]),
            "description": _description_short(exp.get("description")),
            "tags": exp.get("tags", []),
            "started_at": exp.get("started_at"),
            "runtime": exp.get("runtime"),
        })
    running_experiments.sort(key=lambda e: e.get("started_at") or "", reverse=True)

    tag_list = [t.strip() for t in tags.split(",") if t.strip()] if tags else []
    filtered_exps = all_exps
    if tag_list:
        filtered_exps = [
            e for e in all_exps
            if all(t in (e.get("tags") or []) for t in tag_list)
        ]

    completed = [e for e in filtered_exps if e.get("status") == "completed" and e.get("metrics")]
    # Metric lookup uses resolve_metric so callers can address nested
    # paths via dot notation (e.g. "subagent.cache_hits"). Flat keys still
    # win on collision; see resolve_metric in deps.py.
    def _mv(e):  # short alias used several times below
        return resolve_metric(e.get("metrics"), metric)
    with_metric = [e for e in completed if isinstance(_mv(e), (int, float))]

    def _exp_label(e: dict) -> str:
        # Defensive: legacy records can have label=None on disk.
        return (e.get("label") or str(e.get("id") or ""))

    by_value = sorted(with_metric, key=lambda e: _mv(e), reverse=descending)
    leaderboard = []
    for exp in by_value[:top]:
        entry = {
            "experiment_id": exp["id"],
            "experiment_label": _exp_label(exp),
            "idea_id": exp["idea_id"],
            "idea_description": _idea_desc(exp["idea_id"]),
            "value": _mv(exp),
            "tags": exp.get("tags", []),
            "finished_at": exp.get("finished_at"),
        }
        if include_details:
            entry["all_metrics"] = exp.get("metrics", {})
            entry["settings"] = client_data(exp.get("meta", {}))
            entry["meta"] = _public_meta(exp)
            entry["experiment_description"] = exp.get("description")
        leaderboard.append(entry)

    by_time_desc = sorted(with_metric, key=lambda e: e.get("finished_at") or "", reverse=True)
    recent_out = []
    for exp in by_time_desc[:recent]:
        entry = {
            "experiment_id": exp["id"],
            "experiment_label": _exp_label(exp),
            "idea_id": exp["idea_id"],
            "idea_description": _idea_desc(exp["idea_id"]),
            "value": _mv(exp),
            "tags": exp.get("tags", []),
            "finished_at": exp.get("finished_at"),
        }
        if include_details:
            entry["all_metrics"] = exp.get("metrics", {})
            entry["settings"] = client_data(exp.get("meta", {}))
            entry["experiment_description"] = exp.get("description")
        recent_out.append(entry)

    best_idea = None
    if by_value:
        best_exp = by_value[0]
        winning_idea = idea_by_id.get(best_exp["idea_id"])
        if winning_idea:
            insights = [_insight_excerpt(n["text"], winning_idea["id"]) for n in bindings.store.get_notes(winning_idea["id"], levels={"insight"})]
            best_idea = {
                "id": winning_idea["id"],
                "description": _description_short(winning_idea["description"]),
                "parent_ids": winning_idea.get("parent_ids", []),
                "branch": winning_idea.get("branch"),
                "conclusion": _description_short(winning_idea.get("conclusion")),
                "best_value": _mv(best_exp),
                "key_insights": insights[:3],
                "branch_from_this": f"POST /ideas/new with parent_ids=[{winning_idea['id']}]",
            }

    minimize = not descending
    direction = "lower_is_better" if minimize else "higher_is_better"

    by_time_asc = sorted(with_metric, key=lambda e: e.get("finished_at") or "")
    progression = []
    running_best = None
    for exp in by_time_asc:
        v = _mv(exp)
        improved = running_best is None or (v < running_best if minimize else v > running_best)
        if improved:
            running_best = v
            progression.append({
                "experiment_id": exp["id"],
                "experiment_label": _exp_label(exp),
                "idea_id": exp["idea_id"],
                "idea_description": _idea_desc(exp["idea_id"]),
                "value": v,
                "finished_at": exp.get("finished_at"),
            })
    # Cap to the most recent N improvements — older improvements are still
    # implied by the surviving entries.
    progression_total = len(progression)
    if progression_total > max_progression:
        progression = progression[-max_progression:]

    key_insights = []
    for idea in all_ideas:
        for note in bindings.store.get_notes(idea["id"], levels={"insight"}):
            key_insights.append({
                **_insight_excerpt(note["text"], idea["id"]),
                "idea_id": idea["id"],
                "created_at": note.get("created_at"),
            })
    key_insights.sort(key=lambda n: n.get("created_at", ""), reverse=True)

    # Extract a search keyword from the best idea's description
    search_hint = None
    if best_idea:
        desc = best_idea.get("description") or ""
        # Pick the longest non-stopword from the description as a search keyword
        stopwords = {"the", "a", "an", "and", "or", "for", "with", "from", "to", "in", "on", "by", "of", "is", "it", "as", "at", "this", "that", "all", "no", "not", "use", "try", "new", "idea"}
        words = [w.strip("()[]{}:,.'\"") for w in desc.lower().split() if len(w) > 2]
        keywords = [w for w in words if w not in stopwords and w.isalpha()]
        if keywords:
            # Prefer longer, more specific words
            kw = sorted(keywords, key=len, reverse=True)[0]
            search_hint = {
                "action": f"GET /ideas/search?q={kw}",
                "description": f"Find all ideas related to '{kw}' before branching",
            }
    if not search_hint:
        search_hint = {
            "action": "GET /ideas/search?q=keyword",
            "description": "Search for related ideas before branching",
        }

    return {
        "next_step": search_hint,
        "metric": metric,
        "direction": direction,
        "best_idea": best_idea,
        "leaderboard": leaderboard,
        "total_experiments_with_metric": len(with_metric),
        "open_ideas": open_ideas,
        "open_ideas_total": open_ideas_total,
        "running_experiments": running_experiments,
        "recent": recent_out,
        "progression": progression,
        "progression_total": progression_total,
        "key_insights": key_insights[:5],
        "key_insights_total": len(key_insights),
    }


# --- Endpoints ---

def _resolve_descending(metric: str, sort: str | None) -> bool:
    """Explicit ``sort`` wins; otherwise follow the metric's configured direction."""
    if sort:
        return sort.lower() != "asc"
    return metric_direction(metric) != "minimize"


@router.get("/leaderboard")
def get_leaderboard(
    metric: str = Query(..., description="Metric to rank by (e.g. accuracy, accuracy_per_mtoken)"),
    top: int = Query(default=10, description="Number of top experiments to show"),
    recent: int = Query(default=10, description="Number of most recent experiments to show"),
    tags: str | None = Query(default=None, description="Comma-separated tags — experiments must have ALL of them (AND filter)"),
    include_details: bool = Query(default=False, description="Include per-problem metrics and experiment settings/meta"),
    sort: str | None = Query(default=None, description="Sort order: 'desc' (highest first) or 'asc' (lowest first). Defaults to the metric's configured direction (see /config/metric-directions)."),
    max_open_ideas: int = Query(default=20, description="Cap on the open_ideas list (most recently active first)"),
    max_progression: int = Query(default=10, description="Cap on the progression list (most recent improvements)"),
    filter: str | None = Query(default=None, description=FILTER_QUERY_DOC),
    where: str | None = Query(default=None, description=WHERE_QUERY_DOC),
):
    """Get a compact, metric-focused research leaderboard.

    Returns three sections ranked by the given metric:
    1. **Leaderboard** -- top N experiments sorted by metric value
    2. **Recent** -- most recent N experiments with their metric value
    3. **Progression** -- timeline of when the global best was beaten

    Without ``sort``, ranking follows the metric's direction (custom overrides
    in /config/metric-directions, else name heuristics: loss/latency/... are
    lower-is-better). Pass ``sort=asc``/``sort=desc`` to force an order.

    Plus: open ideas, running experiments, key insights, and the best idea
    for this metric. Use ``tags=`` to scope to a subset of experiments.
    Set ``include_details=true`` to get full metrics, settings/meta, and
    experiment descriptions for each leaderboard and recent entry.

    Example:
        GET /api/v1/leaderboard?metric=score&sort=desc
        GET /api/v1/leaderboard?metric=convergence_gap&sort=asc&top=5
        GET /api/v1/leaderboard?metric=score&filter=long
        GET /api/v1/leaderboard?metric=score&where=meta.MAX_WALL_SECONDS%20%3E%3D%209000
    """
    descending = _resolve_descending(metric, sort)
    return _build_leaderboard_response(
        metric, top, recent, tags, include_details, descending=descending,
        max_open_ideas=max_open_ideas, max_progression=max_progression,
        selection=experiment_selection(filter, where),
    )


@router.get("/leaderboard/search")
def leaderboard_with_search(
    metric: str = Query(default="score", description="Metric to rank by"),
    q: str = Query(default="", description="Comma-separated keywords to search for in idea descriptions"),
    top: int = Query(default=10, description="Number of top experiments to show"),
    sort: str | None = Query(default=None, description="Sort order: 'desc' (highest first) or 'asc' (lowest first). Defaults to the metric's configured direction (see /config/metric-directions)."),
    max_open_ideas: int = Query(default=5, description="Cap on the open_ideas list (most recently active first)"),
    max_progression: int = Query(default=5, description="Cap on the progression list (most recent improvements)"),
    max_search_results: int = Query(default=5, description="Cap on idea search_results when q is provided"),
    search_notes_limit: int = Query(
        default=3,
        description="Max notes per search result (most-recent; 0 = all). "
                    "Ignored when search_experiments=true.",
    ),
    search_experiments: bool = Query(
        default=False,
        description="Include full experiment arrays in search results. "
                    "WARNING: can make the response very large (100 KB+). "
                    "Default false — experiment_summary is always included.",
    ),
    fields: str | None = Query(
        default=None,
        description="Comma-separated top-level field projection (e.g. 'leaderboard,best_idea,next_step'). "
                    "Drops the rest of the response (open_ideas, progression, recent, key_insights, …) — "
                    "useful when the agent only needs the ranking and not every supporting section.",
    ),
    filter: str | None = Query(default=None, description=FILTER_QUERY_DOC),
    where: str | None = Query(default=None, description=WHERE_QUERY_DOC),
):
    """Combined leaderboard + search: see rankings and find related ideas in one call.

    Returns the full leaderboard plus search results for the given keywords.
    Use this endpoint to orient yourself in one call instead of calling
    /leaderboard and /ideas/search separately.

    **Search results are slim by default** (no experiments array, 3 notes).
    Each result includes ``experiment_summary`` with aggregate counts and best
    score.  To get experiments use ``search_experiments=true`` (large response)
    or call ``GET /ideas/{id}`` on the specific idea.

    Example:
        GET /api/v1/leaderboard/search?metric=score&sort=desc
        GET /api/v1/leaderboard/search?fields=leaderboard,best_idea
        GET /api/v1/leaderboard/search?q=think&search_notes_limit=5
    """
    descending = _resolve_descending(metric, sort)
    leaderboard = _build_leaderboard_response(
        metric, top, 5, None, False, descending=descending,
        max_open_ideas=max_open_ideas, max_progression=max_progression,
        selection=experiment_selection(filter, where),
    )
    searched_keywords = set()
    if q.strip():
        keywords = [k.strip() for k in q.split(",") if k.strip()]
        searched_keywords = {k.lower() for k in keywords}
        search_results = bindings.store.search_ideas_by_keywords(
            keywords,
            include_experiments=search_experiments,
            notes_limit=search_notes_limit,
        )
        leaderboard["search_results_total"] = len(search_results)
        leaderboard["search_results"] = search_results[:max_search_results]
        leaderboard["search_query"] = q
    # Suggest searching for a keyword found in top leaderboard entries but not yet searched
    if searched_keywords:
        stopwords = {"the", "a", "an", "and", "or", "for", "with", "from", "to", "in", "on", "by", "of", "is", "it", "as", "at", "this", "that", "all", "no", "not", "use", "try", "new", "idea"}
        alt_keywords = []
        for entry in leaderboard.get("leaderboard", [])[:5]:
            desc = (entry.get("idea_description") or "").lower()
            words = [w.strip("()[]{}:,.'\"") for w in desc.split() if len(w) > 3]
            for w in words:
                if w.isalpha() and w not in stopwords and w not in searched_keywords and w not in alt_keywords:
                    alt_keywords.append(w)
        if alt_keywords:
            next_kw = sorted(alt_keywords, key=len, reverse=True)[0]
            leaderboard["next_step"] = {
                "action": f"GET /api/v1/ideas/search?q={next_kw}",
                "description": f"Search for '{next_kw}' ideas to compare approaches",
            }
    return project_fields(leaderboard, fields)


# ---------------------------------------------------------------------------
# Aggregation + comparison (variance-aware)
# ---------------------------------------------------------------------------

def _median(xs: list[float]) -> float:
    s = sorted(xs)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def _percentile(xs: list[float], p: float) -> float:
    """Linear-interpolation percentile (NumPy default), p in [0, 1]."""
    if not xs:
        return 0.0
    s = sorted(xs)
    if len(s) == 1:
        return s[0]
    pos = p * (len(s) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(s) - 1)
    frac = pos - lo
    return s[lo] + (s[hi] - s[lo]) * frac


def _aggregate_metric(values: list[float]) -> dict:
    """Summary stats for a single group of metric values."""
    n = len(values)
    if n == 0:
        return {"n": 0}
    if n == 1:
        v = values[0]
        return {"n": 1, "median": v, "mean": v, "std": 0.0, "min": v, "max": v}
    mean = sum(values) / n
    var = sum((x - mean) ** 2 for x in values) / max(n - 1, 1)
    std = var ** 0.5
    return {
        "n": n,
        "median": _median(values),
        "mean": mean,
        "std": std,
        "min": min(values),
        "max": max(values),
        "p25": _percentile(values, 0.25),
        "p75": _percentile(values, 0.75),
    }


def _bootstrap_diff_medians(
    a: list[float], b: list[float], n_resamples: int = 1000, seed: int = 42,
) -> dict:
    """Bootstrap CI on (median(a) - median(b)). Returns observed delta + 95% CI."""
    import random
    if not a or not b:
        return {"observed_delta": None, "ci95_lo": None, "ci95_hi": None,
                "n_resamples": 0}
    rng = random.Random(seed)
    deltas: list[float] = []
    la, lb = len(a), len(b)
    for _ in range(n_resamples):
        sa = [a[rng.randrange(la)] for _ in range(la)]
        sb = [b[rng.randrange(lb)] for _ in range(lb)]
        deltas.append(_median(sa) - _median(sb))
    deltas.sort()
    return {
        "observed_delta": _median(a) - _median(b),
        "ci95_lo": deltas[int(0.025 * n_resamples)],
        "ci95_hi": deltas[int(0.975 * n_resamples) - 1],
        "n_resamples": n_resamples,
    }


def _resolve_selector(selector: str, metric: str) -> tuple[list[float], list[dict]]:
    """Parse 'tag:foo' / 'idea:5' / 'filter:<saved>' / 'where:<expr>' / 'all' and
    return (numeric values, exp summaries).

    Honours dot-notation metric paths (e.g. ``subagent.cache_hits``) via
    resolve_metric.
    """
    all_exps = [
        e for e in bindings.store.list_all_experiments()
        if e.get("status") == "completed"
        and isinstance(resolve_metric(e.get("metrics"), metric), (int, float))
    ]
    sel = (selector or "").strip()
    if not sel or sel == "all":
        matched = all_exps
    elif sel.startswith("tag:"):
        wanted = sel[4:].strip()
        matched = [e for e in all_exps if wanted in (e.get("tags") or [])]
    elif sel.startswith("idea:"):
        try:
            wanted_id = int(sel[5:])
            matched = [e for e in all_exps if e.get("idea_id") == wanted_id]
        except ValueError:
            matched = []
    elif sel.startswith("filter:") or sel.startswith("where:"):
        kind, _, value = sel.partition(":")
        pred = experiment_selection(value if kind == "filter" else None, value if kind == "where" else None)
        matched = all_exps if pred is None else [e for e in all_exps if pred(e)]
    else:
        # Fallback: treat as a tag for convenience
        matched = [e for e in all_exps if sel in (e.get("tags") or [])]
    values = [float(resolve_metric(e.get("metrics"), metric)) for e in matched]
    summaries = [
        {
            "experiment_label": e.get("label") or str(e.get("id")),
            "idea_id": e.get("idea_id"),
            "value": resolve_metric(e.get("metrics"), metric),
            "tags": e.get("tags") or [],
        }
        for e in matched
    ]
    return values, summaries


@router.get("/leaderboard/aggregate")
def leaderboard_aggregate(
    metric: str = Query(..., description="Metric to aggregate (must be numeric)"),
    group_by: str = Query(default="tag", description="'tag' or 'idea'"),
    tags: str | None = Query(default=None, description="Comma-separated tag filter (AND)"),
    top: int = Query(default=20, description="Cap on returned groups (most populous first)"),
    filter: str | None = Query(default=None, description=FILTER_QUERY_DOC),
    where: str | None = Query(default=None, description=WHERE_QUERY_DOC),
):
    """Per-group summary stats for a metric: median / mean / std / min / max / p25 / p75 / n.

    Useful for "what's the noise floor on tag X?" without fetching every
    experiment. Experiments with multiple tags appear in multiple groups
    when ``group_by=tag``.

    Example:
        GET /api/v1/leaderboard/aggregate?metric=score&group_by=tag
        -> {"groups": [{"key": "baseline", "stats": {n: 5, median: 0.42, ...}}, ...]}
    """
    if group_by not in ("tag", "idea"):
        raise HTTPException(400, "group_by must be 'tag' or 'idea'")

    tag_filter = [t.strip() for t in (tags or "").split(",") if t.strip()]
    selection = experiment_selection(filter, where)
    groups: dict[str, list[float]] = {}
    for exp in bindings.store.list_all_experiments():
        if exp.get("status") != "completed":
            continue
        value = resolve_metric(exp.get("metrics"), metric)
        if not isinstance(value, (int, float)):
            continue
        experiment_tags = exp.get("tags") or []
        if not all(tag in experiment_tags for tag in tag_filter) or (selection and not selection(exp)):
            continue
        keys = experiment_tags if group_by == "tag" else [f"idea/{exp.get('idea_id')}"]
        for key in keys:
            groups.setdefault(key, []).append(float(value))

    largest_groups = sorted(groups.items(), key=lambda group: len(group[1]), reverse=True)[:top]
    rows = [
        {"key": k, "stats": _aggregate_metric(v)}
        for k, v in largest_groups
    ]

    return {
        "metric": metric,
        "metric_direction": metric_direction(metric),
        "group_by": group_by,
        "tags_filter": tag_filter,
        "groups_total": len(groups),
        "groups": rows,
    }


@router.get("/leaderboard/compare")
def leaderboard_compare(
    a: str = Query(..., description="Selector A — 'tag:<name>', 'idea:<id>', 'filter:<saved filter>', 'where:<expression>', or 'all'"),
    b: str = Query(..., description="Selector B — same format"),
    metric: str = Query(default="score", description="Metric to compare on"),
    n_resamples: int = Query(default=1000, description="Bootstrap resamples"),
):
    """Compare two selections via bootstrap-on-difference-of-medians.

    Returns the observed median delta (a - b), a 95% CI from N bootstrap
    resamples, and a verdict that respects the metric's direction:

      - **real_improvement** — CI excludes 0 in the favourable direction
      - **regression**       — CI excludes 0 in the unfavourable direction
      - **inconclusive**     — CI straddles 0

    Selectors:
      tag:<name>   all completed experiments tagged with <name>
      idea:<id>    all completed experiments under idea <id>
      all          everything completed

    Example:
        GET /api/v1/leaderboard/compare?metric=score&a=tag:baseline&b=tag:new
        -> {"a": {...}, "b": {...}, "delta": {"observed": 0.07, "ci95_lo": 0.02, "ci95_hi": 0.11},
            "verdict": "real_improvement", ...}
    """
    a_values, a_summaries = _resolve_selector(a, metric)
    b_values, b_summaries = _resolve_selector(b, metric)
    boot = _bootstrap_diff_medians(a_values, b_values, n_resamples=n_resamples)

    direction = metric_direction(metric)  # "minimize" or "maximize"
    higher_is_better = direction == "maximize"
    lo, hi = boot.get("ci95_lo"), boot.get("ci95_hi")
    if lo is None or hi is None:
        verdict = "insufficient_data"
    elif higher_is_better:
        if lo > 0:
            verdict = "real_improvement"   # a strictly > b in favourable dir
        elif hi < 0:
            verdict = "regression"
        else:
            verdict = "inconclusive"
    else:  # minimize: lower is better, so a < b means "a improved"
        if hi < 0:
            verdict = "real_improvement"
        elif lo > 0:
            verdict = "regression"
        else:
            verdict = "inconclusive"

    return {
        "metric": metric,
        "metric_direction": direction,
        "a": {"selector": a, "stats": _aggregate_metric(a_values),
              "experiments": a_summaries[:50]},
        "b": {"selector": b, "stats": _aggregate_metric(b_values),
              "experiments": b_summaries[:50]},
        "delta": {
            "observed": boot.get("observed_delta"),
            "ci95_lo": lo,
            "ci95_hi": hi,
            "n_resamples": boot.get("n_resamples"),
            "interpretation": (
                "delta = median(A) - median(B); CI excluding 0 in the favourable "
                "direction (per metric_direction) implies a real change."
            ),
        },
        "verdict": verdict,
    }


@router.get("/digest")
def get_digest_compat(
    metric: str = Query(..., description="Metric to rank by"),
    top: int = Query(default=10, description="Number of top experiments to show"),
    recent: int = Query(default=10, description="Number of most recent experiments to show"),
    tags: str | None = Query(default=None, description="Comma-separated tags"),
    include_details: bool = Query(default=False, description="Include per-problem metrics and settings"),
    filter: str | None = Query(default=None, description=FILTER_QUERY_DOC),
    where: str | None = Query(default=None, description=WHERE_QUERY_DOC),
):
    """Deprecated alias for ``/leaderboard``. Use ``/leaderboard`` instead."""
    return _build_leaderboard_response(
        metric, top, recent, tags, include_details,
        descending=_resolve_descending(metric, None),
        selection=experiment_selection(filter, where),
    )


@router.get("/wait")
async def wait_for_experiment(
    request: Request,
    timeout: float = Query(default=3600, le=86400),
    experiment_id: str | None = Query(default=None, description="Global ID or label (e.g. '4' or '1.2')"),
    idea_id: int | None = Query(default=None),
    compare: bool = Query(default=False, description="Include best-score comparison across all experiments (requires full scan, off by default)."),
):
    """Long-poll until an experiment finishes.

    Blocks until a matching experiment completes, fails, or is cancelled, then
    returns the result. Use ``?experiment_id=4`` to wait for a specific
    experiment, ``?idea_id=1`` to wait for any experiment under that idea, or
    neither to wait for any experiment globally. The ``?timeout`` parameter
    (default 3600s, max 86400s) controls how long to wait before returning a
    timeout response.

    **Preferred usage for agents:** run ``the-lab wait <label>`` as a
    background shell command instead of calling this endpoint directly. The CLI
    command exits with code 0 (completed) or 1 (failed) and prints a compact
    JSON result, so the agent is notified automatically when the experiment
    finishes without blocking a tool call slot:

        the-lab wait 3.15 --port 9009
        # exits with the result JSON on stdout; run_in_background=True in Claude Code

    Calling this endpoint directly is fine for simple sequential flows, but the
    CLI approach lets the agent continue working on other tasks while waiting.

    Example:
        GET /api/v1/wait?experiment_id=4&timeout=300
        -> {"status": "completed", "experiment": {"id": 4, "metrics": {...}, ...},
            "current_branch": "idea/1", "idea_id": 1, ...}
    """
    # Resolve label to global ID if needed
    resolved_exp_id = None
    if experiment_id is not None:
        try:
            exp = bindings.store.resolve_experiment(str(experiment_id))
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        if exp:
            resolved_exp_id = exp["id"]
        else:
            raise HTTPException(404, f"experiment '{experiment_id}' not found")
    # Pull the caller's agent + role from the request so wait_any wakes on
    # messages addressed to them (in addition to experiment events).
    from .. import agents as _agents_mod
    _agent_id = getattr(request.state, "agent_id", None)
    _agent_role = None
    if _agent_id:
        _entry = _agents_mod.lookup_agent(bindings.repo_dir, _agent_id) or {}
        _agent_role = _entry.get("role")

    result = await bindings.runner.wait_any(
        timeout=timeout,
        experiment_id=resolved_exp_id,
        idea_id=idea_id,
        agent_id=_agent_id,
        agent_role=_agent_role,
    )
    # This handler is async: git subprocesses (and NFS writes) here would run
    # on the event loop and stall every other request, so push them off-loop.
    result["current_branch"] = await run_in_threadpool(get_current_branch, cwd=bindings.repo_dir)
    exp = result.get("experiment")
    if exp:
        result.update(_idea_context(exp.get("idea_id")))
        # Concise branch diff: which files changed and +/- line counts only.
        # Full patch available via GET /ideas/{id}/diff if needed.
        diff_summary = await run_in_threadpool(_branch_diff_summary, exp.get("idea_id"))
        if diff_summary:
            result["branch_diff"] = diff_summary
        exp_label = exp.get("label", str(exp["id"]))
        metrics = exp.get("metrics") or {}
        current_score = None
        for key in ("score", "accuracy", "final_score"):
            if key in metrics:
                current_score = metrics[key]
                break

        # Best-score comparison is opt-in (?compare=true) because it requires
        # scanning all experiments across all ideas on every /wait call.
        best_score = None
        best_exp_label = None
        if compare and current_score is not None:
            best_exp_id = None
            for idea in bindings.store.list_ideas():
                for e in bindings.store.list_experiments(idea["id"]):
                    if e["id"] == exp.get("id"):
                        continue
                    em = e.get("metrics") or {}
                    for key in ("score", "accuracy", "final_score"):
                        if key in em and (best_score is None or em[key] > best_score):
                            best_score = em[key]
                            best_exp_id = e["id"]
                            best_exp_label = e.get("label", str(e["id"]))
            if best_score is not None:
                result["progress"] = {
                    "this_score": current_score,
                    "best_score": best_score,
                    "best_experiment_id": best_exp_id,
                    "best_experiment_label": best_exp_label,
                    "is_new_best": current_score > best_score,
                    "delta": round(current_score - best_score, 6),
                }

        # If experiment failed or scored poorly, point to /log for diagnosis
        if exp.get("status") == "failed":
            result["diagnosis"] = (
                f"Experiment {exp_label} failed. "
                f"Read the log for error details: GET /api/v1/experiments/{exp_label}/log?tail=50"
            )
        elif compare and current_score is not None and best_score is not None and current_score < best_score:
            result["diagnosis"] = (
                f"Score {current_score} is below best {best_score}. "
                f"Check the log for clues: GET /api/v1/experiments/{exp_label}/log"
            )
        # Auto-log experiment result as observation notes
        idea_id_val = exp.get("idea_id")
        if idea_id_val and exp.get("status") in ("completed", "failed"):
            note_text = f"Experiment {exp_label}: "
            if exp.get("status") == "failed":
                note_text += f"FAILED — {exp.get('error', 'unknown error')}"
            elif current_score is not None:
                note_text += f"score={current_score}"
            else:
                note_text += "completed (no score metric)"
            await run_in_threadpool(bindings.store.add_note, idea_id_val, note_text, level="observation")
            # Second note: comparison analysis
            if current_score is not None and best_score is not None:
                if current_score > best_score:
                    comparison = f"Experiment {exp_label} achieved NEW BEST score (+{current_score - best_score:.4f} over previous best {best_score})"
                else:
                    comparison = f"Experiment {exp_label} scored {current_score} vs best {best_score} (delta={current_score - best_score:.4f}) — consider a different approach"
                await run_in_threadpool(bindings.store.add_note, idea_id_val, comparison, level="observation")
            elif exp.get("status") == "failed":
                await run_in_threadpool(
                    bindings.store.add_note, idea_id_val,
                    f"Experiment {exp_label} needs debugging — check logs with GET /experiments/log",
                    level="debug")
    return result


@router.get("/backlog")
def get_backlog(
    request: Request,
    fields: str | None = Query(
        default=None,
        description="Comma-separated top-level field projection, e.g. "
                    "'current_branch,total_pending,total_running,active_count' — "
                    "skips the per-idea list (~800 KB on a large lab).",
    ),
):
    """Get an overview of active work and the suggestion backlog.

    Returns the current git branch, all active ideas with per-idea experiment
    counts (running, pending, completed, failed), and all suggested ideas
    waiting for adoption. Each active idea includes ``claimed_by`` — other live
    agents currently working on that idea — so agents can avoid collisions.

    Example:
        GET /api/v1/backlog
        -> {"current_branch": "idea/3", "total_running": 1, "total_pending": 2,
            "active_ideas": [{"id": 3, "description": "...", "running_experiments": 1,
                               "claimed_by": [{"agent_id": "abc12", "role": "default"}]}, ...],
            "suggested_ideas": [{"id": 5, "description": "...", "priority": "high", ...}]}
    """
    caller_agent_id = getattr(request.state, "agent_id", None)
    current = get_current_branch(cwd=bindings.repo_dir)
    ideas = bindings.store.list_ideas(status="active")
    # Agent -> branch map built ONCE (one HEAD read per agent); the per-idea
    # lookup below is then a dict hit instead of agents × git forks.
    claims_by_branch = _agents_by_branch(exclude_agent_id=caller_agent_id)
    result = []
    total_running = 0
    total_pending = 0
    for idea in ideas:
        exps = bindings.store.list_experiments(idea["id"])
        pending = sum(1 for e in exps if e["status"] == "pending")
        running = sum(1 for e in exps if e["status"] == "running")
        completed = sum(1 for e in exps if e["status"] == "completed")
        failed = sum(1 for e in exps if e["status"] == "failed")
        total_running += running
        total_pending += pending
        entry: dict = {
            "id": idea["id"],
            "description": idea["description"],
            "source": idea.get("source", "agent"),
            "pending_experiments": pending,
            "running_experiments": running,
            "completed_experiments": completed,
            "failed_experiments": failed,
        }
        claimed = _agents_on_idea(idea["id"], by_branch=claims_by_branch)
        if claimed:
            entry["claimed_by"] = claimed
        result.append(entry)
    suggested = bindings.store.list_ideas(status="suggested")
    suggested_items = [
        {"id": s["id"], "description": s["description"],
         "priority": s.get("priority", "normal"), "resources": s.get("resources", [])}
        for s in suggested
    ]
    resp: dict = {
        "current_branch": current,
        "active_ideas": result,
        "active_count": len(result),
        "suggested_ideas": suggested_items,
        "total_running": total_running,
        "total_pending": total_pending,
    }
    task = _read_task()
    if task:
        resp["current_task"] = task
    return project_fields(resp, fields)


_OrientField = Literal[
    "current_branch", "ideas_active", "experiments_completed", "experiments_running",
    "experiments_failed", "tags_filter", "selection", "status", "recommendation",
    "next_step", "alternatives", "running_experiment_labels", "then", "failures",
    "suggested_ideas", "tag_health", "known_metric_keys", "metric_hint", "filter_hint",
    "active_threads", "active_threads_total", "active_threads_hint",
]
_ORIENT_FIELDS: tuple[str, ...] = get_args(_OrientField)
_ORIENT_STATE_FIELDS = frozenset({
    "status", "recommendation", "next_step", "alternatives",
    "running_experiment_labels", "then", "failures",
})


@dataclass(frozen=True)
class _OrientSections:
    """Dependencies for independent orientation response sections.

    This describes work, rather than response filtering: related state fields
    share one experiment pass, while live branch and caller-specific threads
    stay outside any cached response.
    """

    fields: frozenset[str] | None

    def wants(self, field: _OrientField) -> bool:
        return self.fields is None or field in self.fields

    @property
    def state(self) -> bool:
        return self.fields is None or bool(self.fields & _ORIENT_STATE_FIELDS)

    @property
    def threads(self) -> bool:
        return self.fields is None or bool(self.fields & {"active_threads", "active_threads_total", "active_threads_hint"})

    @classmethod
    def for_fields(cls, fields: set[str] | None) -> _OrientSections:
        return cls(None if fields is None else frozenset(fields))


def _orient_data(
    request: Request,
    tags: str | None = Query(default=None, description="Comma-separated tags to filter completed experiments and active ideas (running experiments always shown)"),
    filter: str | None = Query(default=None, description=FILTER_QUERY_DOC),
    where: str | None = Query(default=None, description=WHERE_QUERY_DOC),
    include_fields: set[str] | None = None,
):
    """Get a compact orientation summary with recommended next action.

    Returns current state and a clear recommendation for what to do next.
    Use ``?tags=swarm-5,held-out`` to filter completed counts and active ideas
    to experiments matching ALL specified tags. Running experiments and
    suggested ideas are always shown regardless of tag filter.

    Example:
        GET /api/v1/orient?tags=held-out
        -> {"current_branch": "idea/3", "status": "has_running",
            "recommendation": "Wait for experiment 1.3 to finish",
            "next_step": "GET /api/v1/wait?experiment_id=1.3", "ideas_active": 2,
            "tags_filter": ["held-out"]}
    """
    tag_filter = {t.strip() for t in tags.split(",") if t.strip()} if tags else set()

    selection = experiment_selection(filter, where)

    def _exp_matches_tags(exp: dict) -> bool:
        if selection is not None and not selection(exp):
            return False
        if not tag_filter:
            return True
        exp_tags = set(exp.get("tags") or [])
        return tag_filter.issubset(exp_tags)

    sections = _OrientSections.for_fields(include_fields)
    # Preserve validation of filter/where even when only independent sections
    # are selected; the predicate itself is only needed for completed records.
    include_completed = sections.state or sections.wants("experiments_completed")
    include_running = sections.state or sections.wants("experiments_running")
    include_failed = sections.state or sections.wants("experiments_failed")
    filtered_active = sections.wants("ideas_active") and bool(tag_filter or selection is not None)
    scan_experiments = include_completed or include_running or include_failed or filtered_active
    all_ideas = bindings.store.list_ideas() if scan_experiments or sections.wants("ideas_active") else []

    # Always collect ALL running/pending (unfiltered)
    all_running = []
    all_pending = []
    failed_count = 0
    # Filtered by tags: completed experiments and active ideas with matching experiments
    completed_count = 0
    filtered_idea_ids = set()

    if scan_experiments:
        for idea in all_ideas:
            exps = bindings.store.list_experiments(idea["id"])
            idea_has_matching = False
            for e in exps:
                # Running/pending: collected from active ideas only.
                if idea["status"] == "active":
                    if include_running and e["status"] == "running":
                        all_running.append(e)
                    elif sections.state and e["status"] == "pending":
                        all_pending.append(e)
                # Failures include every idea, regardless of filters.
                if include_failed and e["status"] == "failed":
                    failed_count += 1
                if (include_completed or filtered_active) and e["status"] == "completed" and _exp_matches_tags(e):
                    completed_count += 1
                    if idea["status"] == "active":
                        idea_has_matching = True
            if idea["status"] == "active" and idea_has_matching:
                filtered_idea_ids.add(idea["id"])

    resp: dict = {}
    if sections.wants("current_branch"):
        resp["current_branch"] = get_current_branch(cwd=bindings.repo_dir)
    if sections.wants("ideas_active"):
        resp["ideas_active"] = len(filtered_idea_ids) if filtered_active else sum(i["status"] == "active" for i in all_ideas)
    if include_completed:
        resp["experiments_completed"] = completed_count
    if include_running:
        resp["experiments_running"] = len(all_running)
    if include_failed:
        resp["experiments_failed"] = failed_count
    if tag_filter:
        resp["tags_filter"] = sorted(tag_filter)
    if selection is not None:
        resp["selection"] = {"filter": filter, "where": where}

    # Preserve idea/creation order for running labels and the first pending action.
    if sections.state:
        if all_running:
            n = len(all_running)
            labels = [(e.get("label") or str(e["id"])) for e in all_running]
            resp["status"] = "has_running"
            if n == 1:
                resp["recommendation"] = f"Wait for experiment {labels[0]} to finish"
                resp["next_step"] = f"GET /api/v1/wait?experiment_id={labels[0]}"
            else:
                shown = ", ".join(labels[:5]) + (", …" if n > 5 else "")
                resp["recommendation"] = (
                    f"{n} experiments running ({shown}). You can wait for any to finish, "
                    "or branch a new idea / start a parallel experiment in the meantime."
                )
                resp["next_step"] = "GET /api/v1/wait  # blocks until any running experiment finishes"
                resp["alternatives"] = [
                    "POST /api/v1/ideas/new       # branch a new idea",
                    "POST /api/v1/ideas/{idea_id}/experiments  # start a parallel experiment under an existing active idea",
                ]
                resp["running_experiment_labels"] = labels
        elif failed_count and not completed_count:
            resp["status"] = "has_failures"
            resp["recommendation"] = (
                f"{failed_count} experiment(s) failed. "
                f"Read the logs to diagnose, then check the leaderboard."
            )
            resp["next_step"] = "GET /api/v1/experiments/log"
            resp["then"] = "GET /api/v1/leaderboard/search?metric=score"
        elif all_pending:
            exp = all_pending[0]
            resp["status"] = "has_pending"
            resp["recommendation"] = f"Start pending experiment {exp.get('label', exp['id'])}"
            resp["next_step"] = f"POST /api/v1/experiments/{exp.get('label', exp['id'])}/start"
        elif failed_count:
            resp["status"] = "has_failures_and_completions"
            resp["recommendation"] = "Check the leaderboard and search for related ideas."
            resp["next_step"] = "GET /api/v1/leaderboard/search?metric=score"
            resp["failures"] = {
                "count": failed_count,
                "action": "GET /api/v1/experiments/log",
                "message": f"{failed_count} experiment(s) failed — read logs to diagnose: GET /api/v1/experiments/log",
            }
        else:
            resp["status"] = "ready" if completed_count else "no_experiments"
            resp["recommendation"] = "Check the leaderboard and search for related ideas."
            resp["next_step"] = "GET /api/v1/leaderboard/search?metric=score"

    # Suggested ideas: always shown (unfiltered)
    suggested = bindings.store.list_ideas(status="suggested") if sections.wants("suggested_ideas") else []
    if suggested:
        resp["suggested_ideas"] = [
            {"id": s["id"], "description": s["description"], "priority": s.get("priority", "normal")}
            for s in suggested
        ]

    # Tag health: only when duplicate/messy tags exist (targeted at T8-like fixtures)
    include_tags = sections.wants("tag_health") or sections.wants("filter_hint")
    all_exps_orient = bindings.store.list_all_experiments() if (include_tags or sections.wants("known_metric_keys") or sections.wants("metric_hint")) else []
    tag_counts: dict[str, int] = {}
    if include_tags:
        for exp in all_exps_orient:
            for tag in exp.get("tags") or []:
                tag_counts[tag] = tag_counts.get(tag, 0) + 1
    if tag_counts and sections.wants("tag_health"):
        by_lower: dict[str, list[str]] = {}
        for tag in tag_counts:
            by_lower.setdefault(tag.lower().replace("-", "").replace("_", ""), []).append(tag)
        duplicates = {k: v for k, v in by_lower.items() if len(v) > 1}
        if duplicates:
            resp["tag_health"] = {
                "duplicates_detected": len(duplicates),
                "action": "GET /api/v1/experiments/tags then POST /api/v1/experiments/tags/rename to normalize",
                "variants": {variants[0]: variants for variants in duplicates.values()},
            }

    # Enumerate all metric keys seen across completed experiments so agents know
    # what to pass to ?metric=, /leaderboard, and /leaderboard/search.
    metric_key_counts: dict[str, int] = {}
    if sections.wants("known_metric_keys"):
        for exp in all_exps_orient:
            if exp.get("status") == "completed":
                for k in (exp.get("metrics") or {}):
                    metric_key_counts[k] = metric_key_counts.get(k, 0) + 1
    if metric_key_counts:
        # Sort by frequency descending so the most-used keys come first
        resp["known_metric_keys"] = sorted(
            metric_key_counts, key=lambda k: -metric_key_counts[k]
        )

    # Targeted hint: if convergence_gap metric exists, tell agent how to query it
    has_convergence_gap = sections.wants("metric_hint") and any(
        "convergence_gap" in (exp.get("metrics") or {})
        for exp in all_exps_orient
        if exp.get("status") == "completed"
    )
    if has_convergence_gap:
        resp["metric_hint"] = "convergence_gap is lower-is-better. Query: GET /api/v1/leaderboard/search?metric=convergence_gap&sort=asc"

    # Targeted hint: if multiple tags exist, suggest filtering
    if sections.wants("filter_hint") and len(tag_counts) >= 2:
        sample_tag = sorted(tag_counts.keys())[0]
        resp["filter_hint"] = f"Filter by approach: add ?tags={sample_tag} to /orient or /leaderboard/search"

    # Ongoing discussions the caller can see, so agents join existing threads
    # rather than re-broadcasting the same topic.
    agent_id = getattr(request.state, "agent_id", None)
    if agent_id and sections.threads:
        from .. import agents as agents_mod
        from .. import messages as messages_mod
        role = (agents_mod.lookup_agent(bindings.repo_dir, agent_id) or {}).get("role")
        resp.update(messages_mod.threads_digest(bindings.repo_dir, agent_id=agent_id, role=role, limit=3))

    return resp


@router.get("/orient/list")
def list_orient_keys(prefix: str = ""):
    """Discover orientation fields; metric names are at /experiments/list?prefix=metrics."""
    return key_catalog([], known=_ORIENT_FIELDS, prefix=prefix,
                       views={"summary": "recommendations, counters, three short suggestions", "full": "all"})


@router.get("/orient")
def orient(
    request: Request,
    tags: str | None = Query(default=None, description="Comma-separated tags"),
    filter: str | None = Query(default=None, description=FILTER_QUERY_DOC),
    where: str | None = Query(default=None, description=WHERE_QUERY_DOC),
    fields: Annotated[str | None, Query(description=FIELDS_HELP)] = None,
    view: Literal["full", "summary"] = "full",
):
    """Orientation and recommendations. /orient/list discovers fields; fields selects them."""
    if fields is not None and fields.strip() == "list":
        return list_orient_keys()
    names = field_names(fields)
    included = {name.split(".")[0] for name in names} if names is not None else None
    if included is None and fields is None and view == "summary":
        included = set(_ORIENT_FIELDS) - {"known_metric_keys", "tag_health"}
    data = _orient_data(request, tags, filter, where, include_fields=included)
    if names is not None:
        data = select(data, fields, known=_ORIENT_FIELDS)
    elif fields is None and view == "summary":
        suggestions = data.get("suggested_ideas", [])
        if suggestions:
            data["suggested_count"] = len(suggestions)
            data["suggested_ideas"] = [{**idea, "description": redacted_excerpt(idea["description"], 200)} for idea in suggestions[:3]]
        if "running_experiment_labels" in data:
            data["running_experiment_labels"] = data["running_experiment_labels"][:10]
        if "active_threads" in data:
            data["active_threads"] = [{**thread, "summary": redacted_excerpt(thread.get("summary") or "", 200)} for thread in data["active_threads"]]
        data["_more"] = "GET /api/v1/orient?fields=all; GET /api/v1/experiments/list?prefix=metrics"
    return conditional_json(request, data)


@router.get("/reference-index")
@cached_response(lambda: ())
def get_reference_index():
    """Small entity labels for messages and the monitor, without chart metrics."""
    return {
        "nodes": [{"id": idea["id"], "description": redacted_excerpt(idea.get("description") or "", 160),
                   "status": idea["status"], "parent_ids": idea.get("parent_ids", []),
                   "created_at": idea.get("created_at"), "source": idea.get("source", "agent")}
                  for idea in bindings.store.list_ideas()],
        "labels": [exp.get("label") or str(exp["id"]) for exp in bindings.store.list_all_experiments()],
    }


@router.get("/graph")
@cached_response(lambda: ())
def get_graph():
    """Get the full idea DAG for the dashboard visualization.

    Returns all ideas as nodes and their parent-child relationships as edges,
    forming a directed acyclic graph. Each node includes the idea's status,
    source, priority, whether it has running experiments, and time range
    information (first experiment start to last experiment finish). This
    powers the dashboard's graph and timeline views.

    Example:
        GET /api/v1/graph
        -> {"nodes": [{"id": 1, "description": "...", "status": "active",
                        "parent_ids": [], "has_running": true, ...}],
            "edges": [{"from": 1, "to": 3}]}
    """
    ideas = bindings.store.list_ideas()
    nodes = []
    for i in ideas:
        exps = bindings.store.list_experiments(i["id"])
        has_running = any(e["status"] == "running" for e in exps)
        has_queued = any(e["status"] in ("queued", "pending") for e in exps)
        # Time range: earliest start -> latest finish (for timeline view)
        starts = [e["started_at"] for e in exps if e.get("started_at")]
        finishes = [e["finished_at"] for e in exps if e.get("finished_at")]
        nodes.append({
            "id": i["id"],
            "description": i["description"],
            "status": i["status"],
            "source": i.get("source", "agent"),
            "priority": i.get("priority", "normal"),
            "has_running": has_running,
            "has_queued": has_queued,
            "created_at": i.get("created_at"),
            "first_start": min(starts) if starts else i.get("created_at"),
            "last_finish": max(finishes) if finishes else None,
            "parent_ids": i.get("parent_ids", []),
        })
    edges = []
    for idea in ideas:
        for pid in idea.get("parent_ids", []):
            edges.append({"from": pid, "to": idea["id"]})
    return {"nodes": nodes, "edges": edges}


# Progress files are re-read on every /chart-data call (one per running
# experiment). mtime-keyed cache: the NFS read + JSON parse happens only when
# the script actually wrote new progress. Pruned when it outgrows the set of
# running experiments by a wide margin.
_progress_read_cache: dict[str, tuple[int, dict | None]] = {}


def _read_progress_cached(path) -> dict | None:
    from .experiments import _published_file_path
    try:
        path, _ = _published_file_path(path.relative_to(bindings.repo_dir).as_posix(), repo_dir=bindings.repo_dir)
        mtime = path.stat().st_mtime_ns
    except (HTTPException, OSError, ValueError):
        return None
    key = str(path)
    hit = _progress_read_cache.get(key)
    if hit is not None and hit[0] == mtime:
        return hit[1]
    try:
        parsed = json.loads(path.read_text())
        if not isinstance(parsed, (dict, list)):
            parsed = None
    except (json.JSONDecodeError, OSError):
        parsed = None
    if len(_progress_read_cache) > 256:
        _progress_read_cache.clear()
    _progress_read_cache[key] = (mtime, parsed)
    return parsed


_ETAG_PROCESS_NONCE = secrets.token_hex(6)


def _chart_data_etag() -> str:
    """Cheap fingerprint of everything /chart-data renders.

    store.version covers ideas/experiments (same contract as cached_response);
    running experiments' progress files and metric_directions.json change
    outside the store, so their mtimes are folded in. A handful of stat()s
    instead of rebuilding + serializing + gzipping ~5 MB.
    """
    # store.version restarts at 0 with the process: the per-process nonce keeps
    # a browser's pre-restart ETag from matching a different post-restart state.
    parts = [_ETAG_PROCESS_NONCE, bindings.identity, str(bindings.store.version)]
    for exp in bindings.store.list_experiments_by_status("running"):
        try:
            m = (bindings.repo_dir / exp["script"].replace(".sh", ".progress")).stat().st_mtime_ns
        except (OSError, KeyError):
            m = 0
        parts.append(f"{exp.get('label')}:{m}")
    try:
        parts.append(str((bindings.repo_dir / ".the_lab" / "metric_directions.json").stat().st_mtime_ns))
    except OSError:
        parts.append("-")
    return 'W/"' + hashlib.blake2b("|".join(parts).encode(), digest_size=12).hexdigest() + '"'


_chart_data_last: tuple[str, dict] | None = None
_research_data_last: tuple[str, bytes, dict[str, bytes]] | None = None
_research_preview_last: tuple[str, bytes, dict[str, bytes]] | None = None
_research_display_last: tuple[str, bytes, dict[str, bytes]] | None = None
_research_text_last: tuple[str, bytes, dict[str, bytes]] | None = None
_research_text_suffix_last: tuple[str, bytes, dict[str, bytes]] | None = None
_research_display_suffix_last: tuple[str, bytes, dict[str, bytes]] | None = None
_research_known_suffix_last: tuple[str, bytes, dict[str, bytes]] | None = None
_research_display_known_suffix_last: tuple[str, bytes, dict[str, bytes]] | None = None
_research_data_lock = threading.Lock()
_RESEARCH_PREVIEW_CHARS = 160


def _research_text_version() -> str:
    return store_generation_token()


def _research_description_suffix(description: str | None, *, omitted: bool = False):
    """Reuse the exact published prefix, counting Unicode code points.

    Sanitize whole descriptions before splitting. Sanitizing isolated suffixes
    could interpret a cutoff fragment differently and prevent exact joins.
    """
    if description is None:
        return None
    full = redact_text(description)
    preview = "" if omitted else redact_text(redacted_excerpt(description, _RESEARCH_PREVIEW_CHARS))
    common = 0
    for before, after in zip(preview, full):
        if before != after:
            break
        common += 1
    return [common, full[common:]]


def _research_encoding(accept_encoding: str) -> str | None:
    """Prefer Brotli on ties, respecting coding weights and explicit vetoes.

    Identity is the fallback when no supported compression is acceptable;
    an explicit identity preference also competes with compression weights.
    """
    weights: dict[str, float] = {}
    for coding in accept_encoding.lower().split(","):
        name, *parameters = (part.strip() for part in coding.split(";"))
        if not name:
            continue
        quality = 1.0
        quality_seen = False
        for parameter in parameters:
            key, separator, value = parameter.partition("=")
            if key.strip() != "q":
                continue
            if quality_seen or not separator or not re.fullmatch(r"(?:0(?:\.[0-9]{0,3})?|1(?:\.0{0,3})?)", value.strip()):
                quality = 0.0
                break
            quality = float(value)
            quality_seen = True
        # Be conservative about contradictory duplicate entries: a q=0
        # entry must not be undone by a later entry or by the wildcard.
        weights[name] = min(weights.get(name, quality), quality)
    options = [(weights.get(name, weights.get("*", 0.0)), name) for name in ("br", "gzip")]
    if "identity" in weights:
        options.append((weights["identity"], "identity"))
    quality, encoding = max(options, key=lambda option: option[0])
    if quality > 0:
        return encoding
    if weights.get("identity", 0.0 if weights.get("*") == 0 else 1.0) > 0:
        return "identity"
    return None


def _chart_columns(rows: list[dict], *, omit: tuple[str, ...] = ()) -> dict:
    """Group values by field to keep related text inside gzip's dictionary."""
    fields = dict.fromkeys(key for row in rows for key in row if key not in omit)
    return {key: [row.get(key) for row in rows] for key in fields}


def _research_metric_columns(rows: list[dict]) -> dict:
    """Sparse metric columns preserve values while avoiding repeated key text.

    Row positions use nonnegative deltas. This is linear in the number of
    present metrics, rather than allocating every row x metric combination.
    """
    columns: dict[str, tuple[list[int], list]] = {}
    for index, row in enumerate(rows):
        for key, value in row.get("metrics", {}).items():
            indices, values = columns.setdefault(key, ([], []))
            indices.append(index)
            values.append(value)
    for indices, _ in columns.values():
        for index in range(len(indices) - 1, 0, -1):
            indices[index] -= indices[index - 1]
    return columns


@router.get("/dashboard/research-data")
def get_research_data(request: Request, view: Literal["full", "preview", "text"] = "full", version: str | None = None, text_format: Literal["full", "suffix-v1"] = "full", preview_format: Literal["standard", "display-v1"] = "standard", nodes: Literal["full", "known"] = "full"):
    """Columnar dashboard snapshot, lossless by default.

    ``view=preview`` bounds descriptions while preserving every graph/chart
    field. ``view=text&version=...`` supplies the exact complementary text for
    that store generation, or returns 409 so callers reconcile a full snapshot.
    Opt-in ``text_format=suffix-v1`` reuses published preview prefixes; the
    default text representation remains compatible with older dashboards.
    ``preview_format=display-v1`` keeps visible idea previews, transposes all
    metric values, and hydrates experiment text that first paint does not use.
    ``nodes=known`` on a versioned suffix request omits idea text that the
    focused Ideas list already supplied for that same complete Store generation.
    The regular graph/chart APIs retain their existing agent-facing contract.
    Cache the serialized/compressed representation as well as the data: warm
    requests must not repeat JSON encoding and compression on the threadpool.
    """
    global _research_data_last, _research_preview_last, _research_text_last, _research_text_suffix_last
    global _research_display_last, _research_display_suffix_last
    global _research_known_suffix_last, _research_display_known_suffix_last
    encoding = _research_encoding(",".join(request.headers.getlist("accept-encoding")))
    headers = {"Cache-Control": "private, no-cache", "Vary": "Accept-Encoding"}
    if encoding is None:
        return Response(status_code=406, headers=headers)
    text_version = _research_text_version()
    if view == "text" and version is not None and version != text_version:
        return Response(status_code=409, headers=headers)
    suffix = view == "text" and text_format == "suffix-v1"
    display = preview_format == "display-v1" and (view == "preview" or suffix)
    known_nodes = suffix and nodes == "known" and version is not None
    if view == "text":
        representation = "text-display-suffix-1" if display else "text-suffix-1" if suffix else "text-1"
        if known_nodes:
            representation += "-known"
        etag = f'W/"research-{representation}-{text_version}"'
    else:
        snapshot_etag = _chart_data_etag()
        representation = "preview-display-1" if display else f"{view}-2"
        etag = snapshot_etag.replace('W/"', f'W/"research-{representation}-')
    # A common weak ETag is valid across these semantically identical JSON
    # representations. GET's If-None-Match uses weak comparison.
    headers["ETag"] = etag
    if view == "preview":
        headers["X-The-Lab-Full-ETag"] = snapshot_etag.replace('W/"', 'W/"research-full-2-')
    validators = {tag.strip().removeprefix("W/") for tag in ",".join(request.headers.getlist("if-none-match")).split(",")}
    if "*" in validators or etag.removeprefix("W/") in validators:
        return Response(status_code=304, headers=headers)
    with _research_data_lock:
        last = {"full": _research_data_last,
                "preview": _research_display_last if display else _research_preview_last,
                "text": (_research_display_known_suffix_last if display else _research_known_suffix_last) if known_nodes else
                _research_display_suffix_last if display else _research_text_suffix_last if suffix else _research_text_last}[view]
        if last is None or last[0] != etag:
            graph = get_graph()
            chart = _build_chart_data()
            sections = (("nodes", graph["nodes"]), ("experiments", chart["experiments"]), ("running", chart["running"]))
            # If hydration is needed anyway, experiment descriptions can wait:
            # graph labels/tooltips and the table use the parent idea text.
            # A short lab still gets every exact description in one request.
            omit_experiment_text = display and any(
                not isinstance(row.get("description"), str) or len(row["description"]) > _RESEARCH_PREVIEW_CHARS
                for _, rows in sections for row in rows)
            data: dict[str, object]
            if view == "text":
                data = {"text_version": text_version, **{
                    key: _chart_columns([{"id": row["id"], "description": _research_description_suffix(row.get("description"), omitted=omit_experiment_text and key != "nodes") if suffix else row.get("description")} for row in rows])
                    for key, rows in sections if not (known_nodes and key == "nodes")
                }}
                if suffix:
                    data["text_format"] = "suffix-v1"
                if known_nodes:
                    data["nodes"] = {}
                    data["nodes_omitted"] = True
            else:
                text_complete = True
                def descriptions(rows, *, experiment=False):
                    nonlocal text_complete
                    if view == "full":
                        return rows
                    # Complete credential patterns are redacted before clipping.
                    # Never clip raw quoted secrets and then sanitize the prefix.
                    projected = []
                    for row in rows:
                        description = row.get("description")
                        preview = "" if experiment and omit_experiment_text else redacted_excerpt(description or "", _RESEARCH_PREVIEW_CHARS)
                        # Short descriptions can already be exact. Long plain
                        # text needs no full scan just to detect truncation.
                        if not isinstance(description, str) or len(description) > _RESEARCH_PREVIEW_CHARS or redact_text(preview) != redact_text(description):
                            text_complete = False
                        projected.append({**row, "description": preview})
                    return projected
                data = {
                    "nodes": _chart_columns(descriptions(graph["nodes"])),
                    "edges": [[edge["from"], edge["to"]] for edge in graph["edges"]],
                    "experiments": _chart_columns(descriptions(chart["experiments"], experiment=True), omit=("idea_description", "idea_status", "metrics") if display else ("idea_description", "idea_status")),
                    "running": _chart_columns(descriptions(chart["running"], experiment=True), omit=("idea_description", "idea_status", "metrics") if display else ("idea_description", "idea_status")),
                    "metric_directions": chart["metric_directions"],
                    "text_complete": text_complete,
                    "text_version": text_version,
                }
                if display:
                    data["preview_format"] = "display-v1"
                    data["metric_columns"] = {key: _research_metric_columns(chart[key]) for key in ("experiments", "running")}
            # A text response must belong to exactly one store generation. If
            # a writer raced the read, the client reconciles with a fresh full
            # snapshot instead of joining descriptions from different versions.
            if view == "text" and _research_text_version() != text_version:
                return Response(status_code=409, headers=headers)
            # Suffixes are slices of fully sanitized text. Publishing them
            # directly preserves fragments at their exact split boundary.
            raw = json.dumps(data if suffix else client_data(data), separators=(",", ":"), ensure_ascii=False).encode()
            last = (etag, raw, {})
            if view == "full":
                _research_data_last = last
            elif view == "preview":
                if display:
                    _research_display_last = last
                else:
                    _research_preview_last = last
            elif known_nodes:
                if display:
                    _research_display_known_suffix_last = last
                else:
                    _research_known_suffix_last = last
            elif suffix:
                if display:
                    _research_display_suffix_last = last
                else:
                    _research_text_suffix_last = last
            else:
                _research_text_last = last
        content = last[1]
        if encoding != "identity":
            encoded = last[2].get(encoding)
            if encoded is None:
                # Build only the requested representation, once per version.
                # This sync endpoint runs on Starlette's worker threadpool.
                encoded = brotli.compress(content, quality=5) if encoding == "br" else gzip.compress(content, compresslevel=6, mtime=0)
                last[2][encoding] = encoded
            content = encoded
            headers["Content-Encoding"] = encoding
    headers["X-The-Lab-Uncompressed-Bytes"] = str(len(last[1]))
    return _PublishedJSONResponse(content=content, media_type="application/json", headers=headers)


@router.get("/chart-data")
def get_chart_data(request: Request, response: Response):
    """Dashboard chart data, with conditional-GET support.

    Responses carry a weak ``ETag``; a request whose ``If-None-Match``
    matches gets ``304 Not Modified`` with no body (the browser HTTP cache
    does this transparently for ``fetch()``). See ``_build_chart_data``.
    """
    global _chart_data_last
    etag = _chart_data_etag()
    inm = request.headers.get("if-none-match")
    if inm and etag in {t.strip() for t in inm.split(",")}:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache"})
    response.headers["ETag"] = etag
    response.headers["Cache-Control"] = "no-cache"
    last = _chart_data_last
    if last is not None and last[0] == etag:
        return last[1]
    data = _build_chart_data()
    _chart_data_last = (etag, data)
    return data


def _build_chart_data():
    """Get all data for the dashboard metrics chart in one request.

    .. note::
       Non-numeric metric values (dicts, strings) are stripped from the
       ``metrics`` object so the dashboard chart receives only plottable data.

    Returns completed experiments (with their final metrics) and running
    experiments (with their latest progress data) in a single response,
    avoiding the N+1 pattern of fetching ideas then experiments per idea.
    Each experiment is enriched with its parent idea's description and status.
    Running experiments include a ``_running: true`` flag and their most
    recent progress metrics.

    Example:
        GET /api/v1/chart-data
        -> {"experiments": [{"id": 4, "metrics": {"acc": 0.91}, "idea_description": "...", ...}],
            "running": [{"id": 6, "metrics": {...}, "_running": true, "idea_description": "...", ...}],
            "metric_directions": {"score": "minimize"}}
    """
    all_exps = bindings.store.list_all_experiments()
    completed_exps = []
    running_progress = []
    # Build idea lookup once
    idea_cache: dict[int, dict | None] = {}

    def _numeric_metrics(metrics: dict, _prefix: str = "") -> dict:
        """Flatten nested dicts with dot notation, keeping only numeric leaves.
        e.g. {"context": {"peak_kchars": 146.1}} → {"context.peak_kchars": 146.1}
        Capped at two levels of nesting to avoid exploding per-game dicts."""
        out: dict = {}
        for k, v in metrics.items():
            key = f"{_prefix}.{k}" if _prefix else k
            if isinstance(v, (int, float)):
                out[key] = v
            elif isinstance(v, dict) and _prefix.count(".") < 1:
                # Recurse one level deep only (level-0 → level-1 dot keys)
                out.update(_numeric_metrics(v, key))
        return out

    # Only the fields the dashboard chart actually needs. Critically, we
    # omit ``meta`` — it carries large per-experiment blobs (scorecards,
    # worktree paths, etc.) that are not used for plotting. On a lab with
    # 486 experiments the meta alone was 5.6 MB of the 6.8 MB response.
    _CHART_FIELDS = (
        "id", "label", "idea_id", "description", "status",
        "started_at", "finished_at", "created_at", "runtime", "tags",
        # Additive restart/timing fields (see Store._enrich_experiment):
        # attempt is 1-based; attempt_started_at is the best signal of when
        # the CURRENT attempt began, for marking/annotating restarted runs
        # on the dashboard charts without a second fetch.
        "attempt", "attempt_started_at", "actual_started_at", "scheduler_state", "runtime_seconds",
    )

    for exp in all_exps:
        idea_id = exp["idea_id"]
        if idea_id not in idea_cache:
            idea_cache[idea_id] = bindings.store.get_idea(idea_id)
        idea = idea_cache[idea_id]
        if not idea:
            continue
        base = {f: exp.get(f) for f in _CHART_FIELDS}
        base["idea_description"] = idea["description"]
        base["idea_status"] = idea["status"]
        if exp.get("status") == "completed" and exp.get("metrics"):
            base["metrics"] = _numeric_metrics(exp["metrics"])
            completed_exps.append(base)
        elif exp.get("status") == "running":
            progress_path = bindings.repo_dir / exp["script"].replace(".sh", ".progress")
            progress = _read_progress_cached(progress_path)
            base["metrics"] = (_numeric_metrics(with_progress_views(progress, exp.get("meta")))
                               if isinstance(progress, dict) else {})
            base["_running"] = True
            # A job waiting in Slurm or warming up still belongs in the list,
            # even before its first progress payload supplies graph points.
            running_progress.append(base)
    return {
        "experiments": completed_exps,
        "running": running_progress,
        # Custom direction overrides so the dashboard's better/worse logic
        # (step chart, colors, trends) matches /leaderboard.
        "metric_directions": _read_metric_directions(),
    }
