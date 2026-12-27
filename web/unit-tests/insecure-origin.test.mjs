import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { Buffer } from 'node:buffer';
import { test } from 'node:test';
import { build } from 'esbuild';

// Over plain HTTP on a home network the browser has neither
// crypto.randomUUID nor crypto.subtle.
async function load(entry) {
  const bundle = await build({
    entryPoints: [entry],
    bundle: true,
    write: false,
    format: 'esm',
    platform: 'browser'
  });
  return import(
    `data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].text).toString('base64')}`
  );
}

function withoutSecureCrypto(t) {
  const previous = Object.getOwnPropertyDescriptor(globalThis, 'crypto');
  const crypto = globalThis.crypto;
  Object.defineProperty(globalThis, 'crypto', {
    configurable: true,
    value: { getRandomValues: (bytes) => crypto.getRandomValues(bytes) }
  });
  t.after(() => Object.defineProperty(globalThis, 'crypto', previous));
}

const texts = [
  '',
  'abc',
  'Zażółć gęślą jaźń',
  '夜の列車 🚂',
  JSON.stringify({ operation: 'generate', settings: { voice: 'Ærø' } }),
  // Around the padding boundaries and over several blocks.
  ...[55, 56, 63, 64, 65, 119, 120, 1000].map((length) => 'x'.repeat(length))
];

test('the hash without crypto.subtle equals the one with it', async (t) => {
  const { sha256Hex } = await load('src/lib/sha256.ts');
  const secure = await Promise.all(texts.map(sha256Hex));
  withoutSecureCrypto(t);
  const plain = await Promise.all(texts.map(sha256Hex));
  assert.deepEqual(plain, secure);
  assert.deepEqual(
    plain,
    texts.map((text) => createHash('sha256').update(text).digest('hex'))
  );
});

test('an ID without crypto.randomUUID is a random UUID', async (t) => {
  const { createId } = await load('src/lib/api.ts');
  withoutSecureCrypto(t);
  const ids = Array.from({ length: 200 }, createId);
  assert.equal(new Set(ids).size, ids.length);
  for (const id of ids)
    assert.match(
      id,
      /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/
    );
});
