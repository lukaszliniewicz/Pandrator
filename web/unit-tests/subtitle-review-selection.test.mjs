import assert from 'node:assert/strict';
import { Buffer } from 'node:buffer';
import { test } from 'node:test';
import { build } from 'esbuild';

const bundle = await build({
  entryPoints: ['src/lib/subtitle-review-selection.ts'],
  bundle: true,
  write: false,
  format: 'esm',
  platform: 'node'
});
const {
  selectedDisplayArtifact,
  editableSubtitleColumn,
  subtitleWorkflowStageKey,
  carryActiveRevisionIds,
  withSelection
} = await import(
  `data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].text).toString('base64')}`
);

function document(stage, name, createdAt) {
  return {
    id: `document-${name}`,
    stage,
    active_revision_id: `revision-${name}`,
    revisions: [
      {
        id: `revision-${name}`,
        revision_number: 1,
        created_at: createdAt,
        artifact: { id: name, state: 'current' }
      }
    ]
  };
}
const documents = [
  document('translation', 'older', '2026-10-12T10:00:00Z'),
  document('translation', 'newer', '2026-10-13T10:00:00Z'),
  document('tts_optimization', 'speech', '2026-10-13T11:00:00Z')
];

test('selected artifact wins across documents with equal revision numbers, including an older deliberate selection', () => {
  for (const selected of ['older', 'newer']) {
    assert.equal(
      selectedDisplayArtifact(documents, {
        stages: [{ key: 'translate', selected_artifact_id: selected }]
      }),
      selected
    );
  }
});

test('fallback uses an active written revision and excludes speech optimization and inactive revisions', () => {
  const inactive = document('translation', 'inactive', '2026-10-13T12:00:00Z');
  inactive.active_revision_id = 'another-revision';
  assert.equal(
    selectedDisplayArtifact([...documents, inactive], { stages: [] }),
    'newer'
  );
});

test('imported captions stand for their newest saved version', () => {
  const imported = document('transcription', 'saved', '2026-10-14T10:00:00Z');
  imported.revisions.push({
    id: 'revision-imported',
    revision_number: 0,
    created_at: '2026-10-13T10:00:00Z',
    artifact: { id: 'imported', state: 'stale' }
  });
  const workflow = {
    stages: [{ key: 'translate' }],
    subtitle_source: { subtitle_artifact_id: 'imported' }
  };
  assert.equal(selectedDisplayArtifact([imported], workflow), 'saved');
  imported.revisions[0].artifact.state = 'deleted';
  assert.equal(selectedDisplayArtifact([imported], workflow), 'imported');
});

const catalogItems = [
  {
    artifact_id: 'v2',
    document_id: 'doc',
    revision_id: 'rev2',
    revision: 2,
    stage: 'translation'
  },
  {
    artifact_id: 'v1',
    document_id: 'doc',
    revision_id: 'rev1',
    revision: 1,
    stage: 'translation'
  },
  {
    artifact_id: 'other-v1',
    document_id: 'doc-other',
    revision_id: 'rev-other1',
    revision: 1,
    stage: 'translation'
  },
  {
    artifact_id: 'c2',
    document_id: 'doc-c',
    revision_id: 'crev2',
    revision: 2,
    stage: 'correction'
  },
  {
    artifact_id: 'c1',
    document_id: 'doc-c',
    revision_id: 'crev1',
    revision: 1,
    stage: 'correction'
  }
];
const column = (
  artifact_id,
  revision_id,
  revision,
  document_id = 'doc',
  stage = 'translation'
) => ({
  artifact_id,
  revision_id,
  revision,
  document_id,
  stage
});

test('the head revision of a document stays editable, including a separate document revision 1', () => {
  assert.equal(
    editableSubtitleColumn(column('v2', 'rev2', 2), catalogItems, [], ''),
    true
  );
  assert.equal(
    editableSubtitleColumn(
      column('other-v1', 'rev-other1', 1, 'doc-other'),
      catalogItems,
      [],
      ''
    ),
    true
  );
});

test('a deliberately selected older revision stays editable and an unselected earlier one does not', () => {
  const selectedOlder = column('v1', 'rev1', 1);
  const stagesSelectedOlder = [
    { key: 'translate', selected_artifact_id: 'v1' }
  ];
  const stagesSelectedHead = [{ key: 'translate', selected_artifact_id: 'v2' }];
  assert.equal(
    editableSubtitleColumn(
      selectedOlder,
      catalogItems,
      stagesSelectedOlder,
      ''
    ),
    true
  );
  assert.equal(
    editableSubtitleColumn(selectedOlder, catalogItems, stagesSelectedHead, ''),
    false
  );
  assert.equal(
    editableSubtitleColumn(selectedOlder, catalogItems, [], 'v1'),
    true
  );
});

