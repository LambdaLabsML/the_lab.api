/** Heavy research data is requested only while a research view is visible. */
export let researchDataVisible = false;
export let researchPreviewAllowed = false;
export let ideasDataVisible = false;
let onChange: (() => void) | null = null;
export function setResearchDataVisible(value: boolean, previewAllowed = false, ideasOnly = false): void {
  researchPreviewAllowed = previewAllowed;
  const changed = value !== researchDataVisible || ideasOnly !== ideasDataVisible;
  researchDataVisible = value;
  ideasDataVisible = ideasOnly;
  if (!changed) return;
  onChange?.();
}
export function subscribeDataDemand(callback: () => void): () => void {
  onChange = callback;
  return () => { if (onChange === callback) onChange = null; };
}
