/** A run of empty columns can share a native table cell without losing values. */
export interface MetricCell {
  key: string;
  index: number;
  span: number;
  value: number | undefined;
}

export function compactMetricCells(
  keys: string[],
  selected: string,
  resolve: (key: string) => number | undefined,
): MetricCell[] {
  const cells: MetricCell[] = [];
  for (let index = 0; index < keys.length; index++) {
    const key = keys[index];
    const value = resolve(key);
    const previous = cells[cells.length - 1];
    // Keep the selected column separate so its background remains continuous.
    // HTML limits colspan to 1000, even when a dataset has more columns.
    if (value === undefined && key !== selected && previous && previous.value === undefined && previous.key !== selected && previous.span < 1000) {
      previous.span++;
    } else {
      cells.push({ key, index, span: 1, value });
    }
  }
  return cells;
}
