// Unit coverage for web/src/lib/voice-defaults.ts: which models a voice can be
// used with by default, and what saving that leaves alone.
// Run: node unit-tests/voice-defaults.test.mjs (from web/).
import assert from 'node:assert/strict';
import { Buffer } from 'node:buffer';
import { fileURLToPath } from 'node:url';
import { test } from 'node:test';
import { build } from 'esbuild';

const bundle = await build({
  entryPoints: [
    fileURLToPath(new URL('../src/lib/voice-defaults.ts', import.meta.url))
  ],
  bundle: true,
  write: false,
  format: 'esm',
  platform: 'browser'
});
const {
  defaultTargets,
  isDefaultVoice,
  ownLanguage,
  withDefaultVoice,
  withSavedDefaultVoice
} = await import(
  `data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].text).toString('base64')}`
);

const SERVICES = [
  { id: 'audio-cpp', name: 'audio.cpp', connection_mode: 'managed_local' },
  { id: 'xtts', name: 'XTTS', connection_mode: 'external' }
];
const binding = (service_id, model, extra = {}) => ({
  service_id,
  model,
  status: 'unknown',
  ready: false,
  prepared: true,
  voice: `${service_id}-anna`,
  supported_languages: [],
  ...extra
});
const voice = (compatibility, language = 'de') => ({
  id: 'anna',
  language,
  profile: { languages: [] },
  compatibility
});

test('a voice is used by every prepared model that speaks its language', () => {
  const anna = voice([
    binding('audio_cpp', 'clone'),
    binding('audio_cpp', 'english', { supported_languages: ['en'] }),
    binding('audio_cpp', 'german', { supported_languages: ['en', 'de-DE'] }),
    binding('audio_cpp', 'unprepared', { prepared: false }),
    binding('xtts', 'xtts_v2', { voice: null }),
    binding('elsewhere', 'gone')
  ]);
  assert.equal(ownLanguage(anna), 'de');
  assert.deepEqual(
    defaultTargets(anna, SERVICES).map(({ model }) => model),
    ['clone', 'german']
  );
  assert.deepEqual(
    defaultTargets(voice([binding('xtts', 'a')], ''), SERVICES),
    []
  );
});

test('using a voice by default, and stopping, leaves every other default alone', () => {
  const targets = defaultTargets(
    voice([binding('audio_cpp', 'clone'), binding('xtts', 'xtts_v2')]),
    SERVICES
  );
  const records = [
    {
      id: 'audio_cpp',
      name: 'audio.cpp',
      secret_ref: 'kept',
      default_voices_by_language: {
        clone: { DE: 'Bernd', fr: 'Claire' },
        preset: { de: 'Mia' }
      }
    }
  ];
  const before = structuredClone(records);
  const used = withDefaultVoice(records, targets, 'de', true);
  assert.deepEqual(records, before);
  const saved = (id, list) => list.find((record) => record.id === id);
  assert.equal(saved('audio_cpp', used).secret_ref, 'kept');
  assert.deepEqual(saved('audio_cpp', used).default_voices_by_language, {
    clone: { fr: 'Claire', de: 'audio_cpp-anna' },
    preset: { de: 'Mia' }
  });
  // A service that nobody had set up keeps the way it is reached.
  assert.equal(saved('xtts', used).connection_mode, 'external');
  assert.equal(isDefaultVoice(used, targets, 'de'), true);
  assert.equal(isDefaultVoice(records, targets, 'de'), false);
  assert.equal(isDefaultVoice(used, [], 'de'), false);

  const stopped = withDefaultVoice(used, targets, 'de', false);
  assert.deepEqual(saved('audio_cpp', stopped).default_voices_by_language, {
    clone: { fr: 'Claire' },
    preset: { de: 'Mia' }
  });
  assert.deepEqual(saved('xtts', stopped).default_voices_by_language, {});
  // Another voice that took its place stays, and nothing is set up to stop.
  assert.deepEqual(
    saved('audio_cpp', withDefaultVoice(records, targets, 'de', false))
      .default_voices_by_language,
    records[0].default_voices_by_language
  );
  assert.deepEqual(withDefaultVoice([], targets, 'de', false), []);
});

test('a default in the older records is changed with the others', () => {
  const service = { id: 'audio-cpp', name: 'audio.cpp' };
  const targets = [{ service, model: 'clone', voice: 'anna' }];
  const value = {
    service_configs: [
      {
        name: 'audio.cpp',
        api_base: 'kept',
        default_voices_by_language: { clone: { de: 'old', en: 'eve' } }
      },
      // Of another service: only the name of the chosen one is the same.
      { id: 'audio_cpp_2', default_voices_by_language: { clone: { de: 'x' } } }
    ]
  };
  const saved = withSavedDefaultVoice(value, targets, 'de', true);
  assert.deepEqual(saved.service_configs[0], {
    name: 'audio.cpp',
    api_base: 'kept',
    default_voices_by_language: { clone: { de: 'anna', en: 'eve' } }
  });
  assert.equal(saved.service_configs[1], value.service_configs[1]);
  const named = [
    { ...targets[0], service: { id: 'own', name: 'audio_cpp_2' } }
  ];
  assert.equal(
    withSavedDefaultVoice(value, named, 'de', true).service_configs[1],
    value.service_configs[1]
  );
});
