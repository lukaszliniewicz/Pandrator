import assert from 'node:assert/strict';
import { Buffer } from 'node:buffer';
import test from 'node:test';
import { build } from 'esbuild';

const bundle = await build({
  entryPoints: ['src/lib/source-fit.ts'],
  bundle: true,
  write: false,
  format: 'esm',
  platform: 'browser'
});
const { bringsCaptions, libraryFilename, pastedExtension, sourceMisfit } =
  await import(
    `data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].text).toString('base64')}`
  );

test('pasted text is saved as what it is', () => {
  const srt = '1\r\n00:00:01,000 --> 00:00:02,500\r\nGood morning.\r\n';
  assert.equal(pastedExtension(srt), '.srt');
  assert.equal(pastedExtension(`\uFEFF\n${srt}`), '.srt');
  assert.equal(pastedExtension('00:00:01.000 --> 00:00:02.500\nHello'), '.srt');
  assert.equal(
    pastedExtension('WEBVTT\n\n00:01.000 --> 00:02.500\nHello'),
    '.vtt'
  );
  assert.equal(
    pastedExtension('1984\nIt was a bright cold day in April.'),
    '.txt'
  );
  assert.equal(pastedExtension('WEBVTTs are files.'), '.txt');
});

test('each kind of project says what it cannot use, and which kind can', () => {
  assert.equal(sourceMisfit('voiceover', 'Talk.docx')?.instead, 'audiobook');
  assert.equal(sourceMisfit('subtitles', 'notes.TXT')?.instead, 'audiobook');
  assert.equal(sourceMisfit('audiobook', 'talk.mp4')?.instead, 'voiceover');
  assert.equal(sourceMisfit('audiobook', 'TALK.M2TS')?.instead, 'voiceover');
  assert.equal(sourceMisfit('voiceover', 'memo.amr'), null);
  assert.equal(sourceMisfit('audiobook', 'talk.srt')?.instead, 'voiceover');
  assert.ok(sourceMisfit('media_edit', 'talk.vtt'));
  assert.ok(sourceMisfit('subtitles', 'talk.ass'));
  for (const [kind, filename] of [
    ['voiceover', 'talk.mp4'],
    ['voiceover', 'talk.srt'],
    ['subtitles', 'talk.v2.wav'],
    ['audiobook', 'book.epub'],
    ['media_edit', 'talk.mov'],
    ['voiceover', 'talk.xyz'],
    ['voiceover', '']
  ])
    assert.equal(sourceMisfit(kind, filename), null, `${kind} ${filename}`);
});

test('a library entry has its type in its name or beside it', () => {
  const named = { display_name: 'Talk.srt', kind: 'subtitle' };
  assert.equal(libraryFilename(named), 'Talk.srt');
  assert.ok(
    bringsCaptions(libraryFilename({ display_name: 'Talk', kind: '.vtt' }))
  );
  assert.equal(
    libraryFilename({ display_name: 'Opus', kind: 'epub' }),
    'Opus.epub'
  );
  // Renamed to something else, it still is what the server stored.
  assert.ok(
    bringsCaptions(libraryFilename({ display_name: 'Talk.txt', kind: 'srt' }))
  );
  assert.ok(
    !bringsCaptions(libraryFilename({ display_name: 'Talk.srt', kind: 'txt' }))
  );
  assert.ok(!bringsCaptions('Talk about .srt files.mp4'));
  assert.ok(!bringsCaptions('talk.srt.mp4'));
});
