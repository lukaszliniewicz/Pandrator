// Unit coverage for web/src/lib/tts-service-records.ts: saved speech services
// that share one address (XTTS, VoxCPM and FishS2 use 127.0.0.1:8020 by default).
// Run: node unit-tests/tts-service-records.test.mjs (from web/).
// No ports, no server, no build.
/*global console */
import assert from 'node:assert/strict';
import { Buffer } from 'node:buffer';
import { fileURLToPath, URL } from 'node:url';
import { build } from 'esbuild';

const bundle = await build({
  stdin: {
    contents:
      "export * from './tts-service-records'; export * from './service-changes';",
    resolveDir: fileURLToPath(new URL('../src/lib', import.meta.url)),
    loader: 'ts'
  },
  bundle: true,
  write: false,
  format: 'esm',
  platform: 'browser'
});
const {
  connectionModeRecord,
  discoveredRecordFrom,
  editedRecord,
  profileRecord,
  recordById,
  removeRecord,
  replacedDiscoveryRecord,
  saveRecord,
  changedFields,
  withChanges
} = await import(
  `data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].text).toString('base64')}`
);

const ADDRESS = 'http://127.0.0.1:8020';

function saved(id, extra = {}) {
  return {
    id,
    name: id,
    api_base: ADDRESS,
    kind: 'local',
    connection_mode: 'external',
    secret_ref: `keyring:${id}`,
    credential_configured: true,
    ...extra
  };
}

function service(id, extra = {}) {
  return {
    id,
    name: id,
    api_base: ADDRESS,
    kind: 'local',
    connection_mode: 'external',
    ...extra
  };
}

function sameIds(records, expected) {
  assert.deepEqual(
    records.map((record) => record.id).sort(),
    [...expected].sort()
  );
}

function testLookupIgnoresTheAddress() {
  const records = [saved('voxcpm')];
  assert.equal(recordById(records, 'xtts'), undefined);
  assert.equal(recordById(records, 'voxcpm').id, 'voxcpm');
  assert.equal(recordById(records, undefined), undefined);
}

function testTheFirstSaveKeepsVoiceCloning() {
  const profile = service('experimental', {
    supports_voice_cloning: true,
    voice_reference_text: 'optional'
  });
  const first = profileRecord([], profile);
  assert.equal(first.supports_voice_cloning, true);
  assert.equal(first.voice_reference_text, 'optional');
  // Set up again, it starts from the profile: only where the key is stays.
  const again = profileRecord(
    [
      {
        ...first,
        api_base: 'http://moved.test',
        supports_voice_cloning: false,
        default_model: 'old',
        settings: { speed: 2 },
        secret_ref: 'keyring:experimental'
      }
    ],
    profile
  );
  assert.equal(again.supports_voice_cloning, true);
  assert.equal(again.api_base, ADDRESS);
  assert.equal(again.default_model, undefined);
  assert.deepEqual(again.settings, {});
  assert.equal(again.secret_ref, 'keyring:experimental');
  const found = discoveredRecordFrom(
    [],
    service('found', { supports_voice_cloning: true })
  );
  assert.equal(found.supports_voice_cloning, true);
}

function testAnEditedServiceSendsNoCopyOfTheCatalogue() {
  const shown = service('openai', {
    kind: 'commercial',
    model_catalog: [{ id: 'gpt-4o-mini-tts' }],
    voice_metadata: { alloy: {} },
    pricing: { 'gpt-4o-mini-tts': {} },
    manager_available: false
  });
  const first = editedRecord([], shown, { api_key: 'k' });
  assert.deepEqual(Object.keys(first).sort(), [
    'adapter',
    'api_base',
    'api_key',
    'connection_mode',
    'id',
    'kind',
    'name',
    'provider'
  ]);
  const kept = saved('openai', { settings: { speed: 1.1 } });
  assert.deepEqual(editedRecord([kept], shown, { default_model: 'tts-1' }), {
    ...kept,
    default_model: 'tts-1'
  });
}

