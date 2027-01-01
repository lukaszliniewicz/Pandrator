import assert from 'node:assert/strict';
import { Buffer } from 'node:buffer';
import { test } from 'node:test';
import { build } from 'esbuild';

const output = await build({
  entryPoints: ['src/lib/named-values.ts'],
  bundle: true,
  format: 'esm',
  write: false
});
const { namedValues, withNamedValue } = await import(
  `data:text/javascript;base64,${Buffer.from(output.outputFiles[0].text).toString('base64')}`
);

test('a glossary kept as a list shows its entries and keeps them', () => {
  const list = [
    { source: 'Nautilus', target: 'Nautylus' },
    { term: 'crew', translation: 'załoga' },
    null,
    { source: 'crew', target: '' },
    { target: 'nobody' }
  ];
  const entries = { Nautilus: 'Nautylus', crew: 'załoga' };
  assert.deepEqual(namedValues(list), entries);
  assert.deepEqual(withNamedValue(list, 'captain'), {
    ...entries,
    captain: ''
  });
});

test('a new entry is a word among words and a number among numbers', () => {
  assert.deepEqual(withNamedValue({ crew: 'załoga' }, 'captain'), {
    crew: 'załoga',
    captain: ''
  });
  assert.deepEqual(withNamedValue({ topK: 40 }, 'seed'), { topK: 40, seed: 0 });
  assert.deepEqual(withNamedValue({}, 'seed'), { seed: 0 });
  assert.deepEqual(namedValues('text'), {});
});
