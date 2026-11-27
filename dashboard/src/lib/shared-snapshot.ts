/** One memory-only snapshot shared by readers, with coalesced revalidation. */
export class SharedSnapshot<T> {
  private latest: { value: T; at: number } | null = null;
  private pending: Promise<T | null> | null = null;
  private generation = 0;
  private listeners = new Set<(value: T) => void>();
  private fetchValue: () => Promise<T>;
  private maxAge: number;

  constructor(fetchValue: () => Promise<T>, maxAge = 30_000) {
    this.fetchValue = fetchValue;
    this.maxAge = maxAge;
  }

  current(): T | null {
    return this.latest && Date.now() - this.latest.at <= this.maxAge ? this.latest.value : null;
  }

  subscribe(listener: (value: T) => void): () => void {
    this.listeners.add(listener);
    const current = this.current();
    if (current != null) listener(current);
    return () => { this.listeners.delete(listener); };
  }

  load(force = false): Promise<T | null> {
    if (this.pending && !force) return this.pending;
    // After a mutation, neither new readers nor a late ordinary response may
    // restore the previous snapshot. Mounted readers retain their last view.
    if (force) this.latest = null;
    const generation = ++this.generation;
    const pending = this.fetchValue().then(value => {
      if (generation !== this.generation) return null;
      this.latest = { value, at: Date.now() };
      for (const listener of this.listeners) listener(value);
      return value;
    }, error => {
      if (generation !== this.generation) return null;
      throw error;
    }).finally(() => {
      if (this.pending === pending) this.pending = null;
    });
    this.pending = pending;
    return pending;
  }
}
