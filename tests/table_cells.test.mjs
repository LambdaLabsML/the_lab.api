import { test } from 'node:test';
import assert from 'node:assert/strict';
import { compactMetricCells } from '../dashboard/src/lib/table-cells.ts';

test('empty runs retain column positions, values, and a separate selected column', () => {
  const keys = ['missing', 'zero', 'a', 'b', 'selected', 'c', 'd', 'negative', 'last'];
  const values = { zero: 0, negative: -2 };
  const cells = compactMetricCells(keys, 'selected', key => values[key]);
  assert.deepEqual(cells.map(({index, span}) => [index, span]), [[0,1],[1,1],[2,2],[4,1],[5,2],[7,1],[8,1]]);
  const expanded = cells.flatMap(cell => Array.from({length:cell.span}, () => cell.value));
  assert.deepEqual(expanded, keys.map(key => values[key]));
});

test('column ordering and visibility can change without stale positions', () => {
  const values = { a: 1, c: 3 };
  const cells = compactMetricCells(['c', 'blank2', 'blank1', 'a'], '', key => values[key]);
  assert.deepEqual(cells, [
    {key:'c',index:0,span:1,value:3},
    {key:'blank2',index:1,span:2,value:undefined},
    {key:'a',index:3,span:1,value:1},
  ]);
});

test('empty spans respect the native HTML limit and cover every column', () => {
  const keys = Array.from({length:2501}, (_, i) => String(i));
  const cells = compactMetricCells(keys, '', () => undefined);
  assert.deepEqual(cells.map(cell => [cell.index, cell.span]), [[0,1000],[1000,1000],[2000,501]]);
  assert.deepEqual(compactMetricCells([], '', () => undefined), []);
});
