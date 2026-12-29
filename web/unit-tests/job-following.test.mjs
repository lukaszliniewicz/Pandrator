import assert from 'node:assert/strict';
import { Buffer } from 'node:buffer';
import { test } from 'node:test';
import { fileURLToPath, URL } from 'node:url';
import { build } from 'esbuild';

const bundle = await build({
  stdin: {
    contents: `export * from './job-following'; export { ApiError } from './api';`,
    resolveDir: fileURLToPath(new URL('../src/lib', import.meta.url))
  },
  bundle: true,
  write: false,
  format: 'esm',
  platform: 'browser',
  external: ['$env/*', '$app/*']
});
const { follow, jobIsActive, ApiError } = await import(
  `data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].text).toString('base64')}`
);

/** Lets everything that waits on a promise go on, then moves the clock. */
async function pass(t, ms) {
  for (let turn = 0; turn < 10; turn += 1) await Promise.resolve();
  t.mock.timers.tick(ms);
  for (let turn = 0; turn < 10; turn += 1) await Promise.resolve();
}

test('a job is followed through a failed request to its end', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const answers = [
    { status: 'queued' },
    new TypeError('Failed to fetch'),
    new ApiError(503, 'starting', 'Starting'),
    { status: 'running' },
    { status: 'succeeded' }
  ];
  let asked = 0;
  const seen = [];
  const finished = follow(
    async () => {
      const answer = answers[asked];
      asked += 1;
      if (answer instanceof Error) throw answer;
      return answer;
    },
    jobIsActive,
    {
      signal: new AbortController().signal,
      onupdate: (job) => seen.push(job.status)
    }
  );
  await pass(t, 0);
  assert.equal(asked, 1);
  await pass(t, 1_000);
  assert.equal(asked, 2);
  // After a failure it waits longer, and longer again.
  await pass(t, 1_000);
  assert.equal(asked, 2);
  await pass(t, 1_000);
  assert.equal(asked, 3);
  await pass(t, 4_000);
  assert.equal(asked, 4);
  await pass(t, 1_000);
  assert.deepEqual(await finished, { status: 'succeeded' });
  assert.deepEqual(seen, ['queued', 'running', 'succeeded']);
});

test('leaving the page ends it, also while a request is under way', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const leaving = new AbortController();
  let asked = 0;
  let answer;
  const following = follow(
    () => {
      asked += 1;
      return new Promise((resolve) => (answer = resolve));
    },
    jobIsActive,
    { signal: leaving.signal, onupdate: () => assert.fail('nobody looks') }
  );
  const ended = assert.rejects(following, { name: 'AbortError' });
  await pass(t, 0);
  leaving.abort();
  answer({ status: 'running' });
  await ended;
  await pass(t, 60_000);
  assert.equal(asked, 1);
});

test('a job that is gone is not asked for again', async () => {
  let asked = 0;
  await assert.rejects(
    follow(
      async () => {
        asked += 1;
        throw new ApiError(404, 'not_found', 'Job not found.');
      },
      jobIsActive,
      { signal: new AbortController().signal }
    ),
    { status: 404 }
  );
  assert.equal(asked, 1);
});
