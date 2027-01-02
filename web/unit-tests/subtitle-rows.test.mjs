import assert from 'node:assert/strict';
import { Buffer } from 'node:buffer';
import { test } from 'node:test';
import { build } from 'esbuild';

const bundle = await build({
  entryPoints: ['src/lib/subtitle-rows.ts'],
  bundle: true,
  write: false,
  format: 'esm',
  platform: 'node'
});
const { joinedText, offsetInRow, originIds, splitPlaces } = await import(
  `data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].text).toString('base64')}`
);

const halves = (text, place) => [
  text.slice(0, place.offset).trim(),
  text.slice(place.offset).trim()
];

test('a subtitle can be divided between any two words, in time with its letters', () => {
  const text = 'One two, (three) four';
  const places = splitPlaces({ text, start_ms: 1000, end_ms: 3100 });
  assert.deepEqual(
    places.map((place) => halves(text, place)),
    [
      ['One', 'two, (three) four'],
      ['One two,', '(three) four'],
      ['One two, (three)', 'four']
    ]
  );
  const times = places.map((place) => place.right_start_ms);
  assert.deepEqual(times, [1300, 1800, 2600]);
  assert.ok(
    places.every((place) => place.left_end_ms === place.right_start_ms)
  );
});

test('quotation marks go with their word, and languages without spaces are divided too', () => {
  const quoted = 'Er sagt „ja“ und geht';
  assert.ok(
    splitPlaces({ text: quoted, start_ms: 0, end_ms: 2000 }).some(
      (place) => halves(quoted, place)[1] === '„ja“ und geht'
    )
  );
  const japanese = '今日は天気がいいです';
  const places = splitPlaces({ text: japanese, start_ms: 0, end_ms: 2000 });
  assert.ok(places.length > 1);
  for (const place of places)
    assert.equal(halves(japanese, place).join(''), japanese);
});

test('one word, or no time for two halves, cannot be divided', () => {
  assert.deepEqual(
    splitPlaces({ text: 'Hello.', start_ms: 0, end_ms: 900 }),
    []
  );
  assert.deepEqual(
    splitPlaces({ text: 'One two', start_ms: 0, end_ms: 150 }),
    []
  );
});

test('joined subtitles lose their line breaks and remember where they came from', () => {
  assert.equal(joinedText('One\ntwo', 'three'), 'One two three');
  assert.equal(joinedText('今日は', '天気'), '今日は天気');
  assert.deepEqual(originIds({ id: 'a', origin_ids: ['b'] }), ['a']);
  assert.deepEqual(originIds({ origin_ids: ['a', 'b'] }), ['a', 'b']);
  assert.deepEqual(originIds({}), []);
});

test('a later place in a text of two scripts never begins earlier', () => {
  const times = splitPlaces({
    text: 'One two three 船 four five',
    start_ms: 0,
    end_ms: 10000
  }).map((place) => place.right_start_ms);
  assert.deepEqual(
    times,
    [...times].sort((a, b) => a - b)
  );
  assert.ok(times.at(-1) < 9000);
});

test('the places of the server are found in a text with line breaks', () => {
  const english = 'Good evening\nand  welcome.';
  const at = (text, place) => text.slice(offsetInRow(text, place));
  assert.equal(at(english, { after_word: 1 }), 'evening\nand  welcome.');
  assert.equal(at(english, { after_word: 3 }), 'welcome.');
  const japanese = '今日は\n蜂の話です。';
  assert.equal(
    at(japanese, { after_word: 2, text_offset_utf16: 2 }),
    'は\n蜂の話です。'
  );
  assert.equal(
    at(japanese, { after_word: 4, text_offset_utf16: 4 }),
    'の話です。'
  );
  // Spaces beside the line break do not count either.
  const spaced = '今日は \n  蜂の話です。';
  assert.equal(
    at(spaced, { after_word: 4, text_offset_utf16: 4 }),
    'の話です。'
  );
  const wide = '今日は \u3000蜂の話です。';
  assert.equal(at(wide, { after_word: 4, text_offset_utf16: 6 }), 'の話です。');
  const korean = '안녕 \n 세상 모두';
  assert.equal(at(korean, { after_word: 2, text_offset_utf16: 6 }), '모두');
});

test('halves of one saved subtitle are joined as they were', () => {
  const saved = 'ฉันรักแมว และหมา';
  assert.equal(joinedText('ฉัน', 'รักแมว และหมา', saved), saved);
  assert.equal(joinedText('ฉันรักแมว', 'และหมา', saved), saved);
  assert.equal(joinedText('ฉันรักแมว', 'และหมา'), saved);
  assert.equal(joinedText('We', 'wait.', 'We wait.'), 'We wait.');
  assert.equal(joinedText('a', 'part', 'a part apart'), 'a part');
});
