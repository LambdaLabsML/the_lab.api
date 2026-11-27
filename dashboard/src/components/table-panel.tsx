import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "preact/hooks";
import { useSignalEffect } from "@preact/signals";
import { plotExperiments } from "../state/filters";
import { allExperiments, allIdeas, researchTextReady, currentLayout, highlightedIdea, runningProgress } from "../state/signals";
import {
  selectedMetric, colorMode, activeTagFilters, tagFilterMode,
  showAbandoned, showConcluded, showRunning,
  improvementsOnly, ideaMean, clipOutliers,
} from "../state/settings";
import { collectChartKeys, resolveNumericValue } from "../lib/chart-data";
import { _colorForExp, isLowerBetter } from "../lib/colors";
import { navigateToIdea } from "../lib/navigate";
import { badgeHtml, fmtMetricName, prefersSci } from "../lib/format";
import { useMultiSelection, useDisclosure } from "../lib/hooks";
import { Badge, EmptyState, type BadgeTone } from "./ui";
import { ExperimentStart, ExperimentRuntime } from "./experiment-timing";
import { jobStart, jobRuntimeSeconds } from "../lib/experiment-timing";
import type { Experiment } from "../lib/types";
import { compactMetricCells } from "../lib/table-cells";

// ---------------------------------------------------------------------------
// Number formatting
// ---------------------------------------------------------------------------

function fmtNum(n: number, sci = false): string {
  if (Number.isInteger(n)) return String(n);
  if (sci || (Math.abs(n) < 0.0001 && n !== 0)) return n.toExponential(2).replace("e+", "e");
  return n.toFixed(4).replace(/0+$/, "").replace(/\.$/, "");
}

/** The table exposes flat metric keys, so inspect only keys present per row. */
function collectScientificColumns(experiments: Experiment[], metricKeys: string[]): Set<string> {
  const visible = new Set(metricKeys);
  const valuesByKey = new Map<string, number[]>();
  const timingKeys = ["runtime_seconds", "started_at", "finished_at", "created_at"];
  for (const exp of experiments) {
    const candidates = new Set([
      ...Object.keys(exp.metrics ?? {}),
      ...Object.keys(exp.meta ?? {}),
      ...timingKeys,
    ]);
    for (const key of candidates) {
      if (!visible.has(key)) continue;
      const value = resolveNumericValue(exp, key);
      if (value === undefined) continue;
      const values = valuesByKey.get(key);
      if (values) values.push(value);
      else valuesByKey.set(key, [value]);
    }
  }
  const scientific = new Set<string>();
  for (const [key, values] of valuesByKey) if (prefersSci(values)) scientific.add(key);
  return scientific;
}

// Idea status → design-language Badge tone.
const STATUS_TONE: Record<string, BadgeTone> = {
  active: "active",
  running: "running",
  concluded: "concluded",
  abandoned: "abandoned",
  suggested: "warn",
};

// ---------------------------------------------------------------------------
// TablePanel component
// ---------------------------------------------------------------------------

type SortDir = "asc" | "desc";

// Keep the full result set available for sorting, filters and live updates,
// but only ask Preact/the browser to build rows near the visible viewport.
const TABLE_ROW_OVERSCAN = 10;

