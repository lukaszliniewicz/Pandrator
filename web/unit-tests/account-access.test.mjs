import assert from 'node:assert/strict';
import { Buffer } from 'node:buffer';
import { test } from 'node:test';
import { build } from 'esbuild';

const bundle = await build({
  entryPoints: ['./src/lib/account-access.ts'],
  bundle: true,
  write: false,
  format: 'esm',
  platform: 'browser'
});
const { accountAccess } = await import(
  `data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].text).toString('base64')}`
);

const now = Date.parse('2026-12-31T12:00:00Z');
const client = (id, changes = {}) => ({
  id,
  name: `Assistant ${id}`,
  allowed_scopes: ['app.read'],
  created_at: '2026-12-01T00:00:00Z',
  last_used_at: null,
  expires_at: null,
  revoked_at: null,
  ...changes
});
const token = (id, changes = {}) => ({
  id,
  label: `Token ${id}`,
  token_prefix: 'pdr_ab12',
  scopes_json: ['app.read'],
  expires_at: null,
  principal_kind: 'owner_token',
  client_id: null,
  created_at: '2026-12-01T00:00:00Z',
  last_used_at: null,
  revoked_at: null,
  ...changes
});

test('says in words what a connection may do', () => {
  const rightsInWords = (allowed_scopes) =>
    accountAccess([client('a', { allowed_scopes })], [], now)[0].rights;
  assert.equal(rightsInWords(['app.read']), 'May only read');
  assert.equal(
    rightsInWords(['app.read', 'app.write']),
    'May read and change projects'
  );
  assert.equal(
    rightsInWords(['app.read', 'app.write', 'app.run', 'app.cancel']),
    'May read, change projects and start work'
  );
  assert.equal(
    rightsInWords(['app.read', 'app.cancel']),
    'May read and stop work'
  );
  assert.equal(
    rightsInWords(['app.read', 'app.admin']),
    'Everything, administration included'
  );
});

test('shows an assistant and its token once, and what is over not at all', () => {
  const shown = accountAccess(
    [
      client('a', { last_used_at: '2026-12-30T10:00:00Z' }),
      client('gone', { revoked_at: '2026-12-02T00:00:00Z' }),
      client('old', { expires_at: '2026-12-31T11:59:00Z' })
    ],
    [
      token('of-a', { client_id: 'a' }),
      token('own', { last_used_at: '2026-12-31T09:00:00Z' }),
      token('gone', { revoked_at: '2026-12-02T00:00:00Z' }),
      token('old', { expires_at: '2026-12-30T00:00:00Z' })
    ],
    now
  );
  assert.deepEqual(
    shown.map((item) => item.key),
    ['token:own', 'assistant:a']
  );
});

test('a token whose assistant is not in the list is still shown', () => {
  assert.equal(
    accountAccess([], [token('x', { client_id: 'unknown' })], now).length,
    1
  );
});
