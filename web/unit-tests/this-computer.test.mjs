// What the server says about its computer becomes what verdicts are given for.
import assert from 'node:assert/strict';
import { buildSync } from 'esbuild';
import { mkdtempSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { pathToFileURL } from 'node:url';

const outfile = path.join(
  mkdtempSync(path.join(tmpdir(), 'this-computer-')),
  'this-computer.mjs'
);
buildSync({
  entryPoints: [path.join('src', 'lib', 'this-computer.ts')],
  bundle: true,
  platform: 'node',
  format: 'esm',
  outfile
});
const { computerFrom } = await import(pathToFileURL(outfile).href);

const card = {
  name: 'Card',
  vendor: 'NVIDIA',
  vram_mb: 8192,
  integrated: false
};
const chip = {
  name: 'Chip',
  vendor: 'Intel',
  vram_mb: 16384,
  integrated: true
};

test('graphics that share the computer memory do not count as a card', () => {
  assert.deepEqual(
    computerFrom({
      gpu: { devices: [chip, card] },
      processor_threads: 4,
      memory_bytes: 16 * 1024 ** 3
    }),
    {
      graphicsName: 'Card',
      graphicsBytes: 8 * 1024 ** 3,
      processorThreads: 4,
      memoryBytes: 16 * 1024 ** 3
    }
  );
  assert.deepEqual(
    computerFrom({ gpu: { devices: [chip] }, processor_threads: 2 }),
    { graphicsBytes: 0, processorThreads: 2, memoryBytes: null }
  );
});

test('nothing is assumed before the server has answered', () => {
  assert.deepEqual(computerFrom(null), { graphicsBytes: null });
  // The first capabilities come before anybody has looked for a graphics card.
  assert.equal(computerFrom({ processor_threads: 4 }).graphicsBytes, null);
});
