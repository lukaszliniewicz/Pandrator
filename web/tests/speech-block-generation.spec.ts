import { expect, test } from '@playwright/test';
import {
  SPEECH_BLOCK_GENERATION_DEFAULTS,
  SPEECH_BLOCK_REGROUP_CONTROLS,
  coerceSpeechBlockGenerationValues,
  isSpeechBlockGenerationMode
} from '../src/lib/speech-block-generation';

test('speech-block generation defaults match the approved contract', () => {
  expect(SPEECH_BLOCK_GENERATION_DEFAULTS).toEqual({
    speech_block_generation_mode: 'passage',
    speech_block_regroup_enabled: false,
    speech_block_regroup_max_mismatch_ms: 500,
    speech_block_regroup_max_mismatch_percent: 15,
    speech_block_regroup_max_gap_ms: 300,
    speech_block_regroup_max_passages: 3,
    speech_block_regroup_max_boundary_shift_ms: 500
  });
});

test('speech-block generation mode accepts only passage or legacy', () => {
  expect(isSpeechBlockGenerationMode('passage')).toBe(true);
  expect(isSpeechBlockGenerationMode('legacy')).toBe(true);
  expect(isSpeechBlockGenerationMode('auto')).toBe(false);
  expect(isSpeechBlockGenerationMode('')).toBe(false);
  expect(isSpeechBlockGenerationMode(undefined)).toBe(false);
});

test('speech-block generation coercion preserves saved values without silent rewrites', () => {
  expect(coerceSpeechBlockGenerationValues(null)).toEqual(
    SPEECH_BLOCK_GENERATION_DEFAULTS
  );
  expect(coerceSpeechBlockGenerationValues(undefined)).toEqual(
    SPEECH_BLOCK_GENERATION_DEFAULTS
  );
  // Unknown mode falls back to passage; explicit legacy is preserved.
  expect(
    coerceSpeechBlockGenerationValues({ speech_block_generation_mode: 'auto' })
      .speech_block_generation_mode
  ).toBe('passage');
  expect(
    coerceSpeechBlockGenerationValues({
      speech_block_generation_mode: 'legacy'
    }).speech_block_generation_mode
  ).toBe('legacy');
  // Booleans never become numeric thresholds; numeric strings coerce.
  expect(
    coerceSpeechBlockGenerationValues({
      speech_block_regroup_enabled: true,
      speech_block_regroup_max_mismatch_ms: true,
      speech_block_regroup_max_mismatch_percent: '20'
    })
  ).toEqual({
    ...SPEECH_BLOCK_GENERATION_DEFAULTS,
    speech_block_regroup_enabled: true,
    speech_block_regroup_max_mismatch_percent: 20
  });
  expect(
    coerceSpeechBlockGenerationValues({
      speech_block_regroup_max_passages: 2.5
    }).speech_block_regroup_max_passages
  ).toBe(SPEECH_BLOCK_GENERATION_DEFAULTS.speech_block_regroup_max_passages);
});

