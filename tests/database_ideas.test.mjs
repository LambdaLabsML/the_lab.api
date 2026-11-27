import { test } from 'node:test';
import assert from 'node:assert/strict';
import { selectDatabaseIdeas } from '../dashboard/src/lib/database-ideas.ts';

const ideas = [
  {id:3, description:'Alpha preview', status:'active'},
  {id:2, description:'Other preview', status:'concluded'},
  {id:1, description:null, status:null},
];
test('preview search distinguishes unresolved descriptions from definitive no matches', () => {
  const result = selectDatabaseIdeas(ideas, 'alpha', false);
  assert.deepEqual(result.matches.map(i=>i.id), [3]);
  assert.equal(result.pendingCount, 2);
  const tail = selectDatabaseIdeas(ideas, 'tail only', false);
  assert.equal(tail.matches.length, 0);
  assert.equal(tail.pendingCount, ideas.length);
});
test('hydration restores exact text filtering and ordered results', () => {
  const full = ideas.map(i => ({...i, description: i.id === 2 ? 'Other preview with tail only match' : i.description}));
  assert.deepEqual(selectDatabaseIdeas(full, 'tail only', true), {matches:[full[1]],pendingCount:0});
  assert.deepEqual(selectDatabaseIdeas(full, 'absent', true), {matches:[],pendingCount:0});
  assert.deepEqual(selectDatabaseIdeas(full, 'concluded', true).matches, [full[1]]);
  assert.deepEqual(selectDatabaseIdeas(full, '3', true).matches, [full[0]]);
});
test('empty search returns the same ordered list without reading descriptions', () => {
  const rows = [{id:1, get description() { throw Error('unnecessary full-text work'); }}];
  for(const ready of [false,true]) assert.equal(selectDatabaseIdeas(rows, '', ready).matches, rows);
  assert.deepEqual(selectDatabaseIdeas([], 'alpha', false), {matches:[],pendingCount:0});
});
test('deletions and edits cannot leave cached preview matches behind', () => {
  assert.equal(selectDatabaseIdeas(ideas, 'alpha', false).matches.length, 1);
  const removed = ideas.filter(i=>i.id!==3);
  assert.deepEqual(selectDatabaseIdeas(removed, 'alpha', true), {matches:[],pendingCount:0});
  const edited = [{...ideas[0],description:'Different exact text'}];
  assert.deepEqual(selectDatabaseIdeas(edited, 'alpha', true), {matches:[],pendingCount:0});
});
