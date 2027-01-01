import assert from 'node:assert/strict';
import { Buffer } from 'node:buffer';
import { test } from 'node:test';
import { fileURLToPath, URL } from 'node:url';
import { build } from 'esbuild';

const bundle = await build({
  stdin: {
    contents: `export * from './project-operations'; export { translationProjectApi } from './domain-api';`,
    resolveDir: fileURLToPath(new URL('../src/lib', import.meta.url))
  },
  bundle: true,
  write: false,
  format: 'esm',
  platform: 'browser',
  external: ['$env/*', '$app/*']
});
const { findOperations, translationProjectApi } = await import(
  `data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].text).toString('base64')}`
);

test('work at work is found behind a full answer of newer previews', async () => {
  const previews = Array.from({ length: 20 }, (_, at) => ({
    id: `preview-${at}`,
    status: 'preview'
  }));
  translationProjectApi.operations = async (_project, limit = 20) => ({
    items: [...previews, { id: 'busy', status: 'running' }].slice(0, limit)
  });
  translationProjectApi.operation = async (id) => ({ id });
  const found = await findOperations('project');
  assert.deepEqual(found.running, { id: 'busy' });
  assert.equal(found.items.length, 20);
});
