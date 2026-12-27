import assert from 'node:assert/strict';
import { Buffer } from 'node:buffer';
import { test } from 'node:test';
import { build } from 'esbuild';

const bundle = await build({
  entryPoints: ['src/lib/generation-edit-queue.ts'],
  bundle: true,
  write: false,
  format: 'esm',
  platform: 'browser'
});
const { GenerationEditQueue, collectMarkedSegmentIds } = await import(
  `data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].text).toString('base64')}`
);

test('a speech edit waits for wording to save and resolves copied segment IDs', async () => {
  const queue = new GenerationEditQueue();
  let release;
  const gate = new Promise((resolve) => {
    release = resolve;
  });
  const save = queue.save('original', async () => {
    await gate;
    return { id: 'copied', revision: 2 };
  });
  let completed = false;
  const ids = queue.settledIds(['original']).then((value) => {
    completed = true;
    return value;
  });
  await Promise.resolve();
  assert.equal(completed, false);
  release();
  await save;
  assert.deepEqual(await ids, ['copied']);
});

test('a failed wording save prevents opening against old text until its successful retry', async () => {
  const queue = new GenerationEditQueue();
  await assert.rejects(
    queue.save('original', async () => {
      throw new Error('Save failed');
    }),
    /Save failed/
  );
  await assert.rejects(queue.settledIds(['original']), /Save failed/);
  await queue.save('original', async () => ({ id: 'copied', revision: 2 }));
  assert.deepEqual(await queue.settledIds(['original']), ['copied']);
});

test('a dropped edit no longer blocks, whichever of its IDs names it', async () => {
  const queue = new GenerationEditQueue();
  const fail = (id) =>
    assert.rejects(
      queue.save(id, async () => {
        throw new Error(`${id} refused`);
      })
    );
  await fail('original');
  await fail('other');
  queue.recordReplacements([['original', 'copied']]);
  queue.discard('copied');
  assert.equal(queue.hasFailures, true);
  await assert.rejects(queue.settledIds([]), /other refused/);
  queue.discard('other');
  assert.equal(queue.hasFailures, false);
  assert.deepEqual(await queue.settledIds(['original']), ['copied']);
});

test('leaving waits for saves on their way and is not stopped by a refused one', async () => {
  const queue = new GenerationEditQueue();
  let refuse;
  const saving = queue.save(
    'a',
    () =>
      new Promise((_resolve, reject) => {
        refuse = reject;
      })
  );
  const refused = assert.rejects(saving, /refused/);
  let settled = false;
  const waiting = queue.settle().then(() => {
    settled = true;
  });
  await Promise.resolve();
  assert.equal(settled, false);
  refuse(new Error('refused'));
  await refused;
  await waiting;
  assert.equal(queue.hasPending, false);
  assert.equal(queue.hasFailures, true);
});

test('marked segments are read from the whole plan and leave removed ones out', async () => {
  const queries = [];
  const ids = await collectMarkedSegmentIds(
    'plan-a',
    async (query) => {
      queries.push(query.toString());
      const start = Number(query.get('cursor') ?? 0);
      return {
        plan_revision_id: 'plan-a',
        total: 500,
        items: [
          { id: `m${start}`, marked: true, removed: false },
          { id: `r${start}`, marked: true, removed: true },
          { id: `u${start}`, marked: false, removed: false }
        ],
        next_cursor: start ? null : 250
      };
    },
    'run-7'
  );
  assert.deepEqual(ids, ['m0', 'm250']);
  assert.deepEqual(queries, [
    'marked=true&generation_run_id=run-7&plan_revision_id=plan-a&limit=250',
    'marked=true&generation_run_id=run-7&plan_revision_id=plan-a&limit=250&cursor=250'
  ]);
});
