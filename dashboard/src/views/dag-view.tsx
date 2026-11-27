// ------------------------------------------------------------
// DagView — Preact component that renders the DAG / subway map.
//
// Ported from the updateGraph() function in dashboard.html
// (lines ~690-1070).  Faithfully reproduces the station
// measurement, column/y-packing, pass-through reservations,
// crossing adjustments, and SVG line rendering.
// ------------------------------------------------------------

import { useRef, useEffect, useLayoutEffect, useState } from "preact/hooks";
import { navigateToIdea } from "../lib/navigate";
import { SearchFilter, type FilterItem } from "../components/search-filter/search-filter";
import type { IdeaNode, StationPos, SubwayLayout } from "../lib/types";
import { graphData, researchTextReady, currentLayout, highlightedIdea, allIdeas, allExperiments, runningProgress } from "../state/signals";
import { colorMode, selectedIdea, selectedMetric, activeTagFilters, tagFilterMode, reverseTime, showAbandoned, showConcluded, showRunning, colorTheme, showNodeText } from "../state/settings";
import { useSetting } from "../state/settings";
import { _ideaHasGlobalImprovement, resetGlobalBestBeforeCache, isLowerBetter } from "../lib/colors";
import { drawSubwayLines } from "../lib/subway-lines";
// dynamic — driven by lib/colors.ts (IDEA_PALETTE lane colours, _colorForIdea for SVG dots)
import { IDEA_PALETTE, STATUS_ORDER, _colorForIdea } from "../lib/colors";
import { filterMetricExperiments } from "../lib/chart-data";
import { escapeHtml, ideaTitle, badgeHtml, fmtMetricName } from "../lib/format";
import { ideaTipContent } from "../components/ui";

// ---------------------------------------------------------------------------
// Module-level station-size cache, keyed by "id:title".
// Persists across renders so we only measure new / changed nodes.
// ---------------------------------------------------------------------------
const _stationSizeCache: Record<string, { w: number; h: number }> = {};

const DEFAULT_MAX_COL_WIDTH = 250;
const MIN_COL_WIDTH = 80;
const COMPACT_H = 22;  // height of compact pill nodes
const COMPACT_W = 42;  // width of compact pill nodes (fits #NNN)

// Per-column width overrides, persisted to localStorage
const colWidthOverrides = useSetting<Record<string, number>>("dagColWidths", {});

const TIP_MARGIN = 8; // min gap from viewport edge (matches shared Tooltip / MiniTooltip)
const TIP_GAP = 8;    // gap between node and card

// ---------------------------------------------------------------------------
// DagTooltip — the shared `.ui-tip` hover card positioned at a hovered node's
// screen rect, clamped to the viewport exactly like the chart's MiniTooltip
// (two-pass measure, prefer-above then flip below, nudge horizontally, hidden
// until measured). The nodes are built imperatively so they can't be wrapped in
// <Tooltip>; this single Preact-managed overlay mirrors the chart approach and
// renders pixel-identical to the timeline/table/chart hovers. pointer-events are
// none (via .ui-tip), so it never blocks clicks on the map.
// ---------------------------------------------------------------------------
function DagTooltip({ anchor, children }: { anchor: DOMRect; children: any }) {
  const cardRef = useRef<HTMLDivElement>(null);
  const [pos, setPos] = useState<{ left: number; top: number } | null>(null);

  useLayoutEffect(() => {
    if (!cardRef.current) return;
    const card = cardRef.current.getBoundingClientRect();
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const cx = anchor.left + anchor.width / 2;
    // Prefer above the node; flip below if it would clip the top edge.
    let top = anchor.top - card.height - TIP_GAP;
    if (top < TIP_MARGIN) top = anchor.bottom + TIP_GAP;
    top = Math.max(TIP_MARGIN, Math.min(top, vh - card.height - TIP_MARGIN));
    let left = cx - card.width / 2;
    left = Math.max(TIP_MARGIN, Math.min(left, vw - card.width - TIP_MARGIN));
    setPos({ left, top });
  }, [anchor]);

  return (
    <div
      ref={cardRef}
      class="ui-tip"
      role="tooltip"
      style={{
        left: `${pos ? pos.left : anchor.left}px`,
        top: `${pos ? pos.top : anchor.top}px`,
        visibility: pos ? "visible" : "hidden",
      }}
    >
      {children}
    </div>
  );
}

