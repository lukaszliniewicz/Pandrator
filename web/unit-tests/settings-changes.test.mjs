import assert from 'node:assert/strict';
import test from 'node:test';
import {
  changedSettings,
  SETTINGS_TOGETHER,
  withEdits,
  withEditsInside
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

test('guidance that says "default" is a text like any other', () => {
  assert.deepEqual(
    changedSettings({ instructions: 'default', effort: 'default' }, {}),
    { instructions: 'default' }
  );
});

test('changes are made on what somebody else has saved', () => {
  const before = { format: 'mp3', bitrate: 128, title: 'Old' };
  // Emptied on purpose, given back to the default, changed, left alone.
  const draft = { artist: '', format: 'm4b', title: 'Old' };
  const now = { format: 'opus', bitrate: 192, title: 'Theirs', album: 'New' };
  assert.deepEqual(withEdits(now, before, draft), {
    format: 'm4b',
    title: 'Theirs',
    album: 'New',
    artist: ''
  });
});

test('groups of a workflow are put together one by one', () => {
  const before = {
    focus: 'custom',
    transformations: { translate: false, correct: true },
    inputs: { generation: 'source' }
  };
  const draft = {
    ...before,
    transformations: { translate: false, correct: false }
  };
  const now = {
    ...before,
    transformations: { translate: true, correct: true },
    inputs: { generation: 'translation' }
  };
  assert.deepEqual(withEditsInside(now, before, draft), {
    focus: 'custom',
    transformations: { translate: true, correct: false },
    inputs: { generation: 'translation' }
  });
});