function testOnlyWhatWasChangedGoesIntoWhatIsSavedNow() {
  const opened = saved('xtts', { settings: { top_p: 0.8, temperature: 0.7 } });
  const edited = {
    ...opened,
    default_model: 'v2',
    settings: { top_p: 0.8, temperature: 0.9 }
  };
  const changes = changedFields(opened, edited);
  assert.deepEqual(changes, {
    default_model: 'v2',
    settings: { temperature: 0.9 }
  });
  assert.deepEqual(changedFields(opened, { ...opened }), {});
  // Meanwhile somebody else has moved the server and set another value.
  const now = saved('xtts', {
    api_base: 'http://127.0.0.1:9000',
    settings: { top_p: 0.5, temperature: 0.7 }
  });
  assert.deepEqual(withChanges(now, changes), {
    ...now,
    default_model: 'v2',
    settings: { top_p: 0.5, temperature: 0.9 }
  });
  // The first settings that are saved are complete.
  const first = editedRecord([saved('xtts')], opened, changes);
  assert.deepEqual(first.settings, { top_p: 0.8, temperature: 0.9 });
}

function testSavingOneServiceKeepsTheOtherAndItsKey() {
  const voxcpm = saved('voxcpm');
  const records = saveRecord(
    [voxcpm],
    saved('xtts', { secret_ref: 'keyring:xtts' })
  );
  sameIds(records, ['voxcpm', 'xtts']);
  assert.deepEqual(recordById(records, 'voxcpm'), voxcpm);
}

function testSavingAgainReplacesOnlyTheSameId() {
  const records = saveRecord(
    [saved('voxcpm'), saved('xtts')],
    saved('xtts', { default_model: 'xtts-v2' })
  );
  sameIds(records, ['voxcpm', 'xtts']);
  assert.equal(recordById(records, 'xtts').default_model, 'xtts-v2');
  assert.equal(recordById(records, 'voxcpm').secret_ref, 'keyring:voxcpm');
}

function testUsingAProfileAtAKnownAddressAddsItsOwnRecord() {
  const records = [saved('voxcpm')];
  const profile = service('xtts2_api', { name: 'XTTS 2 API' });
  const next = saveRecord(records, profileRecord(records, profile));
  sameIds(next, ['voxcpm', 'xtts2_api']);
  assert.equal(recordById(next, 'xtts2_api').api_base, ADDRESS);
  assert.equal(recordById(next, 'voxcpm').secret_ref, 'keyring:voxcpm');
}

function testUsingAProfileNeverTakesAnotherServicesId() {
  const records = [saved('voxcpm')];
  const next = saveRecord(records, profileRecord(records, service('xtts')));
  sameIds(next, ['voxcpm', 'xtts']);
  assert.equal(recordById(next, 'voxcpm').secret_ref, 'keyring:voxcpm');
}

function testSwitchingToManagedLocalKeepsTheOtherRecord() {
  const records = [saved('voxcpm')];
  const managed = service('xtts', { managed_service_id: 'xtts-managed' });
  const record = connectionModeRecord(records, managed, 'managed_local');
  assert.equal(record.id, 'xtts');
  assert.equal(record.connection_mode, 'managed_local');
  assert.equal(record.managed_service_id, 'xtts-managed');
  const next = saveRecord(records, record);
  sameIds(next, ['voxcpm', 'xtts']);
  assert.equal(recordById(next, 'voxcpm').connection_mode, 'external');
  assert.equal(recordById(next, 'voxcpm').secret_ref, 'keyring:voxcpm');
}

function testSwitchingOneSavedServiceLeavesTheOtherAlone() {
  const records = [saved('voxcpm'), saved('xtts')];
  const record = connectionModeRecord(
    records,
    service('voxcpm'),
    'managed_local'
  );
  const next = saveRecord(records, record);
  sameIds(next, ['voxcpm', 'xtts']);
  assert.equal(recordById(next, 'voxcpm').connection_mode, 'managed_local');
  assert.deepEqual(recordById(next, 'xtts'), recordById(records, 'xtts'));
}

