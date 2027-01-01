// Unit coverage for web/src/lib/speech-service-state.ts: what a card says about
// a service. Run: node unit-tests/speech-service-state.test.mjs (from web/).
import assert from 'node:assert/strict';
import test from 'node:test';
import { Buffer } from 'node:buffer';
import { build } from 'esbuild';

// Bundled: the module imports others without an extension.
const bundle = await build({
  entryPoints: ['./src/lib/speech-service-state.ts'],
  bundle: true,
  write: false,
  format: 'esm',
  platform: 'browser'
});
const { checkedLabel, speechServiceState, withEarlierAnswers } = await import(
  `data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].text).toString('base64')}`
);

const service = (extra = {}) => ({ id: 'home', name: 'Home', ...extra });
const observed = (extra = {}) => ({
  source: 'runtime',
  scope: 'service',
  service_id: 'home',
  checked_at: '2026-12-28T10:00:00Z',
  complete: true,
  error: null,
  ...extra
});

test('a list of models is no proof that a service answers', () => {
  const state = speechServiceState(service({ models: ['a', 'b'] }));
  assert.equal(state.kind, 'untested');
  // The list that comes with Pandrator has never been read from the service.
  assert.equal(
    speechServiceState(
      service({ catalogue: observed({ checked_at: null, complete: false }) })
    ).kind,
    'untested'
  );
});

test('an answer counts, with its time; a failure comes with its reason', () => {
  assert.deepEqual(
    speechServiceState(service({ online: true, catalogue: observed() })),
    { kind: 'connected', reason: '', checkedAt: '2026-12-28T10:00:00Z' }
  );
  assert.deepEqual(
    speechServiceState(
      service({ online: false, availability_reason: 'Refused.' })
    ),
    { kind: 'failed', reason: 'Refused.', checkedAt: '' }
  );
  // The list read before it failed does not hide the failure.
  assert.equal(
    speechServiceState(
      service({ catalogue: observed({ error: 'Key refused.' }) })
    ).reason,
    'Key refused.'
  );
});

test('without its key a service is not called broken', () => {
  assert.equal(
    speechServiceState(service({ credential_required: true, online: false }))
      .kind,
    'key'
  );
});

test('an answer is remembered over a new reading, not over a change', () => {
  const before = [
    service({ api_base: 'http://a', online: true, catalogue: observed() })
  ];
  const [kept] = withEarlierAnswers(
    [service({ api_base: 'http://a', online: null })],
    before
  );
  assert.equal(speechServiceState(kept).kind, 'connected');
  const [moved] = withEarlierAnswers(
    [service({ api_base: 'http://b', online: null })],
    before
  );
  assert.equal(speechServiceState(moved).kind, 'untested');
  const [keyed] = withEarlierAnswers(
    [
      service({
        api_base: 'http://a',
        online: null,
        credential_configured: true
      })
    ],
    before
  );
  assert.equal(speechServiceState(keyed).kind, 'untested');
});

test('the time of an older test has its date', () => {
  const now = new Date(2026, 11, 28, 15, 0);
  const today = checkedLabel(new Date(2026, 11, 28, 9, 5).toISOString(), now);
  const earlier = checkedLabel(new Date(2026, 11, 27, 9, 5).toISOString(), now);
  assert.ok(!today.includes(','));
  assert.ok(earlier.endsWith(today));
  assert.ok(earlier.length > today.length);
  assert.equal(checkedLabel('nonsense', now), '');
});
