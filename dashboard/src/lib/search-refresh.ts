/** Debounce typing, with one immediate refresh when a search is committed. */
export class SearchRefresh {
  private timer: ReturnType<typeof setTimeout> | null = null;
  private pending: (() => void) | null = null;

  schedule(refresh: () => void, typing: boolean) {
    this.cancel();
    if (!typing) { refresh(); return; }
    this.pending = refresh;
    this.timer = setTimeout(() => this.flush(), 250);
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
