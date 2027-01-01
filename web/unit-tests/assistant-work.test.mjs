import assert from 'node:assert/strict';
import { Buffer } from 'node:buffer';
import { test } from 'node:test';
import { build } from 'esbuild';

const bundle = await build({
  entryPoints: ['./src/lib/assistant-work.ts'],
  bundle: true,
  write: false,
  format: 'esm',
  platform: 'browser'
});
const { assistantWorkState, assistantWorkTitle, timeSince } = await import(
  `data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].text).toString('base64')}`
);

const now = Date.parse('2026-12-31T12:00:00Z');
const run = {
  kind: 'subtitles',
  id: 'run-1',
  task: 'translation',
  target_language: 'de',
  status: 'running',
  completed: 3,
  total: 12,
  created_at: '2026-12-28T08:00:00Z',
  last_activity_at: '2026-12-31T11:00:00Z',
  working: false,
  idle: false,
  can_end: true
};

test('says what an assistant took on', () => {
  assert.equal(assistantWorkTitle(run), 'Translation into German');
  assert.equal(
    assistantWorkTitle({ ...run, target_language: null }),
    'Translation'
  );
  assert.equal(
    assistantWorkTitle({ ...run, task: 'source_cleaning' }),
    'Cleaning of the source text'
  );
  assert.equal(
    assistantWorkTitle({ ...run, task: 'something_newer' }),
    'Work of an assistant'
  );
});

test('says whether somebody works on it, waits, or has left it', () => {
  assert.equal(
    assistantWorkState({ ...run, working: true }, now),
    '3 of 12 parts done. An assistant is working on it.'
  );
  assert.equal(
    assistantWorkState(run, now),
    '3 of 12 parts done. Waiting for the assistant, last heard 1 hour ago.'
  );
  assert.equal(
    assistantWorkState(
      { ...run, idle: true, last_activity_at: '2026-12-29T12:00:00Z' },
      now
    ),
    '3 of 12 parts done. Nobody has worked on it for 2 days.'
  );
  assert.equal(
    assistantWorkState({ ...run, status: 'finalizing', completed: 12 }, now),
    '12 of 12 parts done. The result is being put into the project.'
  );
});

test('gives a time that a person can place', () => {
  assert.equal(timeSince('2026-12-31T11:59:30Z', now), 'just now');
  assert.equal(timeSince('2026-12-31T11:20:00Z', now), '40 minutes ago');
  assert.equal(timeSince('2026-12-31T02:00:00Z', now), '10 hours ago');
  assert.equal(timeSince('2026-12-30T11:00:00Z', now), '1 day ago');
  // A clock that is a little ahead is not the future.
  assert.equal(timeSince('2026-12-31T12:05:00Z', now), 'just now');
});
