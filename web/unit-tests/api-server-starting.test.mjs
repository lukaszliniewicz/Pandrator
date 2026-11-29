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
const { apiJson, ApiError } = await import(
  `data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].text).toString('base64')}`
);

const starting = () =>
  Response.json(
    {
      error: {
        code: 'starting',
        message: 'Pandrator is getting ready (its library is being prepared).'
      }
    },
    { status: 503, headers: { 'Retry-After': '5' } }
  );

function fakeWindow(t) {
  const reload = t.mock.fn();
  globalThis.window = { location: { reload } };
  t.after(() => {
    delete globalThis.window;
  });
  return reload;
}

// The reloads share one module, so each test starts from its own clock.
let clock = 1_000_000;
function freshClock(t) {
  clock += 10_000_000;
  let now = clock;
  t.mock.method(Date, 'now', () => now);
  return (ms) => {
    now += ms;
  };
}

test('a server getting ready reloads the page into its progress page', async (t) => {
  const reload = fakeWindow(t);
  freshClock(t);
  t.mock.method(globalThis, 'fetch', async () => starting());
  await assert.rejects(apiJson('/sessions/example'), (error) => {
    assert.ok(error instanceof ApiError);
    assert.equal(error.status, 503);
    assert.equal(error.code, 'starting');
    return true;
  });
  assert.equal(reload.mock.callCount(), 1);
});

test('a page that stays after the prompt is asked again only after 30 s', async (t) => {
  const reload = fakeWindow(t);
  const advance = freshClock(t);
  t.mock.method(globalThis, 'fetch', async () => starting());
  await assert.rejects(apiJson('/sessions/example'), ApiError);
  await assert.rejects(apiJson('/sessions/example'), ApiError);
  assert.equal(reload.mock.callCount(), 1);
  advance(29_000);
  await assert.rejects(apiJson('/sessions/example'), ApiError);
  assert.equal(reload.mock.callCount(), 1);
  advance(1_000);
  await assert.rejects(apiJson('/sessions/example'), ApiError);
  assert.equal(reload.mock.callCount(), 2);
});

test('other unavailable answers do not reload', async (t) => {
  const reload = fakeWindow(t);
  freshClock(t);
  t.mock.method(globalThis, 'fetch', async () =>
    Response.json({ error: { code: 'busy', message: 'Busy' } }, { status: 503 })
  );
  await assert.rejects(apiJson('/sessions/example'), ApiError);
  t.mock.method(globalThis, 'fetch', async () =>
    Response.json(
      { error: { code: 'starting', message: 'x' } },
      { status: 409 }
    )
  );
  await assert.rejects(apiJson('/sessions/example'), ApiError);
  assert.equal(reload.mock.callCount(), 0);
});
