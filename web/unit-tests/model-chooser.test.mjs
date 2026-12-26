// The shared rules of the model chooser: rows, verdicts, versions, filters.
import assert from 'node:assert/strict';
import { buildSync } from 'esbuild';
import { mkdtempSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { pathToFileURL } from 'node:url';

const outfile = path.join(
  mkdtempSync(path.join(tmpdir(), 'model-chooser-')),
  'model-chooser.mjs'
);
buildSync({
  entryPoints: [path.join('src', 'lib', 'model-chooser.ts')],
  bundle: true,
  platform: 'node',
  format: 'esm',
  outfile
});
const {
  cautionFor,
  chooseModels,
  chooserLanguages,
  licencePhrase,
  modelRows,
  purposePhrase,
  verdictFor
} = await import(pathToFileURL(outfile).href);

const GIB = 1024 ** 3;
const card = (gb) => ({ graphicsBytes: gb * GIB, processorThreads: 8 });
const none = { graphicsBytes: 0, processorThreads: 8 };
const measured = (memory, speed, processor) => ({
  graphics_memory_bytes: memory * GIB,
  graphics_speed: speed,
  processor_speed: processor
});
const pack = (id, label, more = {}) => ({
  id,
  label,
  capabilities: more.capabilities ?? ['prebuilt_voices'],
  estimated_download_bytes: (more.gb ?? 1) * GIB,
  model_info: {
    category: more.category ?? 'tts',
    supported_languages: more.languages ?? ['en'],
    recommended_for: more.recommended ?? '',
    license: {
      name: 'Apache-2.0',
      commercial_use: more.licence ?? 'permitted'
    },
    measured: more.measured
  }
});
const everything = {
  purpose: '',
  language: '',
  runs: 'slow',
  commercial: false,
  search: ''
};
const big = {
  languages: ['pl'],
  licence: 'noncommercial',
  capabilities: ['voice_cloning']
};
const catalogue = [
  pack('kokoro_82m_q8_0', 'Kokoro 82M Q8_0 GGUF', {
    gb: 0.2,
    languages: ['en-gb', 'en-us', 'ja'],
    recommended: 'Quick narration',
    measured: measured(1, 40, 6)
  }),
  pack('big_tts_q4_k', 'Big TTS 12Hz Q4_K GGUF', { ...big, gb: 4 }),
  pack('big_tts_q8_0', 'Big TTS 12Hz Q8_0 GGUF', {
    ...big,
    gb: 8,
    measured: measured(12, 3, 0.05)
  }),
  pack('song_q8_0', 'Song Q8_0 GGUF', { capabilities: ['music_generation'] })
];

test('packages of one model become one row with versions', () => {
  const rows = modelRows(catalogue);
  assert.deepEqual(
    rows.map((row) => [row.name, row.versions.map((item) => item.label)]),
    [
      ['Kokoro 82M', ['Standard (Q8)']],
      ['Big TTS', ['Smaller (Q4)', 'Standard (Q8)']],
      ['Song', ['Standard (Q8)']]
    ]
  );
  assert.deepEqual(rows[0].languages, ['en', 'ja']);
  assert.equal(purposePhrase(rows[1]), 'Cloned voices');
  assert.equal(licencePhrase('noncommercial'), 'Not for sale');
  assert.equal(licencePhrase('something new'), 'Licence unclear');
});

test('a verdict names the measured figure, never the adjusted one', () => {
  assert.deepEqual(verdictFor(measured(1, 40, 6), none), {
    level: 'well',
    text: 'Runs well here, no graphics card needed',
    detail: 'An hour of audio takes about 10 minutes on 8 processor threads'
  });
  const mid = verdictFor(measured(5, 6, 0.3), card(8));
  assert.equal(mid.level, 'well');
  assert.equal(
    mid.detail,
    '6 times as fast as speech on an RTX 3090; uses 5 GB of your 8 GB'
  );
  assert.equal(verdictFor(measured(5, 2, 0.3), card(8)).level, 'slow');
  assert.equal(verdictFor(measured(5, 6, 0.3), none).level, 'slow');
  const large = verdictFor(measured(12, 3, 0.05), card(12));
  assert.deepEqual(
    [large.level, large.text, large.detail],
    ['card', 'Needs a graphics card with 16 GB', 'Yours has 12 GB']
  );
  assert.equal(
    verdictFor(measured(12, 3), { graphicsBytes: null }).detail,
    'The memory of your graphics card is not known. Not measured without one'
  );
  assert.equal(verdictFor(undefined, card(24)).text, 'Not measured yet');
});

test('a card that the models cannot use changes nothing', () => {
  const unused = { ...card(24), processorOnly: true };
  assert.equal(verdictFor(measured(5, 6, 0.3), unused).level, 'slow');
  const large = verdictFor(measured(12, 3, 0.05), unused);
  assert.deepEqual(
    [large.level, large.detail],
    ['card', 'Models work on the processor here']
  );
});

test('a model that needs more memory than there is does not run without a card', () => {
  const needs = (memory, processor, ordinary) => ({
    ...measured(memory, 6, processor),
    processor_memory_bytes: ordinary * GIB
  });
  const small = { ...none, memoryBytes: 3.8 * GIB };
  assert.equal(verdictFor(needs(2, 3, 1.8), small).level, 'well');
  const large = verdictFor(needs(2, 3, 3.6), small);
  assert.deepEqual(
    [large.level, large.text],
    ['card', 'Needs a graphics card with 4 GB']
  );
  assert.match(large.detail, /takes 3.6 GB .* this computer has 3.8 GB/);
  assert.equal(verdictFor(needs(2, 0.5, 3.6), small).level, 'card');
  // A card does the work instead, and an unknown memory is no obstacle.
  assert.match(
    verdictFor(needs(2, 3, 3.6), { ...small, graphicsBytes: 8 * GIB }).detail,
    /uses 2 GB of your 8 GB/
  );
  assert.equal(verdictFor(needs(2, 3, 3.6), none).level, 'well');
});

test('figures carried over from another version are said to be about right', () => {
  const carried = { ...measured(5, 6, 0.3), estimated: true };
  assert.equal(
    verdictFor(carried, card(8)).detail,
    'About 6 times as fast as speech on an RTX 3090; uses about 5 GB of your 8 GB'
  );
});

test('a card that reports a little less than its nominal size still counts', () => {
  const reported = { graphicsBytes: 7.8 * GIB };
  assert.equal(verdictFor(measured(7, 10), reported).level, 'well');
  assert.match(verdictFor(measured(7, 10), none).text, /with 8 GB/);
  assert.match(verdictFor(measured(7.2, 10), none).text, /with 12 GB/);
});

test('a smaller version is offered when the standard one does not fit', () => {
  const offered = (computer) =>
    chooseModels(modelRows(catalogue), everything, computer).rows.find(
      (item) => item.row.name === 'Big TTS'
    );
  assert.equal(offered(card(24)).version.id, 'big_tts_q8_0');
  assert.equal(offered(card(12)).version.id, 'big_tts_q4_k');
  assert.match(
    offered(card(12)).verdict.detail,
    /uses about 8 GB of your 12 GB/
  );
});

test('filters hide what does not run, and say how much', () => {
  const rows = modelRows(catalogue);
  const small = chooseModels(rows, everything, none);
  assert.deepEqual(
    small.rows.map((item) => item.row.name),
    ['Kokoro 82M', 'Song']
  );
  assert.deepEqual(small.hidden, { slow: 0, card: 1 });
  const polish = chooseModels(
    rows,
    { ...everything, language: 'pl' },
    card(24)
  );
  assert.deepEqual(
    polish.rows.map((item) => item.row.name),
    ['Big TTS']
  );
  assert.equal(
    chooseModels(rows, { ...everything, commercial: true }, card(24)).rows
      .length,
    2
  );
});

test('a search finds every model, whatever the computer', () => {
  const rows = modelRows(catalogue);
  const find = (search) =>
    chooseModels(rows, { ...everything, search }, none).rows.map(
      (item) => item.row.name
    );
  assert.deepEqual(find('big'), ['Big TTS']);
  assert.deepEqual(find('polish clone'), ['Big TTS']);
  assert.deepEqual(find('song'), ['Song']);
  assert.deepEqual(find('apache japanese'), ['Kokoro 82M']);
  assert.deepEqual(find('q4_k'), ['Big TTS']);
});

test('a selected or installed model stays visible in its own version', () => {
  const kept = chooseModels(
    modelRows(catalogue),
    { ...everything, language: 'ja' },
    none,
    new Set(['big_tts_q4_k'])
  );
  assert.deepEqual(
    kept.rows.map((item) => item.version.id),
    ['kokoro_82m_q8_0', 'big_tts_q4_k']
  );
});

test('a model that misread the test passage says so and comes after the others', () => {
  const misread = {
    ...measured(1, 20, 4),
    misread_languages: ['de', 'fr', 'ja']
  };
  assert.equal(
    cautionFor(misread),
    'Added or lost words in test recordings in German, French and Japanese'
  );
  assert.equal(
    cautionFor(misread, 'fr-CA'),
    'Added or lost words in a test recording in French'
  );
  assert.equal(cautionFor(misread, 'zh'), '');
  assert.equal(cautionFor(undefined), '');
  const rows = modelRows([
    pack('small_q8_0', 'Small', {
      measured: misread,
      languages: ['de', 'zh'],
      recommended: 'Anything',
      gb: 0.1
    }),
    pack('other_q8_0', 'Other', {
      measured: measured(2, 20, 4),
      languages: ['de', 'zh']
    })
  ]);
  const order = (language) =>
    chooseModels(rows, { ...everything, language }, none).rows.map(
      (item) => item.row.name
    );
  assert.deepEqual(order('de'), ['Other', 'Small']);
  assert.deepEqual(order('zh'), ['Small', 'Other']);
});

test("the reader's own languages come first", () => {
  assert.deepEqual(
    chooserLanguages(modelRows(catalogue), ['pl-PL', 'sv']).map(
      (item) => item.code
    ),
    ['pl', 'en', 'ja']
  );
});
