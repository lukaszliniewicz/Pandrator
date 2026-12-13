import type {
  DocumentRecord,
  SubtitleReviewCatalogItem,
  SubtitleReviewColumn,
  WorkflowSnapshot,
  WorkflowStage
} from './api-models';

const STAGE_KEYS: Record<string, string> = {
  transcription: 'transcribe',
  correction: 'correct',
  translation: 'translate',
  tts_optimization: 'optimize_tts'
};

/** The workflow stage key whose selected artifact is a document stage's output. */
export function subtitleWorkflowStageKey(stage: string): string | undefined {
  return STAGE_KEYS[stage];
}

/**
 * A column stays editable when it is the head revision of its document or
 * the selected output for its stage. The catalogue carries every revision
 * number for a document, so the head is its highest revision; selection
 * comes from the workflow stages, with the single selected artifact the
 * host page already knows as a fallback.
 */
export function editableSubtitleColumn(
  column: SubtitleReviewColumn | null | undefined,
  catalogItems: readonly SubtitleReviewCatalogItem[],
  workflowStages: readonly WorkflowStage[],
  selectedArtifactId: string
): boolean {
  if (!column) return false;
  let headRevision = -1;
  let headRevisionId = '';
  for (const item of catalogItems) {
    if (
      item.document_id === column.document_id &&
      item.revision > headRevision
    ) {
      headRevision = item.revision;
      headRevisionId = item.revision_id;
    }
  }
  if (headRevisionId && headRevisionId === column.revision_id) return true;
  if (selectedArtifactId && selectedArtifactId === column.artifact_id)
    return true;
  const stageKey = STAGE_KEYS[column.stage];
  return workflowStages.some(
    (stage) =>
      stage.key === stageKey &&
      stage.selected_artifact_id === column.artifact_id
  );
}

/** Choose written captions by their selected artifact, never by cross-document revision numbers. */
export function selectedDisplayArtifact(
  documents: DocumentRecord[],
  workflow: WorkflowSnapshot
): string {
  const candidates = documents.flatMap((document) =>
    document.revisions
      .filter((revision) => revision.artifact?.state !== 'deleted')
      .map((revision) => ({ document, revision }))
  );
  const artifactIds = new Set(
    candidates.map(({ revision }) => revision.artifact?.id).filter(Boolean)
  );
  for (const key of ['translate', 'correct', 'transcribe']) {
    const stage = workflow.stages.find((item) => item.key === key);
    const selected = stage?.selected_artifact_id ?? stage?.artifact?.id;
    if (selected && artifactIds.has(selected)) return selected;
  }
  const imported = workflow.subtitle_source?.subtitle_artifact_id;
  if (imported && artifactIds.has(imported)) return imported;

  const rank = new Map([
    ['translation', 3],
    ['correction', 2],
    ['transcription', 1]
  ]);
  return (
    candidates
      .filter(
        ({ document, revision }) =>
          rank.has(document.stage) &&
          revision.id === document.active_revision_id &&
          revision.artifact
      )
      .sort(
        (left, right) =>
          (rank.get(right.document.stage) ?? 0) -
            (rank.get(left.document.stage) ?? 0) ||
          right.revision.created_at.localeCompare(left.revision.created_at) ||
          right.revision.id.localeCompare(left.revision.id)
      )[0]?.revision.artifact?.id ?? ''
  );
}
