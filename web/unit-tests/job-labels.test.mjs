import assert from 'node:assert/strict';
import { Buffer } from 'node:buffer';
import { test } from 'node:test';
import { build } from 'esbuild';

const bundle = await build({
  entryPoints: ['./src/lib/job-labels.ts'],
  bundle: true,
  write: false,
  format: 'esm',
  platform: 'browser'
});
const { jobKindLabel, jobKindPhrase, jobStatusLabel } = await import(
  `data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].text).toString('base64')}`
);

test('no internal name of a kind or state is shown', () => {
  assert.equal(jobKindLabel('generation.run'), 'Audio generation');
  assert.equal(jobKindLabel('something.new'), 'Background work');
  assert.equal(jobKindPhrase('generation.run'), 'audio generation');
  assert.equal(jobKindPhrase('project.exports.bundle'), 'ZIP of a project');
  assert.equal(jobStatusLabel('cancel_requested'), 'Cancelling');
  assert.equal(jobStatusLabel('canceled'), 'Cancelled');
});