function testDiscoveredEndpointReplacesOnlyItsOwnRecord() {
  const records = [saved('voxcpm'), saved('xtts')];
  const discovered = {
    success: true,
    id: 'voxcpm',
    name: 'VoxCPM',
    api_base: ADDRESS
  };
  assert.equal(replacedDiscoveryRecord(records, discovered).id, 'voxcpm');
  const next = saveRecord(records, discoveredRecordFrom(records, discovered));
  sameIds(next, ['voxcpm', 'xtts']);
  assert.equal(recordById(next, 'voxcpm').secret_ref, 'keyring:voxcpm');
}

function testDiscoveredEndpointWithoutIdTakesItsNameNotAnotherAddressesRecord() {
  const records = [saved('voxcpm'), saved('xtts')];
  const discovered = { success: true, name: 'Kokoro', api_base: ADDRESS };
  assert.equal(replacedDiscoveryRecord(records, discovered), undefined);
  const next = saveRecord(records, discoveredRecordFrom(records, discovered));
  sameIds(next, ['voxcpm', 'xtts', 'kokoro']);
}

function testAServerAtAnotherAddressIsItsOwnService() {
  const records = [saved('voxcpm'), saved('xtts', { name: 'XTTS' })];
  const discovered = {
    success: true,
    name: 'XTTS',
    api_base: 'http://127.0.0.1:9000/'
  };
  assert.equal(replacedDiscoveryRecord(records, discovered), undefined);
  const next = saveRecord(records, discoveredRecordFrom(records, discovered));
  const own = 'xtts_127_0_0_1_9000';
  sameIds(next, ['voxcpm', 'xtts', own]);
  assert.deepEqual(recordById(next, 'xtts'), records[1]);
  const added = recordById(next, own);
  assert.equal(added.name, 'XTTS (127.0.0.1:9000)');
  assert.equal(added.secret_ref, undefined);

  // Found again, either server is the one that was saved.
  assert.equal(replacedDiscoveryRecord(next, discovered).id, own);
  const again = saveRecord(next, discoveredRecordFrom(next, discovered));
  sameIds(again, ['voxcpm', 'xtts', own]);
  assert.equal(recordById(again, own).name, 'XTTS (127.0.0.1:9000)');
  const first = { ...discovered, api_base: `${ADDRESS}/` };
  assert.equal(replacedDiscoveryRecord(next, first).id, 'xtts');
}

function testRemoveTakesOnlyTheNamedService() {
  const records = [saved('voxcpm'), saved('xtts'), saved('fishs2')];
  const next = removeRecord(records, 'xtts');
  sameIds(next, ['voxcpm', 'fishs2']);
  assert.deepEqual(recordById(next, 'voxcpm'), recordById(records, 'voxcpm'));
  assert.deepEqual(recordById(next, 'fishs2'), recordById(records, 'fishs2'));
}

function testOneAddressThroughEveryOperation() {
  let records = [];
  records = saveRecord(records, saved('voxcpm'));
  records = saveRecord(records, saved('xtts'));
  sameIds(records, ['voxcpm', 'xtts']);

  records = saveRecord(records, profileRecord(records, service('xtts2_api')));
  sameIds(records, ['voxcpm', 'xtts', 'xtts2_api']);

  const managed = service('xtts', { managed_service_id: 'xtts-managed' });
  records = saveRecord(
    records,
    connectionModeRecord(records, managed, 'managed_local')
  );
  sameIds(records, ['voxcpm', 'xtts', 'xtts2_api']);
  assert.equal(recordById(records, 'xtts').connection_mode, 'managed_local');

  const discovered = { success: true, name: 'Kokoro', api_base: ADDRESS };
  records = saveRecord(records, discoveredRecordFrom(records, discovered));
  sameIds(records, ['voxcpm', 'xtts', 'xtts2_api', 'kokoro']);

  records = removeRecord(records, 'xtts');
  sameIds(records, ['voxcpm', 'xtts2_api', 'kokoro']);
  assert.equal(recordById(records, 'voxcpm').secret_ref, 'keyring:voxcpm');
}

