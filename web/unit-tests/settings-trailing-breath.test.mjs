import assert from 'node:assert/strict';
import { test } from 'node:test';
import { Buffer } from 'node:buffer';
import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';

// settings-fields.ts imports the language registry JSON, so bundle it.
const built = await build({
  entryPoints: [
    fileURLToPath(new URL('../src/lib/settings-fields.ts', import.meta.url))
  ],
  bundle: true,
  write: false,
  format: 'esm',
  loader: { '.json': 'json' }
});
const { compareSettingOrder, settingLabel } = await import(
  `data:text/javascript;base64,${Buffer.from(built.outputFiles[0].text).toString('base64')}`
);

test('audiobook breath removal follows voice pauses and precedes fades', () => {
  const key = 'trailing_breath_removal_enabled';
  const fields = ['fade_enabled', key, 'voice_change_silence_ms'];
  fields.sort((a, b) => compareSettingOrder('audio', a, b));
  assert.deepEqual(fields, ['voice_change_silence_ms', key, 'fade_enabled']);
  assert.equal(settingLabel(key), 'Remove trailing breaths in audiobooks');
});
