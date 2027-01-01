import assert from 'node:assert/strict';
import { Buffer } from 'node:buffer';
import { test } from 'node:test';
import { fileURLToPath, URL } from 'node:url';
import { build } from 'esbuild';

// The runes of a class kept outside a page are plain values here.
globalThis.$state = (value) => value;

const bundle = await build({
  stdin: {
    contents: `export * from './job-list.svelte'; export { appApi, jobApi } from './domain-api'; export { ApiError } from './api';`,
    resolveDir: fileURLToPath(new URL('../src/lib', import.meta.url))
  },
  bundle: true,
  write: false,
  format: 'esm',
  platform: 'browser',
  external: ['$env/*', '$app/*']
});
const { ApiError, JobList, appApi, jobApi } = await import(
  `data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].text).toString('base64')}`
);

/** Newest first: number 1 is the newest of `total`. */
const job = (number, status = 'succeeded') => ({
  id: `job-${String(number).padStart(4, '0')}`,
  status,
  created_at: new Date(Date.UTC(2027, 0, 1) - number * 1000).toISOString()
});
const answer = (from, to, status) => ({
  items: Array.from({ length: to - from + 1 }, (_, at) =>
    job(from + at, status)
  ),
  next_cursor: `after-${to}`
});

test('a running job further down than one answer reaches is read again', async () => {
  const list = new JobList();
  list.jobs = [...answer(1, 519).items, job(520, 'running')];
  appApi.jobs = async () => answer(1, 500);
  const asked = [];
  jobApi.get = async (id) => {
    asked.push(id);
    return { ...job(520), progress: 1 };
  };
  await list.refresh();
  assert.deepEqual(asked, ['job-0520']);
  assert.equal(list.jobs.at(-1).status, 'succeeded');
  assert.equal(list.jobs.length, 520);
});

test('a job deleted with its project leaves the list, and no error in it', async () => {
  const list = new JobList();
  list.jobs = answer(1, 522).items;
  for (const at of [519, 520, 521]) list.jobs[at].status = 'running';
  appApi.jobs = async () => answer(1, 500);
  jobApi.get = async (id) => {
    if (id === 'job-0520')
      throw new ApiError(404, 'not_found', 'Job not found.');
    if (id === 'job-0521') throw new TypeError('no connection');
    return job(522);
  };
  await list.refresh();
  assert.equal(list.error, '');
  assert.deepEqual(
    list.jobs.slice(-3).map((item) => [item.id, item.status]),
    [
      ['job-0519', 'succeeded'],
      ['job-0521', 'running'],
      ['job-0522', 'succeeded']
    ]
  );
});

test('an event that comes while a single job is read is not undone by it', async () => {
  const list = new JobList();
  list.jobs = [...answer(1, 519).items, job(520, 'running')];
  appApi.jobs = async () => answer(1, 500);
  jobApi.get = async (id, signal) => {
    // A server that never answers must not hold the list up for good.
    assert.ok(signal instanceof AbortSignal);
    list.heard({
      everything: false,
      progressOnly: true,
      resources: ['jobs'],
      session_ids: [],
      events: [{ job_id: id, resource: 'jobs', progress: 0.8 }]
    });
    return { ...job(520, 'running'), progress: 0.2 };
  };
  await list.refresh();
  assert.equal(list.jobs.at(-1).progress, 0.8);
});

test('older rows that answer after the list began again are left out', async () => {
  const list = new JobList();
  list.jobs = answer(101, 140).items;
  list.olderCursor = 'after-140';
  let release;
  appApi.jobs = (limit, options) =>
    options.cursor
      ? new Promise((resolve) => (release = resolve))
      : Promise.resolve(answer(1, 40));
  const older = list.older();
  await list.refresh();
  release({ items: answer(141, 180).items, next_cursor: null });
  await older;
  assert.equal(list.jobs.length, 40);
  assert.equal(list.olderCursor, 'after-40');
  assert.equal(list.loadingOlder, false);
});
