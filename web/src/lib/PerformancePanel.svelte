<script lang="ts">
  import { changedSettings } from './settings-changes';
  import { onDestroy, onMount, untrack, tick } from 'svelte';
  import { beforeNavigate, goto } from '$app/navigation';
  import { apiJson } from './api';
  import { sessionApi } from './domain-api';
  import type { SettingsPayload } from './api-models';
  import { errorMessage } from './errors';
  import { modalDialog } from './modal-dialog';
  import OwnerChoice from './OwnerChoice.svelte';
  import WorkspacePane from './WorkspacePane.svelte';
  let blocksOpen = $state(false);
  import { invalidationBus, invalidates } from './invalidation';
  import { oneReading } from './one-reading';
  import GenerationCastPanel from './GenerationCastPanel.svelte';
  import ParameterLabel from './ParameterLabel.svelte';
  import type { Character } from './generation-controls';
  import {
    controlFields,
    markupControls,
    setMarkupControl,
    clearMarkupDirections,
    markupSummary,
    markSpokenRange,
    directSpokenRange,
    annotatedTextRuns,
    readMarkup,
    type ControlField
  } from './speech-markup-editor';
  type AnalysisPurpose = 'speakers' | 'delivery' | 'combined';
  type AnalysisPreferences = {
    model_name: string;
    instructions: string;
    context_before: number;
    context_after: number;
    context_max_chars: number;
    batch_size: number;
  };
  const analysisDefaults = (): AnalysisPreferences => ({
    model_name: '',
    instructions: '',
    context_before: 2,
    context_after: 1,
    context_max_chars: 4000,
    batch_size: 12
  });
  const purposeLabel = (purpose: string | undefined) =>
    purpose === 'speakers'
      ? 'Speakers'
      : purpose === 'combined'
        ? 'Speakers and delivery'
        : 'Delivery';
  type Annotation = {
    decision: 'none' | 'steer';
    delivery?: Partial<Record<ControlField, string>>;
    spans?: unknown[];
    events?: unknown[];
    reason?: string;
    locked?: boolean;
    [key: string]: unknown;
  };
  type Unit = {
    id: string;
    ordinal: number;
    text: string;
    spoken_text: string;
    annotation: Annotation | null;
    speech_xml?: string | null;
  };
  type Plan = {
    id: string;
    plan_revision_id: string;
    status: string;
    version: number;
    total: number;
    filtered_total?: number;
    analysed_count: number;
    steered_count: number;
    locked_count: number;
    stale: boolean;
    copied_count?: number;
    skipped_count?: number;
    carried_from_id?: string;
    changed_segment_count?: number | null;
    review_segment_count?: number | null;
    review_segments?: { ordinal: number; id: string }[] | null;
    job_id?: string;
    job_status?: string;
    items?: Unit[];
    settings: {
      purpose?: AnalysisPurpose;
      model_name?: string;
      effective_model_name?: string;
      workflow_kind?: string;
      mode?: string;
      instructions?: string;
      annotation_format?: string;
      context_before?: number;
      context_after?: number;
    };
  };
  /** A plan to copy from: the selected one, or the plan an earlier revision
   * adopted when this revision has none. */
  type CopySource = {
    id: string;
    purpose: AnalysisPurpose;
    annotation_format: string;
  };
  type AncestorPlan = {
    plan_id: string;
    revision_number: number | null;
    purpose: AnalysisPurpose;
    annotation_format: string;
  };
  type Capability = {
    model: string;
    instructions: string;
    semantic_context: string;
    status: string;
  };
  type Preview = {
    transcript: string;
    input: string;
    instructions: string;
    request_options?: Record<string, unknown>;
    report: { status: string; control: string; message: string }[];
    capabilities: Capability;
    parts?: {
      text: string;
      voice?: string;
      voice_source?: string;
      fallback?: boolean;
      input?: string;
      instructions?: string;
      request_options?: Record<string, unknown>;
      report?: { status: string; control: string; message: string }[];
    }[];
  };
  const voiceSourceLabels: Record<string, string> = {
    segment: 'Block voice override',
    span: 'Explicit span voice',
    character: 'Character cast',
    source_speaker: 'Source speaker cast',
    category: 'Category default',
    narrator: 'Narrator',
    inherited: 'Project voice',
    base: 'Project voice',
    mixed: 'Combined assignments'
  };
  let {
    sessionId,
    revisionId,
    initialOpen = false,
    busy = false,
    onchanged
  }: {
    sessionId: string;
    revisionId: string;
    initialOpen?: boolean;
    busy?: boolean;
    onchanged?: () => void;
  } = $props();
  let pending = $state(false),
    error = $state(''),
    message = $state('');
  let ancestorPlan = $state<AncestorPlan | null>(null);
  // Replaced plans are many after some edits, so they are listed when asked for.
  let showEarlier = $state(false),
    earlierCount = $state(0);
  let history = $state<Plan[]>([]),
    selected = $state<Plan | null>(null),
    capability = $state<Capability | null>(null);
  let stored = $state<SettingsPayload | null>(null);
  let general = $state(''),
    contextMode = $state('off'),
    before = $state(2),
    after = $state(1),
    maxChars = $state(4000);
  let enabled = $state(false),
    casting = $state(false),
    vocalizations = $state(false),
    settingsBaseline = $state('');
  let analysisPurpose = $state<AnalysisPurpose>(untrack(() => 'speakers'));
  let analysisPreferences = $state<
    Record<AnalysisPurpose, AnalysisPreferences>
  >({
    speakers: analysisDefaults(),
    delivery: analysisDefaults(),
    combined: analysisDefaults()
  });
  let offset = $state(0),
    filter = $state('all');
  let unitId = $state(''),
    draft = $state<Annotation>({ decision: 'none' }),
    xml = $state(''),
    xmlMode = $state(false),
    locked = $state(true),
    unlock = $state(false);
  let advanced = $state(false),
    jsonBuffer = $state(''),
    parseError = $state(''),
    editorBaseline = $state('');
  let preview = $state<Preview | null>(null),
    previewKey = $state('');
  let opened = $state(untrack(() => initialOpen)),
    externalRevision = $state(0);
  // Something changed elsewhere while the page was loading or saving.
  let changedMeanwhile = $state(false);
  /** A newer list waits until the open block is saved or discarded. */
  let listWaits = false;
  let characters = $state<Character[]>([]),
    speaker = $state(''),
    category = $state('unspecified');
  let textArea = $state<HTMLTextAreaElement>(),
    selectionStart = $state(0),
    selectionEnd = $state(0);
  let analysisOpen = $state(false);
  let analysisSection = $state<HTMLDetailsElement>();
  let phraseDirection = $state('');
  let selectionHistory = $state<string[]>([]);
  const textRuns = $derived(annotatedTextRuns(xml));
  const characterNames = $derived(
    new Map(characters.map((item) => [item.id, item.display_name]))
  );
  let navigation = $state<(() => void | Promise<unknown>) | null>(null),
    acceptMissing = $state(false);
  let routeNavigation = $state(false);
  let allowRouteNavigation = false;
  let castPanel = $state<{
    draftState: () => { dirty: boolean; blocked: boolean; valid: boolean };
    saveChanges: () => Promise<boolean>;
    discardChanges: () => void;
  }>();
  const castDraft = $derived(castPanel?.draftState());
  let alive = true,
    serial = 0,
    previewSerial = 0;
  const base = $derived(
    `/sessions/${encodeURIComponent(sessionId)}/performance-plans`
  );
  const currentUnit = $derived(
    selected?.items?.find((item) => item.id === unitId)
  );
  const editable = $derived(selected?.status === 'draft' && !selected.stale);
  // Generation reads the saved settings, not unsaved toggles: directions only
  // with adopted speech directions on, speakers also with casting on.
  const savedDirections = $derived(
    Boolean(stored?.effective.performance_enabled)
  );
  const savedCasting = $derived(Boolean(stored?.effective.casting_enabled));

  function blockCount(count: number): string {
    return `${count} block${count === 1 ? '' : 's'}`;
  }

  let wantedBlock = $state<number | null>(null);
  /**
   * Show a block by its number. Removed blocks have a number and no entry here,
   * so a block stands at the place of its number or some places before it.
   */
  async function goToBlock(number: number) {
    const ordinal = Math.max(0, Math.trunc(number) - 1);
    filter = 'all';
    let low = 0,
      high = Math.min(ordinal, Math.max(0, (selected?.total ?? 1) - 1)),
      place = high;
    while (low <= high) {
      // Without its page the search would ask for the same one for ever.
      if (!(await load(selected?.id, Math.floor(place / 20) * 20, false)))
        return;
      const first = selected?.items?.[0]?.ordinal;
      const last = selected?.items?.at(-1)?.ordinal;
      if (first === undefined || last === undefined) return;
      if (first > ordinal) high = offset - 1;
      else if (last < ordinal) low = offset + 20;
      else break;
      place = Math.floor((low + high) / 2);
    }
    const unit =
      selected?.items?.find((item) => item.ordinal >= ordinal) ??
      selected?.items?.at(-1);
    if (!unit) return;
    selectUnit(unit.id);
    wantedBlock = unit.ordinal + 1;
  }
  const blocked = $derived(pending || busy);
  // Reading goes on while a job of the project runs.
  const unreadable = $derived(pending);
  const settingsKey = $derived(
    JSON.stringify({
      general,
      contextMode,
      before,
      after,
      maxChars,
      enabled,
      casting,
      vocalizations,
      analysisPreferences
    })
  );
  const settingsDirty = $derived(
    Boolean(stored) && settingsKey !== settingsBaseline
  );
  const editorKey = $derived(
    JSON.stringify({
      content: xmlMode ? xml : draft,
      locked,
      invalid: parseError ? jsonBuffer : ''
    })
  );
  const editorDirty = $derived(
    Boolean(currentUnit) && editorKey !== editorBaseline
  );
  const requestKey = $derived(
    JSON.stringify({
      editorKey,
      settingsKey,
      unitId,
      plan: selected?.id,
      model: capability?.model,
      storedRevision: stored?.revision,
      externalRevision
    })
  );
  const previewStale = $derived(Boolean(preview) && previewKey !== requestKey);
  const controls = $derived(
    xmlMode ? markupControls(xml) : (draft.delivery ?? {})
  );
  const summaries = $derived(
    xmlMode
      ? markupSummary(xml)
      : [
          ...(draft.spans ?? []).map(
            (item) => `Phrase: ${JSON.stringify(item)}`
          ),
          ...(draft.events ?? []).map(
            (item) => `Event: ${JSON.stringify(item)}`
          )
        ]
  );
  const total = $derived(selected?.filtered_total ?? selected?.total ?? 0);
  const validWindows = $derived(
    [before, after, maxChars].every(Number.isInteger) &&
      before >= 0 &&
      before <= 20 &&
      after >= 0 &&
      after <= 20 &&
      maxChars >= 0 &&
      maxChars <= 16000
  );
  const validAnalysis = $derived(
    Object.values(analysisPreferences).every(
      (value) =>
        [
          value.context_before,
          value.context_after,
          value.context_max_chars,
          value.batch_size
        ].every(Number.isInteger) &&
        value.context_before >= 0 &&
        value.context_before <= 20 &&
        value.context_after >= 0 &&
        value.context_after <= 20 &&
        value.context_max_chars >= 0 &&
        value.context_max_chars <= 16000 &&
        value.batch_size >= 1 &&
        value.batch_size <= 32
    )
  );
  const service = $derived(
    String(stored?.effective.service ?? stored?.effective.tts_service ?? '')
  );
  const model = $derived(
    String(
      stored?.effective.model ??
        stored?.effective.tts_model ??
        stored?.effective.xtts_model ??
        ''
    )
  );
  beforeNavigate((event) => {
    if (
      allowRouteNavigation ||
      event.willUnload ||
      !(editorDirty || settingsDirty || castDraft?.dirty)
    )
      return;
    const target = event.to?.url;
    if (
      !target ||
      (target.pathname === event.from?.url.pathname &&
        target.search === event.from?.url.search)
    )
      return;
    event.cancel();
    routeNavigation = true;
    navigation = async () => {
      allowRouteNavigation = true;
      try {
        await goto(target, { replaceState: event.type === 'popstate' });
      } finally {
        allowRouteNavigation = false;
      }
    };
  });
  onMount(() =>
    invalidationBus.subscribe((change) => {
      if (
        !change.progressOnly &&
        (invalidates(change, 'generation', sessionId) ||
          invalidates(change, 'workflow', sessionId) ||
          invalidates(change, 'voices'))
      ) {
        externalRevision++;
        if (pending) changedMeanwhile = true;
        else if (opened) void loadQuietly();
      }
    })
  );
  $effect(() => {
    if (pending || !changedMeanwhile) return;
    changedMeanwhile = false;
    if (opened) void untrack(loadQuietly);
  });
  onDestroy(() => {
    alive = false;
    serial++;
    previewSerial++;
  });

  /** Whether the open block has text that only this page holds. */
  export function hasBlockDraft(): boolean {
    return editorDirty;
  }
  // The speech was prepared again: its drafts are read, and the block that
  // was open belongs to the old one.
  let readFor = untrack(() => revisionId);
  $effect(() => {
    if (revisionId === readFor) return;
    readFor = revisionId;
    untrack(() => {
      selected = null;
      selectUnit('');
      message = '';
      navigation = null;
      listWaits = false;
      if (opened) void load(undefined, 0, false);
    });
  });

  function selectUnit(id: string) {
    unitId = id;
    const unit = selected?.items?.find((item) => item.id === id);
    draft = $state.snapshot(unit?.annotation ?? { decision: 'none' });
    xml = unit?.speech_xml ?? '';
    xmlMode = Boolean(xml);
    locked = unit?.annotation?.locked ?? true;
    unlock = false;
    parseError = '';
    jsonBuffer = JSON.stringify(draft, null, 2);
    editorBaseline = JSON.stringify({
      content: xmlMode ? xml : draft,
      locked,
      invalid: ''
    });
    preview = null;
    advanced = false;
    selectionStart = 0;
    selectionEnd = 0;
    phraseDirection = '';
    selectionHistory = [];
  }
  async function navigate(next: () => void | Promise<unknown>) {
    if (blocksOpen && window.matchMedia('(max-width: 900px)').matches) {
      blocksOpen = false;
      await tick();
    }
    routeNavigation = false;
    if (editorDirty) navigation = next;
    else void next();
  }
  let settingsInForce: Record<string, unknown> = {};
  function applySettings(settings: SettingsPayload) {
    general = String(settings.effective.generation_prompt ?? '');
    contextMode = String(settings.effective.tts_context_mode ?? 'off');
    before = Number(settings.effective.performance_context_before ?? 2);
    after = Number(settings.effective.performance_context_after ?? 1);
    maxChars = Number(settings.effective.performance_context_max_chars ?? 4000);
    enabled = Boolean(settings.effective.performance_enabled);
    casting = Boolean(settings.effective.casting_enabled);
    vocalizations = Boolean(settings.effective.performance_allow_vocalizations);
    const saved = settings.effective.speech_analysis_preferences as
      Partial<Record<AnalysisPurpose, AnalysisPreferences>> | undefined;
    analysisPreferences = {
      speakers: { ...analysisDefaults(), ...saved?.speakers },
      delivery: { ...analysisDefaults(), ...saved?.delivery },
      combined: { ...analysisDefaults(), ...saved?.combined }
    };
    // What is shown for a setting that nobody has set counts as set that way.
    settingsInForce = {
      tts_context_mode: contextMode,
      performance_context_before: before,
      performance_context_after: after,
      performance_context_max_chars: maxChars,
      performance_enabled: enabled,
      casting_enabled: casting,
      performance_allow_vocalizations: vocalizations,
      ...settings.effective,
      speech_analysis_preferences: $state.snapshot(analysisPreferences)
    };
    settingsBaseline = JSON.stringify({
      general,
      contextMode,
      before,
      after,
      maxChars,
      enabled,
      casting,
      vocalizations,
      analysisPreferences
    });
  }
  /** Whether what was read is on the page now: a newer request may have replaced it. */
  async function load(
    planId?: string,
    newOffset = offset,
    preserve = true,
    quietly = false
  ): Promise<boolean> {
    const request = ++serial;
    if (!quietly) {
      pending = true;
      error = '';
    }
    // The page stays in use during a quiet reload: what a person saved or
    // opened meanwhile is newer than this answer.
    let known = stored;
    const shown = selected;
    const overtaken = () => {
      if (!quietly || (!pending && stored === known && selected === shown))
        return false;
      changedMeanwhile = true;
      return true;
    };
    try {
      const [listing, settings, dictionary] = await Promise.all([
        apiJson<{
          items: Plan[];
          capabilities: Capability;
          ancestor_adopted_plan?: AncestorPlan | null;
          superseded_count?: number;
        }>(
          `${base}?limit=100&plan_revision_id=${encodeURIComponent(revisionId)}&include_superseded=${showEarlier}`
        ),
        sessionApi.settings(sessionId, 'tts'),
        apiJson<{ characters: Character[] }>(
          `/sessions/${encodeURIComponent(sessionId)}/generation-controls`
        )
      ]);
      if (!alive || request !== serial) return false;
      if (overtaken()) return false;
      history = listing.items;
      earlierCount = listing.superseded_count ?? 0;
      ancestorPlan = listing.ancestor_adopted_plan ?? null;
      capability = listing.capabilities;
      characters = dictionary.characters;
      // Asked now, not before the request: in a quiet reload the page stays in use.
      const keepSettings = settingsDirty;
      if (!keepSettings) applySettings(settings);
      // A draft based on an old revision must conflict instead of overwriting another client's settings.
      if (!keepSettings || !stored) stored = settings;
      known = stored;
      const id = planId ?? selected?.id ?? history[0]?.id;
      if (id) {
        const result = await apiJson<Plan>(
          `${base}/${encodeURIComponent(id)}?offset=${newOffset}&limit=20&filter=${filter}`
        );
        if (!alive || request !== serial) return false;
        if (overtaken()) return false;
        const oldUnit = unitId,
          oldPlan = selected?.id,
          keepEditor = preserve && editorDirty;
        if (
          quietly &&
          keepEditor &&
          !result.items?.some((unit) => unit.id === oldUnit)
        ) {
          message =
            'The block you are editing is no longer in this list. Your draft is kept: save or discard it to see the new list.';
          listWaits = true;
          return true;
        }
        const oldVersion = selected?.version;
        const wasStale = selected?.stale;
        listWaits = false;
        selected = result;
        offset = newOffset;
        if (
          keepEditor &&
          oldPlan === result.id &&
          result.items?.some((unit) => unit.id === oldUnit)
        ) {
          // Keep the revision the draft was based on; save must surface a conflict after concurrent changes.
          // The same goes for a plan that has become stale: the draft stays
          // editable to be copied, and saving it is refused by the server.
          if (result.stale && !wasStale) {
            selected = { ...selected!, stale: false };
            listWaits = true;
          }
          if (oldVersion !== result.version) {
            selected = { ...result, version: oldVersion ?? result.version };
            message =
              'The saved version changed. Your editor draft is preserved; save will check for conflicts.';
          }
        } else
          selectUnit(
            result.items?.some((unit) => unit.id === oldUnit)
              ? oldUnit
              : (result.items?.[0]?.id ?? '')
          );
      } else selected = null;
      return true;
    } catch (caught) {
      if (alive && request === serial && !quietly) error = errorMessage(caught);
      return false;
    } finally {
      if (alive && request === serial && !quietly) pending = false;
    }
  }
  function discardBlock() {
    selectUnit(unitId);
    if (!listWaits) return;
    message = '';
    void loadQuietly();
  }
  /** Something changed elsewhere: read again without taking the page away. */
  const loadQuietly = oneReading(async () => {
    // Asked again here: this one may have waited for an earlier one while work began.
    if (pending) changedMeanwhile = true;
    else await load(undefined, offset, true, true);
  });
  async function action<T>(
    path: string,
    body: unknown,
    method = 'POST'
  ): Promise<T> {
    return apiJson<T>(base + path, {
      method,
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    });
  }
  async function saveSettings() {
    if (!stored || !validWindows || !validAnalysis) return false;
    pending = true;
    error = '';
    try {
      const result = await sessionApi.patchSettings(
        sessionId,
        'tts',
        stored.revision,
        changedSettings(
          {
            generation_prompt: general,
            tts_context_mode: contextMode,
            performance_context_before: before,
            performance_context_after: after,
            performance_context_max_chars: maxChars,
            performance_enabled: enabled,
            casting_enabled: casting,
            performance_allow_vocalizations: vocalizations,
            speech_analysis_preferences: $state.snapshot(analysisPreferences)
          },
          settingsInForce
        )
      );
      stored = result;
      applySettings(result);
      message =
        'Generation defaults saved. Running requests retain their snapshot.';
      onchanged?.();
      return true;
    } catch (caught) {
      error = errorMessage(caught);
      return false;
    } finally {
      pending = false;
    }
  }
  function setControl(field: ControlField, value: string) {
    selectionHistory = [];
    try {
      if (xmlMode) xml = setMarkupControl(xml, field, value);
      else {
        const delivery = { ...draft.delivery, [field]: value };
        draft = {
          ...draft,
          delivery,
          decision:
            Object.values(delivery).some(Boolean) ||
            draft.spans?.length ||
            draft.events?.length
              ? 'steer'
              : 'none'
        };
        jsonBuffer = JSON.stringify(draft, null, 2);
      }
      parseError = '';
    } catch (caught) {
      parseError = errorMessage(caught);
    }
  }
  function editAdvanced(value: string) {
    selectionHistory = [];
    try {
      if (xmlMode) {
        xml = value;
        readMarkup(xml);
      } else {
        jsonBuffer = value;
        const parsed = JSON.parse(value);
        if (!parsed || !['none', 'steer'].includes(parsed.decision))
          throw new Error('Annotation needs decision none or steer.');
        draft = parsed;
        locked = Boolean(parsed.locked);
      }
      parseError = '';
    } catch (caught) {
      parseError = errorMessage(caught);
    }
  }
  function itemPayload() {
    if (parseError) throw new Error(parseError);
    return xmlMode
      ? { speech_xml: xml, locked, reason: draft.reason ?? '' }
      : { annotation: { ...draft, locked } };
  }
  async function saveAnnotation() {
    if (!selected || !currentUnit || !editable) return false;
    pending = true;
    error = '';
    message = '';
    try {
      await action(
        `/${selected.id}`,
        {
          expected_version: selected.version,
          unlock_locked: unlock,
          items: [{ segment_id: currentUnit.id, ...itemPayload() }]
        },
        'PATCH'
      );
      await load(selected.id, offset, false);
      message =
        'Block directions and speaker assignments saved. Spoken words are unchanged.';
      return true;
    } catch (caught) {
      error = errorMessage(caught);
      return false;
    } finally {
      pending = false;
    }
  }
  function selectedSource(): CopySource | null {
    return selected
      ? {
          id: selected.id,
          purpose: selected.settings.purpose ?? 'delivery',
          annotation_format: selected.settings.annotation_format ?? 'pssml'
        }
      : null;
  }
  function copySummary(result: Plan): string {
    const review = result.total - result.analysed_count;
    return `Copied ${result.copied_count ?? 0} of ${result.total} block${result.total === 1 ? '' : 's'}; ${review} need${review === 1 ? 's' : ''} review.`;
  }
  async function create(
    mode: 'manual' | 'passive' | 'llm',
    source: CopySource | null = null,
    keepUnchanged = false
  ) {
    if (!validWindows || !validAnalysis) return;
    if (settingsDirty && !(await saveSettings())) return;
    pending = true;
    error = '';
    message = '';
    const purpose = source
      ? source.purpose
      : mode === 'manual'
        ? 'combined'
        : analysisPurpose;
    try {
      const result = await action<Plan>('', {
        expected_plan_revision_id: revisionId,
        mode,
        purpose,
        annotation_format: source ? source.annotation_format : 'xml',
        ...$state.snapshot(
          analysisPreferences[source ? source.purpose : analysisPurpose]
        ),
        allow_vocalizations: vocalizations,
        ...(source ? { copy_from_id: source.id } : {}),
        ...(source && keepUnchanged ? { keep_unchanged: true } : {})
      });
      filter = 'all';
      await load(result.id, 0, false);
      const copied = source ? `${copySummary(result)} ` : '';
      message =
        mode === 'llm'
          ? `${copied}${purposeLabel(purpose)} analysis queued. Review the result before adopting it.`
          : mode === 'passive'
            ? `${copied}Passive analysis is ready for an MCP worker to claim. No model or speech service was started.`
            : source
              ? `${copied}Review the remaining blocks, then adopt the draft.`
              : 'Editable speech-direction draft created.';
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      pending = false;
    }
  }
  async function compilePreview() {
    if (!selected || !currentUnit) return;
    const key = requestKey,
      request = ++previewSerial;
    pending = true;
    error = '';
    try {
      const payload = itemPayload();
      const result = await action<Preview>(`/${selected.id}/preview`, {
        segment_id: currentUnit.id,
        ...(xmlMode ? { speech_xml: xml } : payload),
        generation_prompt: general,
        context_mode: contextMode,
        context_before: before,
        context_after: after,
        context_max_chars: maxChars,
        allow_vocalizations: vocalizations,
        casting_enabled: casting,
        performance_enabled: enabled
      });
      if (alive && request === previewSerial && key === requestKey) {
        preview = result;
        previewKey = key;
      }
    } catch (caught) {
      if (alive && request === previewSerial) error = errorMessage(caught);
    } finally {
      if (alive && request === previewSerial) pending = false;
    }
  }
  async function adopt() {
    if (!selected) return;
    if (editorDirty && !(await saveAnnotation())) return;
    if (settingsDirty && !(await saveSettings())) return;
    pending = true;
    error = '';
    try {
      await action(`/${selected.id}/adopt`, {
        expected_version: selected.version,
        accept_unanalysed: acceptMissing,
        enable: true
      });
      await load(selected.id, offset, false);
      message = `${purposeLabel(selected.settings.purpose)} adopted for future generation.`;
      onchanged?.();
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      pending = false;
    }
  }
  async function resumeAnalysis() {
    if (!selected) return;
    pending = true;
    error = '';
    try {
      await action(`/${selected.id}/analyse`, {});
      await load(selected.id);
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      pending = false;
    }
  }
  function clearDirections() {
    selectionHistory = [];
    if (xmlMode) xml = clearMarkupDirections(xml);
    else {
      draft = { decision: 'none', locked };
      jsonBuffer = JSON.stringify(draft, null, 2);
    }
    parseError = '';
  }
  function markSelection() {
    try {
      const updated = markSpokenRange(
        xml,
        selectionStart,
        selectionEnd,
        speaker,
        category
      );
      selectionHistory = [...selectionHistory.slice(-19), xml];
      xml = updated;
      parseError = '';
      error = '';
    } catch (caught) {
      error = errorMessage(caught);
    }
  }
  function directSelection() {
    try {
      const updated = directSpokenRange(
        xml,
        selectionStart,
        selectionEnd,
        phraseDirection
      );
      selectionHistory = [...selectionHistory.slice(-19), xml];
      xml = updated;
      phraseDirection = '';
      parseError = '';
      error = '';
    } catch (caught) {
      error = errorMessage(caught);
    }
  }
  function selectTextRun(start: number, end: number) {
    if (!textArea) return;
    selectionStart = start;
    selectionEnd = end;
    textArea.focus();
    textArea.setSelectionRange(start, end);
    // Preview clicks must refresh the speaker picker even though the selected
    // offsets have just been recorded programmatically.
    updateSelection(true);
  }
  function updateSelection(force = false) {
    const start = textArea?.selectionStart ?? 0;
    const end = textArea?.selectionEnd ?? 0;
    // Changing focus to a speaker picker can deliver a late textarea select
    // event. Keep the user's explicit speaker choice if the range is unchanged.
    if (!force && start === selectionStart && end === selectionEnd) return;
    selectionStart = start;
    selectionEnd = end;
    const runs = textRuns.filter(
      (run) => run.start < selectionEnd && run.end > selectionStart
    );
    if (runs.length && runs.every((run) => run.speaker === runs[0].speaker)) {
      speaker = runs[0].speaker;
      category = runs[0].category;
    }
  }
  function namedSummary(summary: string) {
    const character = characters.find((item) =>
      summary.startsWith(`Speaker: ${item.id}`)
    );
    return character
      ? summary.replace(
          `Speaker: ${character.id}`,
          `Speaker: ${character.display_name}`
        )
      : summary;
  }
  onMount(() => {
    blocksOpen = window.matchMedia('(min-width: 901px)').matches;
  });