export function DagView() {
  const containerRef = useRef<HTMLDivElement>(null);
  const [visibleKey, setVisibleKey] = useState(0);
  // Hovered node → its idea id + DOM rect, for the additive `.ui-tip` hover card.
  const [hoverCard, setHoverCard] = useState<{ id: number; rect: DOMRect } | null>(null);

  // Re-render when container transitions from hidden (inside <details>) to visible
  // Also auto-scroll to show recent ideas (rightmost in graph)
  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;
    const ro = new ResizeObserver((entries) => {
      for (const e of entries) {
        if (e.contentRect.width > 10 && e.contentRect.height > 10) {
          setVisibleKey(k => k + 1);
          // Scroll to show the most recent ideas (right end of graph). The
          // scroll container is the #graph-container parent of this #graph ref.
          requestAnimationFrame(() => {
            const scroller = el.closest("#graph-container") as HTMLElement | null;
            if (scroller) scroller.scrollLeft = scroller.scrollWidth;
          });
        }
      }
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  const theme = colorTheme.value;  // subscribe so graph redraws on theme change
  const data = graphData.value;
  const layout = currentLayout.value;
  const mode = colorMode.value;
  const highlighted = highlightedIdea.value;
  const metric = selectedMetric.value;
  const ideas = allIdeas.value;
  const experiments = allExperiments.value;
  const progress = runningProgress.value;

  // Build per-idea progress: max pct across running experiments for each idea
  const ideaProgress: Record<number, number> = {};
  for (const exp of experiments) {
    if (!exp._running) continue;
    const label = exp.label || String(exp.id);
    const pct = progress[label];
    if (typeof pct === "number") {
      ideaProgress[exp.idea_id] = Math.max(ideaProgress[exp.idea_id] || 0, pct);
    }
  }
  // Text vs Mini is a single exclusive choice now (showNodeText). The old
  // "important-only" density tier is retired, so compactMode is always false;
  // textOff alone drives the compact node-only pill map.
  const compactMode = false;
  // When node text is toggled OFF, the whole map collapses to the compact,
  // node-only rendering: every node becomes a pill so the connections stay
  // visible but the labels disappear. Read it like compactMode (a signal).
  const textOff = !showNodeText.value;
  const reversed = reverseTime.value;

  // Build set of hidden idea statuses
  const hiddenStatuses = new Set<string>();
  if (!showAbandoned.value) hiddenStatuses.add("abandoned");
  if (!showConcluded.value) hiddenStatuses.add("concluded");
  if (!showRunning.value) { hiddenStatuses.add("active"); hiddenStatuses.add("suggested"); }

  // In compact mode, only ideas with global improvements get full boxes.
  // Status-hidden ideas are also compacted.
  const tags = activeTagFilters.value;
  const tagMode = tagFilterMode.value;
  // Reset the global-best cache so milestone detection uses the current filtered set
  resetGlobalBestBeforeCache();
  const metricExperiments = metric
    ? filterMetricExperiments(metric, experiments, tags, tagMode, hiddenStatuses)
    : [];
  const isImportant: Record<number, boolean> = {};
  if (data) {
    for (const n of data.nodes) {
      const statusHidden = hiddenStatuses.has(n.has_running ? "active" : n.status);
      if (textOff) {
        // Node text hidden → every node is a compact pill.
        isImportant[n.id] = false;
      } else if (statusHidden) {
        isImportant[n.id] = false;
      } else if (compactMode) {
        isImportant[n.id] =
          !!n.has_running ||
          (!!metric && _ideaHasGlobalImprovement(n.id, metric, metricExperiments));
      } else {
        isImportant[n.id] = true;
      }
    }
  }

  // Compact path is active when: improvements-only mode, any status filter, or
  // node text is toggled off (the whole map becomes node-only pills).
  const effectiveCompactMode = compactMode || hiddenStatuses.size > 0 || textOff;

  // =========================================================================
  // CACHE INVALIDATION — measured full-station heights become wrong when the
  // node-text toggle flips (with text off the markup is hidden / collapsed),
  // so clear the module-level station-size cache whenever it changes. Declared
  // BEFORE the render effect so it runs first (Preact runs effects in order).
  // =========================================================================
  useEffect(() => {
    for (const k in _stationSizeCache) delete _stationSizeCache[k];
  }, [textOff]);

  // =========================================================================
  // COMBINED MEASUREMENT + RENDER — single effect to avoid ordering issues
  // between useLayoutEffect and useEffect in Preact.
  // =========================================================================
  useEffect(() => {
    const container = containerRef.current;
    if (!container) return;
    // A rebuild replaces the node DOM; drop any hover card so it can't linger
    // anchored to a now-removed element (next hover re-captures a fresh rect).
    setHoverCard(null);
    if (!data || !data.nodes.length || !layout) {
      container.innerHTML =
        '<div style="padding:40px;color:var(--text-faint);text-align:center">No ideas yet</div>';
      return;
    }

    // --- Measure station heights ---
    // Heights are measured once and cached. Widths are controlled by colWidth
    // (capped at DEFAULT_MAX_COL_WIDTH or user override), so we only need heights.
    const STATION_HEIGHT = 28; // fallback if measurement fails
    const heights: Record<number, number> = {};
    for (const n of data.nodes) {
      if (effectiveCompactMode && !isImportant[n.id]) {
        heights[n.id] = COMPACT_H;
        continue;
      }
      const key = n.id + ":" + ideaTitle(n.description);
      if (_stationSizeCache[key]) {
        heights[n.id] = _stationSizeCache[key].h;
      }
    }

    // Measure any nodes not in the cache
    const needsMeasure = data.nodes.filter(
      (n) => heights[n.id] === undefined
    );
    if (needsMeasure.length > 0) {
      let mHtml = '<div style="position:absolute;visibility:hidden;top:0;left:0">';
      for (const n of needsMeasure) {
        const ds = n.has_running ? "running" : (n.has_queued ? "queued" : n.status);
        const lc = IDEA_PALETTE[layout.ideaLane[n.id] % IDEA_PALETTE.length];
        mHtml +=
          '<div class="subway-station' +
          (n.status === "suggested" ? " is-suggested" : "") +
          '" data-id="' + n.id +
          '" style="position:static;--lane:' + lc +
          '"><div class="subway-header"><span class="subway-id">#' +
          n.id + "</span>" + badgeHtml(ds, ideaProgress[n.id]) +
          '<span class="subway-desc">' +
          escapeHtml(ideaTitle(n.description)) +
          "</span></div></div>";
      }
      mHtml += "</div>";
      container.innerHTML = mHtml;
      container.querySelectorAll(".subway-station").forEach((el) => {
        const id = parseInt((el as HTMLElement).dataset.id!);
        const h = (el as HTMLElement).offsetHeight || STATION_HEIGHT;
        heights[id] = h;
        const node = data.nodes.find((nn) => nn.id === id);
        if (node) _stationSizeCache[id + ":" + ideaTitle(node.description)] = {
          w: 0, h  // w unused, kept for cache shape
        };
      });
    }

    // Ensure every node has a height
    for (const n of data.nodes) {
      if (heights[n.id] === undefined) heights[n.id] = STATION_HEIGHT;
    }

    // --- Compute column gap from max fan-out ---
    const ROUTING_SPACING = 10;
    const branchCounts: Record<number, number> = {};
    for (const n of data.nodes) {
      for (const pid of n.parent_ids || []) {
        if (layout.ideaLane[n.id] !== layout.ideaLane[pid])
          branchCounts[pid] = (branchCounts[pid] || 0) + 1;
      }
    }
    const maxFanOut = Math.max(0, ...Object.values(branchCounts));
    const colGap = Math.max(30, maxFanOut * ROUTING_SPACING + 20);

    // --- Per-column fan-out: how many branch lines originate from each column ---
    // These lines extend into the GAP after the column, not into the column itself.
    const colBranchOut: Record<number, number> = {};
    for (const n of data.nodes) {
      for (const pid of n.parent_ids || []) {
        if (layout.ideaLane[n.id] === layout.ideaLane[pid]) continue;
        const pc = layout.depth[pid];
        colBranchOut[pc] = (colBranchOut[pc] || 0) + 1;
      }
    }

    // --- Column widths & x-positions ---
    // A column is compact only when ALL its nodes are compact.
    // Any important node forces the column to full width.
    const overrides = colWidthOverrides.value;
    const colWidth: Record<number, number> = {};
    for (let c = 0; c <= layout.maxDepth; c++) {
      const nodesInCol = data.nodes.filter((n) => layout.depth[n.id] === c);
      const hasImportant = effectiveCompactMode
        ? nodesInCol.some((n) => isImportant[n.id])
        : true;
      if (!hasImportant) {
        colWidth[c] = COMPACT_W;
      } else if (overrides[c] !== undefined) {
        colWidth[c] = Math.max(MIN_COL_WIDTH, overrides[c]);
      } else {
        colWidth[c] = DEFAULT_MAX_COL_WIDTH;
      }
    }
    // Pre-compute the gap between each pair of adjacent columns (d, d+1).
    // The gap must fit branch lines from the PARENT column. In the DAG,
    // parents are at lower depth. Lines exit the parent's outgoing edge
    // into the gap toward the child.
    //   Normal:   parent(d).right → gap → child(d+1).left   — gap is AFTER col d
    //   Reversed: parent(d).left  → gap → child(d+1).right  — gap is BEFORE col d
    const COMPACT_GAP = 14;
    const gapAfterDepth: Record<number, number> = {};
    for (let d = 0; d < layout.maxDepth; d++) {
      const fanOut = colBranchOut[d] || 0;
      const minGap = Math.max(COMPACT_GAP, fanOut * ROUTING_SPACING + 10);
      // Use tighter gap if both sides are compact
      const leftCompact = colWidth[d] <= COMPACT_W;
      const rightCompact = colWidth[d + 1] <= COMPACT_W;
      gapAfterDepth[d] = (leftCompact && rightCompact) ? minGap : Math.max(colGap, minGap);
    }

    const colX: Record<number, number> = {};
    let cx = 16;
    if (reversed) {
      // Layout left→right: maxDepth, gap, maxDepth-1, gap, ..., 0
      for (let c = layout.maxDepth; c >= 0; c--) {
        colX[c] = cx;
        cx += colWidth[c] || 0;
        if (c > 0) cx += gapAfterDepth[c - 1] || COMPACT_GAP;
      }
    } else {
      // Layout left→right: 0, gap, 1, gap, ..., maxDepth
      for (let c = 0; c <= layout.maxDepth; c++) {
        colX[c] = cx;
        cx += colWidth[c] || 0;
        if (c < layout.maxDepth) cx += gapAfterDepth[c] || COMPACT_GAP;
      }
    }
    const totalW = cx + 16;

    // --- Per-column y-packing with pass-through reservations ---
    const ROW_GAP = 3;
    const PAD_Y = 12;
    const PASS_H = 14;

    // Group stations by column
    const colNodes: Record<number, IdeaNode[]> = {};
    for (let idx = 0; idx < data.nodes.length; idx++) {
      const n = data.nodes[idx];
      const col = layout.depth[n.id];
      if (!colNodes[col]) colNodes[col] = [];
      colNodes[col].push(n);
    }

    // Compute per-lane SUBTREE activity (includes all descendant lanes via lane tree).
    const laneDirectAct: Record<number, string> = {};
    for (let idx = 0; idx < data.nodes.length; idx++) {
      const n = data.nodes[idx];
      const li = layout.ideaLane[n.id];
      const act = n.last_finish || n.first_start || n.created_at || "";
      if (!laneDirectAct[li] || act > laneDirectAct[li]) laneDirectAct[li] = act;
    }
    const laneFullAct: Record<number, string> = {};
    const computeLaneFullAct = (li: number): string => {
      if (laneFullAct[li] !== undefined) return laneFullAct[li];
      let best = laneDirectAct[li] || "";
      const ch = layout.laneChildren[li];
      if (ch) {
        for (let j = 0; j < ch.length; j++) {
          const ca = computeLaneFullAct(ch[j].childLane);
          if (ca > best) best = ca;
        }
      }
      laneFullAct[li] = best;
      return best;
    };
    for (let li = 0; li < layout.lanes.length; li++) computeLaneFullAct(li);

    // Compute per-lane "worst" status (for sorting: concluded=0, active=1, abandoned=2)
    const laneStatus: Record<number, number> = {};
    for (let idx = 0; idx < data.nodes.length; idx++) {
      const n = data.nodes[idx];
      const li = layout.ideaLane[n.id];
      const rank = STATUS_ORDER[n.status] !== undefined ? STATUS_ORDER[n.status] : 1;
      if (laneStatus[li] === undefined || rank > laneStatus[li]) laneStatus[li] = rank;
    }

    // Build explicit pass-through set by scanning ALL edges.
    const needsPass: Record<string, number> = {};
    // a) Same-lane backbone gaps
    for (let li = 0; li < layout.lanes.length; li++) {
      const laneIdeas = layout.lanes[li].ideas;
      if (laneIdeas.length < 2) continue;
      const cols: number[] = [];
      for (let j = 0; j < laneIdeas.length; j++) cols.push(layout.depth[laneIdeas[j]]);
      cols.sort((a, b) => a - b);
      for (let j = 0; j < cols.length - 1; j++) {
        for (let cc = cols[j] + 1; cc < cols[j + 1]; cc++) needsPass[li + "," + cc] = li;
      }
    }
    // b) Cross-lane edges that skip columns
    for (let idx = 0; idx < data.edges.length; idx++) {
      const e = data.edges[idx];
      const fl = layout.ideaLane[e.from];
      const tl = layout.ideaLane[e.to];
      if (fl === undefined || tl === undefined) continue;
      if (fl === tl) continue;
      const fc = layout.depth[e.from];
      const tc = layout.depth[e.to];
      if (fc === undefined || tc === undefined) continue;
      for (let cc = fc + 1; cc < tc; cc++) {
        needsPass[tl + "," + cc] = e.to;
      }
    }

    // Build slots per column. The vertical order is driven by the GLOBAL lane
    // row (layout.laneRow): the longest lane is row 0 and hugs the top, the next
    // longest is below it, etc. Stacking every column by the same lane order
    // keeps each lane on a stable horizontal band across columns, so the graph
    // grows rightward (single-direction scroll) instead of drifting diagonally
    // down. Status / subtree-activity remain as tie-breaks for the rare case of
    // two stations sharing a column slot order.
    interface Slot {
      type: string;
      nodeId: number;
      lane: number;
      h: number;
      statusRank: number;
      act: string;
      row: number;
    }
    const colSlots: Record<number, Slot[]> = {};
    for (let c = 0; c <= layout.maxDepth; c++) {
      const slots: Slot[] = [];
      const nodes = colNodes[c] || [];
      for (let j = 0; j < nodes.length; j++) {
        const n = nodes[j];
        const li = layout.ideaLane[n.id];
        const sr = STATUS_ORDER[n.status] !== undefined ? STATUS_ORDER[n.status] : 1;
        slots.push({
          type: "station",
          nodeId: n.id,
          lane: li,
          h: heights[n.id],
          statusRank: sr,
          act: laneFullAct[li] || "",
          row: layout.laneRow[li] ?? li,
        });
      }
      // Sort: 1) lane row (longest lane on top, then next, ...)  2) status
      //       3) subtree activity desc  4) node id (stable)
      slots.sort((a, b) => {
        if (a.row !== b.row) return a.row - b.row;
        if (a.statusRank !== b.statusRank) return a.statusRank - b.statusRank;
        if (a.act !== b.act) return b.act > a.act ? 1 : -1;
        return a.nodeId - b.nodeId;
      });
      colSlots[c] = slots;
    }

    // --- Primary parent per node (for merge alignment) ---
    // A multi-parent (merge) node visually CONTINUES one chain — its lane. If we
    // clamp it below ALL parents it jumps to a different row than the chain it
    // continues (the "step"). Instead we pick a single PRIMARY parent and align
    // the node to that one only; the other parent edges curve in (handled by the
    // branch router in subway-lines.ts). Primary = the same-lane parent (the
    // backbone the node continues); failing that, the parent on the topmost lane
    // (lowest laneRow = longest/most-active), tie-broken by subtree activity then
    // id. This keeps the dominant line flat across merges without diagonal drift.
    const primaryParent: Record<number, number> = {};
    for (let idx = 0; idx < data.nodes.length; idx++) {
      const n = data.nodes[idx];
      const pids = (n.parent_ids || []).filter((p) => layout.nodeMap[p]);
      if (!pids.length) continue;
      const myLane = layout.ideaLane[n.id];
      let best = pids[0];
      let bestSameLane = layout.ideaLane[pids[0]] === myLane;
      for (let j = 1; j < pids.length; j++) {
        const p = pids[j];
        const pSame = layout.ideaLane[p] === myLane;
        if (pSame !== bestSameLane) {
          if (pSame) { best = p; bestSameLane = true; }
          continue;
        }
        // Same same-lane status → prefer topmost lane (lowest row), then activity, then id
        const pRow = layout.laneRow[layout.ideaLane[p]] ?? layout.ideaLane[p];
        const bRow = layout.laneRow[layout.ideaLane[best]] ?? layout.ideaLane[best];
        if (pRow !== bRow) { if (pRow < bRow) best = p; continue; }
        const pAct = laneFullAct[layout.ideaLane[p]] || "";
        const bAct = laneFullAct[layout.ideaLane[best]] || "";
        if (pAct !== bAct) { if (pAct > bAct) best = p; continue; }
        if (p < best) best = p;
      }
      primaryParent[n.id] = best;
    }

    // === PASS 1: stack stations without pass-throughs ===
    const stationPos: Record<number, StationPos> = {};
    let maxY = 0;
    for (let c = 0; c <= layout.maxDepth; c++) {
      const slots = colSlots[c] || [];
      let y = PAD_Y;
      for (let i = 0; i < slots.length; i++) {
        const slot = slots[i];
        let minY = y;
        // A node never sits above its PRIMARY parent (the chain it continues), so
        // the dominant line stays flat across a merge. Secondary parents are not
        // used to clamp — their edges curve in instead — which avoids the
        // multi-parent "step" while preserving the no-diagonal-drift property.
        const pp = stationPos[primaryParent[slot.nodeId]];
        if (pp) minY = Math.max(minY, pp.y);
        y = minY;
        const isCompact = effectiveCompactMode && !isImportant[slot.nodeId];
        const nodeW = isCompact ? COMPACT_W : colWidth[c];
        stationPos[slot.nodeId] = { x: colX[c], y: y, w: nodeW, h: slot.h };
        y += slot.h + ROW_GAP;
      }
      if (y > maxY) maxY = y;
    }

    // === PASS 2: push stations down where horizontal line segments cross them ===
    const crossings: Record<number, number[]> = {};
    // a) Same-lane backbone: A(colA) -> B(colB) routes horizontally at B.cy
    for (let li = 0; li < layout.lanes.length; li++) {
      const laneIdeas = layout.lanes[li].ideas;
      if (laneIdeas.length < 2) continue;
      const sorted = laneIdeas.slice().sort((a, b) => layout.depth[a] - layout.depth[b]);
      for (let j = 0; j < sorted.length - 1; j++) {
        const aCol = layout.depth[sorted[j]],
          bCol = layout.depth[sorted[j + 1]];
        if (bCol <= aCol + 1) continue;
        const bP = stationPos[sorted[j + 1]];
        if (!bP) continue;
        const bCy = bP.y + bP.h / 2;
        for (let cc = aCol + 1; cc < bCol; cc++) {
          if (!crossings[cc]) crossings[cc] = [];
          crossings[cc].push(bCy);
        }
      }
    }
    // b) Cross-lane branch: routes horizontally at child.cy
    for (let idx = 0; idx < data.edges.length; idx++) {
      const e = data.edges[idx];
      const fl = layout.ideaLane[e.from],
        tl = layout.ideaLane[e.to];
      if (fl === undefined || tl === undefined || fl === tl) continue;
      const fc = layout.depth[e.from],
        tc = layout.depth[e.to];
      if (fc === undefined || tc === undefined || tc <= fc + 1) continue;
      const cP = stationPos[e.to];
      if (!cP) continue;
      const cCy = cP.y + cP.h / 2;
      for (let cc = fc + 1; cc < tc; cc++) {
        if (!crossings[cc]) crossings[cc] = [];
        crossings[cc].push(cCy);
      }
    }
    // For each column with crossings, check overlap with station boxes and push down
    for (let c = 0; c <= layout.maxDepth; c++) {
      const crs = crossings[c];
      if (!crs || !crs.length) continue;
      crs.sort((a, b) => a - b);
      // Deduplicate nearby crossings
      const unique = [crs[0]];
      for (let j = 1; j < crs.length; j++) {
        if (crs[j] - unique[unique.length - 1] > 4) unique.push(crs[j]);
      }
      const slots = colSlots[c] || [];
      for (let ci = 0; ci < unique.length; ci++) {
        const lineY = unique[ci];
        const halfH = PASS_H / 2;
        // Find any station that overlaps lineY +/- halfH
        for (let j = 0; j < slots.length; j++) {
          const sp = stationPos[slots[j].nodeId];
          if (!sp) continue;
          if (lineY + halfH > sp.y && lineY - halfH < sp.y + sp.h) {
            // Push this station and all below it down
            const pushTo = lineY + halfH + 2;
            const shift = pushTo - sp.y;
            if (shift > 0) {
              for (let k = j; k < slots.length; k++) {
                const sp2 = stationPos[slots[k].nodeId];
                if (!sp2) continue;
                sp2.y += shift;
              }
            }
            break; // only push once per crossing
          }
        }
      }
    }

    // Recompute maxY after adjustments
    maxY = 0;
    for (const nid in stationPos) {
      const sp = stationPos[nid as unknown as number];
      const bot = sp.y + sp.h + ROW_GAP;
      if (bot > maxY) maxY = bot;
    }
    const totalH = maxY + PAD_Y;

    // --- RENDER --- (continues in the same effect)

    // Helper: color for a given idea, closing over current mode/metric/state
    function colorForIdea(ideaId: number, m: string): string {
      return _colorForIdea(ideaId, m, metric, layout!, ideas, metricExperiments);
    }

    // --- Build SVG lines ---
    const svgContent = drawSubwayLines(data, layout, stationPos, mode, colorForIdea, reversed);

    // --- Build station HTML ---
    let html =
      '<svg class="subway-svg" id="subway-svg" width="' +
      totalW +
      '" height="' +
      totalH +
      '"></svg>';

    for (const n of data.nodes) {
      const p = stationPos[n.id];
      if (!p) continue;
      const ds = n.has_running ? "running" : n.status;
      const laneColor = IDEA_PALETTE[layout.ideaLane[n.id] % IDEA_PALETTE.length];

      if (effectiveCompactMode && !isImportant[n.id]) {
        // Compact pill node — positioned at column start like full stations.
        // Lane colour lives in the thin stripe + the mono ID; the surface stays
        // a quiet --bg-elev chip (no saturated fill, no white text).
        html +=
          '<div class="subway-dot" data-id="' + n.id +
          '" title="#' + n.id + ': ' + escapeHtml(n.description) +
          '" style="left:' + p.x +
          'px;top:' + p.y +
          'px;width:' + COMPACT_W +
          'px;height:' + COMPACT_H +
          'px;--lane:' + laneColor +
          '"><span class="subway-dot-id">#' + n.id + '</span></div>';
      } else {
        // Full station node — flat surface, thin lane stripe, badge carries status.
        html +=
          '<div class="subway-station' +
          (n.status === "suggested" ? " is-suggested" : "") +
          '" data-id="' +
          n.id +
          '" title="' +
          escapeHtml(n.description) +
          '" style="' +
          "left:" + p.x + "px;top:" + p.y + "px;width:" + p.w + "px" +
          ";--lane:" + laneColor +
          '">' +
          '<div class="subway-header"><span class="subway-id">#' +
          n.id + "</span>" + badgeHtml(ds, ideaProgress[n.id]) +
          '<span class="subway-desc">' +
          escapeHtml(ideaTitle(n.description)) +
          "</span></div></div>";
      }
    }

    // Add column resize handles
    for (let c = 0; c <= layout.maxDepth; c++) {
      const handleX = colX[c] + colWidth[c];
      html +=
        '<div class="dag-col-resize" data-col="' + c + '" style="' +
        "left:" + (handleX - 3) + "px;top:0;height:" + totalH + 'px"></div>';
    }

    container.innerHTML = html;
    container.style.minWidth = totalW + "px";
    container.style.minHeight = totalH + "px";

    // Inject SVG content
    const svgEl = container.querySelector("#subway-svg");
    if (svgEl) {
      svgEl.innerHTML = svgContent;
    }

    // --- Column resize drag handlers ---
    container.querySelectorAll(".dag-col-resize").forEach((handle) => {
      const col = parseInt((handle as HTMLElement).dataset.col!);
      let startX = 0;
      let startWidth = 0;

      function onMouseMove(e: MouseEvent) {
        const delta = e.clientX - startX;
        const newWidth = Math.max(MIN_COL_WIDTH, startWidth + delta);
        const updated = { ...colWidthOverrides.value, [col]: newWidth };
        colWidthOverrides.value = updated;
      }

      function onMouseUp() {
        document.removeEventListener("mousemove", onMouseMove);
        document.removeEventListener("mouseup", onMouseUp);
        document.body.style.cursor = "";
        document.body.style.userSelect = "";
      }

      (handle as HTMLElement).addEventListener("mousedown", (e: MouseEvent) => {
        e.preventDefault();
        startX = e.clientX;
        startWidth = colWidth[col] || DEFAULT_MAX_COL_WIDTH;
        document.body.style.cursor = "col-resize";
        document.body.style.userSelect = "none";
        document.addEventListener("mousemove", onMouseMove);
        document.addEventListener("mouseup", onMouseUp);
      });
    });

    // --- Build parent map for ancestor traversal ---
    const parentMap: Record<number, number[]> = {};
    for (let idx = 0; idx < data.nodes.length; idx++) {
      const n = data.nodes[idx];
      parentMap[n.id] = (n.parent_ids || []).filter((p) => layout.nodeMap[p]);
    }

    function getAncestors(ideaId: number): Record<number, boolean> {
      const ancestors: Record<number, boolean> = {};
      const queue = [ideaId];
      while (queue.length) {
        const cur = queue.shift()!;
        if (ancestors[cur]) continue;
        ancestors[cur] = true;
        const pids = parentMap[cur] || [];
        for (let j = 0; j < pids.length; j++) queue.push(pids[j]);
      }
      return ancestors;
    }

    const applyHighlight = (ideaId: number | null) => {
      const ancestors = ideaId ? getAncestors(ideaId) : null;
      // Highlight/dim stations
      container.querySelectorAll(".subway-station").forEach((el) => {
        const id = parseInt((el as HTMLElement).dataset.id!);
        if (!ancestors) {
          el.classList.remove("highlighted", "dimmed");
          return;
        }
        if (ancestors[id]) {
          el.classList.add("highlighted");
          el.classList.remove("dimmed");
        } else {
          el.classList.add("dimmed");
          el.classList.remove("highlighted");
        }
      });
      // Highlight/dim SVG edges
      const svg = container.querySelector("#subway-svg");
      if (svg) {
        svg.querySelectorAll(".svg-edge").forEach((el) => {
          const from = parseInt(el.getAttribute("data-from")!);
          const to = parseInt(el.getAttribute("data-to")!);
          if (!ancestors) {
            (el as SVGElement).style.opacity = "";
            (el as SVGElement).style.strokeWidth = "";
            return;
          }
          if (ancestors[from] && ancestors[to]) {
            (el as SVGElement).style.opacity = "1";
            (el as SVGElement).style.strokeWidth = "3";
          } else {
            (el as SVGElement).style.opacity = "0.1";
            (el as SVGElement).style.strokeWidth = "";
          }
        });
        svg.querySelectorAll(".svg-dot").forEach((el) => {
          const id = parseInt(el.getAttribute("data-idea")!);
          if (!ancestors) {
            (el as SVGElement).style.opacity = "";
            return;
          }
          (el as SVGElement).style.opacity = ancestors[id] ? "1" : "0.15";
        });
      }
    };

    // --- Attach hover and click handlers to stations AND dots ---
    // Hover both (a) drives the existing ancestor/edge highlight via
    // highlightedIdea, and (b) captures the hovered node's idea id + its screen
    // rect so the additive `.ui-tip` hover card can render over it. Works for
    // full .subway-station nodes and compact .subway-dot pills alike, so the
    // mini map is skimmable too. The card is pointer-events:none, so it never
    // intercepts the click-to-navigate handler below.
    container.querySelectorAll(".subway-station, .subway-dot").forEach((el) => {
      el.addEventListener("click", () => {
        const id = parseInt((el as HTMLElement).dataset.id!);
        navigateToIdea(id);
      });
      el.addEventListener("mouseenter", () => {
        const id = parseInt((el as HTMLElement).dataset.id!);
        highlightedIdea.value = id;
        setHoverCard({ id, rect: (el as HTMLElement).getBoundingClientRect() });
      });
      el.addEventListener("mouseleave", () => {
        highlightedIdea.value = null;
        setHoverCard((cur) => (cur && cur.id === parseInt((el as HTMLElement).dataset.id!) ? null : cur));
      });
    });

    // Apply current highlight state (in case it was set before render)
    applyHighlight(highlightedIdea.value);
  }, [data, layout, mode, metric, ideas, experiments, effectiveCompactMode, textOff, tags, tagMode, reversed, showAbandoned.value, showConcluded.value, showRunning.value, theme, visibleKey]);

  // =========================================================================
  // HIGHLIGHT EFFECT — reacts to highlightedIdea changes without full re-render
  // =========================================================================
  useEffect(() => {
    const container = containerRef.current;
    if (!container || !data || !layout) return;

    const parentMap: Record<number, number[]> = {};
    for (const n of data.nodes) {
      parentMap[n.id] = (n.parent_ids || []).filter((p) => layout.nodeMap[p]);
    }

    function getAncestors(ideaId: number): Record<number, boolean> {
      const ancestors: Record<number, boolean> = {};
      const queue = [ideaId];
      while (queue.length) {
        const cur = queue.shift()!;
        if (ancestors[cur]) continue;
        ancestors[cur] = true;
        const pids = parentMap[cur] || [];
        for (let j = 0; j < pids.length; j++) queue.push(pids[j]);
      }
      return ancestors;
    }

    const ancestors = highlighted ? getAncestors(highlighted) : null;

    // Highlight/dim stations and dots
    container.querySelectorAll(".subway-station, .subway-dot").forEach((el) => {
      const id = parseInt((el as HTMLElement).dataset.id!);
      if (!ancestors) {
        el.classList.remove("highlighted", "dimmed");
        return;
      }
      if (ancestors[id]) {
        el.classList.add("highlighted");
        el.classList.remove("dimmed");
      } else {
        el.classList.add("dimmed");
        el.classList.remove("highlighted");
      }
    });

    // Highlight/dim SVG edges
    const svg = container.querySelector("#subway-svg");
    if (svg) {
      svg.querySelectorAll(".svg-edge").forEach((el) => {
        const from = parseInt(el.getAttribute("data-from")!);
        const to = parseInt(el.getAttribute("data-to")!);
        if (!ancestors) {
          (el as SVGElement).style.opacity = "";
          (el as SVGElement).style.strokeWidth = "";
          return;
        }
        if (ancestors[from] && ancestors[to]) {
          (el as SVGElement).style.opacity = "1";
          (el as SVGElement).style.strokeWidth = "5";
        } else {
          (el as SVGElement).style.opacity = "0.1";
          (el as SVGElement).style.strokeWidth = "";
        }
      });
      svg.querySelectorAll(".svg-dot").forEach((el) => {
        const id = parseInt(el.getAttribute("data-idea")!);
        if (!ancestors) {
          (el as SVGElement).style.opacity = "";
          return;
        }
        (el as SVGElement).style.opacity = ancestors[id] ? "1" : "0.15";
      });
    }
  }, [highlighted, data, layout]);

  // =========================================================================
  // JSX — the container div hosts imperatively managed DOM content.
  // =========================================================================
  return (
    <div class="subway-wrap">
      {/* Toolbar header strip — quiet .ui-toggle chips + the find-idea search.
          Lives in normal flow ABOVE #graph-container (not floating over it) so
          it reserves its own height and never overlaps the top row of stations.
          TEXT flips showNodeText (off → compact node-only map, labels hidden);
          MINI flips improvementsOnly (the existing compact-only mode). */}
      <div class="subway-toolbar" role="group" aria-label="Graph controls">
        {!researchTextReady.value && <span role="status">Loading searchable idea text…</span>}
        <SearchFilter
          class="subway-search"
          placeholder="find idea…"
          applied={[]}
          suggest={(q, category) => {
            // graph only has ideas; "idea:" lists all, other prefixes match nothing
            if (!researchTextReady.value || (category && category !== "idea")) return [];
            const query = q.trim().toLowerCase();
            if (!query && !category) return [];
            const out: FilterItem[] = [];
            for (const id in ideas) {
              const title = ideaTitle(ideas[id]?.description ?? "");
              const match = !query || `#${id}`.includes(query) || String(id).includes(query) || title.toLowerCase().includes(query);
              if (match) out.push({ id: `idea:${id}`, category: "idea", label: `#${id} ${title}`, value: String(id) });
              if (out.length >= 30) break;
            }
            return out;
          }}
          onApply={(item) => navigateToIdea(Number(item.value))}
          onToggle={() => {}}
          onRemove={() => {}}
        />
        <button
          type="button"
          class={"ui-toggle" + (showNodeText.value ? " is-active" : "")}
          title="Full nodes with idea text"
          aria-pressed={showNodeText.value}
          onClick={() => { showNodeText.value = true; }}
        >
          TEXT
        </button>
        <button
          type="button"
          class={"ui-toggle" + (!showNodeText.value ? " is-active" : "")}
          title="Compact node-only map"
          aria-pressed={!showNodeText.value}
          onClick={() => { showNodeText.value = false; }}
        >
          MINI
        </button>
      </div>
      <div id="graph-container">
        <div
          id="graph"
          ref={containerRef}
          style={{ position: "relative", minHeight: "100%" }}
        />
      </div>
      {/* Additive hover card — the shared `.ui-tip` (purple-outlined, fixed,
          pointer-events:none) rendering ideaTipContent. Idea data is built ONLY
          for the hovered node, not for every node. Shows: idea #id + status
          badge, the best value of the selected metric across the idea's runs
          (omitted when there's no metric/data), the run count, and the title. */}
      {hoverCard && (() => {
        const node = data?.nodes.find((n) => n.id === hoverCard.id);
        if (!node) return null;
        // runs = experiments tagged to this idea; best = best metric value among them.
        let runs = 0;
        let best: { metricName?: string; value: number } | null = null;
        if (experiments.length) {
          const lower = metric ? isLowerBetter(metric) : false;
          let bestVal: number | null = null;
          for (const exp of experiments) {
            if (exp.idea_id !== hoverCard.id) continue;
            runs++;
            if (!metric) continue;
            const v = exp.metrics?.[metric];
            if (typeof v !== "number" || !Number.isFinite(v)) continue;
            if (bestVal === null || (lower ? v < bestVal : v > bestVal)) bestVal = v;
          }
          if (metric && bestVal !== null) best = { metricName: fmtMetricName(metric), value: bestVal };
        }
        return (
          <DagTooltip anchor={hoverCard.rect}>
            {ideaTipContent({
              id: hoverCard.id,
              status: node.has_running ? "running" : node.status,
              title: ideaTitle(node.description),
              best,
              runs,
            })}
          </DagTooltip>
        );
      })()}
    </div>
  );
}
