import type { AgentCostEntry } from "../state/signals";

/** Cost spent in a period, using cumulative snapshots for live agents. */
export function costInWindow(rec: AgentCostEntry, sinceMs: number | null): number {
  if (rec.readings && rec.readings.length > 0) {
    const last = rec.readings[rec.readings.length - 1].cost;
    // A missing price is still loading and cannot contribute a known cost.
    if (last == null) return 0;
    if (sinceMs == null) return last;
    let before = 0;
    for (const reading of rec.readings) {
      if (Date.parse(reading.ts) >= sinceMs) break;
      if (reading.cost != null) before = reading.cost;
    }
    return Math.max(0, last - before);
  }
  if (typeof rec.cost === "number") {
    if (sinceMs == null) return rec.cost;
    return Date.parse(rec.ts) >= sinceMs ? rec.cost : 0;
  }
  return 0;
}
