<script lang="ts">
  import { projectLinkUrl } from './project-link-context';
  import {
    captionProblemText,
    findCaptionProblems,
    joinLines
  } from './caption-limits';
  import ChoiceDialog from './ChoiceDialog.svelte';
  import {
    joinedText,
    offsetInRow,
    originIds,
    splitPlaces,
    type SplitPlace
  } from './subtitle-rows';
  import { errorMessage } from './errors';
  import { followPreparation } from './job-following';
  import {
    ChevronLeft,
    ChevronRight,
    CircleHelp,
    Clock3,
    Columns3,
    Filter,
    Gauge,
    LoaderCircle,
    Merge,
    Play,
    Pause,
    Plus,
    RefreshCw,
    Save,
    Scissors,
    Trash2,
    Undo2,
    X
  } from '@lucide/svelte';
  import { ApiError, createId } from './api';
  import { appState } from './app-state.svelte';
  import { artifactApi, jobApi, sessionApi } from './domain-api';
  import type {
    SubtitleComparisonRow as Row,
    SubtitleReviewCatalog as Catalog,
    SubtitleReviewCatalogItem as CatalogItem,
    SubtitleReviewColumn as ReviewColumn,
    SubtitleReviewPayload as Payload,
    SubtitleAttribution,
    SubtitleEvidenceCandidate,
    SubtitleEvidenceRecord,
    SubtitleSegment as Segment,
    SubtitleSplitInspection,
    SpokenPassage,
    WorkflowStage
  } from './api-models';
  import {
    carryActiveRevisionIds,
    editableSubtitleColumn,
    subtitleWorkflowStageKey,
    withSelection
  } from './subtitle-review-selection';
  import { onDestroy, onMount, tick, untrack } from 'svelte';
  import { beforeNavigate, goto } from '$app/navigation';
  import {
    cloneReview,
    forgetReviewDraft,
    holdReviewDraft,
    readReviewDraft,
    reviewContent,
    reviewDraftKey,
    sameReviewSource,
    settleReviewDraft,
    type ReviewDraft
  } from './subtitle-review-drafts';
  import { SubtitleReviewEdits } from './subtitle-review-edits.svelte';
  import {
    editedRecords,
    isPutBack,
    matchingRecord,
    mergeChanges,
    putBack,
    recordKey,
    recordProblem,
    reviewChanges,
    savedRecords,
    untouched,
    type ReviewChange
  } from './subtitle-review-changes';
  import { openingColumns, rememberColumns } from './subtitle-review-columns';
  import GuidedTour from './GuidedTour.svelte';
  import AudioPlayer from './AudioPlayer.svelte';
  import SubtitleOwnChanges from './SubtitleOwnChanges.svelte';
  import SubtitleEvidencePanel from './SubtitleEvidencePanel.svelte';
  import TextDiff from './TextDiff.svelte';
  import SearchReplaceBar from './SearchReplaceBar.svelte';
  import { editMatch, showMatch } from './search-highlight';
  import type { TextReplacement, TextSearchMatch } from './search-replace';
  import { createSubtitleReviewIndex } from './subtitle-review-index';
  import { findCueTimingOverlaps } from './subtitle-timing';
  import ReviewWorkspace from './ReviewWorkspace.svelte';
  import UnsavedChangesDialog from './UnsavedChangesDialog.svelte';

  const PAGE_SIZE = 50;

  let {
    sessionId,
    primaryArtifactId,
    selectedArtifactId = '',
    onclose,
    onsaved
  }: {
    sessionId: string;
    primaryArtifactId: string;
    selectedArtifactId?: string;
    onclose: () => void;
    onsaved: () => void | Promise<void>;
  } = $props();
  const edits = new SubtitleReviewEdits();
  const payload = $derived(edits.payload);
  let catalog = $state<Catalog | null>(null);
  let workflowStages = $state<WorkflowStage[]>([]);
  let usingVersion = $state(false);
  let selectionReloadPending = $state(false);
  let error = $state('');
  let loading = $state(true);
  let changedOnly = $state(false);
  let needsReviewOnly = $state(false);
  let timingOnly = $state(false);
  /** Too fast to read, too long or too short. */
  let problemsOnly = $state(false);
  let diffView = $state(false);
  let reviewPrimaryArtifactId = $state('');
  let editArtifactId = $state('');
  let comparisonChoice = $state('');
  let comparisonLoading = $state(false);
  let saving = $state(false);
  let pristinePayload = $state<Payload | null>(null);
  let pendingLeave = $state<(() => void) | null>(null);
  /** Own changes to an earlier version, until they are in this one. */
  let aside = $state.raw<ReviewChange[]>([]);
  let conflict = $state(false);
  let checking = $state(false);
  let justSaved = $state(false);
  let permitNavigation = false;
  let pendingSave: { signature: string; key: string } | undefined;
  let pendingLayout: { signature: string; key: string } | undefined;
  let lastEditorField: HTMLInputElement | HTMLTextAreaElement | null = null;
  let heldDraftKey = '';
  let heldDraft: (() => ReviewDraft) | undefined;
  const dirty = $derived(edits.dirty);
  const draftKey = $derived(
    reviewDraftKey(sessionId, reviewPrimaryArtifactId || primaryArtifactId)
  );

  function checkpoint() {
    if (loading || saving) return;
    edits.checkpoint();
  }

  function enterField(event: Event) {
    const field = event.currentTarget;
    if (
      field instanceof HTMLInputElement ||
      field instanceof HTMLTextAreaElement
    )
      lastEditorField = field;
    if (!loading && !saving) edits.enterField();
  }

  function undo() {
    error = '';
    conflict = false;
    if (saving || !edits.undo()) return;
    splitSegment = null;
  }

  function openEvidence(item: Segment) {
    if (!item.id) return;
    const key = `${editArtifactId}:${item.id}`;
    if (!(key in evidenceReasons))
      evidenceReasons[key] =
        item.review_note ||
        'The cue is semantically inconsistent with the surrounding utterance.';
    evidencePanelSegmentId = item.id;
    toolsOpen = true;
  }
  function requestLeave(action = onclose) {
    if (saving) return;
    if (dirty) pendingLeave = action;
    else action();
  }

  function discardAndLeave() {
    const action = pendingLeave;
    forgetReviewDraft(draftKey);
    if (pristinePayload) edits.payload = cloneReview(pristinePayload);
    edits.baseline = reviewContent(edits.payload);
    edits.forgetUndo();
    aside = [];
    pendingLeave = null;
    action?.();
  }

  async function saveAndLeave() {
    const action = pendingLeave;
    // "Keep editing" can be pressed while the last part of the saving goes on.
    if ((await save()) && pendingLeave === action) {
      pendingLeave = null;
      action?.();
    }
  }

  beforeNavigate((navigation) => {
    if ((!dirty && !saving) || permitNavigation) return;
    navigation.cancel();
    if (saving) return;
    if (!navigation.willUnload && navigation.to?.url) {
      const target = navigation.to.url;
      requestLeave(() => {
        permitNavigation = true;
        void goto(target);
      });
    }
  });

  $effect(() => {
    if (!payload || loading) return;
    // A held draft follows the open review, so it must not outlive its key.
    if (heldDraftKey !== draftKey) forgetReviewDraft(heldDraftKey, heldDraft);
    if (dirty || aside.length) {
      heldDraftKey = draftKey;
      heldDraft = () => ({
        payload: edits.payload!,
        baseline: edits.baseline!,
        editableArtifactId: editArtifactId,
        aside
      });
      holdReviewDraft(draftKey, heldDraft);
    } else forgetReviewDraft(draftKey);
  });
  // Another editor may hold this key by now; settle only this one's draft.
  onDestroy(() => settleReviewDraft(heldDraftKey, heldDraft));
  let audioPreview = $state<HTMLAudioElement>();
  let videoPreview = $state<HTMLVideoElement>();
  let captionsUrl = $state('');
  let splitSegment = $state<Segment | null>(null);
  let splitMeasured = $state(false);
  let splitChoices = $state<SplitPlace[]>([]);
  let splitLoading = $state(false);
  let selectedSplitBoundary = $state('');
  let askToLayOut = $state(false);
  let splitLeft = $state('');
  let splitRight = $state('');
  let splitStartsTurn = $state(false);
  let reviewTime = $state(0);
  let mediaPlaying = $state(false);
  $effect(() => {
    const player = playbackElement();
    if (!player) return;
    const update = () => {
      mediaPlaying = !player.paused && !player.ended;
      reviewTime = player.currentTime * 1000;
    };
    update();
    for (const name of ['play', 'pause', 'ended', 'timeupdate'])
      player.addEventListener(name, update);
    return () => {
      for (const name of ['play', 'pause', 'ended', 'timeupdate'])
        player.removeEventListener(name, update);
    };
  });
  async function toggleSourcePlayback() {
    const player = playbackElement();
    if (!player) return;
    stopCuePreview();
    if (!player.paused) player.pause();
    else
      try {
        await player.play();
      } catch (caught) {
        cuePlaybackError = errorMessage(caught);
      }
  }
  function playbackElement() {
    return sourceIsVideo && previewMode !== 'audio'
      ? videoPreview
      : audioPreview;
  }

  let sourceAudioUrl = $state('');
  let previewMode = $state<'original' | 'video' | 'audio'>('original');
  let preferredMedia = $state<'audio' | 'video'>('video');
  let previewResume = $state<{ time: number; playing: boolean } | null>(null);
  let videoPlaybackError = $state('');
  let sourceAudioPreparing = $state(false);
  let sourceAudioError = $state('');
  let sourcePreviewJobId = $state('');
  let cuePlaybackError = $state('');
  let sourceAudioController: AbortController | undefined;
  let cuePreviewFrame: number | null = null;
  let cuePreviewEnd = 0;
  let tourOpen = $state(false);
  let toolsOpen = $state(false);
  let maximized = $state(false);
  let evidenceReasons = $state<Record<string, string>>({});
  let pageIndex = $state(0);
  let rowsViewport = $state<HTMLDivElement>();
  let mediaPanel = $state<HTMLDivElement>();
  let evidenceRecords = $state<SubtitleEvidenceRecord[]>([]);
  let evidenceArtifactId = $state('');
  let evidencePanelSegmentId = $state('');
  const tourSteps = [
    {
      section: 'Review',
      title: 'Lineage keeps changes together',
      body: 'Rows group transcription, correction, and translation through split/merge lineage, with temporal overlap for legacy artifacts.'
    },
    {
      section: 'Review',
      title: 'Edit the selected revision',
      body: 'Change text and boundaries, split a segment, or merge it with the next while comparison columns remain visible.'
    },
    {
      section: 'Review',
      title: 'Saving creates history',
      body: 'A save creates a reviewed immutable revision and invalidates only affected descendants.'
    }
  ];
  const columns = $derived(payload?.columns ?? []);
  const editColumn = $derived(
    columns.find((column) => column.artifact_id === editArtifactId)
  );
  const editableIndex = $derived(
    createSubtitleReviewIndex(editColumn?.segments ?? [])
  );
  const timingOverlaps = $derived(
    findCueTimingOverlaps(editColumn?.segments ?? [])
  );
  const captionProblems = $derived(
    findCaptionProblems(
      editColumn?.segments ?? [],
      editColumn?.limits,
      editColumn?.captions_exact
    )
  );
  const editMode = $derived(payload?.edit_mode ?? 'display');
  const passages = $derived(editColumn?.logical_passages ?? []);
  const pagedPassages = $derived(
    passages.slice(pageIndex * PAGE_SIZE, (pageIndex + 1) * PAGE_SIZE)
  );
  function changeEditMode(mode: 'display' | 'passages') {
    if (!payload || editMode === mode) return;
    requestLeave(() => {
      if (payload) payload.edit_mode = mode;
      pageIndex = 0;
      diffView = false;
    });
  }
  function setPassageDeleted(passage: SpokenPassage, deleted: boolean) {
    checkpoint();
    passage.deleted = deleted;
  }
  const sourceIsVideo = $derived(
    editColumn?.source_media_mime_type?.startsWith('video/') ||
      ['mp4', 'webm', 'mkv', 'mov'].includes(
        editColumn?.source_media_kind ?? ''
      )
  );
  const editStage = $derived(editColumn?.stage ?? '');
  const editWorkflowStage = $derived(
    workflowStages.find(
      (stage) => stage.key === subtitleWorkflowStageKey(editStage)
    )
  );
  const earlierVersion = $derived(
    Boolean(editColumn) &&
      !editableSubtitleColumn(
        editColumn,
        catalog?.items ?? [],
        workflowStages,
        selectedArtifactId
      )
  );
  const readOnlyVersion = $derived(earlierVersion || selectionReloadPending);
  const sourceMediaArtifactId = $derived(
    editColumn?.source_media_artifact_id ?? ''
  );
  const sourceMediaError = $derived(editColumn?.source_media_error ?? '');
  const selectedArtifactIds = $derived(
    columns.map((column) => column.artifact_id)
  );
  const comparisonOptions = $derived(
    (catalog?.items ?? []).filter(
      (item) => !selectedArtifactIds.includes(item.artifact_id)
    )
  );
  const comparisonStages = [
    'transcription',
    'correction',
    'translation',
    'tts_optimization'
  ] as const;
  const visibleRows = $derived(
    (payload?.rows ?? []).filter(
      (row) =>
        (!changedOnly || row.changed) &&
        (!needsReviewOnly || rowNeedsReview(row)) &&
        (!timingOnly || rowHasTimingOverlap(row)) &&
        (!problemsOnly || rowHasProblem(row))
    )
  );
  const needsReviewCount = $derived(
    (payload?.rows ?? []).filter((row) => rowNeedsReview(row)).length
  );
  const editableTexts = $derived(
    editColumn?.segments.map((segment) => segment.text) ?? []
  );
  const pageCount = $derived(
    Math.max(
      1,
      Math.ceil(
        (editMode === 'passages' ? passages.length : visibleRows.length) /
          PAGE_SIZE
      )
    )
  );
  const pageStart = $derived(pageIndex * PAGE_SIZE);
  const pagedRows = $derived(
    visibleRows.slice(pageStart, pageStart + PAGE_SIZE)
  );

  $effect(() => {
    if (pageIndex >= pageCount) pageIndex = pageCount - 1;
  });

  $effect(() => {
    if (timingOnly && !timingOverlaps.size) timingOnly = false;
    if (problemsOnly && !captionProblems.size) problemsOnly = false;
  });

  async function changePage(nextPage: number) {
    pageIndex = Math.max(0, Math.min(nextPage, pageCount - 1));
    await tick();
    rowsViewport?.scrollTo({ top: 0 });
  }

  function toggleChangedOnly() {
    changedOnly = !changedOnly;
    pageIndex = 0;
  }

  function toggleNeedsReviewOnly() {
    needsReviewOnly = !needsReviewOnly;
    pageIndex = 0;
  }

  function rowHasTimingOverlap(row: Row) {
    return (row.cells[editArtifactId] ?? []).some((segment) =>
      timingOverlaps.has(stageIndex(segment))
    );
  }

  function rowHasProblem(row: Row) {
    return (row.cells[editArtifactId] ?? []).some((segment) =>
      captionProblems.has(stageIndex(segment))
    );
  }

  function toggleProblemsOnly() {
    problemsOnly = !problemsOnly;
    pageIndex = 0;
  }

  async function showTimingOverlaps() {
    timingOnly = true;
    problemsOnly = false;
    changedOnly = false;
    needsReviewOnly = false;
    diffView = false;
    pageIndex = 0;
    if (window.matchMedia('(max-width: 900px)').matches) toolsOpen = false;
    await tick();
    rowsViewport?.scrollTo({ top: 0, left: 0 });
  }

  function evidenceId(record: SubtitleEvidenceRecord) {
    return record.evidence_id || record.id;
  }

  function evidenceFor(segment: Segment) {
    return evidenceRecords.filter(
      (record) =>
        segment.evidence_ids?.includes(evidenceId(record)) ||
        (record.source_artifact_id === editArtifactId &&
          record.cue_id === segment.ordinal + 1)
    );
  }

  function segmentNeedsReview(segment: Segment) {
    if (segment.review_state === 'uncertain') return true;
    const latest = evidenceFor(segment)
      .slice()
      .sort((left, right) =>
        right.created_at.localeCompare(left.created_at)
      )[0];
    return Boolean(
      latest &&
      ['queued', 'running', 'completed', 'failed', 'uncertain'].includes(
        latest.status
      )
    );
  }

  function rowNeedsReview(row: Row) {
    return (row.cells[editArtifactId] ?? []).some((segment) =>
      segmentNeedsReview(canonicalSegment(segment))
    );
  }

  async function loadEvidence(artifactId: string) {
    evidenceArtifactId = artifactId;
    try {
      const result = await sessionApi.subtitleEvidence(
        sessionId,
        artifactId,
        true
      );
      if (evidenceArtifactId === artifactId) evidenceRecords = result.items;
    } catch (caught) {
      if (evidenceArtifactId === artifactId) error = errorMessage(caught);
    }
  }

  function updateEvidence(record: SubtitleEvidenceRecord) {
    const id = evidenceId(record);
    const index = evidenceRecords.findIndex(
      (candidate) => evidenceId(candidate) === id
    );
    if (index >= 0) evidenceRecords[index] = record;
    else evidenceRecords = [record, ...evidenceRecords];
  }

  function useEvidenceCandidate(
    segment: Segment,
    candidate: SubtitleEvidenceCandidate,
    requestId: string
  ) {
    checkpoint();
    if (candidate.text?.trim()) segment.text = candidate.text.trim();
    segment.review_state = 'clear';
    segment.review_note = '';
    segment.evidence_ids = Array.from(
      new Set([...(segment.evidence_ids ?? []), requestId])
    );
    evidencePanelSegmentId = '';
  }

  function markSegmentUncertain(
    segment: Segment,
    note: string,
    requestId?: string
  ) {
    checkpoint();
    segment.review_state = 'uncertain';
    segment.review_note = note;
    if (requestId)
      segment.evidence_ids = Array.from(
        new Set([...(segment.evidence_ids ?? []), requestId])
      );
  }

  function clearSegmentUncertainty(segment: Segment) {
    checkpoint();
    segment.review_state = 'clear';
    segment.review_note = '';
  }

  function attributionLine(attribution?: SubtitleAttribution | null) {
    if (!attribution) return '';
    const behalf = attribution.on_behalf_of;
    if (behalf?.written_as === 'model') {
      return behalf.system === 'iarf-network'
        ? 'A model, through the IARF Network'
        : 'A model';
    }
    if (behalf?.name) {
      return behalf.system === 'iarf-network'
        ? `${behalf.name}, through the IARF Network`
        : behalf.name;
    }
    if (attribution.actor.user_id === appState.principal?.user_id) {
      return (
        appState.principal?.display_name ||
        appState.principal?.login_name ||
        'This account'
      );
    }
    if (attribution.actor.via === 'browser') {
      return 'Saved in Pandrator';
    }
    return attribution.actor.via === 'token'
      ? 'Saved through a token'
      : 'Saved through a link';
  }

  function columnLabel(value: ReviewColumn | CatalogItem) {
    const stage = value.stage.replaceAll('_', ' ');
    const version = `r${value.revision}`;
    const language = value.language ? ` · ${value.language}` : '';
    return `${stage} ${version}${language}`;
  }

  function comparisonGroupLabel(stage: (typeof comparisonStages)[number]) {
    if (stage === 'tts_optimization') return 'TTS optimizations';
    return `${stage[0].toUpperCase()}${stage.slice(1)}s`;
  }

  function stageText(row: Row, artifactId: string) {
    return (row.cells[artifactId] ?? [])
      .map(
        (segment) =>
          (artifactId === editArtifactId ? canonicalSegment(segment) : segment)
            .text
      )
      .join('\n');
  }

  function speakerLabel(value?: string | null) {
    const raw = String(value ?? '')
      .trim()
      .replace(/^[[(]/, '')
      .replace(/[\]):]+$/, '');
    if (!raw) return '';
    const prefixed = raw.match(/^speaker[\s_-]*(.+)$/i);
    if (prefixed) return `Speaker ${prefixed[1].replaceAll('_', ' ')}`;
    const moss = raw.match(/^s(\d+)$/i);
    if (moss) return `Speaker ${moss[1]}`;
    if (/^\d+$/.test(raw)) return `Speaker ${raw}`;
    return raw.replaceAll('_', ' ');
  }

  function sameSegment(left: Segment, right: Segment) {
    return (
      left === right ||
      Boolean(left.id && right.id && left.id === right.id) ||
      Boolean(
        left.draft_id && right.draft_id && left.draft_id === right.draft_id
      )
    );
  }

  function canonicalSegment(segment: Segment) {
    return editableIndex.canonical(segment);
  }

  function stageIndex(segment: Segment) {
    return editableIndex.indexOf(segment);
  }

  function replaceInRows(segment: Segment, replacements: Segment[]) {
    for (const row of payload?.rows ?? []) {
      const records = row.cells[editArtifactId];
      const index =
        records?.findIndex((candidate) => sameSegment(candidate, segment)) ??
        -1;
      if (records && index >= 0) records.splice(index, 1, ...replacements);
    }
  }

  function nextSegment(segment: Segment) {
    const records = editColumn?.segments;
    const index = stageIndex(segment);
    return records && index >= 0 ? records[index + 1] : undefined;
  }

  function canMergeNext(segment: Segment) {
    const next = nextSegment(segment);
    return (
      Boolean(next) &&
      speakerLabel(segment.speaker).toLocaleLowerCase() ===
        speakerLabel(next?.speaker).toLocaleLowerCase()
    );
  }

  function mergeTitle(segment: Segment) {
    if (!nextSegment(segment)) return 'There is no following subtitle';
    return canMergeNext(segment)
      ? 'Join with the next subtitle'
      : 'Two speakers cannot share one subtitle';
  }

  function previousColumnText(row: Row) {
    const column = previousColumn(row);
    return column ? stageText(row, column.artifact_id) : '';
  }

  function previousColumn(row: Row): ReviewColumn | null {
    const position = columns.findIndex(
      (column) => column.artifact_id === editArtifactId
    );
    for (let index = position - 1; index >= 0; index -= 1) {
      const column = columns[index];
      const text = stageText(row, column.artifact_id);
      if (text) return column;
    }
    return null;
  }

  async function load(
    artifactIds = [reviewPrimaryArtifactId],
    refreshCatalog = false,
    mode?: 'display' | 'passages',
    savedArtifactId?: string,
    remembered?: ReviewDraft
  ) {
    loading = true;
    splitSegment = null;
    error = '';
    try {
      const [nextPayload, nextCatalog, nextWorkflow] = await Promise.all([
        sessionApi.subtitleReview(sessionId, artifactIds),
        refreshCatalog || !catalog
          ? sessionApi.subtitleCatalog(sessionId)
          : Promise.resolve(catalog),
        sessionApi.workflow(sessionId).catch(() => null)
      ]);
      if (mode) nextPayload.edit_mode = mode;
      if (savedArtifactId) {
        if (reviewPrimaryArtifactId === editArtifactId)
          reviewPrimaryArtifactId = savedArtifactId;
        editArtifactId = savedArtifactId;
      }
      pristinePayload = cloneReview(nextPayload);
      edits.baseline = reviewContent(nextPayload);
      if (remembered && sameReviewSource(remembered.payload, nextPayload)) {
        edits.baseline = remembered.baseline;
        carryActiveRevisionIds(remembered.payload.columns, nextPayload.columns);
        edits.payload = remembered.payload;
        editArtifactId = remembered.editableArtifactId;
        aside = remembered.aside ?? [];
      } else {
        if (remembered)
          aside = mergeChanges(
            remembered.aside ?? [],
            reviewChanges(
              remembered.payload,
              remembered.baseline,
              remembered.editableArtifactId
            ),
            savedRecords(
              remembered.payload,
              remembered.baseline,
              remembered.editableArtifactId
            )
          );
        edits.payload = cloneReview(nextPayload);
      }
      edits.forgetUndo();
      conflict = false;
      checking = false;
      justSaved = false;
      catalog = nextCatalog;
      if (nextWorkflow) workflowStages = nextWorkflow.stages;
      if (!savedArtifactId) pageIndex = 0;
      if (
        !nextPayload.columns.some(
          (column) => column.artifact_id === editArtifactId
        )
      )
        editArtifactId = nextPayload.columns.some(
          (column) => column.artifact_id === reviewPrimaryArtifactId
        )
          ? reviewPrimaryArtifactId
          : nextPayload.primary_artifact_id;
      return true;
    } catch (caught) {
      error = errorMessage(caught);
      return false;
    } finally {
      loading = false;
    }
  }

  /** Open the version that was saved meanwhile, with the own changes beside it. */
  async function loadLatest() {
    const column = editColumn;
    if (!payload || !column || !edits.baseline || loading) return;
    // Nothing can be typed from here on, or it would be lost.
    loading = true;
    const own = mergeChanges(
      aside,
      reviewChanges(payload, edits.baseline, editArtifactId),
      savedRecords(payload, edits.baseline, editArtifactId)
    );
    const key = draftKey;
    const mode = editMode;
    let items: CatalogItem[];
    try {
      items = (await sessionApi.subtitleCatalog(sessionId)).items;
    } catch (caught) {
      error = errorMessage(caught);
      loading = false;
      return;
    }
    const latest = items
      .filter((item) => item.document_id === column.document_id)
      .reduce<CatalogItem | undefined>(
        (best, item) => (!best || item.revision > best.revision ? item : best),
        undefined
      );
    const artifactId = latest?.artifact_id ?? column.artifact_id;
    const ids = selectedArtifactIds.map((id) =>
      id === column.artifact_id ? artifactId : id
    );
    if (!(await load([...new Set(ids)], true, mode, artifactId))) {
      conflict = true;
      return;
    }
    forgetReviewDraft(key);
    aside = own;
    void onsaved();
  }

  /** The record of this version that one of the own changes belongs to. */
  function asideTarget(change: ReviewChange) {
    const wanted = change.unit === 'passage' ? 'passages' : 'display';
    return editMode === wanted
      ? matchingRecord(change, editedRecords(payload, editArtifactId))
      : undefined;
  }

  function mayPutBack(change: ReviewChange) {
    const target = asideTarget(change);
    return Boolean(change.after && target && !isPutBack(change, target));
  }

  const openAside = $derived(
    aside.filter((change) => {
      if (change.document && change.document !== editColumn?.document_id)
        return false;
      const target = asideTarget(change);
      if (change.kind === 'deleted') return Boolean(target);
      return !target || !isPutBack(change, target);
    })
  );
  const easyAside = $derived(
    openAside.filter(
      (change) => mayPutBack(change) && untouched(change, asideTarget(change)!)
    )
  );

  /** Only those of the text on the screen: the other one's are not shown here. */
  function dropAside() {
    const document = editColumn?.document_id;
    aside = aside.filter(
      (change) => change.document && change.document !== document
    );
  }

  function putChangesBack(changes: readonly ReviewChange[]) {
    checkpoint();
    for (const change of changes) {
      const target = asideTarget(change);
      if (target) putBack(change, target);
    }
  }

  function recordName(record: Segment | SpokenPassage) {
    const passage = editMode === 'passages';
    const index = passage
      ? passages.indexOf(record as SpokenPassage)
      : stageIndex(record as Segment);
    const start = Number.isInteger(record.start_ms)
      ? ` at ${clock(record.start_ms)}`
      : '';
    return `${passage ? 'Spoken passage' : 'Subtitle'} ${index + 1}${start}`;
  }

  function clock(ms: number) {
    const seconds = Math.max(0, ms) / 1000;
    const hours = Math.floor(seconds / 3600);
    const minutes = Math.floor(seconds / 60) % 60;
    const rest = (seconds % 60).toFixed(1).padStart(4, '0');
    return hours
      ? `${hours}:${String(minutes).padStart(2, '0')}:${rest}`
      : `${minutes}:${rest}`;
  }

  /** Bring a record into view, whatever is filtered, and enter one field of it. */
  async function goToRecord(
    record: Segment | SpokenPassage,
    field: 'text' | 'start_ms' | 'end_ms' = 'text'
  ) {
    diffView = false;
    let index: number;
    let key: string;
    if (editMode === 'passages') {
      index = passages.indexOf(record as SpokenPassage);
      key = `passage-${record.id}-${field}`;
    } else {
      changedOnly = needsReviewOnly = timingOnly = problemsOnly = false;
      index = (payload?.rows ?? []).findIndex((row) =>
        (row.cells[editArtifactId] ?? []).some((segment) =>
          sameSegment(segment, record as Segment)
        )
      );
      key = `cue-${stageIndex(record as Segment)}-${field}`;
    }
    if (index >= 0) pageIndex = Math.floor(index / PAGE_SIZE);
    await tick();
    const target = Array.from(
      rowsViewport?.querySelectorAll<HTMLElement>('[data-review-focus]') ?? []
    ).find((element) => element.dataset.reviewFocus === key);
    target?.scrollIntoView({ block: 'center' });
    target?.focus({ preventScroll: true });
  }

  const refused = $derived(
    checking
      ? editedRecords(payload, editArtifactId).flatMap((record) => {
          if ('deleted' in record && record.deleted) return [];
          const problem = recordProblem(record);
          return problem ? [{ record, problem }] : [];
        })
      : []
  );
  const refusedKeys = $derived(
    new Map(refused.map((item) => [recordKey(item.record), item.problem]))
  );
  function goToRefused() {
    const first = refused[0];
    if (!first) return;
    const { record, problem } = first;
    const field =
      problem === 'text'
        ? 'text'
        : !Number.isInteger(record.start_ms) || record.start_ms < 0
          ? 'start_ms'
          : 'end_ms';
    void goToRecord(record, field);
  }

  async function addComparison() {
    if (!comparisonChoice || selectedArtifactIds.length >= 4) return;
    if (dirty) {
      requestLeave(() => void addComparison());
      return;
    }
    comparisonLoading = true;
    try {
      if (await load([...selectedArtifactIds, comparisonChoice])) keepColumns();
      comparisonChoice = '';
    } finally {
      comparisonLoading = false;
    }
  }

  async function removeComparison(artifactId: string) {
    if (usingVersion || artifactId === reviewPrimaryArtifactId) return;
    if (dirty) {
      requestLeave(() => void removeComparison(artifactId));
      return;
    }
    const remaining = selectedArtifactIds.filter((item) => item !== artifactId);
    if (editArtifactId === artifactId) editArtifactId = reviewPrimaryArtifactId;
    if (await load(remaining)) keepColumns();
  }

  function keepColumns() {
    rememberColumns(
      sessionId,
      selectedArtifactIds,
      reviewPrimaryArtifactId,
      catalog?.items ?? []
    );
  }

  function changeEditableArtifact(artifactId: string) {
    if (artifactId === editArtifactId) return;
    requestLeave(() => {
      editArtifactId = artifactId;
      checking = false;
      justSaved = false;
    });
  }

  async function useThisVersion() {
    const column = editColumn;
    const stage = editWorkflowStage;
    if (!column || usingVersion) return;
    if (dirty) {
      requestLeave(() => void useThisVersion());
      return;
    }
    usingVersion = true;
    error = '';
    try {
      if (selectionReloadPending) {
        if (await load(selectedArtifactIds, true)) {
          selectionReloadPending = false;
          onsaved();
        }
        return;
      }
      if (!stage) return;
      const receipt = await sessionApi.selectStageArtifact(
        sessionId,
        stage.key,
        stage.selection_revision ?? 0,
        column.artifact_id
      );
      workflowStages = withSelection(workflowStages, receipt);
      if (await load(selectedArtifactIds, true)) onsaved();
      else selectionReloadPending = true;
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      usingVersion = false;
    }
  }

  /** Word times belong to the saved text, so a split waits until it is saved. */
  function textUnsaved(segment: Segment) {
    if (!segment.id) return false;
    const saved = pristineTexts.get(segment.id);
    return saved !== undefined && saved !== segment.text;
  }
  const pristineTexts = $derived(
    new Map(
      (
        pristinePayload?.columns.find(
          (column) => column.artifact_id === editArtifactId
        )?.segments ?? []
      ).map((segment) => [segment.id, segment.text])
    )
  );

  const splitState = ({ text, start_ms, end_ms }: Segment) =>
    JSON.stringify([text, start_ms, end_ms]);
  /** The text and the times that the places on offer were made for. */
  let splitFor = '';
  // Whoever goes on writing meanwhile gets the places of the new text.
  $effect(() => {
    if (splitSegment && splitState(splitSegment) !== splitFor)
      void untrack(() => inspectSplit(splitSegment!));
  });

  /** Places to divide it: at the times of its words, where they are known. */
  async function inspectSplit(segment: Segment) {
    const column = editColumn;
    if (!column) return;
    splitSegment = segment;
    splitFor = splitState(segment);
    splitStartsTurn = false;
    selectedSplitBoundary = '';
    splitMeasured = false;
    splitLoading = false;
    splitChoices = splitPlaces(segment);
    // Word times belong to the saved text, and to a subtitle of one passage.
    if (
      !segment.id ||
      textUnsaved(segment) ||
      segment.edit_capabilities?.ownership !== 'exact'
    )
      return;
    const artifactId = column.artifact_id;
    splitLoading = true;
    try {
      const measured: SplitPlace[] = [];
      let offset: number | null = 0;
      while (offset !== null) {
        const found: SubtitleSplitInspection =
          await sessionApi.subtitleSplitBoundaries(sessionId, {
            source_artifact_id: artifactId,
            segment_id: segment.id,
            expected_revision: column.revision,
            offset
          });
        if (
          editArtifactId !== artifactId ||
          splitSegment !== segment ||
          textUnsaved(segment)
        )
          return;
        for (const place of found.boundaries) {
          const at = offsetInRow(segment.text, place);
          if (at)
            measured.push({
              id: place.id,
              offset: at,
              left_end_ms: place.left_end_ms,
              right_start_ms: place.right_start_ms
            });
        }
        offset = found.next_offset;
      }
      if (measured.length) {
        splitChoices = measured;
        splitMeasured = true;
        selectedSplitBoundary = '';
      }
    } catch {
      // The places worked out from the text are good enough to go on.
    } finally {
      if (splitSegment === segment) splitLoading = false;
    }
  }

  function chooseSplitBoundary() {
    const place = splitChoices.find(
      (value) => value.id === selectedSplitBoundary
    );
    if (!place || !splitSegment) return;
    splitLeft = joinLines(splitSegment.text.slice(0, place.offset));
    splitRight = joinLines(splitSegment.text.slice(place.offset));
  }

  function applySplit() {
    const segment = splitSegment;
    const place = splitChoices.find(
      (value) => value.id === selectedSplitBoundary
    );
    const records = editColumn?.segments;
    if (!segment || !place || !records) return;
    if (!splitLeft.trim() || !splitRight.trim()) return;
    const index = stageIndex(segment);
    if (index < 0) return;
    checkpoint();
    const shared = {
      ...segment,
      id: undefined,
      origin_ids: originIds(segment)
    };
    const first = {
      ...shared,
      draft_id: createId(),
      text: splitLeft.trim(),
      end_ms: place.left_end_ms
    };
    const second = {
      ...shared,
      draft_id: createId(),
      text: splitRight.trim(),
      start_ms: place.right_start_ms,
      starts_new_turn: splitStartsTurn
    };
    records.splice(index, 1, first, second);
    replaceInRows(segment, [first, second]);
    splitSegment = null;
  }

  /** The way back from rows divided by hand. It is a version of its own. */
  async function layOutAgain() {
    const column = editColumn;
    if (!column?.composition_hash || saving) return;
    saving = true;
    error = '';
    conflict = false;
    const request = {
      source_artifact_id: column.artifact_id,
      expected_revision: column.revision,
      expected_source_hash: column.source_content_hash || '',
      expected_composition_hash: column.composition_hash,
      dry_run: false
    };
    // The same key again if the answer was lost: then it may have been done already.
    const signature = JSON.stringify([sessionId, column.stage, request]);
    if (pendingLayout?.signature !== signature)
      pendingLayout = { signature, key: createId() };
    try {
      const result = await sessionApi.laySubtitlesOutAgain(
        sessionId,
        column.stage,
        request,
        pendingLayout.key
      );
      const ids = selectedArtifactIds.map((id) =>
        id === column.artifact_id ? result.artifact_id : id
      );
      askToLayOut = false;
      if (await load(ids, true, 'display', result.artifact_id)) {
        pendingLayout = undefined;
        await onsaved();
      }
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      saving = false;
    }
  }

  function mergeNext(segment: Segment) {
    const records = editColumn?.segments;
    if (!records) return;
    const index = stageIndex(segment);
    if (index < 0) return;
    const next = records[index + 1];
    if (next && canMergeNext(segment)) {
      checkpoint();
      const divided = originIds(segment).find((id) =>
        originIds(next).includes(id)
      );
      const merged = {
        ...segment,
        id: undefined,
        draft_id: createId(),
        end_ms: next.end_ms,
        text: joinedText(
          segment.text,
          next.text,
          divided && pristineTexts.get(divided)
        ),
        origin_ids: [...new Set([...originIds(segment), ...originIds(next)])],
        source_passage_ids: Array.from(
          new Set([
            ...(segment.source_passage_ids ?? []),
            ...(next.source_passage_ids ?? [])
          ])
        ),
        uncertain_source_cue_ids: Array.from(
          new Set([
            ...(segment.uncertain_source_cue_ids ?? []),
            ...(next.uncertain_source_cue_ids ?? [])
          ])
        ),
        review_state:
          segment.review_state === 'uncertain' ||
          next.review_state === 'uncertain'
            ? ('uncertain' as const)
            : ('clear' as const),
        review_note: [segment.review_note, next.review_note]
          .filter(Boolean)
          .join(' '),
        evidence_ids: Array.from(
          new Set([
            ...(segment.evidence_ids ?? []),
            ...(next.evidence_ids ?? [])
          ])
        )
      };
      records.splice(index, 2, merged);
      replaceInRows(segment, [merged]);
      replaceInRows(next, []);
    }
  }

  function removeSegment(segment: Segment) {
    const records = editColumn?.segments;
    const index = stageIndex(segment);
    if (records && index >= 0) {
      checkpoint();
      records.splice(index, 1);
      replaceInRows(segment, []);
    }
  }
  function searchIndex(segment: Segment) {
    return stageIndex(segment);
  }

  function applySearchReplacements(updates: TextReplacement[]) {
    const records = editColumn?.segments;
    if (!records) return;
    checkpoint();
    for (const update of updates) {
      if (records[update.index]) records[update.index].text = update.text;
    }
  }

  /** Bring the row of a match into view and return its text field. */
  async function searchMatchField(match: TextSearchMatch) {
    if (diffView) diffView = false;
    changedOnly = needsReviewOnly = timingOnly = problemsOnly = false;
    const target = editColumn?.segments[match.itemIndex];
    const targetRow = target
      ? (payload?.rows ?? []).findIndex((row) =>
          (row.cells[editArtifactId] ?? []).some((segment) =>
            sameSegment(segment, target)
          )
        )
      : -1;
    if (targetRow >= 0) pageIndex = Math.floor(targetRow / PAGE_SIZE);
    await tick();
    return document.querySelector<HTMLTextAreaElement>(
      `[data-subtitle-search-index="${match.itemIndex}"]`
    );
  }

  async function navigateSearchMatch(match: TextSearchMatch) {
    // On a narrow screen the tools cover the rows.
    if (window.matchMedia('(max-width: 900px)').matches) toolsOpen = false;
    showMatch(await searchMatchField(match), match);
  }

  async function editSearchMatch(match: TextSearchMatch) {
    if (window.matchMedia('(max-width: 900px)').matches) toolsOpen = false;
    editMatch(await searchMatchField(match), match);
  }
  function stopCuePreview(pause = false) {
    if (cuePreviewFrame !== null) window.cancelAnimationFrame(cuePreviewFrame);
    cuePreviewFrame = null;
    if (pause) playbackElement()?.pause();
  }

  function watchCueBoundary() {
    const player = playbackElement();
    if (!player || player.paused) {
      cuePreviewFrame = null;
      return;
    }
    if (player.currentTime >= cuePreviewEnd - 0.01) {
      player.pause();
      player.currentTime = cuePreviewEnd;
      cuePreviewFrame = null;
      return;
    }
    cuePreviewFrame = window.requestAnimationFrame(watchCueBoundary);
  }

  async function previewSegment(segment: Segment) {
    const player = playbackElement();
    if (!player) {
      cuePlaybackError = 'Source audio is not ready for cue playback yet.';
      return;
    }
    cuePlaybackError = '';
    stopCuePreview(true);
    try {
      player.currentTime = segment.start_ms / 1000;
      cuePreviewEnd = segment.end_ms / 1000;
      await player.play();
      cuePreviewFrame = window.requestAnimationFrame(watchCueBoundary);
    } catch (caught) {
      cuePreviewFrame = null;
      cuePlaybackError =
        errorMessage(caught) || 'This cue could not be played.';
    }
  }

  async function cancelSourcePreview() {
    if (!sourcePreviewJobId) return;
    try {
      await jobApi.cancel(sourcePreviewJobId);
    } catch (caught) {
      sourceAudioError = errorMessage(caught);
    }
  }

  function selectMedia(view: 'audio' | 'video') {
    const player = playbackElement();
    previewResume = {
      time: player?.currentTime ?? reviewTime / 1000,
      playing: Boolean(player && !player.paused)
    };
    preferredMedia = view;
    void prepareSourceAudio(sourceMediaArtifactId);
  }

  async function prepareSourceAudio(
    artifactId: string,
    mode: 'original' | 'video' | 'audio' = 'original'
  ) {
    if (!artifactId) return;
    sourceAudioController?.abort();
    stopCuePreview(true);
    sourceAudioUrl = '';
    sourcePreviewJobId = '';
    sourceAudioPreparing = false;
    previewMode = mode;
    videoPlaybackError = '';
    sourceAudioError = '';
    if (sourceIsVideo && mode === 'original') {
      previewMode = preferredMedia === 'audio' ? 'audio' : 'original';
      sourceAudioUrl = `/api/v1/artifacts/${encodeURIComponent(artifactId)}/content`;
      return;
    }
    previewMode = mode === 'video' ? 'video' : 'audio';
    const requestPreview =
      mode === 'video' ? artifactApi.videoPreview : artifactApi.audioPreview;
    const controller = new AbortController();
    sourceAudioController = controller;
    sourceAudioPreparing = true;
    sourceAudioError = '';
    cuePlaybackError = '';
    try {
      const preparation = await followPreparation(
        (signal) => requestPreview(artifactId, signal),
        (value) => value.status === 'ready' && Boolean(value.content_url),
        {
          signal: controller.signal,
          every: 1_500,
          onjob: (id) => (sourcePreviewJobId = id)
        }
      );
      sourceAudioUrl = preparation.content_url ?? '';
    } catch (caught) {
      if (!controller.signal.aborted) sourceAudioError = errorMessage(caught);
    } finally {
      if (sourceAudioController === controller) {
        sourceAudioController = undefined;
        sourceAudioPreparing = false;
      }
    }
  }

  onDestroy(() => {
    sourceAudioController?.abort();
    stopCuePreview(true);
  });

  async function save() {
    const column = editColumn;
    if (!column || readOnlyVersion) return false;
    const records =
      editMode === 'passages'
        ? (column.logical_passages ?? []).filter((item) => !item.deleted)
        : column.segments;
    if (!records.length) {
      error =
        'Keep at least one spoken passage or cue. Restore a deleted item or use Undo.';
      return false;
    }
    checking = true;
    conflict = false;
    error = '';
    if (refused.length) {
      goToRefused();
      return false;
    }
    const signature = JSON.stringify([
      sessionId,
      column.stage,
      editMode,
      column.artifact_id,
      column.revision,
      column.source_content_hash,
      column.composition_hash,
      reviewContent(payload)
    ]);
    if (pendingSave?.signature !== signature)
      pendingSave = { signature, key: createId() };
    const saveKey = pendingSave.key;
    const savedPage = pageIndex;
    const savedScroll = rowsViewport?.scrollTop ?? 0;
    const focus = lastEditorField?.isConnected
      ? {
          key: lastEditorField.dataset.reviewFocus,
          start: lastEditorField.selectionStart,
          end: lastEditorField.selectionEnd
        }
      : undefined;
    saving = true;
    error = '';
    try {
      const mode = editMode;
      const result =
        mode === 'passages'
          ? await sessionApi.saveSubtitlePassageReview(
              sessionId,
              column.stage,
              {
                source_artifact_id: column.artifact_id,
                expected_source_hash: column.source_content_hash || '',
                expected_revision: column.revision,
                expected_composition_hash: column.composition_hash || '',
                passages: (column.logical_passages ?? []).map((item) => ({
                  id: item.id,
                  text: item.text,
                  speaker: item.speaker || '',
                  start_ms: item.start_ms,
                  end_ms: item.end_ms,
                  starts_new_turn: item.starts_new_turn ?? false,
                  deleted: item.deleted ?? false,
                  review_state:
                    item.review_state === 'uncertain' ? 'uncertain' : 'clear',
                  review_note: item.review_note || ''
                }))
              },
              saveKey
            )
          : await sessionApi.saveSubtitleRows(
              sessionId,
              column.stage,
              {
                source_artifact_id: column.artifact_id,
                expected_revision: column.revision,
                expected_source_hash: column.source_content_hash || '',
                break_long_lines: true,
                dry_run: false,
                rows: column.segments.map((item) => ({
                  origin_ids: originIds(item),
                  starts_new_turn: item.starts_new_turn ?? false,
                  start_ms: item.start_ms,
                  end_ms: item.end_ms,
                  text: item.text,
                  speaker: item.speaker,
                  review_state: item.review_state ?? 'clear',
                  review_note: item.review_note ?? '',
                  evidence_ids: item.evidence_ids ?? [],
                  uncertain_source_cue_ids: item.uncertain_source_cue_ids ?? []
                }))
              },
              saveKey
            );
      const previousId = column.artifact_id;
      const nextIds = selectedArtifactIds.map((artifactId) =>
        artifactId === previousId ? result.artifact_id : artifactId
      );
      forgetReviewDraft(reviewDraftKey(sessionId, previousId));
      // Retain the editor and search component while loading the new revision.
      // Switching its artifact before the payload arrived used to unmount both.
      if (!(await load(nextIds, true, mode, result.artifact_id))) {
        error = `The revision was saved, but refreshing failed. Retry Save to reload the same result. ${error}`;
        return false;
      }
      pendingSave = undefined;
      saving = false;
      pageIndex = Math.min(savedPage, pageCount - 1);
      await tick();
      rowsViewport?.scrollTo({ top: savedScroll });
      const field = focus?.key
        ? Array.from(
            rowsViewport?.querySelectorAll<
              HTMLInputElement | HTMLTextAreaElement
            >('[data-review-focus]') ?? []
          ).find((candidate) => candidate.dataset.reviewFocus === focus.key)
        : undefined;
      field?.focus({ preventScroll: true });
      if (
        field instanceof HTMLTextAreaElement &&
        focus?.start !== null &&
        focus?.end !== null
      )
        field.setSelectionRange(focus?.start ?? 0, focus?.end ?? 0);
      await onsaved();
      justSaved = true;
      return true;
    } catch (caught) {
      conflict =
        caught instanceof ApiError && caught.code === 'revision_conflict';
      error = conflict
        ? 'Somebody saved a newer version while you were editing. Nothing of yours is lost.'
        : errorMessage(caught);
      return false;
    } finally {
      saving = false;
    }
  }
  onMount(() => {
    const compactDisplay = window.matchMedia(
      '(max-width: 80rem), (max-height: 56rem)'
    ).matches;
    maximized = compactDisplay;
    preferredMedia = compactDisplay ? 'audio' : 'video';
    reviewPrimaryArtifactId = primaryArtifactId;
    editArtifactId = primaryArtifactId;
    void open();
  });

  async function open() {
    loading = true;
    try {
      catalog = await sessionApi.subtitleCatalog(sessionId);
    } catch (caught) {
      error = errorMessage(caught);
      loading = false;
      return;
    }
    const items = catalog.items;
    const text = items.find(
      (item) => item.artifact_id === primaryArtifactId
    )?.document_id;
    // A draft of an earlier version counts too: somebody may have saved since.
    const key = [
      primaryArtifactId,
      ...items
        .filter((item) => item.document_id === text)
        .map((item) => item.artifact_id)
    ]
      .map((id) => reviewDraftKey(sessionId, id))
      .find((candidate) => readReviewDraft(candidate));
    const draft = key ? readReviewDraft(key) : undefined;
    if (key) heldDraftKey = key;
    const known = new Set(items.map((item) => item.artifact_id));
    const ids = draft?.payload.columns
      .map((column) => column.artifact_id)
      .filter((id) => known.has(id));
    await load(
      ids?.includes(primaryArtifactId)
        ? ids
        : openingColumns(sessionId, primaryArtifactId, items),
      false,
      draft?.payload.edit_mode,
      undefined,
      draft
    );
  }

  $effect(() => {
    const artifactId = sourceMediaArtifactId;
    void sourceIsVideo;
    untrack(() => {
      sourceAudioController?.abort();
      stopCuePreview(true);
      sourceAudioUrl = '';
      sourceAudioError = '';
      cuePlaybackError = '';
      previewResume = null;
      sourceAudioPreparing = false;
      if (artifactId) void prepareSourceAudio(artifactId);
    });
  });

  $effect(() => {
    const player = playbackElement();
    if (!player) return;
    const update = () => (reviewTime = player.currentTime * 1000);
    player.addEventListener('timeupdate', update);
    return () => player.removeEventListener('timeupdate', update);
  });

  $effect(() => {
    const player = playbackElement();
    const resume = previewResume;
    const source = sourceAudioUrl;
    if (!player || !resume || !source) return;
    const restore = () => {
      if (
        playbackElement() !== player ||
        previewResume !== resume ||
        sourceAudioUrl !== source
      )
        return;
      player.currentTime = Math.min(
        resume.time,
        Number.isFinite(player.duration) ? player.duration : resume.time
      );
      previewResume = null;
      if (resume.playing)
        void player.play().catch((caught) => {
          cuePlaybackError = errorMessage(caught);
        });
    };
    if (player.readyState >= 1) restore();
    else player.addEventListener('loadedmetadata', restore, { once: true });
    return () => player.removeEventListener('loadedmetadata', restore);
  });

  $effect(() => {
    const artifactId = editArtifactId;
    if (artifactId && artifactId !== evidenceArtifactId)
      void loadEvidence(artifactId);
  });
  function vttTime(ms: number) {
    const value = Math.max(0, Math.round(ms));
    return `${String(Math.floor(value / 3600000)).padStart(2, '0')}:${String(Math.floor(value / 60000) % 60).padStart(2, '0')}:${String(Math.floor(value / 1000) % 60).padStart(2, '0')}.${String(value % 1000).padStart(3, '0')}`;
  }
  let captionsOf = '';
  $effect(() => {
    if (!sourceIsVideo || previewMode === 'audio') {
      captionsUrl = '';
      captionsOf = '';
      return;
    }
    const mode = editMode;
    const column = edits.current?.columns.find(
      (item) => item.artifact_id === editArtifactId
    );
    // Typing on puts the captions off; what is opened gets them at once.
    const shown = `${editArtifactId}:${mode}`;
    const timer = window.setTimeout(
      () => {
        captionsOf = shown;
        captionsUrl = URL.createObjectURL(
          new Blob([captions(column, mode)], { type: 'text/vtt' })
        );
      },
      captionsOf === shown ? 500 : 0
    );
    return () => window.clearTimeout(timer);
  });
  $effect(() => {
    const url = captionsUrl;
    return () => {
      if (url) URL.revokeObjectURL(url);
    };
  });
  function captions(
    column: ReviewColumn | undefined,
    mode: 'display' | 'passages'
  ) {
    const cues =
      mode === 'passages'
        ? (column?.logical_passages ?? []).filter((item) => !item.deleted)
        : (column?.segments ?? []);
    return (
      'WEBVTT\n\n' +
      cues
        .map(
          (cue, index) =>
            `${index + 1}\n${vttTime(cue.start_ms)} --> ${vttTime(cue.end_ms)}\n${cue.text.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;')}\n`
        )
        .join('\n')
    );
  }

  async function showMedia() {
    toolsOpen = true;
    await tick();
    mediaPanel?.scrollIntoView({ block: 'start' });
  }

  const exportsUse = $derived(
    !selectedArtifactId
      ? ''
      : editArtifactId === selectedArtifactId
        ? 'this version'
        : (() => {
            const item = catalog?.items.find(
              (candidate) => candidate.artifact_id === selectedArtifactId
            );
            if (!item) return '';
            const label = columnLabel(item);
            return editColumn && label === columnLabel(editColumn)
              ? 'another version'
              : label;
          })()
  );
