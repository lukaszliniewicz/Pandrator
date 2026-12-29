import assert from 'node:assert/strict';
import { Buffer } from 'node:buffer';
import { test } from 'node:test';
import { build } from 'esbuild';

const bundle = await build({
  entryPoints: ['src/lib/api.ts'],
  bundle: true,
  write: false,
  format: 'esm',
  platform: 'browser'
});
const { ApiMutationAttempt, apiJson } = await import(
  `data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].text).toString('base64')}`
);
const key = (attempt, target, body) =>
  attempt.headersFor(target, body)['Idempotency-Key'];

test('an unchanged mutation retry retains its key after the original body is mutated', () => {
  const attempt = new ApiMutationAttempt();
  const body = { ids: ['old'], settings: { voice: 'original' } };
  const original = key(attempt, '/session-a/start', body);
  assert.ok(original);
  body.ids[0] = 'edited';
  body.settings.voice = 'changed';
  assert.equal(
    key(attempt, '/session-a/start', {
      ids: ['old'],
      settings: { voice: 'original' }
    }),
    original
  );
  const changed = key(attempt, '/session-a/start', body);
  assert.notEqual(changed, original);
  assert.equal(key(attempt, '/session-a/start', body), changed);
});

test('different targets and independent attempts cannot replay one another', () => {
  const body = { operation: 'regenerate', ids: ['segment'] };
  const attempt = new ApiMutationAttempt();
  const first = key(attempt, '/session-a/start', body);
  assert.notEqual(key(attempt, '/session-b/start', body), first);
  assert.notEqual(
    key(new ApiMutationAttempt(), '/session-a/start', body),
    first
  );
});

test('an answer ends the attempt, and only an unknown outcome is sent again under its key', async (t) => {
  const refused = (status, code) =>
    Response.json({ error: { code, message: 'No.' } }, { status });
  const answers = [
    () => {
      throw new TypeError('The connection was lost');
    },
    () => refused(500, 'internal_error'),
    () => refused(409, 'idempotency_in_progress'),
    () => new Response('{"job_id": "cut'),
    () => Response.json({ job_id: 'first' }),
    () => refused(409, 'busy'),
    () => Response.json({ job_id: 'second' })
  ];
  const keys = [];
  t.mock.method(globalThis, 'fetch', async (_url, request) => {
    keys.push(request.headers.get('Idempotency-Key'));
    return answers[keys.length - 1]();
  });
  const attempt = new ApiMutationAttempt();
  const press = () =>
    apiJson('/render', {
      method: 'POST',
      headers: attempt.headersFor('/render', { revision: 3 })
    }).catch(() => undefined);
  while (keys.length < answers.length) await press();
  assert.equal(new Set(keys.slice(0, 5)).size, 1);
  assert.equal(new Set(keys.slice(4)).size, 3);
});
