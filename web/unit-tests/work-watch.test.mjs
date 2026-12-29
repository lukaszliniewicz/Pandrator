import assert from 'node:assert/strict';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';

const bundled = await build({
  entryPoints: [
    fileURLToPath(new URL('../src/lib/work-watch.ts', import.meta.url))
  ],
  bundle: true,
  format: 'esm',
  write: false
});
const { WorkWatch, workProgress } = await import(
  `data:text/javascript,${encodeURIComponent(bundled.outputFiles[0].text)}`
);

const at = (seconds) =>
  new Date(1_800_000_000_000 + seconds * 1000).toISOString();
const job = (id, more = {}) => ({
  id,
  kind: 'generation.run',
  session_id: 'book',
  project: { id: 'book', name: 'Winter', available: true, trashed: false },
  status: 'running',
  progress: 0.5,
  created_at: at(0),
  started_at: at(0),
  ...more
});
const ended = (id, seconds, more = {}) =>
  job(id, {
    status: 'succeeded',
    progress: 1,
    finished_at: at(seconds),
    ...more
  });

/** Look at each list of jobs; ten seconds pass between two looks unless said otherwise. */
function follow(...lists) {
  const watch = new WorkWatch();
  let now = 0;
  const said = [];
  for (const jobs of [...lists, lists.at(-1), lists.at(-1)]) {
    said.push(...watch.look(jobs, now).notices);
    now += 10_000;
  }
  return said;
}

test('long work says once that it is done, and where', () => {
  const [notice, ...more] = follow([job('a')], [ended('a', 600)]);
  assert.deepEqual(more, []);
  assert.equal(notice.state, 'finished');
  assert.equal(notice.project, 'Winter');
  assert.equal(notice.text, 'The narration is done.');
  assert.equal(notice.href, '/sessions/book');
});

test('nothing is said of short work, of old work and of cancelled work', () => {
  assert.deepEqual(follow([job('a')], [ended('a', 20)]), []);
  assert.deepEqual(follow([ended('a', 600)]), []);
  assert.deepEqual(
    follow([job('a')], [ended('a', 600, { status: 'canceled' })]),
    []
  );
});

test('the steps of a project speak once, when the last is done', () => {
  const said = follow(
    [job('prepare', { kind: 'text.prepare' })],
    [ended('prepare', 90, { kind: 'text.prepare' })],
    [ended('prepare', 90), job('speak', { started_at: at(91) })],
    [
      ended('prepare', 90),
      ended('speak', 500, { started_at: at(91) }),
      job('mix', { kind: 'outputs.refresh', started_at: at(501) })
    ],
    [
      ended('prepare', 90),
      ended('speak', 500),
      ended('mix', 505, { kind: 'outputs.refresh', started_at: at(501) })
    ]
  );
  assert.deepEqual(
    said.map((item) => item.text),
    ['The audio is put together.']
  );
});

test('the next step may follow within a moment', () => {
  const watch = new WorkWatch();
  watch.look([job('a')], 0);
  const between = watch.look([ended('a', 600)], 600_000);
  assert.deepEqual(between.notices, []);
  assert.equal(between.again, 4_000);
  assert.deepEqual(
    watch.look([ended('a', 600), job('b', { started_at: at(602) })], 602_000)
      .notices,
    []
  );
  assert.deepEqual(
    watch.look(
      [ended('a', 600), ended('b', 610, { started_at: at(602) })],
      610_000
    ).notices,
    []
  );
  assert.equal(
    watch.look(
      [ended('a', 600), ended('b', 610, { started_at: at(602) })],
      615_000
    ).notices.length,
    1
  );
});

test('an end without its times counts by what was watched', () => {
  const watch = new WorkWatch();
  const bare = (more) => job('a', { started_at: undefined, ...more });
  watch.look([bare()], 0);
  watch.look([bare({ status: 'succeeded' })], 100_000);
  assert.equal(
    watch.look([bare({ status: 'succeeded' })], 105_000).notices.length,
    1
  );
  // The times come a moment after the end, and count.
  const other = new WorkWatch();
  other.look([job('b')], 0);
  other.look([job('b', { status: 'succeeded' })], 1_000);
  other.look([ended('b', 600)], 1_500);
  assert.equal(other.look([ended('b', 600)], 6_000).notices.length, 1);
});

test('a failure gives its reason, and a question waits for the person', () => {
  const [failure] = follow(
    [job('a')],
    [
      ended('a', 600, {
        status: 'failed',
        error_message: 'The key was refused.\nTrace'
      })
    ]
  );
  assert.equal(failure.state, 'failed');
  assert.equal(failure.text, 'The key was refused.');
  const [question] = follow(
    [job('a')],
    [
      ended('a', 5, {
        status: 'failed',
        error_code: 'VideoTailExtensionRequired'
      })
    ]
  );
  assert.equal(question.state, 'waiting');
  const full = job('a', { status: 'queued', error_code: 'storage_pressure' });
  assert.deepEqual(
    follow([full], [full]).map((item) => item.state),
    ['waiting']
  );
});

test('the title counts the work that has run longest', () => {
  assert.equal(workProgress([]), null);
  assert.equal(
    workProgress([job('a', { status: 'queued', progress: 0.4 })]),
    null
  );
  assert.equal(
    workProgress([
      job('b', { progress: 0.9, started_at: at(50) }),
      job('a', { progress: 0.129 })
    ]),
    12
  );
  assert.equal(workProgress([job('a', { progress: 1 })]), 99);
});

test('the times and the reason of an end may follow late', () => {
  const watch = new WorkWatch();
  const bare = { status: 'failed', finished_at: undefined };
  watch.look([job('a', { started_at: null })], 0);
  assert.deepEqual(watch.look([job('a', bare)], 5_000).notices, []);
  const later = watch.look([job('a', bare)], 25_000);
  assert.deepEqual(later.notices, []);
  assert.ok(later.again > 0);
  const [notice] = watch.look(
    [ended('a', 600, { status: 'failed', error_message: 'The disk is full.' })],
    30_000
  ).notices;
  assert.equal(notice.state, 'failed');
  assert.equal(notice.text, 'The disk is full.');
});

test('an export that failed beside another one is told', () => {
  const made = { kind: 'export.create' };
  const [notice, ...more] = follow(
    [job('m4b', made), job('mp3', made)],
    [
      ended('m4b', 300, {
        ...made,
        status: 'failed',
        error_message: 'The cover cannot be read.'
      }),
      ended('mp3', 600, made)
    ]
  );
  assert.deepEqual(more, []);
  assert.equal(notice.state, 'failed');
  assert.equal(notice.text, 'The cover cannot be read.');
  // The same export made again after its failure is a success.
  const [again] = follow(
    [job('m4b', made)],
    [
      ended('m4b', 300, { ...made, status: 'failed' }),
      job('again', { ...made, started_at: at(301) })
    ],
    [
      ended('m4b', 300, { ...made, status: 'failed' }),
      ended('again', 600, { ...made, started_at: at(301) })
    ]
  );
  assert.equal(again.state, 'finished');
});