</script>

<ReviewWorkspace
  closeLabel="Close subtitle review"
  titleId="review-title"
  onclose={() => requestLeave()}
  busy={saving}
  bind:toolsOpen
  bind:maximized
  toolsTitle="Tools"
  toolsSummary={`${columns.length}/4 revisions${changedOnly ? ' · changed' : ''}${needsReviewOnly ? ' · needs review' : ''}${timingOnly ? ' · timing overlaps' : ''}${problemsOnly ? ' · hard to read' : ''}${diffView ? ' · diff' : ''}`}
>
  {#snippet header()}
    <div>
      <h2
        id="review-title"
        class="flex items-center gap-2 text-lg font-semibold"
      >
        <Columns3 size={20} /> Compare and refine
      </h2>
      {#if editColumn}<p class="muted mt-1 text-xs">
          Editing {columnLabel(editColumn)}{exportsUse
            ? ` · exports use ${exportsUse}`
            : ''}
        </p>{/if}
    </div>
    <div class="flex min-w-0 flex-wrap items-center justify-end gap-2">
      <span class="muted text-xs" role="status"
        >{dirty
          ? 'Unsaved changes'
          : justSaved
            ? `Saved.${exportsUse ? ` Exports use ${exportsUse}.` : ''}`
            : 'Saved revision'}</span
      >
      <button
        onclick={undo}
        disabled={!edits.canUndo || saving}
        class="flex items-center gap-2 rounded-xl border border-[var(--line)] px-3 py-2 text-sm disabled:opacity-40"
        ><Undo2 size={16} /> Undo</button
      >
      {#if !readOnlyVersion}<button
          onclick={save}
          disabled={saving || !editColumn}
          class="flex items-center gap-2 rounded-xl bg-[var(--action-bg)] px-4 py-2 text-sm font-semibold text-white disabled:opacity-40"
          ><Save size={16} />
          {saving ? 'Saving…' : 'Save revision'}</button
        >{/if}
    </div>
  {/snippet}
  {#snippet tools()}
    <div class="space-y-4">
      <div class="grid gap-3" aria-label="Subtitle comparisons and filters">
        <label class="min-w-0 text-xs font-semibold">
          Editable revision
          <select
            value={editArtifactId}
            disabled={usingVersion}
            onchange={(event) =>
              changeEditableArtifact(event.currentTarget.value)}
            class="input mt-1 w-full min-w-0"
            aria-label="Subtitle artifact to edit"
            >{#each columns as column}<option value={column.artifact_id}
                >{columnLabel(column)}</option
              >{/each}</select
          >
        </label>
        <button
          onclick={toggleChangedOnly}
          aria-pressed={changedOnly}
          class:active={changedOnly}
          class="flex items-center gap-2 rounded-xl border border-[var(--line)] px-3 py-2 text-sm font-semibold"
          ><Filter size={16} /> Changed only</button
        >
        <button
          onclick={toggleNeedsReviewOnly}
          aria-pressed={needsReviewOnly}
          class:active={needsReviewOnly}
          class="flex items-center gap-2 rounded-xl border border-[var(--line)] px-3 py-2 text-sm font-semibold"
          ><CircleHelp size={16} /> Needs review
          {#if needsReviewCount}<span
              class="rounded-full bg-[var(--warning-soft)] px-1.5 py-0.5 text-xs tabular-nums text-[var(--warning)]"
              >{needsReviewCount}</span
            >{/if}</button
        >
        <button
          onclick={() => {
            if (timingOnly) timingOnly = false;
            else showTimingOverlaps();
          }}
          aria-pressed={timingOnly}
          disabled={editMode !== 'display' || !timingOverlaps.size}
          class:active={timingOnly}
          class="flex items-center gap-2 rounded-xl border border-[var(--line)] px-3 py-2 text-sm font-semibold"
          ><Clock3 size={16} /> Timing overlaps {#if timingOverlaps.size}<span
              class="rounded-full bg-[var(--warning-soft)] px-1.5 py-0.5 text-xs tabular-nums"
              >{timingOverlaps.size}</span
            >{/if}</button
        >
        <button
          onclick={toggleProblemsOnly}
          aria-pressed={problemsOnly}
          disabled={editMode !== 'display' || !captionProblems.size}
          class:active={problemsOnly}
          title="Captions that are too fast to read, too long for their lines or shown too briefly"
          class="flex items-center gap-2 rounded-xl border border-[var(--line)] px-3 py-2 text-sm font-semibold"
          ><Gauge size={16} /> Hard to read {#if captionProblems.size}<span
              class="rounded-full bg-[var(--warning-soft)] px-1.5 py-0.5 text-xs tabular-nums"
              >{captionProblems.size}</span
            >{/if}</button
        >
        <button
          onclick={() => (diffView = !diffView)}
          aria-pressed={diffView}
          class:active={diffView}
          class="rounded-xl border border-[var(--line)] px-3 py-2 text-sm font-semibold"
          >Diff view</button
        >
        <label class="min-w-0 text-xs font-semibold">
          Add a comparison
          <select
            bind:value={comparisonChoice}
            disabled={usingVersion ||
              selectedArtifactIds.length >= 4 ||
              comparisonLoading}
            class="input mt-1 w-full"
          >
            <option value="">Choose any subtitle revision…</option>
            {#each comparisonStages as stage}
              {@const stageOptions = comparisonOptions.filter(
                (item) => item.stage === stage
              )}
              {#if stageOptions.length}
                <optgroup label={comparisonGroupLabel(stage)}>
                  {#each stageOptions as item (item.artifact_id)}
                    <option value={item.artifact_id}
                      >{columnLabel(item)} · {item.segment_count} cues{#if attributionLine(item.attribution)}
                        · {attributionLine(item.attribution)}{/if}</option
                    >
                  {/each}
                </optgroup>
              {/if}
            {/each}
          </select>
        </label>
        <button
          onclick={addComparison}
          disabled={usingVersion ||
            !comparisonChoice ||
            selectedArtifactIds.length >= 4 ||
            comparisonLoading}
          class="flex items-center gap-2 rounded-xl border border-[var(--line)] px-3 py-2 text-sm font-semibold disabled:opacity-40"
        >
          <Plus size={15} />
          {comparisonLoading ? 'Loading…' : 'Add'}
        </button>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        {#each columns as column (column.artifact_id)}
          <span
            class="inline-flex max-w-full items-center gap-1 rounded-full bg-[var(--accent-soft)] px-2.5 py-1 text-xs"
          >
            <span class="truncate">{columnLabel(column)}</span>
            {#if attributionLine(column.attribution)}<span
                class="truncate"
                data-testid="revision-attribution"
                >{attributionLine(column.attribution)}</span
              >{/if}
            {#if column.artifact_id !== reviewPrimaryArtifactId}
              <button
                onclick={() => removeComparison(column.artifact_id)}
                disabled={usingVersion}
                aria-label={`Remove ${columnLabel(column)} from comparison`}
                class="rounded-full p-0.5 hover:bg-[var(--paper)]"
              >
                <X size={12} />
              </button>
            {:else}
              <span class="font-semibold text-[var(--accent)]">Primary</span>
            {/if}
          </span>
        {/each}
      </div>
      {#if editColumn && editMode === 'display'}<SearchReplaceBar
          texts={editableTexts}
          disabled={saving || readOnlyVersion}
          onreplace={applySearchReplacements}
          onnavigate={navigateSearchMatch}
          onedit={editSearchMatch}
          label={`${editStage.replaceAll('_', ' ')} segments`}
        />{/if}
    </div>
    <div class="mt-4 space-y-3">
      <p class="muted text-xs">
        {editMode === 'passages'
          ? 'Edit spoken text, timing and speaker here. Saving rebuilds display cues inside each passage’s timing window using the current subtitle limits.'
          : 'What you save here is what an export shows, line breaks and times included.'}
      </p>
      {#if editMode === 'display' && !readOnlyVersion && editColumn?.captions_exact && editColumn.composition_hash}<button
          disabled={saving}
          onclick={() => requestLeave(() => (askToLayOut = true))}
          class="rounded-xl border border-[var(--line)] px-3 py-2 text-sm font-semibold"
          >Lay out again…</button
        >{/if}
      <button
        onclick={() => {
          toolsOpen = false;
          tourOpen = true;
        }}
        class="rounded-xl border border-[var(--line)] px-3 py-2 text-sm font-semibold"
        >Review tour</button
      >
    </div>
    {#if sourceMediaArtifactId || sourceMediaError}<div
        bind:this={mediaPanel}
        class="mt-5 border-t border-[var(--line)] pt-4"
      >
        {#if sourceIsVideo && !sourceMediaError}
          <div
            class="mb-2 flex items-center gap-2 text-xs"
            aria-label="Review media"
          >
            <span class="muted">Preview</span>
            <div
              class="inline-flex rounded-lg border border-[var(--line)] p-0.5"
            >
              <button
                type="button"
                class="rounded-md px-3 py-1.5 font-semibold"
                class:active={previewMode === 'audio'}
                aria-pressed={previewMode === 'audio'}
                disabled={sourceAudioPreparing}
                onclick={() => selectMedia('audio')}>Audio</button
              >
              <button
                type="button"
                class="rounded-md px-3 py-1.5 font-semibold"
                class:active={previewMode !== 'audio'}
                aria-pressed={previewMode !== 'audio'}
                disabled={sourceAudioPreparing}
                onclick={() => selectMedia('video')}>Video</button
              >
            </div>
          </div>
        {/if}
        {#if sourceMediaError}<p
            class="text-xs text-[var(--danger)]"
            role="alert"
          >
            {sourceMediaError}
          </p>{:else if sourceAudioUrl && sourceIsVideo && previewMode !== 'audio'}<div
            class="mx-auto max-w-3xl"
          >
            <video
              bind:this={videoPreview}
              onerror={() =>
                (videoPlaybackError =
                  'Your browser could not play this video.')}
              onloadedmetadata={() => {
                if (
                  videoPreview &&
                  (!videoPreview.videoWidth || !videoPreview.videoHeight)
                )
                  videoPlaybackError =
                    'This file loaded audio but no playable video.';
              }}
              src={projectLinkUrl(sourceAudioUrl)}
              controls
              preload="metadata"
              class="max-h-80 w-full rounded-xl bg-black"
              aria-label="Edited video with selected subtitle revision"
              ontimeupdate={() =>
                (reviewTime = (videoPreview?.currentTime ?? 0) * 1000)}
            >
              <track
                kind="captions"
                src={projectLinkUrl(captionsUrl)}
                srclang={editColumn?.language || 'en'}
                label="Selected subtitle revision"
                default
              />
            </video>
            <p class="muted mt-1 text-xs">
              {previewMode === 'video'
                ? 'Compatible preview'
                : 'Original media'} · captions include your current draft changes
            </p>
          </div>{:else if sourceAudioUrl}<AudioPlayer
            bind:element={audioPreview}
            src={projectLinkUrl(sourceAudioUrl)}
            label="Source audio preview"
          />{:else if sourceAudioPreparing}<div
            class="muted flex items-center gap-2 text-xs"
            role="status"
          >
            <LoaderCircle class="animate-spin" size={15} /> Preparing a compatible
            {previewMode === 'video' ? 'video' : 'audio'} preview…
            {#if sourcePreviewJobId}<button
                type="button"
                class="font-semibold text-[var(--accent)]"
                onclick={cancelSourcePreview}>Cancel preparation</button
              >{/if}
          </div>{:else}<div class="flex flex-wrap items-center gap-2 text-xs">
            <span class="text-[var(--danger)]" role="alert"
              >{sourceAudioError ||
                'Source audio is not ready for playback.'}</span
            ><button
              type="button"
              onclick={() =>
                prepareSourceAudio(sourceMediaArtifactId, previewMode)}
              class="flex items-center gap-1 rounded-lg border border-[var(--line)] px-2 py-1 font-semibold"
              ><RefreshCw size={13} /> Retry</button
            >
          </div>{/if}
        {#if sourceIsVideo}
          {#if videoPlaybackError}<p
              class="mt-2 text-sm text-[var(--danger)]"
              role="alert"
            >
              {videoPlaybackError}
            </p>{/if}
          <div class="mt-2 flex flex-wrap gap-3 text-xs">
            <button
              type="button"
              class="font-semibold text-[var(--accent)]"
              disabled={sourceAudioPreparing}
              onclick={() =>
                prepareSourceAudio(
                  sourceMediaArtifactId,
                  previewMode === 'audio' ? 'audio' : 'video'
                )}
              >Prepare compatible {previewMode === 'audio' ? 'audio' : 'video'} preview</button
            >
          </div>
        {/if}
        {#if cuePlaybackError}<p
            class="mt-2 text-xs text-[var(--danger)]"
            role="alert"
          >
            {cuePlaybackError}
          </p>{/if}
      </div>{/if}
    {#if editColumn && !readOnlyVersion && evidencePanelSegmentId}{@const item =
        editColumn.segments.find(
          (segment) => segment.id === evidencePanelSegmentId
        )}{#if item}{#key `${editArtifactId}:${item.id}`}<SubtitleEvidencePanel
            {sessionId}
            bind:reason={evidenceReasons[`${editArtifactId}:${item.id}`]}
            sourceArtifactId={editArtifactId}
            segment={item}
            records={evidenceFor(item)}
            onupdated={updateEvidence}
            onaccept={(candidate, requestId) =>
              useEvidenceCandidate(item, candidate, requestId)}
            ondelete={() => removeSegment(item)}
            onuncertain={(note, requestId) =>
              markSegmentUncertain(item, note, requestId)}
            onclear={() => clearSegmentUncertainty(item)}
          />{/key}{/if}{/if}
  {/snippet}
  {#snippet notices()}
    {#if !loading && editMode === 'display' && (timingOverlaps.size || captionProblems.size)}<div
        role="note"
        class="flex flex-wrap items-center gap-x-4 gap-y-1 border-b border-[var(--warning)]/40 bg-[var(--warning-soft)] px-5 py-2 text-xs sm:px-7"
      >
        {#if timingOverlaps.size}<span
            >{timingOverlaps.size} cues have overlapping timing. Listen before changing
            it.
            <button class="font-semibold underline" onclick={showTimingOverlaps}
              >Review overlaps</button
            ></span
          >{/if}
        {#if captionProblems.size}<span
            >{captionProblems.size === 1
              ? '1 caption is'
              : `${captionProblems.size.toLocaleString()} captions are`} hard to read:
            too fast, too long or too short.
            <button class="font-semibold underline" onclick={toggleProblemsOnly}
              >{problemsOnly ? 'Show all captions' : 'Show only these'}</button
            ></span
          >{/if}
      </div>{/if}
    {#if !loading && readOnlyVersion && editColumn}<div
        role="note"
        class="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--warning)]/40 bg-[var(--warning-soft)] px-5 py-2 text-xs sm:px-7"
      >
        <span
          >An earlier version. To work from it, use it as the output first.</span
        >
        <button
          class="font-semibold underline"
          onclick={() => void useThisVersion()}
          disabled={usingVersion ||
            (!editWorkflowStage && !selectionReloadPending)}
          >{usingVersion ? 'Using…' : 'Use this version'}</button
        >
      </div>{/if}
    {#if openAside.length && !loading}<SubtitleOwnChanges
        changes={openAside}
        easy={easyAside}
        disabled={saving || readOnlyVersion}
        nowOf={(change) => asideTarget(change)?.text}
        {mayPutBack}
        onputback={putChangesBack}
        ongoto={(change) => {
          const target = asideTarget(change);
          if (target) void goToRecord(target);
        }}
        ondiscard={dropAside}
      />{/if}
    {#if error || refused.length}<div
        role="alert"
        class="mx-5 mt-4 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[var(--danger)]/40 bg-[var(--danger-soft)] px-4 py-3 text-sm sm:mx-7"
      >
        {#if refused.length}
          <span
            >{recordName(refused[0].record)}: {refused[0].problem === 'text'
              ? 'enter a text, or delete it.'
              : 'the end must be after the start, and both are needed.'}
            {#if refused.length > 1}{refused.length - 1}
              {refused.length === 2 ? 'other needs' : 'others need'} a change too.{/if}
            Nothing was saved yet.</span
          >
          <button class="btn btn-sm btn-secondary" onclick={goToRefused}
            >Show it</button
          >
        {:else}
          <span>{error}</span>
          {#if conflict}<button
              class="btn btn-sm btn-secondary"
              onclick={() => void loadLatest()}
              >Load the latest and keep my changes beside it</button
            >{/if}
        {/if}
      </div>{/if}
    {#if diffView}<div
        class="border-b border-[var(--line)] bg-[var(--accent-soft)] px-5 py-2 text-xs sm:px-7"
      >
        Side-by-side diff is read-only. Turn off <strong>Diff view</strong> to edit
        cue text or timing.
      </div>{/if}
    {#if sourceAudioPreparing}<p role="status" class="muted px-4 py-1 text-xs">
        Preparing media preview… <button
          class="underline"
          onclick={() => (toolsOpen = true)}>Show media controls</button
        >
      </p>{/if}
    {#if cuePlaybackError || videoPlaybackError}<p
        role="alert"
        class="px-4 py-1 text-xs text-[var(--danger)]"
      >
        {cuePlaybackError || videoPlaybackError}
      </p>{/if}
  {/snippet}
  {#snippet footer()}
    {#if !loading && (editMode === 'passages' ? passages.length : visibleRows.length) > PAGE_SIZE}<nav
        class="flex flex-wrap items-center justify-between gap-3 border-t border-[var(--line)] px-5 py-3 text-xs sm:px-7"
        aria-label="Subtitle review pages"
      >
        <span class="muted tabular-nums"
          >Showing {pageStart + 1}–{Math.min(
            pageStart + PAGE_SIZE,
            editMode === 'passages' ? passages.length : visibleRows.length
          )} of {editMode === 'passages' ? passages.length : visibleRows.length}
          {editMode === 'passages' ? 'passages' : 'rows'}</span
        >
        <div class="flex items-center gap-2">
          <button
            type="button"
            onclick={() => changePage(pageIndex - 1)}
            disabled={pageIndex === 0}
            class="flex items-center gap-1 rounded-lg border border-[var(--line)] px-2.5 py-1.5 font-semibold disabled:opacity-35"
            ><ChevronLeft size={14} /> Previous</button
          >
          <span class="min-w-20 text-center tabular-nums"
            >Page {pageIndex + 1} of {pageCount}</span
          >
          <button
            type="button"
            onclick={() => changePage(pageIndex + 1)}
            disabled={pageIndex >= pageCount - 1}
            class="flex items-center gap-1 rounded-lg border border-[var(--line)] px-2.5 py-1.5 font-semibold disabled:opacity-35"
            >Next <ChevronRight size={14} /></button
          >
        </div>
      </nav>{/if}
  {/snippet}
  {#if splitSegment && !readOnlyVersion}<div
      class="mx-5 mt-4 rounded-xl border border-[var(--line)] bg-[var(--paper)] p-4 sm:mx-7"
    >
      <div class="flex items-center justify-between">
        <strong class="text-sm">Divide this subtitle</strong><button
          onclick={() => (splitSegment = null)}
          aria-label="Close split preview"><X size={16} /></button
        >
      </div>
      {#if splitLoading}<p class="muted mt-2 text-xs" role="status">
          Looking for the times of its words…
        </p>{:else if !splitChoices.length}<p
          class="muted mt-2 text-xs"
          role="status"
        >
          It has one word, or is too short to be divided.
        </p>{:else}<label class="mt-3 block text-xs"
          >Where<select
            bind:value={selectedSplitBoundary}
            aria-label="Where to divide it"
            onchange={chooseSplitBoundary}
            class="input mt-1 w-full"
            ><option value="">Choose a place</option
            >{#each splitChoices as place (place.id)}<option value={place.id}
                >{joinLines(splitSegment.text.slice(0, place.offset))} | {joinLines(
                  splitSegment.text.slice(place.offset)
                )} · {(place.left_end_ms / 1000).toFixed(2)}s</option
              >{/each}</select
          ></label
        >{#if !splitMeasured}<p class="muted mt-2 text-xs">
            The times are worked out from the length of the text. You can change
            them afterwards.
          </p>{/if}{/if}
      {#if selectedSplitBoundary}<div class="mt-3 grid gap-3 sm:grid-cols-2">
          <label class="text-xs"
            >First part<textarea
              bind:value={splitLeft}
              class="input mt-1 w-full"
              rows="3"></textarea></label
          ><label class="text-xs"
            >Second part<textarea
              bind:value={splitRight}
              class="input mt-1 w-full"
              rows="3"></textarea></label
          >
        </div>
        <label class="muted mt-2 flex items-center gap-2 text-xs"
          ><input type="checkbox" bind:checked={splitStartsTurn} /> Second part starts
          a new utterance</label
        ><button
          onclick={applySplit}
          disabled={!splitLeft.trim() || !splitRight.trim()}
          class="mt-3 rounded-lg bg-[var(--action-bg)] px-3 py-2 text-xs font-semibold text-white disabled:opacity-40"
          >Apply split</button
        >{/if}
    </div>{/if}
  {#if editColumn}<div
      class="flex flex-wrap items-center gap-2 border-b border-[var(--line)] px-3 py-1"
    >
      <div
        class="flex gap-1 rounded-lg border border-[var(--line)] p-0.5"
        aria-label="Subtitle edit view"
      >
        <button
          type="button"
          class="rounded-md px-3 py-1 text-xs"
          class:bg-[var(--accent-soft)]={editMode === 'display'}
          aria-pressed={editMode === 'display'}
          disabled={saving}
          onclick={() => changeEditMode('display')}>Display cues</button
        >
        <button
          type="button"
          class="rounded-md px-3 py-1 text-xs"
          class:bg-[var(--accent-soft)]={editMode === 'passages'}
          aria-pressed={editMode === 'passages'}
          disabled={saving || !editColumn.composition_hash || !passages.length}
          onclick={() => changeEditMode('passages')}>Spoken passages</button
        >
      </div>
    </div>{/if}
  {#if sourceAudioUrl}<div
      class="flex flex-wrap items-center gap-3 border-b border-[var(--line)] px-3 py-1 text-xs"
      aria-label="Source playback"
    >
      <button
        class="btn btn-sm btn-secondary"
        onclick={() => void toggleSourcePlayback()}
        aria-label={mediaPlaying
          ? 'Pause source playback'
          : 'Play source playback'}
        >{#if mediaPlaying}<Pause size={14} /> Pause{:else}<Play size={14} /> Play{/if}</button
      >
      <span class="muted tabular-nums"
        >Source · {(reviewTime / 1000).toFixed(1)}s</span
      >
      <button
        class="font-semibold text-[var(--accent)]"
        onclick={() => void showMedia()}
        >{sourceIsVideo
          ? 'Show video & controls'
          : 'Show audio controls'}</button
      >
    </div>{/if}
  <div
    bind:this={rowsViewport}
    data-review-rows
    inert={saving ||
      loading ||
      usingVersion ||
      readOnlyVersion ||
      Boolean(pendingLeave)}
    class="min-h-0 flex-1 overflow-auto"
  >
    {#if loading && !payload}<div class="grid h-full place-items-center">
        <div class="section-label">Aligning subtitle lineage…</div>
      </div>
    {:else if editMode === 'passages'}
      <div class="grid gap-3 p-5 sm:p-7">
        {#each pagedPassages as passage (passage.id)}
          <section
            class="rounded-xl border border-[var(--line)] p-4"
            aria-label={`Spoken passage ${passage.id}`}
          >
            <div class="mb-3 flex items-center justify-between gap-3">
              <strong class="text-sm">Spoken passage {passage.id}</strong>
              <button
                type="button"
                class="text-xs font-semibold"
                onclick={() => setPassageDeleted(passage, !passage.deleted)}
                >{passage.deleted
                  ? 'Restore passage'
                  : 'Delete passage'}</button
              >
            </div>
            {#if passage.deleted}<p class="muted text-sm">
                Deleted in this draft. Restore it here or use Undo.
              </p>{:else}
              <div class="mb-3 grid gap-3 sm:grid-cols-3">
                <label class="text-xs"
                  >Spoken start (ms)<input
                    type="number"
                    min="0"
                    data-review-focus={`passage-${passage.id}-start_ms`}
                    aria-invalid={refusedKeys.get(passage.id) === 'time'}
                    bind:value={passage.start_ms}
                    onfocus={enterField}
                    class="input mt-1 w-full"
                  /></label
                >
                <label class="text-xs"
                  >Spoken end (ms)<input
                    type="number"
                    min="1"
                    data-review-focus={`passage-${passage.id}-end_ms`}
                    aria-invalid={refusedKeys.get(passage.id) === 'time'}
                    bind:value={passage.end_ms}
                    onfocus={enterField}
                    class="input mt-1 w-full"
                  /></label
                >
                <label class="text-xs"
                  >Speaker<input
                    data-review-focus={`passage-${passage.id}-speaker`}
                    bind:value={passage.speaker}
                    onfocus={enterField}
                    class="input mt-1 w-full"
                  /></label
                >
              </div>
              <label class="text-xs"
                >Spoken text<textarea
                  rows="3"
                  data-review-focus={`passage-${passage.id}-text`}
                  aria-invalid={refusedKeys.get(passage.id) === 'text'}
                  bind:value={passage.text}
                  onfocus={enterField}
                  class="input mt-1 w-full"></textarea></label
              >
              <label class="mt-2 flex items-center gap-2 text-xs"
                ><input
                  type="checkbox"
                  checked={passage.starts_new_turn}
                  onchange={(event) => {
                    checkpoint();
                    passage.starts_new_turn = event.currentTarget.checked;
                  }}
                /> Start a new utterance here</label
              >
              <label class="mt-3 block text-xs"
                >Review note<textarea
                  rows="2"
                  data-review-focus={`passage-${passage.id}-review_note`}
                  bind:value={passage.review_note}
                  onfocus={enterField}
                  class="input mt-1 w-full"></textarea></label
              >
              <label class="mt-2 flex items-center gap-2 text-xs"
                ><input
                  type="checkbox"
                  checked={passage.review_state === 'uncertain'}
                  onchange={(event) => {
                    checkpoint();
                    passage.review_state = event.currentTarget.checked
                      ? 'uncertain'
                      : 'clear';
                  }}
                /> Needs another check</label
              >
            {/if}
          </section>
        {/each}
      </div>
    {:else if !visibleRows.length}<div class="grid h-full place-items-center">
        <p class="muted">No comparable subtitle rows are available.</p>
      </div>
    {:else}
      <table class="w-full min-w-[66rem] border-collapse text-sm">
        <thead class="sticky top-0 z-10 bg-[var(--paper-strong)]"
          ><tr
            ><th
              class="w-32 border-b border-r border-[var(--line)] p-3 text-left"
              >Timing</th
            >{#each columns as column (column.artifact_id)}<th
                class="border-b border-r border-[var(--line)] p-3 text-left capitalize last:border-r-0"
                ><span class="block">{column.stage.replaceAll('_', ' ')}</span
                ><span
                  class="muted mt-0.5 block text-xs font-normal normal-case"
                  >{columnLabel(column)}</span
                ></th
              >{/each}</tr
          ></thead
        >
        <tbody
          >{#each pagedRows as row}<tr
              class:changed={row.changed}
              class="align-top"
              ><td
                class="muted border-b border-r border-[var(--line)] p-3 font-mono text-xs"
                >{(row.start_ms / 1000).toFixed(2)}<br />→ {(
                  row.end_ms / 1000
                ).toFixed(2)}</td
              >
              {#each columns as column (column.artifact_id)}<td
                  class="border-b border-r border-[var(--line)] p-3 last:border-r-0"
                  >{#if diffView && column.artifact_id === previousColumn(row)?.artifact_id}<TextDiff
                      before={previousColumnText(row)}
                      after={stageText(row, editArtifactId)}
                      view="before"
                    />{:else if diffView && column.artifact_id === editArtifactId}<TextDiff
                      before={previousColumnText(row)}
                      after={stageText(row, editArtifactId)}
                      view="after"
                    />{:else}<div class="space-y-3">
                      {#each row.cells[column.artifact_id] ?? [] as segment}{@const item =
                          column.artifact_id === editArtifactId
                            ? canonicalSegment(segment)
                            : segment}
                        <div
                          class:needs-review={column.artifact_id ===
                            editArtifactId && segmentNeedsReview(item)}
                          class="rounded-xl border border-[var(--line)] bg-[var(--paper)] p-2.5"
                          class:playing-cue={reviewTime >= item.start_ms &&
                            reviewTime < item.end_ms}
                        >
                          {#if column.artifact_id === editArtifactId && segmentNeedsReview(item)}<div
                              class="mb-2 flex items-start gap-2 rounded-lg bg-[var(--warning-soft)] px-2 py-1.5 text-xs text-[var(--warning)]"
                            >
                              <CircleHelp size={13} class="mt-0.5 shrink-0" />
                              <span class="min-w-0 flex-1">
                                <strong>Needs review</strong>
                                {#if item.review_note}<span class="ml-1"
                                    >{item.review_note}</span
                                  >{/if}
                              </span>
                            </div>{/if}
                          {#if column.artifact_id === editArtifactId && timingOverlaps.has(stageIndex(item))}{@const overlap =
                              timingOverlaps.get(stageIndex(item))!}
                            <p
                              class="mb-2 max-w-[13rem] whitespace-normal rounded-lg border border-[var(--warning)]/40 bg-[var(--warning-soft)] px-2 py-1.5 text-xs"
                            >
                              <strong
                                >Timing overlap · {overlap.overlap_ms} ms.</strong
                              >
                              {overlap.different_speakers
                                ? ' Different speakers may be talking at once.'
                                : ' Check the source audio before adjusting this cue.'}
                              Use Play or Recheck audio below.
                            </p>{/if}
                          {#if column.artifact_id === editArtifactId && editColumn?.limits && captionProblems.has(stageIndex(item))}<p
                              class="mb-2 max-w-[13rem] whitespace-normal rounded-lg border border-[var(--warning)]/40 bg-[var(--warning-soft)] px-2 py-1.5 text-xs"
                            >
                              {captionProblemText(
                                captionProblems.get(stageIndex(item))!,
                                editColumn.limits
                              )}
                            </p>{/if}
                          {#if item.turn_id && stageIndex(item) > 0 && editColumn?.segments[stageIndex(item) - 1]?.turn_id !== item.turn_id}<p
                              class="muted mb-2 text-xs font-semibold"
                            >
                              New utterance
                            </p>{/if}
                          {#if column.artifact_id === editArtifactId}<label
                              class="muted mb-2 flex items-center gap-2 text-xs"
                              ><input
                                type="checkbox"
                                checked={item.starts_new_turn}
                                onchange={(event) => {
                                  checkpoint();
                                  item.starts_new_turn =
                                    event.currentTarget.checked;
                                }}
                              /> Start a new utterance here</label
                            >{/if}
                          {#if column.artifact_id === editArtifactId && ['combined', 'fragment'].includes(item.edit_capabilities?.ownership ?? '')}
                            <details class="muted mb-2 text-xs">
                              <summary class="cursor-pointer"
                                >The whole sentence</summary
                              >
                              {#each item.owned_passages ?? [] as passage (passage.id)}
                                <p class="mt-2 whitespace-pre-wrap">
                                  <strong
                                    >{speakerLabel(passage.speaker) ||
                                      'Unassigned speaker'}</strong
                                  >
                                  · {passage.start_ms}–{passage.end_ms} ms<br
                                  />{passage.text}
                                </p>
                              {/each}
                            </details>
                          {/if}
                          {#if column.artifact_id === editArtifactId}
                            <label class="muted mb-2 block text-xs"
                              >Speaker
                              <input
                                type="text"
                                onfocus={enterField}
                                data-review-focus={`cue-${stageIndex(item)}-speaker`}
                                bind:value={item.speaker}
                                placeholder="Unassigned"
                                class="input input-sm mt-1 w-full"
                              />
                            </label>
                          {:else if speakerLabel(item.speaker)}<div
                              class="mb-2"
                            >
                              <span
                                class="inline-flex rounded-full bg-[var(--accent-soft)] px-2 py-0.5 text-xs font-semibold text-[var(--muted)]"
                                >{speakerLabel(item.speaker)}</span
                              >
                            </div>{/if}
                          {#if column.artifact_id === editArtifactId}<div
                              class="mb-2 grid grid-cols-2 gap-2"
                            >
                              <label class="muted text-xs"
                                >Start ms<input
                                  type="number"
                                  onfocus={enterField}
                                  data-review-focus={`cue-${stageIndex(item)}-start_ms`}
                                  aria-invalid={refusedKeys.get(
                                    recordKey(item)
                                  ) === 'time'}
                                  bind:value={item.start_ms}
                                  class="input input-sm mt-1 w-full"
                                /></label
                              ><label class="muted text-xs"
                                >End ms<input
                                  type="number"
                                  onfocus={enterField}
                                  data-review-focus={`cue-${stageIndex(item)}-end_ms`}
                                  aria-invalid={refusedKeys.get(
                                    recordKey(item)
                                  ) === 'time'}
                                  bind:value={item.end_ms}
                                  class="input input-sm mt-1 w-full"
                                /></label
                              >
                            </div>
                            <textarea
                              onfocus={enterField}
                              aria-label="Subtitle text"
                              data-review-focus={`cue-${stageIndex(item)}-text`}
                              aria-invalid={refusedKeys.get(recordKey(item)) ===
                                'text'}
                              bind:value={item.text}
                              data-subtitle-search-index={searchIndex(item)}
                              rows="3"
                              class="input w-full resize-y leading-relaxed"
                            ></textarea>
                            <div class="mt-2 flex flex-wrap gap-2">
                              <button
                                type="button"
                                onclick={() => previewSegment(item)}
                                disabled={!sourceAudioUrl || !playbackElement()}
                                title={sourceAudioUrl && playbackElement()
                                  ? 'Play this cue from the source recording'
                                  : sourceAudioPreparing
                                    ? 'Source audio is still being prepared'
                                    : !sourceMediaArtifactId
                                      ? 'Attach a recording to play this cue'
                                      : sourceAudioError ||
                                        'Source audio is unavailable'}
                                class="flex items-center gap-1 rounded-lg border border-[var(--line)] px-2 py-1 text-xs disabled:cursor-not-allowed disabled:opacity-40"
                                ><Play size={13} /> Play</button
                              ><button
                                onclick={() => inspectSplit(item)}
                                title="Divide it into two subtitles"
                                class="flex items-center gap-1 rounded-lg border border-[var(--line)] px-2 py-1 text-xs"
                                ><Scissors size={13} /> Split</button
                              ><button
                                onclick={() => mergeNext(item)}
                                disabled={!canMergeNext(item)}
                                title={mergeTitle(item)}
                                class="flex items-center gap-1 rounded-lg border border-[var(--line)] px-2 py-1 text-xs disabled:cursor-not-allowed disabled:opacity-40"
                                ><Merge size={13} /> Merge next</button
                              ><button
                                onclick={() => removeSegment(item)}
                                class="flex items-center gap-1 rounded-lg border border-[var(--danger)]/40 px-2 py-1 text-xs text-[var(--danger)]"
                                ><Trash2 size={13} /> Delete</button
                              >
                              <button
                                onclick={() => openEvidence(item)}
                                disabled={!item.id}
                                aria-expanded={evidencePanelSegmentId ===
                                  item.id}
                                class:active={evidencePanelSegmentId ===
                                  item.id}
                                class="flex items-center gap-1 rounded-lg border border-[var(--line)] px-2 py-1 text-xs disabled:cursor-not-allowed disabled:opacity-40"
                                title={item.id
                                  ? 'Re-transcribe a bounded clip around this cue'
                                  : 'Save this new cue before requesting audio evidence'}
                                ><CircleHelp size={13} /> Recheck audio</button
                              >
                            </div>{:else}<p
                              class="whitespace-pre-wrap leading-relaxed"
                            >
                              {item.text}
                            </p>{/if}
                        </div>{/each}
                    </div>{/if}</td
                >{/each}
            </tr>{/each}</tbody
        >
      </table>
    {/if}
  </div>
  <GuidedTour tourId="subtitle-review" steps={tourSteps} bind:open={tourOpen} />
</ReviewWorkspace>
{#if askToLayOut}<ChoiceDialog
    title="Lay out all subtitles again?"
    description="The text is divided into subtitles anew, by the line length and reading speed of this project. Subtitles that were divided, joined, moved or broken into lines by hand lose that. The present version stays in the list of versions."
    choices={[
      {
        label: 'Lay out again',
        primary: true,
        onselect: () => void layOutAgain()
      }
    ]}
    oncancel={() => (askToLayOut = false)}
    busy={saving}
    {error}
  />{/if}
{#if pendingLeave}<UnsavedChangesDialog
    onsave={saveAndLeave}
    ondiscard={discardAndLeave}
    oncancel={() => (pendingLeave = null)}
    busy={saving}
    {error}
    description="Saving creates a new revision. A failed save keeps this draft open."
  />{/if}

<style>
  .playing-cue {
    outline: 2px solid var(--accent);
    outline-offset: 2px;
  }
  tr.changed > td {
    background: color-mix(in srgb, var(--accent-soft) 22%, transparent);
  }
  .needs-review {
    border-color: color-mix(in srgb, var(--warning) 48%, var(--line));
    box-shadow: 0 0 0 1px color-mix(in srgb, var(--warning) 10%, transparent);
  }
  :is(input, textarea)[aria-invalid='true'] {
    border-color: var(--danger);
    outline: 1px solid var(--danger);
  }
  button.active {
    color: var(--accent);
    background: var(--accent-soft);
  }
</style>
