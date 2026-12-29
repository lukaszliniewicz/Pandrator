import assert from 'node:assert/strict';
import { Buffer } from 'node:buffer';
import { test } from 'node:test';
import { fileURLToPath, URL } from 'node:url';
import { build } from 'esbuild';

const bundle = await build({
  stdin: {
    contents: `export * from './subtitle-review-changes';
      export * from './subtitle-review-columns';
      export { reviewContent } from './subtitle-review-drafts';`,
    resolveDir: fileURLToPath(new URL('../src/lib', import.meta.url))
  },
  bundle: true,
  write: false,
  format: 'esm',
  platform: 'browser'
});
const review = await import(
  `data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].text).toString('base64')}`
);

const cue = (id, start_ms, text, more = {}) => ({
  id,
  ordinal: 0,
  start_ms,
  end_ms: start_ms + 1000,
  text,
  ...more
});
const payload = (segments) => ({
  columns: [{ artifact_id: 'v1', segments }],
  rows: []
});

test('a draft gives the records that were changed, and no others', () => {
  const saved = payload([
    cue('a', 0, 'One'),
    cue('b', 1000, 'Two'),
    cue('c', 2000, 'Three')
  ]);
  const baseline = review.reviewContent(saved);
  const draft = payload([
    cue('a', 0, 'One'),
    cue('b', 1000, 'Two, corrected', { starts_new_turn: true }),
    { ...cue(undefined, 2000, 'Thr'), draft_id: 'new' }
  ]);
  const changes = review.reviewChanges(draft, baseline, 'v1');
  assert.deepEqual(
    changes.map(({ kind, id, number }) => [kind, id, number]),
    [
      ['changed', 'b', 2],
      ['added', 'new', 3],
      ['deleted', 'c', 3]
    ]
  );
  assert.deepEqual(review.otherChanges(changes[0]), ['Starts a new utterance']);
});

test('a change finds its place in a newer version by its time, and writes only what was changed', () => {
  const baseline = review.reviewContent(
    payload([cue('a', 0, 'One'), cue('b', 1000, 'Two', { speaker: 'Ann' })])
  );
  const [change] = review.reviewChanges(
    payload([cue('a', 0, 'One'), cue('b', 1000, 'Two!', { speaker: 'Ann' })]),
    baseline,
    'v1'
  );
  // A saved version gives every cue a new id.
  const newer = [
    cue('x', 0, 'One'),
    cue('y', 1050, 'Two', { speaker: 'Beth' }),
    cue('z', 2100, 'Three')
  ];
  const place = review.matchingRecord(change, newer);
  assert.equal(place.id, 'y');
  assert.equal(review.untouched(change, place), true);
  assert.equal(review.isPutBack(change, place), false);
  review.putBack(change, place);
  assert.deepEqual(
    [place.text, place.speaker, place.start_ms],
    ['Two!', 'Beth', 1050]
  );
  assert.equal(review.isPutBack(change, place), true);

  // Somebody else changed the same words, or the cue is gone.
  assert.equal(review.untouched(change, cue('y', 1000, 'Too')), false);
  assert.equal(
    review.matchingRecord(change, [cue('x', 0, 'One'), cue('z', 9000, 'End')]),
    undefined
  );
});

test('a translation opens beside its source, and then as it was left', () => {
  const kept = new Map();
  globalThis.localStorage = {
    getItem: (key) => kept.get(key) ?? null,
    setItem: (key, value) => void kept.set(key, value),
    removeItem: (key) => void kept.delete(key)
  };
  const item = (artifact_id, document_id, revision, source_artifact_id) => ({
    artifact_id,
    document_id,
    revision,
    source_artifact_id
  });
  const items = [
    item('de-1', 'de', 1, 'en-1'),
    item('en-1', 'en', 1),
    item('en-2', 'en', 2),
    item('raw-1', 'raw', 1)
  ];
  const open = (id, list = items) => review.openingColumns('p', id, list);
  assert.deepEqual(open('de-1'), ['en-1', 'de-1']);
  assert.deepEqual(open('en-2'), ['en-2']);
  assert.deepEqual(open('not in the list'), ['not in the list']);

  // The newest version stays the newest one; an earlier one that was chosen stays.
  review.rememberColumns('p', ['en-2', 'de-1', 'raw-1'], 'de-1', items);
  const later = [
    ...items,
    item('de-2', 'de', 2, 'en-1'),
    item('en-3', 'en', 3)
  ];
  assert.deepEqual(open('de-2', later), ['en-3', 'de-2', 'raw-1']);
  review.rememberColumns('p', ['en-1', 'de-1'], 'de-1', items);
  assert.deepEqual(open('de-2', later), ['en-1', 'de-2']);

  // Whoever removed the source does not get it back.
  review.rememberColumns('p', ['de-1'], 'de-1', items);
  assert.deepEqual(open('de-1'), ['de-1']);
  delete globalThis.localStorage;
});