</script>

<svelte:window
  onbeforeunload={(event) => {
    if (editorDirty || settingsDirty || castDraft?.dirty)
      event.preventDefault();
  }}
/>
<details
  open={opened}
  class="annotation-workspace speech-controls mt-5 border-t border-[var(--line)] pt-5 sm:rounded-2xl sm:border sm:p-4"
  ontoggle={(event) => {
    opened = event.currentTarget.open;
    if (event.currentTarget.open && !stored && !pending) void load();
  }}
>
  <summary class="cursor-pointer font-semibold"
    >Speakers and delivery <span class="muted ml-2 text-xs"
      >Optional analysis and draft review</span
    ></summary
  >
  <div class="panel-body mt-4 space-y-5">
    <p class="muted text-sm">
      Select words in a block to label dialogue, choose a speaker or direct a
      phrase. Save each block, then adopt the reviewed draft for future audio.
      To change the spoken wording, open <a
        class="underline"
        href={`/sessions/${encodeURIComponent(sessionId)}/generation?inspect=speech`}
        >Generation</a
      >.
      {selected?.settings.workflow_kind === 'voiceover'
        ? ' Voiceover parts share their block’s timing window.'
        : ''}
    </p>
    {#if error}<p class="text-sm text-[var(--danger)]" role="alert">
        {error}
      </p>{/if}
    {#if message}<p class="muted text-sm" role="status">{message}</p>{/if}
    {#snippet options()}
      <GenerationCastPanel
        bind:this={castPanel}
        {sessionId}
        {service}
        {model}
        sessionVoice={String(stored?.effective.voice ?? '')}
        {busy}
        onchanged={(items) => {
          characters = items;
          preview = null;
          onchanged?.();
        }}
      />
      <details class="rounded-xl border border-[var(--line)] p-4">
        <summary class="cursor-pointer font-semibold"
          >Generation defaults</summary
        >
        <fieldset disabled={blocked} class="mt-4 space-y-3">
          <legend class="mb-2 font-semibold">Generation defaults</legend>
          <label class="block text-sm"
            ><ParameterLabel
              section="speech"
              name="general-direction"
              label="General speech direction"
              description="Project-wide narration guidance for future recordings. Local block or phrase directions add more specific guidance. Preview model request explains what the selected speech model can actually use."
            /><textarea
              aria-label="General speech direction"
              class="input mt-1 w-full"
              rows="2"
              maxlength="4000"
              bind:value={general}
              placeholder="Natural, restrained narration."></textarea></label
          >
          <div class="grid gap-3 sm:grid-cols-2">
            <label class="text-sm"
              ><ParameterLabel
                section="speech"
                name="speech-context"
                label="Context sent to speech model"
                description="Sends neighbouring accepted text as background to speech models that support semantic context. Only the current block should be spoken. This is separate from the context used by AI analysis. Preview model request shows what your model receives."
              /><select class="input mt-1 w-full" bind:value={contextMode}
                ><option value="off">Off</option><option value="before"
                  >Preceding text</option
                ><option value="both">Preceding and following text</option
                ></select
              ></label
            >
            <p class="muted text-xs self-center">
              Only supporting models receive semantic context. Preview shows
              what the selected model can encode or approximate.
            </p>
          </div>
          {#if contextMode !== 'off'}
            <div class="grid gap-3 sm:grid-cols-3">
              <label class="text-sm"
                >Before (blocks)<input
                  class="input mt-1 w-full"
                  type="number"
                  min="0"
                  max="20"
                  bind:value={before}
                /></label
              ><label class="text-sm"
                >After (blocks)<input
                  class="input mt-1 w-full"
                  type="number"
                  min="0"
                  max="20"
                  bind:value={after}
                /></label
              ><label class="text-sm"
                >Context character limit<input
                  class="input mt-1 w-full"
                  type="number"
                  min="0"
                  max="16000"
                  bind:value={maxChars}
                /></label
              >
            </div>{/if}
          <label class="flex items-center gap-2 text-sm"
            ><input type="checkbox" bind:checked={enabled} />Use adopted speech
            directions</label
          >
          <p class="muted text-sm">
            Voice mode: {casting ? 'Multiple voices' : 'One voice'}.
            <a
              class="underline"
              href={`/sessions/${sessionId}/voice#voice-setup`}
              >Change voice mode</a
            >
          </p>
          <label class="flex items-center gap-2 text-sm"
            ><input type="checkbox" bind:checked={vocalizations} />Allow
            explicitly requested vocalizations</label
          >
          <div class="flex flex-wrap items-center gap-2">
            <button
              class="btn btn-secondary"
              disabled={!stored ||
                !validWindows ||
                !validAnalysis ||
                !settingsDirty}
              onclick={() => void saveSettings()}
              >Save generation defaults</button
            >{#if settingsDirty}<span class="text-xs text-[var(--warning)]"
                >Unsaved settings</span
              ><button
                class="btn btn-secondary"
                onclick={() => {
                  if (stored) applySettings(stored);
                }}>Discard settings changes</button
              >{/if}
          </div>
        </fieldset>
      </details>
      <details
        bind:this={analysisSection}
        bind:open={analysisOpen}
        class="rounded-xl border border-[var(--line)] p-3"
      >
        <summary class="cursor-pointer font-semibold"
          >AI &amp; passive analysis <span class="muted ml-2 text-xs"
            >Optional</span
          ></summary
        >
        <p class="muted mt-3 text-sm">
          Analyse uses the configured LLM to propose speaker labels or delivery
          directions. Review its draft here before adopting it. For manual work,
          use Create manual draft below. Prepare passive analysis waits for an
          MCP client.
        </p>
        <fieldset disabled={blocked || !validWindows} class="mt-3 space-y-3">
          <label class="block text-sm"
            ><ParameterLabel
              section="speech"
              name="analysis-pass"
              label="Analysis pass"
              description="Analyse starts your configured LLM, or the named model override, and may use a paid provider. It proposes a draft for this task; you review and adopt it separately. Prepare passive analysis creates a task for an MCP client without starting a model in Pandrator. Manual drafts need neither."
            /><select class="input mt-1 w-full" bind:value={analysisPurpose}>
              <option value="speakers">Identify speakers</option>
              <option value="delivery">Add delivery directions</option>
              <option value="combined"
                >Identify speakers and add directions together</option
              >
            </select></label
          >
          <p class="muted text-xs">
            {analysisPurpose === 'speakers'
              ? 'Keep every spoken word and existing delivery direction. Use existing source labels or assign speakers manually when no analysis is needed.'
              : analysisPurpose === 'combined'
                ? 'One call uses the model and settings below for both tasks. Separate pass settings stay saved. Spoken words remain unchanged.'
                : 'Keep every spoken word and speaker assignment. Add delivery directions for the selected speech model.'}
          </p>
          <label class="block text-sm"
            >Analysis guidance<textarea
              class="input mt-1 w-full"
              rows="2"
              maxlength="6000"
              bind:value={analysisPreferences[analysisPurpose].instructions}
              placeholder={analysisPurpose === 'speakers'
                ? 'Identify speakers only where the text and context support them.'
                : 'Direct only where context changes how a line should be spoken.'}
            ></textarea></label
          >
          <OwnerChoice
            ><label class="block text-sm"
              >Analysis model <span class="muted text-xs"
                >Blank uses the configured default</span
              ><input
                class="input mt-1 w-full"
                bind:value={analysisPreferences[analysisPurpose].model_name}
                maxlength="255"
              /></label
            ></OwnerChoice
          >
          <p class="muted text-xs">
            Analysis uses the model above, or the configured default. Passive
            analysis lets an MCP client claim and submit work without starting a
            model. Both produce a draft for review and leave the words
            unchanged.
          </p>
          <div class="grid gap-3 sm:grid-cols-2">
            <label class="text-sm"
              >Preceding blocks<input
                class="input mt-1 w-full"
                type="number"
                min="0"
                max="20"
                bind:value={analysisPreferences[analysisPurpose].context_before}
              /></label
            >
            <label class="text-sm"
              >Following blocks<input
                class="input mt-1 w-full"
                type="number"
                min="0"
                max="20"
                bind:value={analysisPreferences[analysisPurpose].context_after}
              /></label
            >
            <label class="text-sm"
              >Context character limit<input
                class="input mt-1 w-full"
                type="number"
                min="0"
                max="16000"
                bind:value={
                  analysisPreferences[analysisPurpose].context_max_chars
                }
              /></label
            >
            <label class="text-sm"
              >Blocks per request<input
                class="input mt-1 w-full"
                type="number"
                min="1"
                max="32"
                bind:value={analysisPreferences[analysisPurpose].batch_size}
              /></label
            >
          </div>
          <div class="flex flex-wrap gap-2">
            <button
              class="btn btn-primary"
              disabled={!validAnalysis}
              onclick={() => navigate(() => create('llm'))}
              >Analyse {analysisPurpose === 'speakers'
                ? 'speakers'
                : analysisPurpose === 'combined'
                  ? 'speakers and delivery'
                  : 'delivery'}</button
            ><button
              class="btn btn-secondary"
              disabled={!validAnalysis}
              onclick={() => navigate(() => create('passive'))}
              >Prepare passive analysis</button
            >
          </div>
        </fieldset>
      </details>
    {/snippet}
    <div
      class="flex flex-wrap items-end gap-2 border-t border-[var(--line)] pt-4"
    >
      <h4 class="mr-auto font-semibold">Annotation drafts</h4>

      <button
        class="btn btn-secondary"
        disabled={blocked}
        onclick={() => navigate(() => create('manual'))}
        >Create manual draft</button
      >
      <button
        class="btn btn-secondary"
        onclick={() => {
          if (analysisSection) {
            analysisSection.open = true;
            analysisSection.scrollIntoView({ block: 'start' });
          }
        }}>AI / MCP analysis</button
      >{#if selected && !selected.stale}<button
          class="btn btn-secondary"
          disabled={blocked}
          onclick={() => navigate(() => create('manual', selectedSource()))}
          >Copy for editing</button
        >{/if}<button
        class="btn btn-secondary"
        disabled={unreadable}
        onclick={() => void load()}>Refresh</button
      >
    </div>
    {#if ancestorPlan && !history.some((plan) => plan.status === 'adopted')}<div
        role="status"
        class="space-y-2 rounded-xl border border-[var(--line)] p-3 text-sm"
        data-testid="performance-ancestor-plan"
      >
        <p>
          This speech plan has no adopted speaker or delivery plan, but {ancestorPlan.revision_number
            ? `revision ${ancestorPlan.revision_number}`
            : 'an earlier revision'} had one. Copy it to keep every block that still
          matches. Blocks that were split, merged or rewritten need review.
        </p>
        <button
          class="btn btn-secondary"
          disabled={blocked}
          onclick={() => {
            const source = ancestorPlan;
            if (source)
              navigate(() =>
                create('manual', {
                  id: source.plan_id,
                  purpose: source.purpose,
                  annotation_format: source.annotation_format
                })
              );
          }}>Copy earlier plan</button
        >
      </div>{/if}
    {#if history.length}<label class="block text-sm"
        >Annotation draft<select
          class="input mt-1 w-full"
          disabled={unreadable}
          value={selected?.id ?? ''}
          onchange={(event) => {
            const id = event.currentTarget.value;
            // Until the question about unsaved changes is answered.
            event.currentTarget.value = selected?.id ?? '';
            navigate(() => load(id, 0, false));
          }}
          >{#each selected && !history.some((plan) => plan.id === selected?.id) ? [...history, selected] : history as plan}<option
              value={plan.id}
              >{purposeLabel(plan.settings.purpose)} · {plan.status} · {plan.steered_count}
              directed / {plan.total} blocks{plan.stale
                ? ' · stale'
                : ''}</option
            >{/each}</select
        ></label
      >{/if}
    {#if !showEarlier && earlierCount}<button
        class="btn btn-secondary"
        disabled={unreadable}
        onclick={() => {
          showEarlier = true;
          void load();
        }}>Show earlier plans ({earlierCount})</button
      >{/if}
    {#if selected}
      <p class="muted text-sm">
        {selected.analysed_count} of {selected.total}
        annotated · {selected.locked_count}
        protected{selected.job_status
          ? ` · Analysis ${selected.job_status}`
          : ''}.
      </p>
      {#if selected.job_id}<a class="text-sm underline" href="/activity"
          >Open analysis job</a
        >{/if}
      {#if selected.stale}<div
          role="status"
          class="space-y-2 text-sm text-[var(--warning)]"
          data-testid="performance-stale-plan"
        >
          {#if selected.status === 'adopted' && (selected.changed_segment_count ?? 0) > 0}<p
            >
              {blockCount(selected.changed_segment_count ?? 0)} changed since adoption.
              {#if selected.review_segment_count}{@const listed =
                  selected.review_segments ?? []}
                {selected.review_segment_count}
                {selected.review_segment_count === 1 ? 'needs' : 'need'} a new speaker
                plan review before generation: {selected.review_segment_count ===
                1
                  ? 'block'
                  : 'blocks'}
                {#each listed as segment, index (segment.ordinal)}{index
                    ? ', '
                    : ''}<button
                    type="button"
                    class="font-semibold underline"
                    disabled={blocked}
                    onclick={() =>
                      navigate(() => goToBlock(segment.ordinal + 1))}
                    >#{segment.ordinal + 1}</button
                  >{/each}{selected.review_segment_count > listed.length
                  ? ` and ${selected.review_segment_count - listed.length} more`
                  : ''}.{/if} Every other block keeps its entry. A neighbour of an
              edited block may still deserve a look: copy the plan to review it again,
              since a copy keeps only blocks whose text and neighbours are unchanged.
            </p>{:else if selected.status === 'adopted' && selected.changed_segment_count === 0}<p
            >
              Block settings such as voice or pauses changed since adoption.
              Every entry still fits{savedDirections
                ? ', so generation still uses this plan.'
                : savedCasting
                  ? '. Generation uses its speakers; its directions apply once Use adopted speech directions is on and saved.'
                  : '. Generation uses it once Use adopted speech directions is on and saved.'}
            </p>{:else if selected.status === 'adopted'}<p>
              This plan was adopted for another version of the speech, not the
              one now in use, so generation does not use it. {selected.plan_revision_id ===
              revisionId
                ? 'Copying it keeps every block whose text and neighbours are unchanged, so only the rest need review.'
                : 'The version in use offers to copy it when it has no adopted plan of its own.'}
            </p>{:else}<p>
              The speech changed after this draft was made, so it can no longer
              be adopted. Copying it keeps every block whose text and neighbours
              are unchanged, so only the rest need review.
            </p>{/if}
          {#if selected.plan_revision_id === revisionId}<div
              class="flex flex-wrap gap-2"
            >
              <button
                class="btn btn-secondary"
                disabled={blocked}
                onclick={() =>
                  navigate(() => create('manual', selectedSource()))}
                >Copy unchanged blocks</button
              ><button
                class="btn btn-secondary"
                disabled={blocked || !validAnalysis}
                onclick={() =>
                  navigate(() => create('llm', selectedSource(), true))}
                >Copy and analyse the rest</button
              >
            </div>{/if}
        </div>{/if}
      {#snippet blockNavigation()}
        <label class="block text-sm"
          >Show blocks<select
            class="input mt-1 w-full"
            disabled={unreadable}
            value={filter}
            onchange={(event) => {
              const value = event.currentTarget.value;
              event.currentTarget.value = filter;
              navigate(() => {
                filter = value;
                return load(selected?.id, 0, false);
              });
            }}
            ><option value="all">All blocks</option><option value="directed"
              >Directed</option
            ><option value="unreviewed">Unannotated</option><option
              value="locked">Protected</option
            ><option value="dialogue">Dialogue</option><option
              value="unresolved">Unresolved speakers</option
            ></select
          ></label
        >
        <!-- svelte-ignore a11y_no_noninteractive_tabindex (Keyboard users must be able to scroll this list after its buttons are disabled.) -->
        <nav
          aria-label="Speech blocks"
          tabindex="0"
          class="max-h-48 overflow-auto rounded-xl border border-[var(--line)] divide-y divide-[var(--line)]"
        >
          {#each selected?.items ?? [] as unit}<button
              class="block w-full p-3 text-left text-sm hover:bg-[var(--accent-soft)]"
              class:bg-[var(--accent-soft)]={unitId === unit.id}
              aria-current={unitId === unit.id ? 'true' : undefined}
              disabled={unreadable}
              onclick={() => navigate(() => selectUnit(unit.id))}
              ><span class="font-medium">#{unit.ordinal + 1}</span> · {unit
                .annotation?.decision === 'steer'
                ? 'Directed'
                : unit.annotation
                  ? 'Reviewed'
                  : 'Unannotated'}{unit.annotation?.locked
                ? ' · Protected'
                : ''}<span class="block truncate">{unit.spoken_text}</span
              ></button
            >{/each}
        </nav>
        <div class="flex flex-wrap items-center gap-2 text-xs">
          <button
            class="btn"
            disabled={unreadable || !offset}
            onclick={() =>
              navigate(() =>
                load(selected?.id, Math.max(0, offset - 20), false)
              )}>Previous blocks</button
          ><span
            >{total ? offset + 1 : 0}–{Math.min(offset + 20, total)} of {total}</span
          ><button
            class="btn"
            disabled={unreadable || offset + 20 >= total}
            onclick={() =>
              navigate(() => load(selected?.id, offset + 20, false))}
            >Next blocks</button
          >
          <form
            class="flex items-center gap-2"
            onsubmit={(event) => {
              event.preventDefault();
              const number = wantedBlock;
              if (number) void navigate(() => goToBlock(number));
            }}
          >
            <label class="flex items-center gap-2"
              >Go to block <input
                type="number"
                min="1"
                bind:value={wantedBlock}
                disabled={unreadable}
                class="input input-sm w-24"
              /></label
            >
          </form>
        </div>
      {/snippet}
      {#snippet blockEditor()}
        <div
          class="annotation-editor min-h-0 min-w-0 flex-1 space-y-4 overflow-auto p-4"
        >
          {#if currentUnit}
            <h4 class="font-semibold">
              Block {currentUnit.ordinal + 1}
              <span class="muted text-xs font-normal"
                >{editable
                  ? 'Editable draft'
                  : 'Read only · copy for editing'}</span
              >
            </h4>
            <label class="block text-sm font-medium"
              >Accepted spoken text <span class="muted text-xs font-normal"
                >Select words to mark dialogue or direct a phrase</span
              ><textarea
                class="input mt-1 w-full whitespace-pre-wrap"
                rows="8"
                readonly
                value={currentUnit.spoken_text}
                bind:this={textArea}
                onselect={() => {
                  updateSelection();
                }}></textarea></label
            >
            {#if xmlMode && textRuns.length}
              <section
                class="rounded-xl border border-[var(--line)] bg-[var(--paper)] p-4"
                aria-label="Annotated text preview"
              >
                <h5 class="muted mb-3 text-xs font-semibold">
                  Annotated text. Select a marked phrase to find its words
                </h5>
                <p class="whitespace-pre-wrap text-base leading-loose">
                  {#each textRuns as run}{#if run.dialogue || run.speaker || run.direction}<button
                        class="annotation-phrase"
                        class:dialogue={run.dialogue}
                        title={`${run.speaker ? (characterNames.get(run.speaker) ?? (run.speaker === '__narrator' ? 'Narrator' : run.speaker)) : run.dialogue ? 'Dialogue' : 'Phrase'}${run.direction ? ` · ${run.direction}` : ''}`}
                        onclick={() => selectTextRun(run.start, run.end)}
                        >{run.text}</button
                      >{:else}{run.text}{/if}{/each}
                </p>
              </section>
            {/if}
            {#if draft.reason}<p class="muted text-xs">
                Rationale: {draft.reason}
              </p>{/if}
            {#if xmlMode && editable}<fieldset
                disabled={blocked}
                class="rounded-xl border border-[var(--line)] p-4 flex flex-wrap items-end gap-3"
              >
                <legend class="px-1 text-sm font-semibold"
                  ><ParameterLabel
                    section="speech"
                    name="selection"
                    label="Selected words"
                    description="Select words in the accepted text above, then mark them as dialogue, assign a speaker or add a phrase direction. To change an existing speaker, select the complete marked turn. Saving annotations preserves the accepted wording."
                  /></legend
                >
                <p class="w-full text-sm muted" aria-live="polite">
                  {selectionEnd > selectionStart
                    ? `“${currentUnit.spoken_text.slice(selectionStart, selectionEnd)}”`
                    : 'Select some words above to enable these tools.'}
                </p>
                <label class="min-w-40 flex-1 text-sm"
                  >Selected words belong to<select
                    class="input mt-1 w-full"
                    bind:value={speaker}
                    ><option value="">Unnamed dialogue</option><option
                      value="__narrator">Narrator</option
                    >{#each characters as character}<option value={character.id}
                        >{character.display_name}</option
                      >{/each}</select
                  ></label
                >{#if !speaker}<label class="text-sm"
                    >Voice category<select
                      class="input mt-1 w-full"
                      bind:value={category}
                      ><option value="unspecified">Unknown</option><option
                        value="male">Male</option
                      ><option value="female">Female</option><option
                        value="androgynous">Androgynous</option
                      ></select
                    ></label
                  >{/if}<button
                  class="btn btn-secondary"
                  disabled={selectionEnd <= selectionStart}
                  onclick={markSelection}>Mark selected text</button
                >
                {#if selectionHistory.length}<button
                    class="btn btn-secondary"
                    onclick={() => {
                      xml = selectionHistory.at(-1)!;
                      selectionHistory = selectionHistory.slice(0, -1);
                      parseError = '';
                      error = '';
                    }}>Undo selection change</button
                  >{/if}
                <div
                  class="flex w-full flex-wrap items-end gap-3 border-t border-[var(--line)] pt-3"
                >
                  <label class="min-w-40 flex-1 text-sm"
                    >Direction for selected words<textarea
                      class="input mt-1 w-full"
                      rows="2"
                      maxlength="1200"
                      bind:value={phraseDirection}
                      placeholder="For example: quietly, as an aside."
                    ></textarea></label
                  >
                  <button
                    class="btn btn-secondary"
                    disabled={selectionEnd <= selectionStart ||
                      !phraseDirection.trim()}
                    onclick={directSelection}>Direct selected words</button
                  >
                </div>
              </fieldset>{/if}
            <fieldset
              disabled={blocked || !editable || Boolean(parseError)}
              class="grid gap-3 sm:grid-cols-2"
            >
              <label class="block text-sm sm:col-span-2"
                >Block delivery direction<textarea
                  class="input mt-1 w-full"
                  rows="2"
                  maxlength="1200"
                  value={controls.instruction ?? ''}
                  oninput={(event) =>
                    setControl('instruction', event.currentTarget.value)}
                  placeholder="Add a local direction; other controls remain active."
                ></textarea></label
              >
              {#each controlFields.filter((field) => field !== 'instruction') as field}<label
                  class="block text-sm"
                  >{field[0].toUpperCase() +
                    field.slice(1)}{#if field === 'emotion'}<input
                      class="input mt-1 w-full"
                      maxlength="80"
                      value={controls[field] ?? ''}
                      oninput={(event) =>
                        setControl(field, event.currentTarget.value)}
                      placeholder="No local emotion"
                    />{:else}<select
                      class="input mt-1 w-full"
                      value={controls[field] ?? ''}
                      onchange={(event) =>
                        setControl(field, event.currentTarget.value)}
                      ><option value="">No local override</option
                      >{#each field === 'pace' ? ['natural', 'slower', 'brisk'] : field === 'cadence' ? ['continuing', 'concluding', 'questioning', 'contrast'] : ['light', 'moderate', 'strong'] as option}<option
                          value={option}>{option}</option
                        >{/each}</select
                    >{/if}</label
                >{/each}
              <div class="sm:col-span-2 flex flex-wrap gap-3 items-center">
                <label class="flex items-center gap-2 text-sm"
                  ><input type="checkbox" bind:checked={locked} />Protect this
                  block from analysis</label
                ><button class="btn btn-secondary" onclick={clearDirections}
                  >Clear block directions</button
                >
              </div>
            </fieldset>
            <p class="muted text-xs">
              Clearing local directions keeps speaker assignments and the
              general narration guidance.
            </p>
            {#if summaries.length}<ul
                class="rounded-xl bg-[var(--accent-soft)] p-3 text-xs space-y-1"
                aria-label="Active phrase, dialogue and event controls"
              >
                {#each summaries as summary}<li class="break-words">
                    {namedSummary(summary)}
                  </li>{/each}
              </ul>{/if}
            <details bind:open={advanced} class="text-sm">
              <summary class="cursor-pointer"
                >{xmlMode ? 'XML annotation' : 'Advanced pSSML JSON'}
                {editable ? '' : '· read only'}</summary
              ><textarea
                class="input mt-2 w-full font-mono text-xs"
                aria-label={xmlMode ? 'XML annotation' : 'Annotation JSON'}
                rows="10"
                readonly={!editable}
                disabled={blocked}
                value={xmlMode ? xml : jsonBuffer}
                oninput={(event) => editAdvanced(event.currentTarget.value)}
                spellcheck="false"></textarea>
              <p class="muted mt-1 text-xs">
                {xmlMode
                  ? '<ins> and <em> contain directions, never spoken words. Keep the segment ID and extracted transcript unchanged.'
                  : 'This legacy annotation shares its state with the controls above.'}
              </p>
            </details>
            {#if parseError}<p
                role="alert"
                class="text-sm text-[var(--danger)]"
              >
                {parseError}
              </p>{/if}
            {#if currentUnit.annotation?.locked && editable}<label
                class="flex items-center gap-2 text-sm"
                ><input type="checkbox" bind:checked={unlock} />Authorize
                changing this protected annotation</label
              >{/if}
            <div class="flex flex-wrap items-center gap-2">
              {#if editable}<button
                  class="btn btn-primary"
                  disabled={blocked ||
                    Boolean(parseError) ||
                    (Boolean(currentUnit.annotation?.locked) && !unlock)}
                  onclick={() => void saveAnnotation()}
                  >Save block annotations</button
                >{#if editorDirty}<button
                    class="btn btn-secondary"
                    disabled={blocked}
                    onclick={discardBlock}>Discard block changes</button
                  >{/if}{/if}<button
                class="btn btn-secondary"
                disabled={blocked || !validWindows || Boolean(parseError)}
                onclick={() => void compilePreview()}
                >Preview model request</button
              >{#if editorDirty}<span class="text-xs text-[var(--warning)]"
                  >Unsaved block changes</span
                >{/if}
            </div>
            {#if preview}<section
                aria-label="Compiled model request"
                class="rounded-xl border border-[var(--line)] p-3 space-y-3"
              >
                <p class="font-medium text-sm">
                  {previewStale
                    ? 'Preview is out of date — compile it again.'
                    : 'Preview of these editor settings · no audio generated'}
                </p>
                {#if !previewStale}{#each preview.report ?? [] as item}<p
                      class="text-xs"
                    >
                      <strong>{item.status}</strong> · {item.message}
                    </p>{/each}{#each preview.parts ?? [] as part, index}<div
                      class="text-xs rounded-lg bg-[var(--accent-soft)] p-2"
                    >
                      <strong
                        >Part {index + 1}: {part.voice ||
                          'project voice'}</strong
                      >
                      · {voiceSourceLabels[part.voice_source ?? 'base'] ??
                        part.voice_source}{part.fallback ? ' · fallback' : ''}
                      <p class="mt-1 whitespace-pre-wrap">{part.text}</p>
                    </div>{/each}
                  <details>
                    <summary class="cursor-pointer text-xs"
                      >Exact provider input</summary
                    >
                    {#each preview.parts?.length ? preview.parts : [preview] as request, index}
                      {#if (preview.parts?.length ?? 0) > 1}<p
                          class="mt-3 text-xs font-semibold"
                        >
                          Part {index + 1}
                        </p>{/if}
                      {#if request.instructions}<p
                          class="mt-2 text-xs font-semibold"
                        >
                          Instructions
                        </p>
                        <pre
                          class="max-h-72 overflow-auto whitespace-pre-wrap break-words text-xs">{request.instructions}</pre>{/if}
                      <p class="mt-2 text-xs font-semibold">Input</p>
                      <pre
                        class="max-h-72 overflow-auto whitespace-pre-wrap break-words text-xs">{request.input}</pre>
                      {#if request.request_options && Object.keys(request.request_options).length}<p
                          class="mt-2 text-xs font-semibold"
                        >
                          Request options
                        </p>
                        <pre
                          class="max-h-72 overflow-auto whitespace-pre-wrap break-words text-xs">{JSON.stringify(
                            request.request_options,
                            null,
                            2
                          )}</pre>{/if}
                    {/each}
                  </details>{/if}
              </section>{/if}
          {/if}
        </div>
      {/snippet}
      <div class="flex justify-end">
        <button
          class="btn"
          aria-expanded={blocksOpen}
          onclick={() => (blocksOpen = !blocksOpen)}
          >{blocksOpen ? 'Hide' : 'Show'} blocks & filters</button
        >
      </div>
      <div class="annotation-workspace-area">
        <WorkspacePane
          bind:open={blocksOpen}
          title="Blocks & filters"
          side="left"
          >{#snippet tools()}{@render blockNavigation()}{/snippet}{@render blockEditor()}</WorkspacePane
        >
      </div>
      {#if editable}<div class="border-t border-[var(--line)] pt-4 space-y-3">
          <p class="muted text-sm">
            Adopting applies this draft to future recordings. Existing takes
            stay available; changed blocks can be regenerated from Generation.
          </p>
          {#if selected.analysed_count < selected.total}<label
              class="flex items-center gap-2 text-sm"
              ><input type="checkbox" bind:checked={acceptMissing} />Accept {selected.total -
                selected.analysed_count} unanalysed blocks as they are</label
            >{/if}
          <div class="flex flex-wrap gap-2">
            <button
              class="btn btn-primary"
              disabled={blocked ||
                Boolean(parseError) ||
                (selected.analysed_count < selected.total && !acceptMissing)}
              onclick={() => void adopt()}
              >{editorDirty || settingsDirty
                ? 'Save changes and adopt'
                : selected.settings.purpose === 'speakers'
                  ? 'Adopt speaker assignments'
                  : selected.settings.purpose === 'combined'
                    ? 'Adopt speakers and directions'
                    : 'Adopt speech directions'}</button
            >{#if selected.settings.mode === 'llm'}<button
                class="btn"
                disabled={blocked}
                onclick={() => void resumeAnalysis()}>Resume analysis</button
              >{/if}
          </div>
        </div>{/if}
    {:else}<p class="muted text-sm">
        Create a manual draft, analyse speakers or delivery, or prepare work for
        a passive MCP client.
      </p>{/if}
    <section
      class="border-t border-[var(--line)] pt-5 space-y-4"
      aria-label="Workspace options"
    >
      <h4 class="font-semibold">Workspace options</h4>
      {@render options()}
    </section>
    {#if capability}<p class="muted text-xs">
        Model: {capability.model || 'not selected'} · Directions: {capability.instructions}
        · Context: {capability.semantic_context}. Encoded controls still need an
        audio listening check.
      </p>{/if}
    {#if selected}
      <details class="text-xs muted">
        <summary class="cursor-pointer">Saved analysis configuration</summary>
        <p class="mt-2 whitespace-pre-wrap">
          {purposeLabel(selected.settings.purpose)} · {selected.settings.mode ??
            'manual'} · Model: {selected.settings.effective_model_name ||
            selected.settings.model_name ||
            'Configured default'} · {selected.settings.context_before ?? 2} before
          / {selected.settings.context_after ?? 1} after. {selected.settings
            .instructions || 'No extra analysis guidance.'}
        </p>
      </details>
    {/if}
  </div>
</details>
{#if navigation}<dialog
    use:modalDialog={{
      onclose: () => {
        if (!pending) navigation = null;
      }
    }}
    aria-labelledby="speech-draft-title"
    class="compact-confirmation m-auto w-[calc(100vw-2rem)] max-w-md max-h-[calc(100dvh-2rem)] overflow-y-auto rounded-2xl border border-[var(--line)] bg-[var(--paper-strong)] p-5 shadow-lg space-y-4"
  >
    <h3 id="speech-draft-title" class="font-semibold">
      {routeNavigation
        ? 'Save your changes before leaving?'
        : 'Save this block before leaving?'}
    </h3>
    <p class="muted text-sm">
      {routeNavigation
        ? 'You have unsaved speech directions, generation defaults, or character assignments. Save them or discard the changes before switching sections.'
        : 'The block has unsaved directions or speaker assignments. Generation-default changes stay in their own draft.'}
    </p>
    {#if error}<p role="alert" class="text-sm text-[var(--danger)]">
        {error}
      </p>{/if}
    <div class="flex flex-wrap gap-2">
      <button
        class="btn btn-primary"
        disabled={blocked ||
          Boolean(parseError) ||
          (routeNavigation &&
            (!validWindows ||
              castDraft?.blocked ||
              castDraft?.valid === false))}
        onclick={async () => {
          const next = navigation;
          if (
            routeNavigation &&
            castDraft?.dirty &&
            !(await castPanel?.saveChanges())
          )
            return;
          if (editorDirty && !(await saveAnnotation())) return;
          if (routeNavigation && settingsDirty && !(await saveSettings()))
            return;
          navigation = null;
          await next?.();
        }}>Save and continue</button
      ><button
        class="btn"
        disabled={unreadable}
        onclick={() => {
          const next = navigation;
          selectUnit(unitId);
          if (routeNavigation) {
            if (stored) applySettings(stored);
            castPanel?.discardChanges();
          }
          navigation = null;
          void next?.();
        }}>Discard and continue</button
      ><button
        class="btn"
        disabled={unreadable}
        onclick={() => (navigation = null)}>Stay here</button
      >
    </div>
  </dialog>{/if}

<style>
  .annotation-workspace {
    margin-top: 0;
    padding: 0;
    border: 0;
  }
  .annotation-workspace > summary {
    display: none;
  }
  .annotation-workspace > .panel-body {
    margin-top: 0;
  }
  .annotation-workspace-area {
    display: flex;
    height: max(30rem, 65dvh);
    min-height: 0;
  }
  .annotation-phrase {
    border-radius: 0.3rem;
    text-align: left;
    background: var(--accent-soft);
    text-decoration: underline;
    text-decoration-style: dotted;
    text-underline-offset: 0.25rem;
  }
  .annotation-phrase.dialogue {
    box-shadow: inset 0 -0.15rem
      color-mix(in srgb, var(--accent) 35%, transparent);
  }
  .annotation-phrase:focus-visible {
    outline: 2px solid var(--accent);
    outline-offset: 2px;
  }
</style>
