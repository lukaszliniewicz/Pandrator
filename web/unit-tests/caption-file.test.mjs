import assert from 'node:assert/strict';
import { Buffer } from 'node:buffer';
import test from 'node:test';
import { build } from 'esbuild';

const bundle = await build({
  entryPoints: ['src/lib/caption-file.ts'],
  bundle: true,
  write: false,
  format: 'esm',
  platform: 'browser'
});
const { parseCaptions, readCaptionFile } = await import(
  `data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].text).toString('base64')}`
);

test('every caption is kept as the file has it', () => {
  assert.deepEqual(
    parseCaptions(
      '\uFEFF1\r\n00:00:01,000 --> 00:00:02,500\r\n Good \r\nmorning.\r\n\r\n\r\n' +
        '2\r\n01:00:03,000 --> 01:00:04,000 X1:10\r\nhome -> away\r\n'
    ),
    [
      { start_ms: 1000, end_ms: 2500, text: ' Good \nmorning.', speaker: null },
      {
        start_ms: 3_603_000,
        end_ms: 3_604_000,
        text: 'home -> away',
        speaker: null
      }
    ]
  );
});

test('WebVTT keeps its short times and speakers, and loses its notes', () => {
  const captions = parseCaptions(
    'WEBVTT - film\nKind: captions\n\nNOTE\nnot a caption\n\nSTYLE\n::cue { }\n\n' +
      '00:01.000 --> 00:02.000 align:start\n<v.loud Ana Maria>Hello</v> \n\n' +
      'name\n00:03.000 --> 00:04.000\n[Ben]: stays\n'
  );
  assert.deepEqual(
    captions.map(({ text, speaker, start_ms }) => [start_ms, speaker, text]),
    [
      [1000, 'Ana Maria', 'Hello '],
      [3000, null, '[Ben]: stays']
    ]
  );
});

test('a speaker in front of a caption is read only where it is asked for', () => {
  const srt = '1\n00:00:01,000 --> 00:00:02,000\n[Ben]: Hello.\n';
  assert.equal(parseCaptions(srt)[0].text, '[Ben]: Hello.');
  const [caption] = parseCaptions(srt, true);
  assert.deepEqual([caption.speaker, caption.text], ['Ben', 'Hello.']);
});

// The same files as in tests/test_mcp_subtitle_import_patch.py.
for (const [name, content, said] of [
  [
    'a mistyped time',
    '1\n00:00:01,000 --> 00:00:02,000\none\n\n2\n00:00:0x,000 --> 00:00:04,000\nmistyped\n',
    /^Caption 2 has no readable timing line/
  ],
  [
    'an empty line inside a caption',
    '1\n00:00:01,000 --> 00:00:02,000\nfirst line\n\nsecond line\n',
    /Look for an empty line inside caption 1/
  ],
  [
    'ninety-nine seconds',
    'WEBVTT\n\n00:01.000 --> 00:02.000\none\n\n00:99.000 --> 01:40.000\ntwo\n',
    /^Caption 2 has no readable timing line/
  ],
  [
    'four digits',
    'WEBVTT\n\n00:01.000 --> 00:02.000\none\n\n00:03.000 --> 00:04.0009\ntwo\n',
    /^Caption 2 has no readable timing line/
  ],
  [
    'two captions without a line between them',
    'WEBVTT\n\n00:03.000 --> 00:04.000\ntwo\n00:05.000 --> 00:06.000\nthree\n',
    /^Caption 1 has a second timing line/
  ],
  [
    'a caption that ends at once',
    '1\n00:00:01,000 --> 00:00:01,000\none\n',
    /^Caption 1 does not end after it starts/
  ],
  [
    'text before the times',
    '1\none\n00:00:01,000 --> 00:00:02,000\none\n',
    /^Caption 1 has text before its timing line/
  ],
  ['no text', '1\n00:00:01,000 --> 00:00:02,000\n', /^Caption 1 has no text/],
  [
    'a caption right after the header',
    'WEBVTT\n00:01.000 --> 00:02.000\none\n',
    /between WEBVTT and the first caption/
  ],
  ['nothing', ' \n\n', /Could not read any captions/]
])
  test(`a file with ${name} is refused`, () => {
    assert.throws(() => parseCaptions(content), { message: said });
  });

test('a file in another encoding is refused and not guessed', async () => {
  const latin = new File([new Uint8Array([0x7a, 0xb3, 0x6f])], 'pl.srt');
  await assert.rejects(readCaptionFile(latin), /as UTF-8/);
  assert.equal(await readCaptionFile(new File(['zło'], 'pl.srt')), 'zło');
});

test('WebVTT text is cleaned as the program cleans it', () => {
  const [caption, plain] = parseCaptions(
    'WEBVTT\n\n00:01.000 --> 00:02.000\n<v Ana>Hello</v>\n<v Ben><i.x>Good&amp;bye</i> &#8211; <00:01.500><c.y>now</c></v>\n\n' +
      '00:03.000 --> 00:04.000\n<Music> 1 &lt; 2\n'
  );
  assert.deepEqual(
    [caption.speaker, caption.text],
    ['Ana', 'Hello\n<i>Good&bye</i> – now']
  );
  assert.equal(plain.text, '<Music> 1 < 2');
});

const vtt = (text) =>
  parseCaptions(`WEBVTT\n\n00:01.000 --> 00:02.000\n${text}\n`);

test('an unknown entity stays as written', () => {
  const [caption] = vtt('Rock &amp; roll &constructor; &toString; &hellip;');
  assert.equal(caption.text, 'Rock & roll &constructor; &toString; &hellip;');
});

test(
  'thousands of tags without an end are read at once',
  { timeout: 20_000 },
  () => {
    for (const tag of ['<c ', '<rt.', '<v.a', '<v ', '<v' + ' '.repeat(50)]) {
      const text = tag.repeat(40_000).trim();
      assert.equal(vtt(text)[0].text, text);
    }
  }
);

test('empty lines inside a long file are kept out of the captions', () => {
  const gap = '\n'.repeat(5000);
  const captions = parseCaptions(
    `1\n00:00:01,000 --> 00:00:02,000\none${gap}2\n00:00:03,000 --> 00:00:04,000\ntwo${gap}`
  );
  assert.deepEqual(
    captions.map(({ text }) => text),
    ['one', 'two']
  );
});
