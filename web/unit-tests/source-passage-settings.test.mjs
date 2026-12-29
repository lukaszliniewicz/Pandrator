import assert from 'node:assert/strict';
import { Buffer } from 'node:buffer';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { fileURLToPath, URL } from 'node:url';
import { build, transformSync } from 'esbuild';
import { compileModule } from 'svelte/compiler';

const filename = 'source-passage-settings.svelte.ts';
const source = readFileSync(
  new URL(`../src/lib/${filename}`, import.meta.url),
  'utf8'
);
const compiled = compileModule(transformSync(source, { loader: 'ts' }).code, {
  filename,
  generate: 'client'
}).js.code;
const bundle = await build({
  stdin: {
    contents: compiled,
    resolveDir: fileURLToPath(new URL('../src/lib', import.meta.url)),
    sourcefile: filename
  },
  bundle: true,
  write: false,
  format: 'esm',
  platform: 'browser',
  plugins: [
    {
      name: 'passages-api',
      setup(builder) {
        builder.onResolve(
          { filter: /^\.\/(api|domain-api|errors)$/ },
          (args) => ({
            path: args.path,
            namespace: 'passages-mock'
          })
        );
        builder.onLoad(
          { filter: /.*/, namespace: 'passages-mock' },
          (args) => ({
            contents: {
              './api':
                'export class ApiError extends Error {} export const apiJson = (...args) => globalThis.passages.request(...args);',
              './domain-api':
                'export const sessionApi = { settings: () => globalThis.passages.settings() };',
              './errors':
                'export const errorMessage = (error) => error.message;'
            }[args.path],
            loader: 'js'
          })
        );
      }
    }
  ]
});
const { SourcePassageSettingsState } = await import(
  `data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].text).toString('base64')}`
);

function held() {
  let answer;
  const promise = new Promise((resolve) => {
    answer = resolve;
  });
  return { promise, answer };
}

/** Opened while the saved values could not be read. */
async function opened() {
  const previews = [];
  const rebuilds = [];
  let refreshed = 0;
  let readable = false;
  globalThis.passages = {
    settings: async () => {
      if (!readable) throw new Error('The disk is slow.');
      return { effective: { preferred_chars: 190 }, override: {} };
    },
    request: (path) => {
      if (!/preview|rebuild/.test(path)) return Promise.resolve({});
      const request = held();
      (path.includes('rebuild') ? rebuilds : previews).push(request);
      return request.promise;
    }
  };
  const state = new SourcePassageSettingsState('project', async () => {
    refreshed++;
  });
  await state.open('source');
  assert.equal(state.settingsError, 'The disk is slow.');
  readable = true;
  return { state, previews, rebuilds, refreshed: () => refreshed };
}
const preview = {
  revision_id: 'one',
  content_hash: 'one',
  settings_revision: 1,
  settings_hash: 'one'
};

test('a preview of the defaults leaves the one made after the reading alone', async () => {
  const { state, previews } = await opened();
  const older = state.runPreview();
  await state.loadSettings();
  assert.equal(state.values.preferred_chars, 190);
  assert.equal(state.previewLoading, false);

  const newer = state.runPreview();
  previews[0].answer(preview);
  await older;
  assert.equal(state.previewLoading, true);
  assert.equal(state.preview, null);

  previews[1].answer({ ...preview, revision_id: 'two' });
  await newer;
  assert.equal(state.previewLoading, false);
  assert.equal(state.preview.revision_id, 'two');
});

test('a rebuild keeps its result when the saved values are read meanwhile', async () => {
  const { state, previews, rebuilds, refreshed } = await opened();
  const looking = state.runPreview();
  previews[0].answer(preview);
  await looking;

  const rebuilding = state.runRebuild();
  await state.loadSettings();
  assert.equal(state.values.preferred_chars, 190);
  rebuilds[0].answer({ branch: 'made' });
  await rebuilding;
  assert.deepEqual({ ...state.rebuildResult }, { branch: 'made' });
  assert.equal(refreshed(), 1);
  assert.equal(state.rebuildLoading, false);
});
