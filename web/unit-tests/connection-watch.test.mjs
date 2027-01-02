import assert from 'node:assert/strict';
import { Buffer } from 'node:buffer';
import { test } from 'node:test';
import { build } from 'esbuild';

const bundle = await build({
  stdin: {
    contents:
      "export * from './src/lib/connection-watch.ts'; export * from './src/lib/errors.ts'; export * from './src/lib/api.ts';",
    resolveDir: process.cwd()
  },
  bundle: true,
  write: false,
  format: 'esm',
  platform: 'browser'
});
const {
  ConnectionWatch,
  askServer,
  errorMessage,
  isMissingPart,
  isNoAnswer,
  apiJson,
  keepPageWhileStarting
} = await import(
  `data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].text).toString('base64')}`
);

/** Let what is waiting finish, then let the given time pass. */
async function pass(t, ms) {
  for (let turn = 0; turn < 5; turn += 1) await Promise.resolve();
  t.mock.timers.tick(ms);
  for (let turn = 0; turn < 5; turn += 1) await Promise.resolve();
}

function watching(t, answers, recover = async () => {}) {
  t.mock.timers.enable({ apis: ['setTimeout', 'Date'], now: 1_000 });
  const reported = [];
  const recovered = t.mock.fn(recover);
  const watch = new ConnectionWatch({
    ask: async () => (answers.length > 1 ? answers.shift() : answers[0]),
    report: (state) => reported.push(state),
    recover: recovered
  });
  return { watch, reported, recovered };
}

test('one missed answer says nothing, the second does', async (t) => {
  const { watch, reported } = watching(t, ['away', 'away', 'starting']);
  watch.start();
  await pass(t, 0);
  assert.deepEqual(reported, []);
  await pass(t, 3_000);
  assert.deepEqual(reported, ['away']);
  await pass(t, 3_000);
  assert.deepEqual(reported, ['away', 'starting']);
  watch.stop();
});

test('it tries again, ever more slowly, until the updates are back', async (t) => {
  const { watch, recovered } = watching(t, ['ready'], async () => {
    if (recovered.mock.callCount() < 2) throw new Error('not yet');
    if (recovered.mock.callCount() === 3) watch.stop();
  });
  watch.start();
  await pass(t, 0);
  assert.equal(recovered.mock.callCount(), 1);
  await pass(t, 5_000);
  assert.equal(recovered.mock.callCount(), 2);
  await pass(t, 5_000);
  assert.equal(recovered.mock.callCount(), 2);
  await pass(t, 5_000);
  assert.equal(recovered.mock.callCount(), 3);
  await pass(t, 60_000);
  await pass(t, 60_000);
  assert.equal(recovered.mock.callCount(), 4);
});

test('an answer that comes after the end changes nothing', async (t) => {
  const { watch, reported, recovered } = watching(t, ['ready']);
  watch.start();
  watch.stop();
  await pass(t, 60_000);
  assert.deepEqual(reported, []);
  assert.equal(recovered.mock.callCount(), 0);
});

test('an answer to an earlier watch counts for nothing', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout', 'Date'], now: 1_000 });
  const waiting = [];
  const reported = [];
  const watch = new ConnectionWatch({
    ask: () => new Promise((resolve) => waiting.push(resolve)),
    report: (state) => reported.push(state),
    recover: async () => {}
  });
  // Stopped and started again within the same millisecond.
  watch.start();
  watch.stop();
  watch.start();
  waiting[0]('starting');
  await pass(t, 0);
  assert.deepEqual(reported, []);
  waiting[1]('ready');
  await pass(t, 0);
  assert.deepEqual(reported, ['ready']);
  watch.stop();
});

test('what an answer means', async (t) => {
  const answer = (response) =>
    t.mock.method(globalThis, 'fetch', async () => {
      if (response instanceof Error) throw response;
      return response;
    });
  answer(Response.json({ ready: true, version: '1.2.3' }));
  assert.deepEqual(await askServer(), { state: 'ready', version: '1.2.3' });
  answer(Response.json({ ready: false }));
  assert.equal((await askServer()).state, 'starting');
  answer(new Response('Bad gateway', { status: 502 }));
  assert.equal((await askServer()).state, 'away');
  answer(new TypeError('Failed to fetch'));
  assert.equal((await askServer()).state, 'away');
});

test("the browser's own words for no answer are not shown", () => {
  for (const words of [
    'Failed to fetch',
    'NetworkError when attempting to fetch resource.',
    'Load failed'
  ])
    assert.match(errorMessage(new TypeError(words)), /is not answering/);
  assert.equal(errorMessage(new TypeError('x is null')), 'x is null');
});

test('a page that was open waits for a starting server without a reload', async (t) => {
  const reload = t.mock.fn();
  globalThis.window = { location: { reload } };
  t.after(() => {
    delete globalThis.window;
  });
  t.mock.method(globalThis, 'fetch', async () =>
    Response.json(
      { error: { code: 'starting', message: 'Getting ready.' } },
      { status: 503 }
    )
  );
  keepPageWhileStarting(() => true);
  await assert.rejects(apiJson('/sessions/example'));
  assert.equal(reload.mock.callCount(), 0);
  keepPageWhileStarting(() => false);
  await assert.rejects(apiJson('/sessions/example'));
  assert.equal(reload.mock.callCount(), 1);
});

test('a part that cannot be loaded is not taken for a server that is gone', () => {
  const missing = [
    'Failed to fetch dynamically imported module: http://x/_app/a.js',
    'error loading dynamically imported module: http://x/_app/a.js',
    'Importing a module script failed.',
    'Unable to preload CSS for /_app/a.css'
  ];
  for (const message of missing) {
    assert.equal(isMissingPart(new TypeError(message)), true, message);
    assert.equal(isNoAnswer(new TypeError(message)), false, message);
  }
  for (const message of ['Failed to fetch', 'Load failed']) {
    assert.equal(isMissingPart(new TypeError(message)), false, message);
    assert.equal(isNoAnswer(new TypeError(message)), true, message);
  }
  assert.equal(isMissingPart('Failed to fetch dynamically imported'), false);
});

test('an unexpected error ends with the number the log has', () => {
  const unexpected = Object.assign(new Error('The server failed.'), {
    code: 'internal_error',
    requestId: 'abc-123'
  });
  assert.equal(
    errorMessage(unexpected),
    'The server failed. Reference: abc-123'
  );
  const refusal = Object.assign(new Error('Choose a voice.'), {
    code: 'speech_voice_not_chosen',
    requestId: 'abc-123'
  });
  assert.equal(errorMessage(refusal), 'Choose a voice.');
});
