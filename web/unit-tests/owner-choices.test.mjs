import assert from 'node:assert/strict';
import { Buffer } from 'node:buffer';
import { test } from 'node:test';
import { build } from 'esbuild';

const bundle = await build({
  entryPoints: ['src/lib/owner-choices.ts'],
  bundle: true,
  write: false,
  format: 'esm',
  platform: 'browser'
});
const { ownerChooses } = await import(
  `data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].text).toString('base64')}`
);

test('the settings that name a service or a model are the owner’s', () => {
  for (const key of [
    'service',
    'openai_audio_endpoint',
    'xtts_model',
    'stt_engine',
    'stt_model_quantization',
    'stt_lid_backend',
    'model_name',
    'backend',
    'web_research_provider',
    'tts_optimization_model'
  ])
    assert.equal(ownerChooses(key), true, key);
});

test('the voice, the language and the part of the computer are not', () => {
  for (const key of [
    'voice',
    'language',
    'stt_compute_backend',
    'audio_cpp_backend',
    'book_alignment_engine',
    'audio_cpp_model_settings'
  ])
    assert.equal(ownerChooses(key), false, key);
});
