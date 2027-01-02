import assert from 'node:assert/strict';
import test from 'node:test';
import {
  captionProblemText,
  characterCount,
  findCaptionProblems
} from '../src/lib/caption-limits.ts';

const limits = {
  max_chars_per_second: 20,
  max_chars_per_line: 60,
  max_lines: 2,
  min_duration_ms: 833,
  wide_characters: false
};
const caption = (text, seconds) => ({
  start_ms: 1000,
  end_ms: 1000 + seconds * 1000,
  text
});

test('characters are counted as the export counts them', () => {
  assert.equal(characterCount('ferry'), 5);
  assert.equal(characterCount('zażółć'), 6);
  assert.equal(characterCount('e\u0301'), 1);
  assert.equal(characterCount('船が出た'), 4);
  assert.equal(characterCount('船 ok'), 2.5);
  assert.equal(characterCount('ﾌﾈ船'), 2);
  assert.equal(characterCount('🇵🇱', true), 0.5);
  assert.equal(characterCount('ㄅ', true), 1);
});

test('fast, long and short captions are named; a limit that is just met is not', () => {
  const found = findCaptionProblems(
    [
      caption('x'.repeat(40), 2),
      caption('x'.repeat(41), 2),
      caption('word '.repeat(30), 10),
      caption('Yes.', 0.5),
      caption('', 1),
      caption('No length', 0)
    ],
    limits
  );
  assert.deepEqual([...found.keys()], [1, 2, 3]);
  assert.equal(found.get(1).speed, 20.5);
  assert.deepEqual(found.get(2), { tooLong: true });
  assert.deepEqual(found.get(3), { tooShort: true });
  assert.equal(findCaptionProblems([caption('x', 0.1)], undefined).size, 0);
});

test('line breaks count only where the export keeps them', () => {
  const captions = [
    caption('word '.repeat(13) + '\nend', 8),
    caption('one\ntwo\nthree', 8),
    caption('one\ntwo', 8),
    caption('word '.repeat(13), 8)
  ];
  assert.equal(findCaptionProblems(captions, limits).size, 0);
  const found = findCaptionProblems(captions, limits, true);
  assert.deepEqual([...found.keys()], [0, 1]);
  assert.equal(
    captionProblemText(found.get(0), limits),
    'Its line breaks do not fit: at most 2 lines of 60 characters.'
  );
});

test('the words name the limit', () => {
  assert.equal(
    captionProblemText({ speed: 46.9, tooLong: true }, limits),
    'Too fast to read: 47 characters a second, at most 20. Too long for 2 lines of 60 characters.'
  );
});

test('lines of Japanese are joined without a space, as the export joins them', () => {
  const limits = {
    max_chars_per_second: 4,
    max_chars_per_line: 20,
    max_lines: 2,
    min_duration_ms: 500,
    wide_characters: true
  };
  const ten = '船'.repeat(10);
  const captions = [{ start_ms: 0, end_ms: 5000, text: `${ten}\n${ten}` }];
  assert.equal(findCaptionProblems(captions, limits).size, 0);
});

test('lines are joined at the same places as in the export', () => {
  const limits = {
    max_chars_per_second: 0.1,
    max_chars_per_line: 20,
    max_lines: 2,
    min_duration_ms: 500,
    wide_characters: true
  };
  // The numbers are those of text_units.join_wrapped_lines and its count.
  for (const [text, characters] of [
    ['Ａ\nＢ', 2.5],
    ['ﾡ\nﾢ', 1.5],
    ['한국\n사람', 4.5],
    ['船\nabc', 2.5],
    ['ab \n cd', 2.5],
    ['𠮷\n𠮷', 2],
    ["船。\n's avonds", 7],
    ['ㄅ\n˪', 2]
  ]) {
    const captions = [{ start_ms: 0, end_ms: 1000, text }];
    assert.equal(
      findCaptionProblems(captions, limits).get(0)?.speed,
      characters,
      text
    );
  }
});

test('an ideographic space at a line break counts, as in the export', () => {
  const limits = {
    max_chars_per_second: 2.5,
    max_chars_per_line: 20,
    max_lines: 2,
    min_duration_ms: 500,
    wide_characters: true
  };
  const text = '船\u3000\n船';
  const problem = findCaptionProblems(
    [{ start_ms: 0, end_ms: 1000, text }],
    limits
  ).get(0);
  assert.equal(problem?.speed, 3);
});

test('a long run of spaces or of lines does not hold up typing', () => {
  const limits = {
    max_chars_per_second: 1,
    max_chars_per_line: 20,
    max_lines: 2,
    min_duration_ms: 500,
    wide_characters: false
  };
  const started = performance.now();
  for (const [text, characters] of [
    [`a${' '.repeat(200_000)}b`, 3],
    ['a\n'.repeat(200_000), 399_999]
  ]) {
    const captions = [{ start_ms: 0, end_ms: 1000, text }];
    assert.equal(
      findCaptionProblems(captions, limits).get(0)?.speed,
      characters
    );
  }
  assert.ok(performance.now() - started < 4000);
});
