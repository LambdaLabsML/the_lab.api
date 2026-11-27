import { listArtifacts } from "./api";
import { ArtifactListingCache } from "../lib/artifact-listing-cache";

const artifactCache = new ArtifactListingCache(listArtifacts);
export const artifactListings = artifactCache.listings;

export function loadArtifactListing(path: string, force = false): Promise<void> {
  return artifactCache.loadPath(path, force);
}

/** Start loading the root only when the user shows intent to open Artifacts. */
export function prefetchArtifactRoot(): Promise<void> {
  return loadArtifactListing("");
}
