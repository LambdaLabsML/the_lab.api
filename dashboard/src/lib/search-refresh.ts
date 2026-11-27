/** Debounce typing, with one immediate refresh when a search is committed. */
export class SearchRefresh {
  private timer: ReturnType<typeof setTimeout> | null = null;
  private pending: (() => void) | null = null;
  private lastQuery: string | null = null;
  private lastTypedAt: number | null = null;

  get isPending() { return this.pending !== null; }

  schedule(refresh: () => void, typing: boolean, query = "", initialDelay = 0) {
    this.cancel();
    let delay = initialDelay;
    if (typing) {
      const now = Date.now();
      const gap = this.lastTypedAt === null ? 0 : now - this.lastTypedAt;
      const continuing = this.lastQuery !== null
        && (query.startsWith(this.lastQuery) || this.lastQuery.startsWith(query));
      // Fast typing gets a short trailing delay. Learn slower key intervals
      // before shortening it, so continuous typing still sends one request.
      delay = continuing && gap > 0 && gap < 750
        ? Math.max(150, Math.min(500, Math.ceil(gap * 1.2)))
        : query.length < 3 ? 250 : 150;
      this.lastTypedAt = now; this.lastQuery = query;
    } else {
      this.lastTypedAt = null; this.lastQuery = null;
    }
    if (delay <= 0) { refresh(); return; }
    this.pending = refresh;
    this.timer = setTimeout(() => this.flush(), delay);
  }

  flush() {
    const refresh = this.pending;
    this.cancel();
    refresh?.();
  }

  cancel() {
    if (this.timer !== null) clearTimeout(this.timer);
    this.timer = null;
    this.pending = null;
  }
}