export function TablePanel({ ideaId, experimentLabel, records }: { ideaId?: number; experimentLabel?: string; records?: Experiment[] } = {}) {
  // Default: sort by selected metric descending so best experiments are first
  const defaultMetric = selectedMetric.value;
  const textReady = records !== undefined || researchTextReady.value;
  const [sortKey, setSortKey] = useState<string>(defaultMetric || "label");
  const [sortDir, setSortDir] = useState<SortDir>(defaultMetric ? "desc" : "asc");
  // column visibility — Set-backed multi-selection (the "hidden" set)
  const { set: hiddenCols, toggle: toggleHiddenCol, clear: clearHiddenCols } = useMultiSelection<string>();
  // hidden-columns picker disclosure
  const colMenu = useDisclosure(false);
  const [colOrder, setColOrder] = useState<string[] | null>(null);
  const [dragCol, setDragCol] = useState<string | null>(null);
  const [dragOverCol, setDragOverCol] = useState<string | null>(null);
  const tableWrapRef = useRef<HTMLDivElement>(null);
  const [scrollWindow, setScrollWindow] = useState({ top: 0, height: 640, header: 30, rowHeight: 28 });
  // Match the existing compact CSS layout. Do not construct hundreds of metric
  // columns which it hides; restore them when the viewport becomes wider.
  const [compact, setCompact] = useState(() => window.matchMedia("(max-width: 600px)").matches);
  useEffect(() => {
    const query = window.matchMedia("(max-width: 600px)");
    const update = () => setCompact(query.matches);
    query.addEventListener("change", update);
    update();
    return () => query.removeEventListener("change", update);
  }, []);

  const allRows = records ?? (experimentLabel ? allExperiments.value : plotExperiments.value);
  const experiments = useMemo(() => allRows.filter(e => (ideaId == null || e.idea_id === ideaId) && (!experimentLabel || String(e.label ?? e.id) === experimentLabel)), [allRows, ideaId, experimentLabel]);
  const ideas = allIdeas.value;
  const layout = currentLayout.value;
  const metric = selectedMetric.value;

  // Compute milestone experiment IDs (new global bests in chronological order)
  const milestoneIds = useMemo(() => {
    if (!metric) return new Set<number>();
    const lower = isLowerBetter(metric);
    const sorted = experiments.filter(e => !e._running && e.metrics && typeof e.metrics[metric] === "number")
      .slice().sort((a, b) => a.id - b.id);
    const set = new Set<number>();
    let best: number | null = null;
    for (const e of sorted) {
      const v = e.metrics![metric] as number;
      if (best === null || (lower ? v < best : v > best)) { best = v; set.add(e.id); }
    }
    return set;
  }, [experiments, metric]);
  const mode = colorMode.value;
  const tags = activeTagFilters.value;
  const tagMode = tagFilterMode.value;
  const impOnly = improvementsOnly.value;
  const mean = ideaMean.value;

  // Idea-status filters (abandoned/concluded). The "running" toggle is
  // experiment-level — completed experiments under active ideas remain
  // visible when running is toggled off.
  const hiddenStatuses = useMemo(() => {
    const s = new Set<string>();
    if (!showAbandoned.value) s.add("abandoned");
    if (!showConcluded.value) s.add("concluded");
    return s;
  }, [showAbandoned.value, showConcluded.value]);
  const hideRunning = !showRunning.value;
  const filterKey = `${ideaId ?? ""}|${experimentLabel ?? ""}|${[...hiddenStatuses].sort().join(",")}|${tags.join(",")}|${tagMode}|${hideRunning}|${impOnly}|${mean}`;

  // Filter experiments by tags + status. When improvements-only is on and a
  // metric is selected, further filter to only improvement points.
  const filtered = useMemo(() => {
    // Base filter: tags + status (always applied)
    let result = experiments.filter((e) => {
      if (experimentLabel) return true;
      if (hiddenStatuses.has(e.idea_status || "active")) return false;
      if (hideRunning && (e._running || e.status === "running")) return false;
      if (tags.length > 0) {
        const expTags = e.tags || [];
        if (expTags.length === 0) return false;
        const tagSet = new Set(tags);
        if (tagMode === "and") {
          if (!tags.every((t) => expTags.includes(t))) return false;
        } else {
          if (!expTags.some((t) => tagSet.has(t))) return false;
        }
      }
      return true;
    });

    // Improvements-only: keep only experiments that beat the previous best
    if (impOnly && metric && !experimentLabel) {
      const lower = isLowerBetter(metric);
      let best = lower ? Infinity : -Infinity;
      result = result.filter((e) => {
        if (e._running) return true;
        const v = resolveNumericValue(e, metric);
        if (v === undefined) return true; // keep experiments without the metric
        if (lower ? v < best : v > best) {
          best = v;
          return true;
        }
        return false;
      });
    }

    // Idea mean: aggregate to one row per idea
    if (mean && !experimentLabel) {
      const groups: Record<number, { exps: Experiment[]; sums: Record<string, number>; counts: Record<string, number> }> = {};
      for (const e of result) {
        if (e._running) continue;
        if (!groups[e.idea_id]) groups[e.idea_id] = { exps: [], sums: {}, counts: {} };
        const g = groups[e.idea_id];
        g.exps.push(e);
        if (e.metrics) {
          for (const [k, v] of Object.entries(e.metrics)) {
            if (typeof v === "number") {
              g.sums[k] = (g.sums[k] || 0) + v;
              g.counts[k] = (g.counts[k] || 0) + 1;
            }
          }
        }
      }
      result = Object.keys(groups).map(Number).sort((a, b) => a - b).map((ideaId) => {
        const g = groups[ideaId];
        const last = g.exps[g.exps.length - 1];
        const meanMetrics: Record<string, number> = {};
        for (const k of Object.keys(g.sums)) {
          meanMetrics[k] = g.sums[k] / g.counts[k];
        }
        return {
          ...last,
          metrics: meanMetrics,
          label: `idea/${ideaId}`,
          description: `mean of ${g.exps.length} exp${g.exps.length > 1 ? "s" : ""}`,
          _ideaMean: true,
          _meanCount: g.exps.length,
        } as Experiment;
      });
    }

    return result;
  }, [experiments, hiddenStatuses, hideRunning, tags, tagMode, metric, impOnly, mean]);

  // Collect all metric keys from the filtered set
  const allMetricKeys = useMemo(() => {
    const keys = collectChartKeys(filtered);
    return keys.metrics;
  }, [filtered]);

  // Order columns: selected metric first, then the rest alphabetically
  const orderedMetrics = useMemo(() => {
    if (!metric || !allMetricKeys.includes(metric)) return allMetricKeys;
    return [metric, ...allMetricKeys.filter((k) => k !== metric)];
  }, [allMetricKeys, metric]);

  // Column ordering + visibility
  const visibleMetrics = useMemo(() => {
    const effectiveOrder = colOrder
      ? colOrder.filter((k) => allMetricKeys.includes(k))
      : orderedMetrics;
    const finalOrder = colOrder
      ? [...effectiveOrder, ...orderedMetrics.filter((k) => !effectiveOrder.includes(k))]
      : orderedMetrics;
    return finalOrder.filter((k) => !hiddenCols.has(k));
  }, [orderedMetrics, allMetricKeys, colOrder, hiddenCols]);

  // Sort experiments
  const sorted = useMemo(() => {
    const arr = filtered.slice();
    arr.sort((a, b) => {
      let cmp = 0;
      if (sortKey === "label") {
        const la = a.label || String(a.id);
        const lb = b.label || String(b.id);
        // Natural sort: "1.10" > "1.4" (compare idea then seq as integers)
        const pa = la.split(".").map(Number);
        const pb = lb.split(".").map(Number);
        for (let i = 0; i < Math.max(pa.length, pb.length); i++) {
          const va = pa[i] ?? 0, vb = pb[i] ?? 0;
          if (va !== vb) { cmp = va - vb; break; }
        }
        if (cmp === 0) cmp = la.localeCompare(lb);
      } else if (sortKey === "idea") {
        const da = (a.idea_description || "").toLowerCase();
        const db = (b.idea_description || "").toLowerCase();
        cmp = da.localeCompare(db);
      } else if (sortKey === "started") {
        cmp = (Date.parse(jobStart(a) || "") || 0) - (Date.parse(jobStart(b) || "") || 0);
      } else if (sortKey === "runtime") {
        cmp = (jobRuntimeSeconds(a) ?? -1) - (jobRuntimeSeconds(b) ?? -1);
      } else if (sortKey === "status") {
        cmp = (a.idea_status || "active").localeCompare(b.idea_status || "active");
      } else if (sortKey === "milestone") {
        // Milestones first, then by label
        const ma = milestoneIds.has(a.id) ? 1 : 0;
        const mb = milestoneIds.has(b.id) ? 1 : 0;
        cmp = mb - ma;
      } else {
        // Metric column — always put missing values at bottom regardless of sort direction
        const va = resolveNumericValue(a, sortKey);
        const vb = resolveNumericValue(b, sortKey);
        if (va === undefined && vb === undefined) cmp = 0;
        else if (va === undefined) return 1;   // a has no value → goes to bottom
        else if (vb === undefined) return -1;  // b has no value → goes to bottom
        else cmp = va - vb;
      }
      return sortDir === "asc" ? cmp : -cmp;
    });
    return arr;
  }, [filtered, sortKey, sortDir]);

  // Reset to the first result after a sort, scope or filter change. Data
  // reconciliation and live row patches do not reset the user's position.
  useEffect(() => {
    const el = tableWrapRef.current;
    if (!el) return;
    el.scrollTop = 0;
    setScrollWindow((current) => ({ ...current, top: 0 }));
  }, [filterKey, sortKey, sortDir]);

  // Track the scroll container and table geometry. ResizeObserver keeps the
  // rendered window correct when the inspector, font size or mobile viewport
  // changes the available space or row height.
  useEffect(() => {
    const el = tableWrapRef.current;
    if (!el) return;
    const measure = () => {
      const header = el.querySelector("thead")?.getBoundingClientRect().height ?? 30;
      setScrollWindow((current) => ({ ...current, top: el.scrollTop, height: el.clientHeight, header }));
    };
    let frame = 0;
    const onScroll = () => {
      if (frame) return;
      frame = requestAnimationFrame(() => {
        frame = 0;
        setScrollWindow((current) => ({ ...current, top: el.scrollTop }));
      });
    };
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(measure);
    observer?.observe(el);
    const header = el.querySelector("thead");
    if (header) observer?.observe(header);
    el.addEventListener("scroll", onScroll, { passive: true });
    measure();
    return () => {
      if (frame) cancelAnimationFrame(frame);
      observer?.disconnect();
      el.removeEventListener("scroll", onScroll);
    };
  }, []);

  // Measure a rendered row instead of assuming a fixed line height. The CSS
  // height is a minimum, so larger text, zoom and mobile font scaling can grow
  // rows without clipping; the measured height keeps spacer geometry aligned.
  useEffect(() => {
    const row = tbodyRef.current?.querySelector<HTMLTableRowElement>("tr[data-idea]");
    if (!row) return;
    const measureRow = () => {
      const rowHeight = row.getBoundingClientRect().height;
      if (rowHeight > 0) setScrollWindow((current) => current.rowHeight === rowHeight ? current : { ...current, rowHeight });
    };
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(measureRow);
    observer?.observe(row);
    measureRow();
    return () => observer?.disconnect();
  }, [scrollWindow.top, sorted.length]);

  // A live deletion may shrink the list while the user is near its end. Keep
  // the native scroller at the new maximum so the final result remains visible.
  useEffect(() => {
    const el = tableWrapRef.current;
    if (!el) return;
    const maxTop = Math.max(0, el.scrollHeight - el.clientHeight);
    if (el.scrollTop > maxTop) el.scrollTop = maxTop;
  }, [sorted.length]);

  const bodyOffset = Math.max(0, scrollWindow.top - scrollWindow.header);
  const firstVisibleRow = Math.max(0, Math.floor(bodyOffset / scrollWindow.rowHeight));
  const lastVisibleRow = Math.min(sorted.length, Math.ceil(
    Math.max(0, scrollWindow.top + scrollWindow.height - scrollWindow.header) / scrollWindow.rowHeight,
  ));
  const windowStart = Math.min(sorted.length, Math.max(0, firstVisibleRow - TABLE_ROW_OVERSCAN));
  const windowEnd = Math.min(sorted.length, lastVisibleRow + TABLE_ROW_OVERSCAN);
  const visibleRows = sorted.slice(windowStart, windowEnd);
  const tableColumnCount = 7 + visibleMetrics.length + (hiddenCols.size > 0 ? 1 : 0);

  // Replacing the top and bottom spacer can briefly reduce the table's height
  // during Preact's DOM diff. Restore the intended native scroll offset before
  // paint so reaching the last row does not jump back to the first.
  useLayoutEffect(() => {
    const el = tableWrapRef.current;
    if (el && Math.abs(el.scrollTop - scrollWindow.top) > 1) el.scrollTop = scrollWindow.top;
  }, [scrollWindow.top, windowStart, windowEnd]);

  // Per-column notation: a column of tiny/huge values renders all-scientific.
  const sciCols = useMemo(() => {
    return collectScientificColumns(sorted, visibleMetrics);
  }, [sorted, visibleMetrics]);

  // Range of the selected metric over the visible rows — hoisted out of the
  // per-row cell render, which used to rebuild this array for EVERY row
  // (O(n²): ~0.7 s per render at 2k experiments).
  const selRange = useMemo(() => {
    if (!metric) return null;
    let mn = Infinity, mx = -Infinity, n = 0;
    for (const e of sorted) {
      const v = resolveNumericValue(e, metric);
      if (v === undefined) continue;
      n++;
      if (v < mn) mn = v;
      if (v > mx) mx = v;
    }
    return n > 1 ? { mn, mx, lower: isLowerBetter(metric) } : null;
  }, [sorted, metric]);

  // Row highlight is applied imperatively so hovering an idea anywhere on the
  // page doesn't re-render (and re-diff) every row of this table.
  const tbodyRef = useRef<HTMLTableSectionElement>(null);
  function applyHighlightedRows() {
    const id = highlightedIdea.value;
    const tb = tbodyRef.current;
    if (!tb) return;
    tb.querySelectorAll("tr.is-highlighted").forEach((r) => r.classList.remove("is-highlighted"));
    if (id != null) tb.querySelectorAll(`tr[data-idea="${id}"]`).forEach((r) => r.classList.add("is-highlighted"));
  }
  useSignalEffect(() => {
    highlightedIdea.value;
    applyHighlightedRows();
  });
  useEffect(applyHighlightedRows, [windowStart, windowEnd]);

  // Toggle sort on column header click
  function handleSort(key: string) {
    if (key === "idea" && !textReady) return;
    if (sortKey === key) {
      setSortDir(sortDir === "asc" ? "desc" : "asc");
    } else {
      setSortKey(key);
      setSortDir("asc");
    }
  }

  // Sort indicator
  function sortArrow(key: string): string {
    if (sortKey !== key) return "";
    return sortDir === "asc" ? " \u25B2" : " \u25BC";
  }

  // Header class builder
  function thClass(key: string, isMetric?: boolean): string {
    let cls = "";
    if (sortKey === key) cls += " sorted";
    if (isMetric && key === metric) cls += " metric-selected";
    return cls;
  }

  // Get experiment color dot
  function dotColor(exp: Experiment): string {
    const c = _colorForExp(exp, metric || "", mode, layout, ideas, filtered);
    return c || "var(--text-muted)";
  }

  return (
    <div class="table-panel">
      <div class="table-wrap" ref={tableWrapRef}>
        <table aria-rowcount={sorted.length + 1} aria-colcount={tableColumnCount}>
          <thead>
            <tr>
              <th style="width: 16px"></th>
              <th
                style="width: 14px; padding: 4px 2px; text-align: center; cursor: pointer;"
                title="New global best at time it ran — click to sort"
                class={thClass("milestone", false)}
                onClick={() => handleSort("milestone")}
              >★{sortArrow("milestone")}</th>
              <th
                class={thClass("label")}
                onClick={() => handleSort("label")}
              >
                Exp{sortArrow("label")}
              </th>
              <th
                class={thClass("idea")}
                aria-disabled={!textReady}
                title={textReady ? undefined : "Idea text sorting is available when complete descriptions load"}
                onClick={() => handleSort("idea")}
              >
                Idea{sortArrow("idea")}
              </th>
              <th
                class={thClass("status")}
                onClick={() => handleSort("status")}
              >
                Status{sortArrow("status")}
              </th>
              {!compact && <th class={thClass("started")} onClick={() => handleSort("started")}>Started{sortArrow("started")}</th>}
              {!compact && <th class={thClass("runtime")} onClick={() => handleSort("runtime")}>Runtime{sortArrow("runtime")}</th>}
              {!compact && visibleMetrics.map((mk, index) => (
                <th
                  key={mk}
                  aria-colindex={index + 8}
                  class={`metric-val${thClass(mk, true)}`}
                  onClick={() => handleSort(mk)}
                  title={mk}
                  draggable
                  onDragStart={(e) => {
                    setDragCol(mk);
                    (e as DragEvent).dataTransfer!.effectAllowed = "move";
                  }}
                  onDragOver={(e) => {
                    e.preventDefault();
                    setDragOverCol(mk);
                  }}
                  onDragEnd={() => {
                    if (dragCol && dragOverCol && dragCol !== dragOverCol) {
                      const arr = [...visibleMetrics];
                      const fromIdx = arr.indexOf(dragCol);
                      const toIdx = arr.indexOf(dragOverCol);
                      if (fromIdx >= 0 && toIdx >= 0) {
                        arr.splice(fromIdx, 1);
                        arr.splice(toIdx, 0, dragCol);
                        // Preserve hidden cols at end so they keep their position
                        setColOrder([...arr, ...[...hiddenCols]]);
                      }
                    }
                    setDragCol(null);
                    setDragOverCol(null);
                  }}
                  onContextMenu={(e) => {
                    e.preventDefault();
                    if (!hiddenCols.has(mk)) toggleHiddenCol(mk);
                  }}
                  style={`${dragOverCol === mk ? "border-left: 2px solid var(--accent);" : ""}cursor: grab;`}
                >
                  {fmtMetricName(mk)}{sortArrow(mk)}
                </th>
              ))}
              {!compact && hiddenCols.size > 0 && (
                <th class="table-colmenu-th">
                  <button
                    type="button"
                    class={`table-colmenu-toggle${colMenu.open ? " is-open" : ""}`}
                    onClick={colMenu.toggle}
                    title={`Show hidden columns (${hiddenCols.size})`}
                  >+{hiddenCols.size}</button>
                  {colMenu.open && (
                    <div class="table-colmenu">
                      {[...hiddenCols].sort().map((col) => (
                        <button
                          type="button"
                          key={col}
                          class="table-colmenu-item"
                          onClick={() => {
                            toggleHiddenCol(col);
                            colMenu.onClose();
                          }}
                        >
                          {col}
                        </button>
                      ))}
                      <button
                        type="button"
                        class="table-colmenu-item table-colmenu-all"
                        onClick={() => { clearHiddenCols(); colMenu.onClose(); }}
                      >
                        Show all
                      </button>
                    </div>
                  )}
                </th>
              )}
            </tr>
          </thead>
          <tbody ref={tbodyRef}>
            {windowStart > 0 && <tr class="table-virtual-spacer" aria-hidden="true"><td colspan={tableColumnCount} style={{ height: `${windowStart * scrollWindow.rowHeight}px` }} /></tr>}
            {visibleRows.map((exp, visibleIndex) => {
              const rowIndex = windowStart + visibleIndex + 2;
              return (
                <tr
                  key={exp.id}
                  aria-rowindex={rowIndex}
                  data-idea={exp.idea_id}
                  data-experiment-label={exp.label || exp.id}
                  data-idea-id={exp.idea_id}
                  onMouseEnter={() => { highlightedIdea.value = exp.idea_id; }}
                  onMouseLeave={() => { if (highlightedIdea.value === exp.idea_id) highlightedIdea.value = null; }}
                  onClick={() => navigateToIdea(exp.idea_id, exp.label)}
                >
                  <td>
                    <span
                      class="color-dot"
                      style={`background: ${dotColor(exp)}`}
                    />
                  </td>
                  <td style="text-align:center; padding:3px 2px;">
                    {milestoneIds.has(exp.id) && <span class="exp-milestone">★</span>}
                  </td>
                  <td>
                    <span class="exp-link">
                      exp/{exp.label || exp.id}{exp._running ? " \u25B6" : ""}
                    </span>
                  </td>
                  <td>
                    <span class="idea-desc" title={exp.idea_description || ""}>
                      {exp.idea_description || `idea/${exp.idea_id}`}
                    </span>
                  </td>
                  <td>
                    {exp._running ? (
                      <span dangerouslySetInnerHTML={{ __html: badgeHtml("running", runningProgress.value[exp.label || String(exp.id)]) }} />
                    ) : (
                      <Badge tone={STATUS_TONE[exp.idea_status || "active"] ?? "neutral"}>
                        {exp.idea_status || "active"}
                      </Badge>
                    )}
                  </td>
                  {!compact && <td class="experiment-timing-cell">{!exp._ideaMean && <ExperimentStart exp={exp} />}</td>}
                  {!compact && <td class="experiment-timing-cell">{!exp._ideaMean && <ExperimentRuntime exp={exp} />}</td>}
                  {!compact && compactMetricCells(visibleMetrics, metric, mk => resolveNumericValue(exp, mk)).map(({ key: mk, index, span, value: v }) => {
                    const isSelected = mk === metric;
                    // Color-code selected metric column by value quality
                    let valColor: string | undefined;
                    if (isSelected && v !== undefined) {
                      if (selRange) {
                        const { mn, mx, lower } = selRange;
                        const range = mx - mn;
                        if (range > 0) {
                          const frac = lower ? 1 - (v - mn) / range : (v - mn) / range;
                          if (frac >= 0.75) valColor = "var(--green)";
                          else if (frac >= 0.4) valColor = "var(--yellow)";
                          else if (frac > 0) valColor = "var(--text-muted)";
                          else valColor = "var(--text-faint)";
                        }
                      }
                    }
                    return (
                      <td
                        key={mk}
                        colspan={span}
                        aria-colindex={index + 8}
                        class={`metric-val${isSelected ? " metric-selected" : ""}`}
                        style={valColor ? { color: valColor, fontWeight: valColor === "var(--green)" ? "700" : undefined } : undefined}
                      >
                        {v !== undefined ? fmtNum(v, sciCols.has(mk)) : ""}
                      </td>
                    );
                  })}
                  {!compact && hiddenCols.size > 0 && <td aria-colindex={tableColumnCount} />}
                </tr>
              );
            })}
            {windowEnd < sorted.length && <tr class="table-virtual-spacer" aria-hidden="true"><td colspan={tableColumnCount} style={{ height: `${(sorted.length - windowEnd) * scrollWindow.rowHeight}px` }} /></tr>}
            {sorted.length === 0 && (
              <tr>
                <td colspan={7 + visibleMetrics.length + (hiddenCols.size > 0 ? 1 : 0)}>
                  <EmptyState
                    icon="⊘"
                    title="No experiments"
                    body="No experiments match the current filters."
                  />
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
}