// The catalogue answers with "example-tts" for a record saved as "example_tts".
function testOneServiceHoweverItsIdIsWritten() {
  const records = [saved('example_tts'), saved('other')];
  const listed = service('example-tts');
  assert.equal(recordById(records, listed.id).id, 'example_tts');
  const again = saveRecord(records, profileRecord(records, listed));
  sameIds(again, ['example_tts', 'other']);
  assert.equal(
    recordById(again, 'example-tts').secret_ref,
    'keyring:example_tts'
  );
  sameIds(saveRecord(records, listed), ['example-tts', 'other']);
  sameIds(removeRecord(records, listed.id), ['other']);
}

// Two services by the server's rule, although the catalogue calls both "studio-voice".
function testIdsThatOnlyResembleEachOtherStayApart() {
  const records = [
    saved('studio.voice'),
    saved('studio_voice', { api_base: 'http://127.0.0.1:9000' })
  ];
  assert.equal(recordById(records, 'studio.voice').id, 'studio.voice');
  assert.equal(recordById(records, 'studio-voice').id, 'studio_voice');
  sameIds(removeRecord(records, 'studio-voice'), ['studio.voice']);
  sameIds(saveRecord(records, saved('studio_voice')), [
    'studio.voice',
    'studio_voice'
  ]);
  sameIds(removeRecord([saved('studio.voice')], 'studio-voice'), []);
  // One service for the server, so both go together.
  sameIds(
    removeRecord(
      [saved('studio_voice'), saved('Studio-Voice')],
      'studio-voice'
    ),
    []
  );
}

function testServersThatDifferOnlyInTheirSchemeAreFoundAgain() {
  let records = [saved('xtts')];
  for (const api_base of [
    'http://tts.example',
    'https://tts.example',
    'http://tts.example/new'
  ]) {
    const discovered = { success: true, name: 'XTTS', api_base };
    assert.equal(replacedDiscoveryRecord(records, discovered), undefined);
    records = saveRecord(records, discoveredRecordFrom(records, discovered));
    assert.equal(
      replacedDiscoveryRecord(records, discovered).api_base,
      api_base
    );
  }
  assert.equal(records.length, 4);
}

const tests = [
  testIdsThatOnlyResembleEachOtherStayApart,
  testServersThatDifferOnlyInTheirSchemeAreFoundAgain,
  testOneServiceHoweverItsIdIsWritten,
  testLookupIgnoresTheAddress,
  testTheFirstSaveKeepsVoiceCloning,
  testAnEditedServiceSendsNoCopyOfTheCatalogue,
  testOnlyWhatWasChangedGoesIntoWhatIsSavedNow,
  testSavingOneServiceKeepsTheOtherAndItsKey,
  testSavingAgainReplacesOnlyTheSameId,
  testUsingAProfileAtAKnownAddressAddsItsOwnRecord,
  testUsingAProfileNeverTakesAnotherServicesId,
  testSwitchingToManagedLocalKeepsTheOtherRecord,
  testSwitchingOneSavedServiceLeavesTheOtherAlone,
  testDiscoveredEndpointReplacesOnlyItsOwnRecord,
  testDiscoveredEndpointWithoutIdTakesItsNameNotAnotherAddressesRecord,
  testAServerAtAnotherAddressIsItsOwnService,
  testRemoveTakesOnlyTheNamedService,
  testOneAddressThroughEveryOperation
];

for (const test of tests) {
  test();
  console.log(`ok - ${test.name}`);
}
