import type {
  DocumentRecord,
  StageSelectionReceipt,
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
 * the selected output for its stage. The column names its document's active
 * revision when the payload carries it; otherwise the head is the highest
 * catalogue revision for the document. A known workflow stage selection
 * outranks the host page's single selected artifact, used only when the
 * workflow names no stage for this column.
 */
export function editableSubtitleColumn(
  column: SubtitleReviewColumn | null | undefined,
  catalogItems: readonly SubtitleReviewCatalogItem[],
  workflowStages: readonly WorkflowStage[],
  selectedArtifactId: string
): boolean {
  if (!column) return false;
  if (column.active_revision_id !== undefined) {
    if (column.active_revision_id === column.revision_id) return true;
  } else {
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
  }
  const stageKey = STAGE_KEYS[column.stage];
  const stage = workflowStages.find((item) => item.key === stageKey);
  if (stage) return stage.selected_artifact_id === column.artifact_id;
  return Boolean(
    selectedArtifactId && selectedArtifactId === column.artifact_id
  );
}

/** The stages with a choice that the server has saved, until they are read again. */
export function withSelection(
  stages: readonly WorkflowStage[],
  receipt: StageSelectionReceipt
): WorkflowStage[] {
  const cleared = Array.isArray(receipt.cleared) ? receipt.cleared : [];
  // What is not in the list that was read cannot be shown until it is read again.
  const choose = (
    stage: WorkflowStage,
    id: string | null,
    revision: number
  ) => ({
    ...stage,
    artifact:
      [stage.artifact, ...(stage.artifacts ?? [])].find(
        (item) => item && item.id === id
      ) ?? null,
    selected_artifact_id: id,
    selection_revision: revision
  });
  return stages.map((stage) => {
    if (stage.key === receipt.stage_key)
      return choose(stage, receipt.artifact_id, receipt.revision);
    const restored = receipt.restored?.[stage.key];
    const next = restored ?? (cleared.includes(stage.key) ? null : undefined);
    if (next === undefined || next === (stage.selected_artifact_id ?? null))
      return stage;
    // The server counts a choice that changed along with this one, too.
    return choose(stage, next, (stage.selection_revision ?? 0) + 1);
  });
}

/**
 * Copy the newest known active revision identity onto restored columns.
 * Undo snapshots and remembered drafts carry the head identity from when
 * they were taken, which a later refresh may have superseded.
 */
export function carryActiveRevisionIds(
  columns: SubtitleReviewColumn[],
  known: readonly SubtitleReviewColumn[]
): void {
  const activeByDocument = new Map<string, string | null>();
  for (const column of known) {
    if (column.active_revision_id !== undefined) {
      activeByDocument.set(column.document_id, column.active_revision_id);
    }
  }
  for (const column of columns) {
    const active = activeByDocument.get(column.document_id);
    if (active !== undefined) column.active_revision_id = active;
  }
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
  if (imported && artifactIds.has(imported)) {
    // A saved review is a newer version of the captions that were imported.
    const versions = documents.find((document) =>
      document.revisions.some((revision) => revision.artifact?.id === imported)
    )?.revisions;
    return (
      versions?.find((revision) => revision.artifact?.state === 'current')
        ?.artifact?.id ?? imported
    );
  }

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
