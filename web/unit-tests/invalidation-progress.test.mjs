import assert from 'node:assert/strict';
import { test } from 'node:test';
import { InvalidationCoordinator } from '../src/lib/invalidation.ts';

function batches(events) {
  globalThis.window ??= globalThis;
  const seen = [];
  const coordinator = new InvalidationCoordinator((batch) => seen.push(batch));
  for (const event of events) coordinator.enqueue(event);
  coordinator.flush();
  return seen;
}

const progress = {
  type: 'job.progress',
  job_id: 'one',
  session_id: 'book',
  changed_entities: ['jobs', 'generation']
};

test('a batch of nothing but progress says so', () => {
  const [batch] = batches([progress, { ...progress, job_id: 'two' }]);
  assert.equal(batch.progressOnly, true);
  assert.deepEqual(batch.resources, ['jobs', 'generation']);
});

test('one other event among the progress makes it a change', () => {
  const [batch] = batches([
    progress,
    { ...progress, type: 'job.succeeded' },
    progress
  ]);
  assert.equal(batch.progressOnly, false);
});
