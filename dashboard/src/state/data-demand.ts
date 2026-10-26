/** Heavy research data is requested only while a research view is visible. */
export let researchDataVisible = false;
let onChange: (() => void) | null = null;
export function setResearchDataVisible(value: boolean): void {
  if (value === researchDataVisible) return;
  researchDataVisible = value;
  onChange?.();
}
export function subscribeDataDemand(callback: () => void): () => void {
  onChange = callback;
  return () => { if (onChange === callback) onChange = null; };
}
