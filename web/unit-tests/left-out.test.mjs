import assert from 'node:assert/strict';
import test from 'node:test';
import { leftOutSummary, restoredMessage } from '../src/lib/left-out.ts';

test('the share of what was left out is told in words', () => {
  assert.equal(
    leftOutSummary({
      left_out_counts: { note: 12, table_of_contents: 2 },
      left_out_word_share: 0.0312
    }),
    '14 passages, 3 % of the text'
  );
  assert.equal(
    leftOutSummary({
      left_out_counts: { page_number: 1 },
      left_out_word_share: 0.0004
    }),
    '1 passage, less than 1 % of the text'
  );
  // Nothing left out, and texts cleaned before the lists existed.
  assert.equal(leftOutSummary({ left_out_counts: {} }), '');
  assert.equal(leftOutSummary({}), '');
  assert.equal(leftOutSummary(null), '');
});

test('passages that lost their place are named', () => {
  const placed = { id: 'a', placed_at_end_of_chapter: true };
  const text = 'cleaned';
  assert.equal(
    restoredMessage({
      clean_text_artifact_id: text,
      restored_count: 1,
      placements: [placed]
    }),
    'The passage is back in the text. The paragraph it stood before is gone, so it is at the end of its chapter. Prepare the text again to hear it.'
  );
  assert.equal(
    restoredMessage({
      clean_text_artifact_id: text,
      restored_count: 3,
      placements: [placed, { ...placed, id: 'b' }]
    }),
    '3 passages are back in the text. 2 of them are at the end of their chapters, because the next paragraph is gone. Prepare the text again to hear them.'
  );
});
