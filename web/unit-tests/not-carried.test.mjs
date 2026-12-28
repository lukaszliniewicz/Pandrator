import assert from 'node:assert/strict';
import { Buffer } from 'node:buffer';
import { test } from 'node:test';
import { build } from 'esbuild';

const bundle = await build({
  entryPoints: ['./src/lib/not-carried.ts'],
  bundle: true,
  write: false,
  format: 'esm',
  platform: 'browser'
});
const { notCarriedText } = await import(
  `data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].text).toString('base64')}`
);

test('names what a newly prepared plan could not keep', () => {
  assert.equal(notCarriedText(undefined), '');
  assert.equal(notCarriedText({ texts: 0 }), '');
  assert.match(notCarriedText({ texts: 1 }), /: 1 corrected text\. /);
  assert.match(
    notCarriedText({ texts: 2, removed_blocks: 1, node_kinds: 3 }),
    /: 2 corrected texts, 1 removed block and 3 chapter or section marks\. /
  );
});
