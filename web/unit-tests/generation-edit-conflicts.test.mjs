import assert from 'node:assert/strict';
import test from 'node:test';
import { changedElsewhere } from '../src/lib/generation-edit-conflicts.ts';

const row = { text: 'Old.', optimized_text: 'Olde.', marked: false };

test('a change that fits the row it was made on goes out', () => {
  const changes = { text: 'Mine.' };
  assert.equal(changedElsewhere({ changes, item: row, current: row }), '');
  // Something else about the row is newer.
  const current = { ...row, marked: true };
  assert.equal(changedElsewhere({ changes, item: row, current }), '');
});

test('a change that waited does not replace what came in meanwhile', () => {
  const current = { ...row, text: 'Theirs.', optimized_text: null };
  for (const changes of [{ text: 'Mine.' }, { optimized_text: 'Mine.' }])
    assert.match(
      changedElsewhere({ changes, item: row, current }),
      /changed elsewhere.*now reads “Theirs\.”/
    );
  // The same value, or another field, is no conflict.
  for (const changes of [
    { text: 'Theirs.', optimized_text: null },
    { marked: true }
  ])
    assert.equal(changedElsewhere({ changes, item: row, current }), '');
});

test('the page may go on from its own last save', () => {
  const current = { ...row, text: 'First.', optimized_text: null };
  const changes = { text: 'Second.' };
  assert.equal(
    changedElsewhere({ changes, item: row, current, own: current }),
    ''
  );
});

test('a refused change is measured against what was shown with it', () => {
  const changes = { optimized_text: 'Mine.' };
  const current = { ...row, text: 'Theirs.', optimized_text: null };
  const again = (seen) =>
    changedElsewhere({
      changes,
      item: row,
      current,
      earlier: { changes, seen },
      own: current
    });
  assert.match(again(row), /changed elsewhere/);
  assert.equal(again(current), '');
});