const change = (start_ms, before, after, more = {}) => {
  const values = (fields) => ({
    text: 'Text',
    speaker: '',
    start_ms,
    end_ms: start_ms + 1000,
    starts_new_turn: false,
    review_state: 'clear',
    review_note: '',
    ...fields
  });
  return {
    id: 'p000002',
    unit: 'passage',
    kind: 'changed',
    number: 2,
    before: before && values(before),
    after: after && values(after),
    ...more
  };
};

test('a passage number that names another passage now is not taken for the same', () => {
  const note = change(1000, {}, { review_note: 'Check Second' });
  assert.equal(
    review.matchingRecord(note, [cue('p000002', 3000, 'Third')]),
    undefined
  );
  assert.equal(
    review.matchingRecord(note, [
      cue('p000001', 1000, 'Second'),
      cue('p000002', 3000, 'Third')
    ])?.text,
    'Second'
  );
});

test('a passage that was deleted and is still there is not done', () => {
  const removed = change(1000, {}, undefined, { kind: 'deleted' });
  assert.equal(review.isPutBack(removed, cue('p000002', 1000, 'Text')), false);
});

test('changes made in turn become one, field by field', () => {
  const first = change(1000, { text: 'A' }, { text: 'B', speaker: 'Ann' });
  const second = change(1000, { text: 'B' }, { text: 'C' });
  const elsewhere = change(9000, {}, { text: 'Z' });
  const records = [
    { ...cue(second.id, 1000, 'B'), end_ms: second.before.end_ms },
    cue('far', 9000, 'Y')
  ];
  const merged = review.mergeChanges([first, elsewhere], [second], records);
  assert.equal(merged.length, 2);
  assert.equal(merged[0], elsewhere);
  assert.deepEqual(
    [merged[1].before.text, merged[1].after.text, merged[1].after.speaker],
    ['B', 'C', 'Ann']
  );
  // The same number in another document is something else.
  assert.equal(
    review.mergeChanges(
      [{ ...first, document: 'source' }],
      [{ ...second, document: 'translation' }],
      records
    ).length,
    2
  );
});

test('changes of two captions that overlap both stay', () => {
  const span = (id, start_ms, text) => ({
    ...cue(id, start_ms, text),
    end_ms: start_ms + 2000
  });
  const version = (one, two, id) =>
    payload([span(`${id}-a`, 1000, one), span(`${id}-b`, 2000, two)]);
  const draftOf = (saved, draft) => [
    review.reviewChanges(draft, review.reviewContent(saved), 'v1'),
    review.savedRecords(draft, review.reviewContent(saved), 'v1')
  ];
  const [first] = draftOf(
    version('A', 'B', 'old'),
    version('A, mine', 'B', 'old')
  );
  const [second, records] = draftOf(
    version('A', 'B', 'new'),
    version('A', 'B, mine', 'new')
  );
  const both = review.mergeChanges(first, second, records);
  assert.deepEqual(
    both.map((change) => change.after.text),
    ['A, mine', 'B, mine']
  );
  const [again] = draftOf(
    version('A', 'B', 'new'),
    version('A, better', 'B', 'new')
  );
  assert.deepEqual(
    review.mergeChanges(first, again, records).map((item) => item.after.text),
    ['A, better']
  );
});
