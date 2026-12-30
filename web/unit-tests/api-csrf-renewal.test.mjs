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
let imports = 0;
const client = () =>
  import(
    `data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].text + `\n// ${imports++}`).toString('base64')}`
  );

const REFUSED = {
  error: {
    code: 'csrf_failed',
    message: 'The CSRF token is missing or invalid.'
  }
};

/** A server that accepts writes only with `token`, and records each of them. */
function server(t, token) {
  const writes = [];
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    writes.push({
      url,
      key: init.headers.get('Idempotency-Key'),
      token: init.headers.get('X-CSRF-Token'),
      type: init.headers.get('Content-Type'),
      body: init.body
    });
    return init.headers.get('X-CSRF-Token') === token
      ? Response.json({ saved: true })
      : Response.json(REFUSED, { status: 403 });
  });
  return writes;
}

const save = (api) =>
  api.apiJson('/sessions/a', { method: 'PATCH', body: '{"name":"Draft"}' });

test('a write refused after a second sign-in is repeated once with the new token and the same key', async (t) => {
  const api = await client();
  const writes = server(t, 'new');
  let renewals = 0;
  api.setCsrfToken('old');
  api.renewCsrfTokenWith({
    account: () => 'installation:owner:1',
    renew: async () => {
      renewals += 1;
      api.setCsrfToken('new');
    }
  });
  assert.deepEqual(await save(api), { saved: true });
  assert.equal(renewals, 1);
  assert.deepEqual(
    writes.map((write) => write.token),
    ['old', 'new']
  );
  assert.equal(writes[0].key, writes[1].key);
  assert.equal(writes[0].body, writes[1].body);
});

test('a write is never repeated for another account, nor after signing out', async (t) => {
  for (const [next, message] of [
    ['installation:guest:1', /Somebody else has signed in/],
    ['installation:owner:2', /Somebody else has signed in/],
    ['', /You are signed out/]
  ]) {
    const api = await client();
    const writes = server(t, 'new');
    let account = 'installation:owner:1';
    api.setCsrfToken('old');
    api.renewCsrfTokenWith({
      account: () => account,
      renew: async () => {
        account = next;
        api.setCsrfToken('new');
      }
    });
    await assert.rejects(save(api), message);
    assert.equal(writes.length, 1);
    globalThis.fetch.mock.restore();
  }
});

test('a second refusal and a failed renewal end with the refusal', async (t) => {
  const api = await client();
  const writes = server(t, 'never');
  let renew = async () => {};
  api.setCsrfToken('old');
  api.renewCsrfTokenWith({ account: () => 'owner', renew: () => renew() });
  await assert.rejects(save(api), { code: 'csrf_failed' });
  assert.equal(writes.length, 2);
  renew = async () => {
    throw new TypeError('Failed to fetch');
  };
  await assert.rejects(save(api), { code: 'csrf_failed' });
  assert.equal(writes.length, 3);
});

test('an upload takes the same way', async (t) => {
  const api = await client();
  const sent = [];
  const previous = globalThis.XMLHttpRequest;
  globalThis.XMLHttpRequest = class {
    upload = { addEventListener() {} };
    headers = {};
    listeners = {};
    open() {}
    setRequestHeader(name, value) {
      this.headers[name] = value;
    }
    getResponseHeader() {
      return null;
    }
    addEventListener(type, listener) {
      this.listeners[type] = listener;
    }
    send() {
      sent.push(this.headers);
      const accepted = this.headers['x-csrf-token'] === 'new';
      this.status = accepted ? 200 : 403;
      this.responseText = JSON.stringify(accepted ? { saved: true } : REFUSED);
      queueMicrotask(this.listeners.load);
    }
  };
  t.after(() => (globalThis.XMLHttpRequest = previous));
  api.setCsrfToken('old');
  api.renewCsrfTokenWith({
    account: () => 'owner',
    renew: async () => api.setCsrfToken('new')
  });
  assert.deepEqual(
    await api.apiJsonUpload('/uploads', { method: 'POST', body: 'x' }),
    { saved: true }
  );
  assert.equal(sent.length, 2);
  assert.equal(sent[0]['idempotency-key'], sent[1]['idempotency-key']);
});

test('what is sent is called JSON, as text and as an object', async (t) => {
  const api = await client();
  const writes = server(t, 'new');
  api.setCsrfToken('new');
  await save(api);
  await api.apiJson('/sessions/a', {
    method: 'PATCH',
    body: { name: 'Draft' }
  });
  assert.deepEqual(
    writes.map((write) => [write.type, write.body]),
    Array(2).fill(['application/json', '{"name":"Draft"}'])
  );
});
