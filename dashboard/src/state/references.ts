import { signal } from "@preact/signals";
/** Labels for rich-text links; does not require downloading experiment metrics. */
export const knownExperimentLabels = signal<Set<string>>(new Set());
