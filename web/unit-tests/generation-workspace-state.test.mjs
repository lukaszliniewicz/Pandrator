import assert from 'node:assert/strict';
import { Buffer } from 'node:buffer';
import { readFile } from 'node:fs/promises';
import process from 'node:process';
import { test } from 'node:test';
import { setImmediate } from 'node:timers';
import { URLSearchParams } from 'node:url';
import { build, transform } from 'esbuild';
import { compileModule } from 'svelte/compiler';

const bundle = await build({
  stdin: {
    contents:
      "export { GenerationWorkspaceState } from './src/lib/generation-workspace-state.svelte.ts';" +
      "export { GenerationStore } from './src/lib/generation-store.svelte.ts';",
    resolveDir: process.cwd(),
    loader: 'ts'
  },
  bundle: true,
  write: false,
  platform: 'node',
  format: 'esm',
  conditions: ['browser'],
  plugins: [
    {
      name: 'runes',
      setup(builder) {
        builder.onResolve({ filter: /^\.\/domain-api$/ }, () => ({
          path: 'api',
          namespace: 'fixture'
        }));
        builder.onLoad({ filter: /.*/, namespace: 'fixture' }, () => ({
          contents:
            'export const generationApi = { segments: (...asked) => globalThis.nextPage(...asked), runs: (...asked) => globalThis.nextRuns(...asked), latestAssembly: async () => ({ item: null }) };'
        }));
        builder.onLoad({ filter: /\.svelte\.ts$/ }, async ({ path }) => {
          const code = await transform(await readFile(path, 'utf8'), {
            loader: 'ts'
          });
          return {
            contents: compileModule(code.code, {
              filename: path,
              generate: 'client'
            }).js.code,
            loader: 'js'
          };
        });
      }
    }
  ]
});
const { GenerationStore, GenerationWorkspaceState } = await import(
  `data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].text).toString('base64')}`
);
const settled = () => new Promise((resolve) => setImmediate(resolve));

const rows = (...ids) => ({
  items: ids.map((id, ordinal) => ({
    id,
    ordinal,
    removed: false,
    takes: [
      {
        id: `take-${id}`,
        artifact_id: id,
        is_active: true,
        status: 'completed'
      }
    ]
  })),
  next_cursor: null
});
const taken = {
  historical: false,
  audioVersion: false,
  sequence: 0,
  sequences: {}
};

test('what is read goes on after a jump, and playing from the list plays the list', async (t) => {
  const previous = globalThis.Audio;
  const sources = [];
  globalThis.Audio = class {
    constructor(source) {
      sources.push(source);
    }
    play() {
      return Promise.resolve();
    }
    pause() {}
  };
  const state = new GenerationWorkspaceState('project');
  t.after(() => {
    state.playback.stop();
    globalThis.Audio = previous;
  });
  const show = (page) => state.sync(page, new URLSearchParams(), taken);
  const heard = () => sources.at(-1).match(/artifacts\/([^/]+)/)[1];

  show(rows('one', 'two'));
  void state.playback.playFrom('two');
  await settled();
  assert.equal(state.playback.activePlayingId, 'two');

  show(rows('ninety', 'ninety-one'));
  assert.equal(state.playback.activePlayingId, 'two');
  assert.deepEqual(
    state.items.map((item) => item.id),
    ['one', 'two']
  );

  state.playFromList();
  assert.deepEqual(
    state.items.map((item) => item.id),
    ['ninety', 'ninety-one']
  );
  void state.playback.playFrom('ninety-one');
  await settled();
  assert.equal(state.playback.activePlayingId, 'ninety-one');
  assert.equal(heard(), 'ninety-one');

  // A list that was not moved is left as it is, and so is what is read.
  state.playFromList();
  assert.equal(state.playback.activePlayingId, 'ninety-one');
});

test('a page that the old place asked for does not come into the list played now', async (t) => {
  const previous = globalThis.Audio;
  globalThis.Audio = class {
    play() {
      return Promise.resolve();
    }
    pause() {}
  };
  let answer;
  globalThis.nextPage = () => new Promise((resolve) => (answer = resolve));
  const state = new GenerationWorkspaceState('project');
  t.after(() => {
    state.playback.stop();
    globalThis.Audio = previous;
    delete globalThis.nextPage;
  });
  const show = (page) => state.sync(page, new URLSearchParams(), taken);
  show({ ...rows('one'), next_cursor: 1 });
  void state.playback.playFrom('one');
  await settled();
  show(rows('ninety'));
  void state.loadMore();
  await settled();
  state.playFromList();
  answer(rows('two'));
  await settled();
  assert.deepEqual(
    state.items.map((item) => item.id),
    ['ninety']
  );
});

test('the runs that a failed attempt asked for do not come after those of the next', async (t) => {
  t.after(() => {
    delete globalThis.nextPage;
    delete globalThis.nextRuns;
  });
  const run = (id) => ({ id, sequence_number: 1, status: 'completed' });
  let arrive;
  globalThis.nextRuns = () => new Promise((resolve) => (arrive = resolve));
  globalThis.nextPage = () => Promise.reject(new Error('The server is busy.'));
  const store = new GenerationStore('project');
  await assert.rejects(store.load({}), /busy/);
  const late = arrive;

  globalThis.nextRuns = async () => ({ items: [run('new')] });
  globalThis.nextPage = async () => ({ items: [], total: 0 });
  await store.load({});
  late({ items: [run('old')] });
  await settled();
  assert.deepEqual(
    store.runs.map((item) => item.id),
    ['new']
  );
});
