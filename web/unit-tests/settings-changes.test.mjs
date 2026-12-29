import assert from 'node:assert/strict';
import test from 'node:test';
import {
  changedSettings,
  SETTINGS_TOGETHER
} from '../src/lib/settings-changes.ts';

test('only what differs from the values in force is stored', () => {
  assert.deepEqual(
    changedSettings(
      { model_name: 'new', char_limit: 6000, instructions: '' },
      { model_name: 'old', char_limit: 6000 }
    ),
    { model_name: 'new' }
  );
  assert.deepEqual(changedSettings({ a: [1, 2], b: {} }, { a: [1, 2] }), {});
  assert.deepEqual(changedSettings({ a: [2, 1] }, { a: [1, 2] }), {
    a: [2, 1]
  });
});

test('emptying a field and switching one off are changes', () => {
  assert.deepEqual(
    changedSettings(
      { instructions: '', enabled: false, gap: 0 },
      { instructions: 'Keep names.', enabled: true, gap: 80 }
    ),
    { instructions: '', enabled: false, gap: 0 }
  );
  assert.deepEqual(changedSettings({ enabled: false }, {}), { enabled: false });
});

test('a voice is stored with its service and model', () => {
  const inForce = { service: 'kokoro', model: 'v1', voice: 'af', speed: 1 };
  assert.deepEqual(
    changedSettings(
      { service: 'kokoro', model: 'v1', voice: 'bf', speed: 1 },
      inForce,
      SETTINGS_TOGETHER.tts
    ),
    { service: 'kokoro', model: 'v1', voice: 'bf' }
  );
  assert.deepEqual(
    changedSettings(
      { service: 'kokoro', model: 'v1', voice: 'af', speed: 2 },
      inForce,
      SETTINGS_TOGETHER.tts
    ),
    { speed: 2 }
  );
});