test('a selection for another stage does not make this stage column editable', () => {
  const correctionOlder = column('c1', 'crev1', 1, 'doc-c', 'correction');
  const stages = [
    { key: 'translate', selected_artifact_id: 'c1' },
    { key: 'correct', selected_artifact_id: 'c2' }
  ];
  assert.equal(
    editableSubtitleColumn(correctionOlder, catalogItems, stages, ''),
    false
  );
  assert.equal(subtitleWorkflowStageKey('correction'), 'correct');
  assert.equal(subtitleWorkflowStageKey('translation'), 'translate');
  assert.equal(subtitleWorkflowStageKey('tts_optimization'), 'optimize_tts');
  assert.equal(subtitleWorkflowStageKey('transcription'), 'transcribe');
});

test('the document active revision, when named, decides the head over the catalogue maximum', () => {
  const columnAtHead = {
    ...column('v2', 'rev2', 2),
    active_revision_id: 'rev2'
  };
  const columnBelowDeletedHead = {
    ...column('v2', 'rev2', 2),
    active_revision_id: 'rev3'
  };
  assert.equal(
    editableSubtitleColumn(columnAtHead, catalogItems, [], ''),
    true
  );
  assert.equal(
    editableSubtitleColumn(columnBelowDeletedHead, catalogItems, [], ''),
    false
  );
  const stagesSelected = [{ key: 'translate', selected_artifact_id: 'v2' }];
  assert.equal(
    editableSubtitleColumn(
      columnBelowDeletedHead,
      catalogItems,
      stagesSelected,
      ''
    ),
    true
  );
});

test('a known workflow stage selection takes precedence over the host selected prop', () => {
  const older = column('v1', 'rev1', 1);
  const stages = [{ key: 'translate', selected_artifact_id: 'v2' }];
  assert.equal(
    editableSubtitleColumn(older, catalogItems, stages, 'v1'),
    false
  );
  assert.equal(editableSubtitleColumn(older, catalogItems, [], 'v1'), true);
});

test('restored snapshots keep the newest known active revision for their document', () => {
  const restored = [
    { ...column('v2', 'rev2', 2), active_revision_id: 'rev2' },
    { ...column('v1', 'rev1', 1), active_revision_id: 'rev2' }
  ];
  const known = [
    { ...column('v2', 'rev2', 2), active_revision_id: 'rev3' },
    { ...column('v1', 'rev1', 1), active_revision_id: 'rev3' }
  ];
  carryActiveRevisionIds(restored, known);
  assert.deepEqual(
    restored.map((item) => item.active_revision_id),
    ['rev3', 'rev3']
  );
  const untouched = [
    { ...column('v2', 'rev2', 2), active_revision_id: 'rev2' }
  ];
  carryActiveRevisionIds(untouched, [{ ...column('v2', 'rev2', 2) }]);
  assert.deepEqual(
    untouched.map((item) => item.active_revision_id),
    ['rev2']
  );
});

test('deleted selected artifacts are excluded and an adopted subtitle source can be used', () => {
  const deleted = document('translation', 'deleted', '2026-10-13T12:00:00Z');
  deleted.revisions[0].artifact.state = 'deleted';
  assert.equal(
    selectedDisplayArtifact([...documents, deleted], {
      stages: [{ key: 'translate', selected_artifact_id: 'deleted' }]
    }),
    'newer'
  );
  assert.equal(
    selectedDisplayArtifact([document('transcription', 'imported', '')], {
      stages: [],
      subtitle_source: { subtitle_artifact_id: 'imported' }
    }),
    'imported'
  );
});

test('a saved choice moves the stages it was made from and clears those made from another one', () => {
  const stage = (key, selected_artifact_id) => ({
    key,
    selected_artifact_id,
    selection_revision: 1,
    artifact: selected_artifact_id ? { id: selected_artifact_id } : null,
    artifacts: ['text-1', 'text-2', 'translation-1', 'translation-2'].map(
      (id) => ({ id })
    )
  });
  const stages = [
    stage('transcribe', 'text-2'),
    stage('translate', 'translation-2'),
    stage('generate_audio', 'speech-2'),
    stage('export', null)
  ];
  const chosen = withSelection(stages, {
    stage_key: 'translate',
    artifact_id: 'translation-1',
    revision: 2,
    restored: { translate: 'translation-1', transcribe: 'text-1' },
    cleared: ['generate_audio']
  });
  assert.deepEqual(
    chosen.map((item) => [item.selected_artifact_id, item.selection_revision]),
    [
      ['text-1', 2],
      ['translation-1', 2],
      [null, 2],
      [null, 1]
    ]
  );
  // The preview opens what is chosen, or nothing until the list is read again.
  assert.deepEqual(
    chosen.map((item) => item.artifact?.id ?? null),
    ['text-1', 'translation-1', null, null]
  );
});
