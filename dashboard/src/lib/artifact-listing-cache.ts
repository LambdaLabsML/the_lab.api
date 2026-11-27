import { signal } from "@preact/signals";
import type { ArtifactEntry } from "../state/api";

type ArtifactListing = ArtifactEntry[] | "loading" | "error";
type ArtifactListLoader = (path: string) => Promise<{ entries: ArtifactEntry[] }>;

/** Shares list requests and results between intent prefetch, tree, and folder pane. */
export class ArtifactListingCache {
  readonly listings = signal<Record<string, ArtifactListing>>({});
  private readonly load: ArtifactListLoader;
  private readonly pending = new Map<string, symbol>();

  constructor(load: ArtifactListLoader) {
    this.load = load;
  }

  async loadPath(path: string, force = false): Promise<void> {
    const current = this.listings.peek()[path];
    if (!force && (current === "loading" || Array.isArray(current))) return;
    const request = Symbol();
    this.pending.set(path, request);
    this.listings.value = { ...this.listings.peek(), [path]: "loading" };
    let listing: ArtifactListing;
    try {
      listing = (await this.load(path)).entries;
    } catch {
      listing = "error";
    }
    // A manual refresh or a save may supersede an intent prefetch in flight.
    if (this.pending.get(path) === request) {
      this.pending.delete(path);
      this.listings.value = { ...this.listings.peek(), [path]: listing };
    }
  }
}
