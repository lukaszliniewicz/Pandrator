<script lang="ts">
  import { apiTimestamp } from './run-metrics';
  import { onDestroy, onMount, tick, untrack } from 'svelte';
  import { page as route } from '$app/state';
  import {
    ArrowLeft,
    Filter,
    FolderPlus,
    Library,
    LoaderCircle,
    Play,
    Plus,
    Search,
    SlidersHorizontal,
    WandSparkles,
    X
  } from '@lucide/svelte';
  import { settingApi, voiceApi } from './admin-api';
  import { sessionApi } from './domain-api';
  import type { SpeechCatalogueScope } from './speech-catalogue-api';
  import { serviceMatches } from './tts-provider-policy';
  import { ApiError } from './api';
  import { errorMessage } from './errors';
  import { changesVoices, invalidationBus } from './invalidation';
  import type {
    TtsCompactCatalogue,
    TtsService,
    TtsSettingsValue,
    VoiceRecord
  } from './api-models';
  import {
    emptyVoiceProfile,
    voiceFacetLabel,
    voiceOriginLabel,
    voiceLibraryApi,
    type CatalogVoice,
    type VoiceCatalogPage,
    type VoiceCollection,
    type VoiceProfile
  } from './voice-library-api';
  import ChoiceDialog from './ChoiceDialog.svelte';
  import DialogError from './DialogError.svelte';
  import { guardEditorNavigation } from './editor-navigation';
  import VoiceManager from './VoiceManager.svelte';
  import VoiceProfileEditor from './VoiceProfileEditor.svelte';
  import VoiceDesignDialog from './VoiceDesignDialog.svelte';
  import AudioPlayer from './AudioPlayer.svelte';
  import { modalFocus } from './modal-focus';
  import VoiceComparison from './VoiceComparison.svelte';
  import {
    defaultTargets,
    isDefaultVoice,
    ownLanguage,
    withSavedDefaultVoice
  } from './voice-defaults';
  import {
    voiceLanguageName,
    readinessLabel,
    bestBinding,
    setupHref
  } from './voice-presentation';

  let {
    initialService = '',
    initialModel = '',
    currentModel = '',
    initialVoice = '',
    initialView,
    embedded = false,
    workspaceId,
    sessionId,
    onselect,
    onvoicepublished
  }: {
    initialService?: string;
    initialModel?: string;
    /** The model in use where the voice is chosen, not a filter. */
    currentModel?: string;
    initialVoice?: string;
    initialView?: 'references' | 'prebuilt';
    embedded?: boolean;
    workspaceId?: string;
    sessionId?: string;
    onselect?: (voice: CatalogVoice) => void;
    onvoicepublished?: (
      providerVoiceId: string,
      from?: { service_id: string; model?: string | null }
    ) => void;
  } = $props();
  let query = $state('');
  let language = $state('');
  let origin = $state('');
  let accent = $state('');
  let category = $state('');
  let pitch = $state('');
  let useCase = $state('');
  let texture = $state('');
  let perceivedAge = $state('');
  let deliveryPreset = $state('');
  let tag = $state('');
  let collectionId = $state('');
  // My voices, or the voices of the service while there are none of my own.
  let defaultKind = $state('managed');
  let kind = $state('managed');
  let service = $state('');
  let model = $state('');
  let readyOnly = $state(false);
  let reviewedOnly = $state(false);
  let sort = $state('relevance');
  let filtersOpen = $state(false);
  let page = $state<VoiceCatalogPage | null>(null);
  let collections = $state<VoiceCollection[]>([]);
  const scope: SpeechCatalogueScope = $derived({ workspaceId, sessionId });
  const writeWorkspaceId = $derived(page?.workspace_id);
  const canEdit = $derived(Boolean(page?.can_edit && writeWorkspaceId));
  let services = $state<TtsService[]>([]);
  let voices = $state<VoiceRecord[]>([]);
  /** The saved speech services, for whoever may change them. */
  let savedServices = $state<TtsService[] | null>(null);
  let savingDefault = $state(false);
  let defaultsSaved = 0;
  let loading = $state(false);
  let error = $state('');
  let notice = $state('');
  let detail = $state<CatalogVoice | null>(null);
  const designedRegistrations = $derived(
    Object.entries(
      voices.find((item) => item.id === detail?.id)?.metadata_json?.providers ??
        {}
    ).filter(
      ([, registration]) => registration.resource_kind === 'designed_voice'
    )
  );
  const defaultLanguage = $derived(detail ? ownLanguage(detail) : '');
  const defaultFor = $derived(
    savedServices && detail ? defaultTargets(detail, services) : []
  );
  const isDefault = $derived(
    isDefaultVoice(savedServices ?? [], defaultFor, defaultLanguage)
  );
  let editing = $state(false);
  let samplesOpen = $state(false);
  let editName = $state('');
  let editDescription = $state('');
  let editCategory = $state('unspecified');
  let profile = $state<VoiceProfile>(emptyVoiceProfile());
  let editBaseline = $state('');
  let saving = $state(false);
  // Somebody else changed the open voice while its form holds unsaved text.
  let changedElsewhere = $state(false);
  let collectionName = $state('');
  let collectionForm = $state(false);
  let collectionBusy = $state(false);
  let designerOpen = $state(false);
  let redesignVoice = $state<CatalogVoice | null>(null);
  let compare = $state<CatalogVoice[]>([]);
  let comparisonOpen = $state(false);
  let bulkMode = $state(false);
  let bulkVoices = $state<CatalogVoice[]>([]);
  let bulkCollectionId = $state('');
  let renameId = $state('');
  let selectedVariants = $state<Record<string, string>>({});
  const voiceGroups = $derived.by(() => {
    const groups = new Map<string, CatalogVoice[]>();
    for (const voice of page?.items ?? []) {
      const key =
        voice.reference.kind === 'provider'
          ? `provider:${voice.reference.voice}:${voice.name}`
          : voice.key;
      const entries = groups.get(key) ?? [];
      entries.push(voice);
      groups.set(key, entries);
    }
    return [...groups.entries()].map(([key, variants]) => ({
      key,
      variants,
      voice:
        variants.find((voice) => voice.key === selectedVariants[key]) ??
        variants.find((voice) =>
          voice.compatibility.some((binding) => binding.ready)
        ) ??
        variants[0]
    }));
  });
  let filterPanel = $state<HTMLElement>();
  $effect(() => {
    if (!filtersOpen || !filterPanel) return;
    const focus = modalFocus(filterPanel, {
      onclose: () => (filtersOpen = false)
    });
    return () => focus?.destroy?.();
  });
  let playing = $state('');
  let pendingClose = $state<{
    action: () => void;
    // The sample tools stay open, so what is unsaved there is not at stake.
    keepsSamples?: boolean;
    error?: string;
  } | null>(null);
  let sampleTools = $state<VoiceManager>();
  let initialized = $state(false);
  let sequence = 0;
  let auxiliarySequence = 0;
  let collectionsSequence = 0;
  let alive = true;
  let opener: HTMLButtonElement | null = null;
  let scrollY = 0;
  let libraryRoot: HTMLDivElement;
  let scrollContainer: HTMLElement | null = null;
  const dirty = $derived(
    editing &&
      JSON.stringify({ editName, editDescription, editCategory, profile }) !==
        editBaseline
  );
  // Recordings and corrected transcripts are kept by the sample tools only.
  const samplesUnsaved = $derived(sampleTools?.hasUnsaved() ?? false);
  const parameters = $derived({
    query,
    language,
    origin,
    accent,
    voice_category: category,
    pitch,
    texture,
    perceived_age: perceivedAge,
    delivery_preset: deliveryPreset,
    tag,
    use_case: useCase,
    collection_id: collectionId,
    kind,
    service_id: service,
    model,
    ready_only: readyOnly,
    reviewed_only: reviewedOnly,
    sort
  });
  const selectedService = $derived(
    service ? services.find((s) => serviceMatches(s, service)) : undefined
  );
  const filterCount = $derived(
    [
      language,
      origin,
      accent,
      category,
      pitch,
      texture,
      useCase,
      perceivedAge,
      deliveryPreset,
      tag,
      kind !== defaultKind,
      service !== initialService && service,
      model !== initialModel && model,
      readyOnly,
      reviewedOnly
    ].filter(Boolean).length
  );
  const kindLabels = $derived({
    managed: 'My voices',
    provider: selectedService
      ? `Voices of ${selectedService.name}`
      : 'Voices of the services',
    all: 'All voices'
  } as Record<string, string>);
  const narrowed = $derived(
    Boolean(
      query || collectionId || filterCount - Number(kind !== defaultKind) > 0
    )
  );
  const languages = $derived(Object.keys(page?.facets.language ?? {}).sort());
  const origins = $derived(Object.keys(page?.facets.origin ?? {}).sort());
  function openDesigner(voice: CatalogVoice | null = null) {
    if (!canEdit) return;
    redesignVoice = voice;
    designerOpen = true;
  }

  let firstLook = true;
  let loadedFor = '';
  let loadedTyping = '';
  /** What the list that is shown was asked for. */
  let shownFor = $state('');
  /** What is typed letter by letter; everything else is chosen. */
  const typed = $derived(JSON.stringify([query, accent, tag]));
  let underWay: Promise<void> | undefined;
  /** Shown until the list could be read again. */
  let readAgainError = '';
  function load(cursor?: string): Promise<void> {
    return (underWay = readPage(cursor));
  }
  /** What is asked for now. The page knows by it when the filters have changed. */
  function wantedPage(cursor?: string) {
    loadedFor = JSON.stringify(parameters);
    loadedTyping = typed;
    return { ...parameters, limit: 100, cursor };
  }
  async function readPage(cursor?: string): Promise<void> {
    const ticket = ++sequence;
    const request = wantedPage(cursor);
    const asked = loadedFor;
    loading = true;
    error = '';
    try {
      const result = await voiceLibraryApi.query(request, scope);
      if (!alive || ticket !== sequence) return;
      const nothingOfMine =
        firstLook &&
        request.kind === 'managed' &&
        !result.total &&
        !query &&
        !collectionId &&
        filterCount === 0;
      firstLook = false;
      if (nothingOfMine) {
        defaultKind = kind = 'provider';
        return load();
      }
      page =
        cursor && page && !result.cursor_reset
          ? { ...result, items: [...page.items, ...result.items] }
          : result;
      shownFor = asked;
    } catch (caught) {
      if (alive && ticket === sequence) {
        error = errorMessage(caught);
        loadedFor = '';
      }
    } finally {
      if (alive && ticket === sequence) loading = false;
    }
  }
  /** After a change: as many voices as are open now, so that nobody is moved back to the top. */
  async function readAgain(): Promise<void> {
    // Another one may begin while this waits; to overtake it would leave it loading.
    for (let waited; waited !== underWay;) await (waited = underWay);
    const open = page?.items.length ?? 0;
    if (!open) return load();
    const ticket = ++sequence;
    const request = wantedPage();
    const asked = loadedFor;
    const current = () => alive && ticket === sequence;
    try {
      let result = await voiceLibraryApi.query(request, scope);
      let items = result.items;
      while (current() && result.next_cursor && items.length < open) {
        result = await voiceLibraryApi.query(
          { ...request, cursor: result.next_cursor },
          scope
        );
        items = result.cursor_reset
          ? result.items
          : [...items, ...result.items];
      }
      if (!current()) return;
      page = { ...result, items, cursor_reset: page?.cursor_reset };
      shownFor = asked;
      if (error === readAgainError) error = '';
      readAgainError = '';
    } catch (caught) {
      if (!current()) return;
      error = readAgainError = errorMessage(caught);
      loadedFor = '';
    }
  }
  $effect(() => {
    const wanted = JSON.stringify(parameters);
    if (!initialized || wanted === loadedFor) return;
    // Only typing asks for several lists in a row.
    const wait = typed === loadedTyping ? 0 : 200;
    const timeout = setTimeout(() => void load(), wait);
    return () => clearTimeout(timeout);
  });
  async function savedVoice(id: string) {
    const result = await voiceLibraryApi.query(
      { query: id, kind: 'managed', limit: 1 },
      scope
    );
    return result.items.find((voice) => voice.id === id);
  }
  /** The open voice as it is saved now. Unsaved text stays until it is given up. */
  async function readDetail(giveUpText = false) {
    if (detail?.kind !== 'managed') return;
    const { id, name } = detail;
    const found = await savedVoice(id);
    // Saving shows the new state itself.
    if (!alive || detail?.id !== id || saving) return;
    if (!giveUpText && (dirty || (!found && samplesUnsaved))) {
      changedElsewhere = found?.revision !== detail.revision;
      return;
    }
    changedElsewhere = false;
    if (!found) {
      leaveDetail();
      notice = `${name} is no longer in the library.`;
      return;
    }
    detail = found;
    if (editing) edit();
  }
  async function refreshDetail() {
    await Promise.all([refreshAuxiliary(), readAgain()]);
    await readDetail();
  }
  const sampleToolsChanged = () =>
    void refreshDetail().catch((caught) => {
      if (alive) error = errorMessage(caught);
    });
  const closeSamples = () => requestClose(() => void hideSamples());
  async function hideSamples() {
    samplesOpen = false;
    try {
      await refreshDetail();
    } catch (caught) {
      error = errorMessage(caught);
    }
  }
  const savedSpeech = (workspace: string | undefined) =>
    settingApi.get<TtsSettingsValue>('services.tts', workspace);
  /** The defaults as they are saved; nothing where they cannot be changed. */
  async function readSavedServices(catalogue: TtsCompactCatalogue) {
    if (embedded || !catalogue.can_manage) return null;
    if (!catalogue.revision) return [];
    const saved = await savedSpeech(catalogue.workspace_id).catch(() => null);
    return saved && (saved.value.provider_configs ?? []);
  }
  async function readServices() {
    const catalogue = await sessionApi.ttsCatalogueCompact(false, scope);
    return {
      services: catalogue.services,
      saved: await readSavedServices(catalogue)
    };
  }
  /** Also after every change made here, since an answer asked for before may not know of it. */
  async function readCollections() {
    const ticket = ++collectionsSequence;
    const { items } = await voiceLibraryApi.collections(scope);
    if (alive && ticket === collectionsSequence) collections = items;
  }
  async function refreshAuxiliary() {
    const ticket = ++auxiliarySequence;
    const before = defaultsSaved;
    const [speech, library] = await Promise.all([
      readServices(),
      voiceApi.list<VoiceRecord>(scope),
      readCollections()
    ]);
    if (!alive || ticket !== auxiliarySequence) return;
    services = speech.services;
    // What was read before a default was saved does not know of it.
    if (before === defaultsSaved) savedServices = speech.saved;
    voices = library.items;
  }
  async function useByDefault(use: boolean) {
    if (savingDefault || !writeWorkspaceId) return;
    const targets = defaultFor;
    const language = defaultLanguage;
    savingDefault = true;
    error = '';
    try {
      const { value, revision } = await savedSpeech(writeWorkspaceId).catch(
        (caught) => {
          // No speech service has been saved yet.
          if (caught instanceof ApiError && caught.status === 404)
            return { value: {} as TtsSettingsValue, revision: 0 };
          throw caught;
        }
      );
      const saved = await settingApi.put<TtsSettingsValue>(
        'services.tts',
        revision,
        withSavedDefaultVoice(value, targets, language, use),
        writeWorkspaceId
      );
      defaultsSaved += 1;
      if (alive) savedServices = saved.value.provider_configs ?? [];
    } catch (caught) {
      if (alive) error = errorMessage(caught);
    } finally {
      savingDefault = false;
    }
  }
  let backgroundRefreshRunning = false;
  let backgroundRefreshPending = false;
  async function refreshBackgroundVoices() {
    backgroundRefreshPending = true;
    if (backgroundRefreshRunning) return;
    backgroundRefreshRunning = true;
    try {
      while (alive && backgroundRefreshPending) {
        backgroundRefreshPending = false;
        await refreshDetail();
      }
    } catch (caught) {
      if (alive) error = errorMessage(caught);
    } finally {
      backgroundRefreshRunning = false;
    }
  }
  onMount(() => {
    service = initialService || route.url.searchParams.get('service') || '';
    model = initialModel || route.url.searchParams.get('model') || '';
    if ((initialView ?? route.url.searchParams.get('view')) === 'prebuilt')
      defaultKind = 'provider';
    kind = defaultKind;
    initialized = true;
    // The voices first: what the filters and the default need takes the server longer.
    void load()
      .then(async () => {
        if (alive) await refreshAuxiliary();
      })
      .catch((caught) => (error = errorMessage(caught)));
    if (initialVoice)
      void voiceLibraryApi
        .query({ query: initialVoice, kind: 'managed', limit: 1 }, scope)
        .then((result) => {
          const match = result.items.find((item) => item.id === initialVoice);
          if (alive && match) openDetail(match);
        })
        .catch((caught) => (error = errorMessage(caught)));
    return invalidationBus.subscribe((change) => {
      if (changesVoices(change)) void refreshBackgroundVoices();
    });
  });
  onDestroy(() => {
    alive = false;
  });
  export function requestClose(close: () => void) {
    if (dirty || samplesUnsaved) pendingClose = { action: close };
    else close();
  }
  guardEditorNavigation({
    dirty: () => dirty || samplesUnsaved,
    pending: () => false,
    requestLeave: (action) => (pendingClose = { action })
  });
  // The profile is asked about first, then what the sample tools hold.
  function profileSettled() {
    if (!pendingClose || (samplesUnsaved && !pendingClose.keepsSamples)) return;
    const { action } = pendingClose;
    pendingClose = null;
    action();
  }
  // A recording can also be saved while the question about it is open.
  $effect(() => {
    if (pendingClose && !dirty && !samplesUnsaved && !saving)
      untrack(profileSettled);
  });
  function openDetail(voice: CatalogVoice, target?: HTMLButtonElement) {
    opener = target ?? null;
    scrollContainer =
      libraryRoot?.closest<HTMLElement>('.modal-scroll') ?? null;
    scrollY = scrollContainer?.scrollTop ?? window.scrollY;
    detail = voice;
    editing = false;
    samplesOpen = false;
    changedElsewhere = false;
    notice = '';
    error = '';
    void tick().then(() => {
      if (scrollContainer) scrollContainer.scrollTo({ top: 0 });
      else window.scrollTo({ top: 0 });
    });
  }
  async function leaveDetail() {
    detail = null;
    editing = false;
    samplesOpen = false;
    changedElsewhere = false;
    await tick();
    if (scrollContainer) scrollContainer.scrollTo({ top: scrollY });
    else window.scrollTo({ top: scrollY });
    opener?.focus({ preventScroll: true });
  }
  const closeDetail = () => requestClose(() => void leaveDetail());
  async function voiceDeleted(message: string) {
    void leaveDetail();
    notice = message;
    try {
      await Promise.all([refreshAuxiliary(), readAgain()]);
    } catch (caught) {
      if (alive) error = errorMessage(caught);
    }
  }
  /** The sample tools saved a designed sample with another voice. */
  async function openSaved(id: string, message: string) {
    try {
      const saved = await savedVoice(id);
      if (!alive || !saved) return;
      requestClose(() => {
        openDetail(saved);
        notice = message;
      });
    } catch (caught) {
      if (alive) error = errorMessage(caught);
    }
  }
  function edit() {
    if (!detail || !canEdit) return;
    editName = detail.name;
    editDescription = detail.description;
    editCategory = detail.voice_category;
    profile = structuredClone($state.snapshot(detail.profile));
    editBaseline = JSON.stringify({
      editName,
      editDescription,
      editCategory,
      profile
    });
    editing = true;
  }
  async function save() {
    if (!detail || !canEdit || !writeWorkspaceId) return false;
    saving = true;
    error = '';
    try {
      const result = await voiceLibraryApi.update(
        detail,
        {
          name: editName.trim(),
          description: editDescription.trim() || null,
          voice_category: editCategory,
          profile
        },
        writeWorkspaceId
      );
      if (!alive) return false;
      detail = {
        ...detail,
        name: editName.trim(),
        description: editDescription.trim(),
        voice_category: editCategory,
        profile: structuredClone($state.snapshot(profile)),
        revision: result.revision
      };
      editing = false;
      changedElsewhere = false;
      await load();
      await refreshAuxiliary();
      notice = 'Voice profile saved.';
      return true;
    } catch (caught) {
      error = errorMessage(caught);
      if (caught instanceof ApiError && caught.code === 'revision_conflict')
        changedElsewhere = true;
      return false;
    } finally {
      saving = false;
    }
  }
  async function createCollection() {
    if (!collectionName.trim() || !canEdit || !writeWorkspaceId) return;
    collectionBusy = true;
    error = '';
    try {
      const existing = collections.find(
        (collection) => collection.id === renameId
      );
      const created = existing
        ? await voiceLibraryApi.updateCollection(
            existing,
            {
              name: collectionName.trim()
            },
            writeWorkspaceId
          )
        : await voiceLibraryApi.createCollection(
            collectionName.trim(),
            writeWorkspaceId
          );
      if (!alive) return;
      collections = existing
        ? collections.map((collection) =>
            collection.id === created.id ? created : collection
          )
        : [...collections.filter((item) => item.id !== created.id), created];
      renameId = '';
      collectionName = '';
      collectionForm = false;
      collectionId = created.id;
      await readCollections();
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      collectionBusy = false;
    }
  }
  async function membership(collection: VoiceCollection, add: boolean) {
    if (!detail || !canEdit || !writeWorkspaceId) return;
    const target = detail;
    collectionBusy = true;
    error = '';
    try {
      const updated = await voiceLibraryApi.membership(
        collection,
        target.reference,
        add,
        writeWorkspaceId
      );
      if (!alive) return;
      collections = collections.map((c) => (c.id === updated.id ? updated : c));
      if (detail?.key === target.key)
        detail = {
          ...detail,
          collections: add
            ? [
                ...detail.collections.filter((c) => c.id !== collection.id),
                { id: collection.id, name: collection.name }
              ]
            : detail.collections.filter((c) => c.id !== collection.id)
        };
      await Promise.all([readCollections(), load()]);
    } catch (caught) {
      error = errorMessage(caught);
      await refreshAuxiliary();
    } finally {
      collectionBusy = false;
    }
  }
  async function bulkMembership(add: boolean) {
    const collection = collections.find((item) => item.id === bulkCollectionId);
    if (
      !collection ||
      !bulkVoices.length ||
      collectionBusy ||
      !canEdit ||
      !writeWorkspaceId
    )
      return;
    collectionBusy = true;
    error = '';
    try {
      const updated = await voiceLibraryApi.updateCollection(
        collection,
        {
          [add ? 'add_members' : 'remove_members']: bulkVoices.map(
            (voice) => voice.reference
          )
        },
        writeWorkspaceId
      );
      if (!alive) return;
      collections = collections.map((item) =>
        item.id === updated.id ? updated : item
      );
      notice = `${bulkVoices.length} voice${bulkVoices.length === 1 ? '' : 's'} ${add ? 'added to' : 'removed from'} ${updated.name}.`;
      bulkVoices = [];
      await Promise.all([readCollections(), load()]);
    } catch (caught) {
      error = errorMessage(caught);
      await refreshAuxiliary();
    } finally {
      collectionBusy = false;
    }
  }
  function toggleBulk(voice: CatalogVoice) {
    bulkVoices = bulkVoices.some((item) => item.key === voice.key)
      ? bulkVoices.filter((item) => item.key !== voice.key)
      : bulkVoices.length < 200
        ? [...bulkVoices, voice]
        : bulkVoices;
  }
  async function reloadChoices() {
    loading = true;
    try {
      await refreshAuxiliary();
      await load();
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      loading = false;
    }
  }
  function selectVoice(voice: CatalogVoice) {
    if (onselect) {
      onselect(voice);
      return;
    }
    const prepared = voice.compatibility.filter(
      (c) =>
        (!service || c.service_id === (selectedService?.id ?? service)) &&
        (!model || c.model === model) &&
        (c.prepared ?? c.ready)
    );
    // Choosing a voice changes the model only where the chosen one lacks the voice.
    const registration =
      prepared.find((c) => c.model === currentModel) ?? prepared[0];
    if (registration?.voice)
      onvoicepublished?.(registration.voice, registration);
    else
      error =
        'Choose a compatible renderer and prepare this voice before assigning it.';
  }
  function toggleCompare(voice: CatalogVoice) {
    if (compare.some((v) => v.key === voice.key))
      compare = compare.filter((v) => v.key !== voice.key);
    else if (compare.length < 3) compare = [...compare, voice];
  }
  function clearFilters() {
    language = '';
    origin = '';
    accent = '';
    category = '';
    pitch = '';
    texture = '';
    perceivedAge = '';
    deliveryPreset = '';
    tag = '';
    kind = defaultKind;
    query = '';
    collectionId = '';
    useCase = '';
    readyOnly = false;
    reviewedOnly = false;
    service = initialService;
    model = initialModel;
  }
  function rendererLabel(voice: CatalogVoice) {
    if (voice.reference.kind !== 'provider') {
      const registration = Object.entries(
        voices.find((item) => item.id === voice.id)?.metadata_json?.providers ??
          {}
      ).find(([, item]) => item.resource_kind === 'designed_voice');
      if (registration)
        return `${services.find((item) => item.id === registration[0])?.name ?? registration[0]} designed voice`;
      return `${voice.sample_count ?? 0} reference samples`;
    }
    const ref = voice.reference;
    return `${services.find((s) => s.id === ref.service_id)?.name || ref.service_id} · ${ref.model}`;
  }
  function traits(voice: CatalogVoice) {
    return [
      voice.voice_category !== 'unspecified'
        ? voiceFacetLabel(voice.voice_category)
        : '',
      voice.profile.pitch
        ? `${voiceFacetLabel(voice.profile.pitch)} pitch`
        : '',
      voice.profile.perceived_age
        ? voiceFacetLabel(voice.profile.perceived_age)
        : '',
      ...voice.profile.textures.map(voiceFacetLabel),
      ...voice.profile.delivery_presets.map(voiceFacetLabel)
    ].filter(Boolean);
  }
</script>

<div
  bind:this={libraryRoot}
  class="catalog-library mx-auto w-full max-w-7xl"
  class:embedded
>
  {#if !detail && !samplesOpen}
    <header class="mb-4 flex flex-wrap items-end justify-between gap-4 sm:mb-6">
      {#if !embedded}<div>
          <h1 class="mt-2 text-3xl font-semibold sm:text-4xl">Voice library</h1>
          <p class="muted mt-2 max-w-2xl text-sm">
            Find a familiar voice, audition a new one, or design the speaker you
            have in mind.
          </p>
        </div>{/if}
      <div class="flex flex-wrap gap-2">
        <button
          class="btn btn-primary"
          disabled={!canEdit}
          onclick={() => openDesigner()}
          ><WandSparkles size={16} />Design voice</button
        ><button
          class="btn btn-secondary"
          disabled={!canEdit}
          onclick={() => {
            samplesOpen = true;
            detail = null;
          }}><Plus size={16} />Add reference</button
        >
      </div>
    </header>
  {:else}
    <button
      class="muted mb-5 flex min-h-10 items-center gap-2 text-sm font-semibold"
      onclick={() => (detail ? closeDetail() : closeSamples())}
      ><ArrowLeft size={16} />Back to voices</button
    >
  {/if}
  {#if error}<p
      role="alert"
      class="mb-4 rounded-xl border border-[var(--danger)]/40 bg-[var(--danger-soft)] p-4 text-sm"
    >
      {error}
    </p>{/if}
  {#if notice}<p
      role="status"
      class="mb-4 rounded-xl bg-[var(--accent-soft)] p-4 text-sm"
    >
      {notice}
    </p>{/if}
  {#if changedElsewhere}<div
      role="status"
      class="mb-4 flex flex-wrap items-center justify-between gap-3 rounded-xl bg-[var(--accent-soft)] p-4 text-sm"
    >
      <span>This voice was changed elsewhere.</span>
      <button
        type="button"
        class="btn btn-sm btn-secondary"
        onclick={() => {
          error = '';
          readDetail(true).catch((caught) => (error = errorMessage(caught)));
        }}>Load it again</button
      >
    </div>{/if}

  {#if detail}
    <article class="surface rounded-2xl p-4 sm:p-7">
      <div class="flex flex-wrap items-start justify-between gap-4">
        <div class="min-w-0">
          <h2 class="mt-2 break-words text-2xl font-semibold">{detail.name}</h2>
          <p class="muted mt-2 text-sm">
            {detail.description || 'Add a description to help with casting.'}
          </p>
        </div>
        <div class="flex flex-wrap gap-2">
          {#if defaultFor.length && !editing}{#if isDefault}<span
                class="muted self-center text-sm"
                >Default for {voiceLanguageName(defaultLanguage)}</span
              >{/if}<button
              class="btn btn-secondary"
              aria-busy={savingDefault}
              onclick={() => useByDefault(!isDefault)}
              >{isDefault
                ? 'Stop using by default'
                : `Use by default for ${voiceLanguageName(defaultLanguage)}`}</button
            >{/if}
          {#if detail.origin === 'designed' && !editing && canEdit}<button
              class="btn btn-secondary"
              onclick={() => openDesigner(detail)}
              ><WandSparkles size={15} />Redesign</button
            >{/if}
          {#if !detail.bundled && !editing && canEdit}<button
              class="btn btn-secondary"
              onclick={edit}><SlidersHorizontal size={15} />Edit profile</button
            >{/if}{#if onselect || onvoicepublished}<button
              class="btn btn-primary"
              onclick={() => requestClose(() => selectVoice(detail!))}
              >Use this voice</button
            >{/if}
        </div>
      </div>
      {#if detail.kind === 'managed' && !editing}<div
          class="mt-5 flex gap-2 border-b border-[var(--line)] pb-3"
          aria-label="Voice workspace"
        >
          <button
            class="btn"
            class:btn-primary={!samplesOpen}
            onclick={closeSamples}>Profile</button
          ><button
            class="btn"
            class:btn-primary={samplesOpen}
            onclick={() => (samplesOpen = true)}>Samples &amp; setup</button
          >
        </div>{/if}
      {#if !samplesOpen && detail.preview_artifact_id}<div class="mt-5">
          <AudioPlayer
            src={`/api/v1/artifacts/${detail.preview_artifact_id}/content`}
            label={`${detail.name} reference`}
          />
        </div>{/if}
      {#if editing}
        <form
          class="mt-6 space-y-5"
          onsubmit={async (event) => {
            event.preventDefault();
            // Somebody may have asked to leave while it was being saved.
            if ((await save()) && !dirty) profileSettled();
          }}
        >
          <div class="grid gap-3 sm:grid-cols-2">
            <label class="text-sm font-semibold"
              >Name<input
                class="input mt-1 w-full"
                required
                maxlength="255"
                bind:value={editName}
              /></label
            ><label class="text-sm font-semibold"
              >Voice presentation<select
                class="input mt-1 w-full"
                bind:value={editCategory}
                onchange={() =>
                  (profile.evidence = {
                    ...profile.evidence,
                    voice_category: { source: 'user', status: 'described' }
                  })}
                >{#each ['unspecified', 'male', 'female', 'androgynous'] as value}<option
                    {value}>{voiceFacetLabel(value)}</option
                  >{/each}</select
              ></label
            >
          </div>
          <label class="block text-sm font-semibold"
            >Description<textarea
              class="input mt-1 w-full"
              rows="2"
              maxlength="4000"
              bind:value={editDescription}></textarea></label
          >
          <VoiceProfileEditor
            bind:profile
            disabled={saving}
            evidenceArtifactId={detail.preview_artifact_id || ''}
          />
          <div class="flex flex-wrap justify-end gap-2">
            <button
              type="button"
              class="btn btn-secondary"
              disabled={saving}
              onclick={() => {
                if (dirty)
                  pendingClose = { action: () => {}, keepsSamples: true };
                else editing = false;
              }}>Cancel</button
            ><button
              class="btn btn-primary"
              disabled={saving || !editName.trim()}
              >{saving ? 'Saving…' : 'Save profile'}</button
            >
          </div>
        </form>
      {:else if !samplesOpen}
        <div class="mt-5 flex flex-wrap gap-2">
          {#each traits(detail) as trait}<span class="catalog-chip"
              >{trait}</span
            >{/each}{#each detail.profile.use_cases as use}<span
              class="catalog-chip">{voiceFacetLabel(use)}</span
            >{/each}{#each detail.profile.tags as tag}<span class="catalog-chip"
              >#{tag}</span
            >{/each}
        </div>
        <div class="mt-4 space-y-2">
          {#each detail.profile.languages as lang}<p class="text-sm">
              <strong>{voiceLanguageName(lang.language)}</strong><span
                class="muted ml-1 text-xs">({lang.language})</span
              >{lang.accent ? ` · ${lang.accent}` : ''}<span
                class="muted ml-2 text-xs"
                >{lang.evidence?.status === 'reviewed'
                  ? 'Audition reviewed'
                  : lang.evidence?.status === 'requested'
                    ? 'Requested · needs audition'
                    : 'Described'}</span
              >
            </p>{/each}
        </div>
        <section class="mt-6 border-t border-[var(--line)] pt-5">
          <h3 class="font-semibold">Collections</h3>
          <div class="mt-3 flex flex-wrap gap-3">
            {#each collections as collection}<label
                class="flex min-h-10 items-center gap-2 text-sm"
                ><input
                  type="checkbox"
                  checked={detail.collections.some(
                    (c) => c.id === collection.id
                  )}
                  disabled={collectionBusy || !canEdit}
                  onchange={(event) =>
                    void membership(collection, event.currentTarget.checked)}
                />{collection.name}</label
              >{:else}<p class="muted text-sm">
                Create a collection from the library to group voices by project
                or use.
              </p>{/each}
          </div>
        </section>
        <details
          class="mt-6 border-t border-[var(--line)] pt-5"
          open={detail.kind === 'provider' || Boolean(service)}
        >
          <summary class="cursor-pointer font-semibold"
            >Renderers <span class="muted text-xs font-normal"
              >({detail.compatibility.length} models)</span
            ></summary
          >
          <div class="mt-3 space-y-2">
            {#each detail.compatibility as binding}<div
                class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[var(--line)] p-3 text-sm"
              >
                <div class="min-w-0 break-words">
                  <span
                    >{services.find((item) => item.id === binding.service_id)
                      ?.name ?? binding.service_id} · {services
                      .find((item) => item.id === binding.service_id)
                      ?.model_catalog?.find((item) => item.id === binding.model)
                      ?.label ?? binding.model}</span
                  >
                  <p class="muted mt-1 text-xs">
                    {readinessLabel(binding)}{binding.modes
                      .reference_with_instructions
                      ? ' · clone + direction'
                      : ''}
                  </p>
                  {#if binding.health_checked_at}<p class="muted mt-1 text-xs">
                      Availability checked {new Date(
                        apiTimestamp(binding.health_checked_at)
                      ).toLocaleTimeString()}{binding.availability_reason
                        ? ` · ${binding.availability_reason}`
                        : ''}
                    </p>{/if}
                  {#if binding.catalogue}<p class="muted mt-1 text-xs">
                      {#if binding.catalogue.checked_at}
                        Model list checked {new Date(
                          apiTimestamp(binding.catalogue.checked_at)
                        ).toLocaleTimeString()}{binding.catalogue.source ===
                        'cache'
                          ? ' · cached'
                          : ''}.
                      {:else}
                        Using the saved model list.
                      {/if}
                      {#if !binding.catalogue.complete}Refresh this service to
                        check current models.{/if}
                      {#if binding.catalogue.error}
                        {binding.catalogue.error}{/if}
                    </p>{/if}
                </div>
                {#if ['needs_reference', 'needs_transcript', 'needs_link', 'too_long'].includes(binding.status)}<button
                    class="btn btn-sm"
                    onclick={() => (samplesOpen = true)}
                    >{binding.status === 'needs_reference'
                      ? 'Add a sample'
                      : binding.status === 'needs_transcript'
                        ? 'Review transcript'
                        : binding.status === 'too_long'
                          ? 'Crop the sample'
                          : 'Prepare reference'}</button
                  >
                {:else if !binding.ready}<a
                    class="btn btn-sm"
                    href={setupHref(binding)}
                    >{binding.status === 'model_unavailable'
                      ? 'Find model'
                      : 'Open service settings'}</a
                  >{/if}
              </div>{:else}<p class="muted text-sm">
                No compatible renderer is configured yet.
              </p>{/each}
          </div>
        </details>
        {#if detail.kind === 'managed'}<button
            class="btn mt-6"
            onclick={() =>
              samplesOpen ? closeSamples() : (samplesOpen = true)}
            >{samplesOpen
              ? 'Hide sample tools'
              : 'Manage samples and provider links'}</button
          >{/if}
      {/if}
    </article>
    {#if samplesOpen && detail.kind === 'managed'}<div class="mt-5">
        <VoiceManager
          bind:this={sampleTools}
          workspaceId={writeWorkspaceId ?? workspaceId}
          {sessionId}
          {canEdit}
          initialVoice={detail.id}
          initialService={service}
          {onvoicepublished}
          onchanged={sampleToolsChanged}
          ondeleted={(message) => void voiceDeleted(message)}
          onopen={(id, message) => void openSaved(id, message)}
        />
      </div>{/if}
    {#if !samplesOpen && detail.kind === 'managed'}
      {#each designedRegistrations as [serviceId, registration]}
        <section
          class="mt-5 rounded-xl border border-[var(--line)] p-4 text-sm"
        >
          <h3 class="font-semibold">Google designed voice</h3>
          <p class="muted mt-2">
            {services.find((item) => item.id === serviceId)?.name ?? serviceId}
            {#if registration.project}
              · Project: {String(registration.project)}{:else}
              · Linked to the Gemini credential used for creation{/if}
          </p>
          <p class="mt-2 break-all font-mono text-xs">
            {registration.voice_id}
          </p>
          {#if registration.expire_time}<p class="muted mt-2 text-xs">
              Google reported expiry: {String(registration.expire_time)}. Using
              the voice renews its lifetime.
            </p>{/if}
          <p class="muted mt-2 text-xs">
            The audition uses Google's own text. You can use this voice with
            either Gemini 3.8 TTS model in the original Google scope.
          </p>
        </section>
      {/each}
    {/if}
  {:else if samplesOpen}
    <h2 class="mb-2 text-2xl font-semibold">Add a reference voice</h2>
    <p class="muted mb-5 text-sm">
      Name a new voice, then upload or record a sample. Choose an existing voice
      to add another recording.
    </p>
    <VoiceManager
      bind:this={sampleTools}
      workspaceId={writeWorkspaceId ?? workspaceId}
      {sessionId}
      {canEdit}
      focused
      initialService={service}
    />
  {:else}
    <div class="mb-4 flex flex-wrap items-center justify-between gap-3">
      <div class="flex flex-wrap gap-1" aria-label="Voice sources">
        {#each Object.entries(kindLabels) as [value, label] (value)}<button
            class="btn btn-sm"
            class:btn-primary={kind === value}
            aria-pressed={kind === value}
            onclick={() => (kind = value)}>{label}</button
          >{/each}
      </div>
    </div>
    {#if initialService || initialModel}<p class="muted mb-4 text-xs">
        Voices for {services.find((item) =>
          serviceMatches(item, initialService)
        )?.name ?? initialService}{initialModel ? `, ${initialModel}` : ''}.
      </p>{/if}
    <div class="catalog-toolbar mb-4">
      <label
        class="search-field flex min-w-0 items-center gap-2 rounded-xl border border-[var(--field-line)] bg-[var(--paper-strong)] px-3"
        ><Search size={17} class="muted" /><input
          class="min-h-12 min-w-0 flex-1 bg-transparent text-sm outline-none"
          type="search"
          aria-label="Search voices"
          placeholder="Search names, accents, textures, tags…"
          bind:value={query}
        /></label
      >
      <button
        class="btn btn-secondary catalog-mobile-only"
        aria-expanded={filtersOpen}
        onclick={() => (filtersOpen = true)}
        ><Filter size={16} />Filters{filterCount
          ? ` (${filterCount})`
          : ''}</button
      >
      <label class="collection-field min-w-0"
        ><span class="sr-only">Collection</span><select
          class="input h-full min-h-12 w-full"
          bind:value={collectionId}
          onchange={() => {
            if (collectionId) kind = 'all';
          }}
          ><option value="">All collections</option
          >{#each collections as collection}<option value={collection.id}
              >{collection.name} ({collection.member_count})</option
            >{/each}</select
        ></label
      >
      <button
        class="btn btn-icon"
        aria-label="Create collection"
        title="Create collection"
        disabled={!canEdit}
        onclick={() => {
          renameId = '';
          collectionName = '';
          collectionForm = !collectionForm;
        }}><FolderPlus size={18} /></button
      >
    </div>
    {#if collectionId && canEdit}<div class="mb-4 flex flex-wrap gap-2">
        <button
          class="btn btn-sm"
          onclick={() => {
            const collection = collections.find(
              (item) => item.id === collectionId
            );
            if (collection) {
              renameId = collection.id;
              collectionName = collection.name;
              collectionForm = true;
            }
          }}>Rename collection</button
        >
      </div>{/if}
    {#if bulkMode}<div
        class="surface mb-4 space-y-3 rounded-xl border border-[var(--line)] p-4"
      >
        <p class="text-sm font-semibold">
          {bulkVoices.length} voices selected
          <span class="muted font-normal">· up to 200</span>
        </p>
        <div class="flex flex-wrap gap-2">
          <label class="min-w-0 flex-1"
            ><span class="sr-only">Destination collection</span><select
              class="input w-full"
              bind:value={bulkCollectionId}
              disabled={collectionBusy}
              ><option value="">Choose a collection</option
              >{#each collections as collection}<option value={collection.id}
                  >{collection.name}</option
                >{/each}</select
            ></label
          >
          <button
            class="btn btn-primary"
            disabled={collectionBusy ||
              !canEdit ||
              !bulkCollectionId ||
              !bulkVoices.length}
            onclick={() => void bulkMembership(true)}>Add selected</button
          >
          <button
            class="btn"
            disabled={collectionBusy ||
              !canEdit ||
              !bulkCollectionId ||
              !bulkVoices.length}
            onclick={() => void bulkMembership(false)}>Remove selected</button
          >
        </div>
        <p class="muted text-xs">
          Select voices below, then update their collection membership. Removing
          membership keeps the voices in your library.
        </p>
      </div>{/if}
    {#if collectionForm}<form
        class="mb-4 flex flex-wrap gap-2 rounded-xl border border-[var(--line)] p-3"
        onsubmit={(event) => {
          event.preventDefault();
          void createCollection();
        }}
      >
        <label class="min-w-0 flex-1"
          ><span class="sr-only">Collection name</span><input
            class="input w-full"
            placeholder="e.g. A Christmas Carol"
            maxlength="255"
            bind:value={collectionName}
          /></label
        ><button
          class="btn btn-primary"
          disabled={collectionBusy || !canEdit || !collectionName.trim()}
          >{renameId ? 'Save collection name' : 'Create collection'}</button
        ><button
          class="btn btn-secondary"
          type="button"
          onclick={() => (collectionForm = false)}>Cancel</button
        >
      </form>{/if}
    <div class="catalog-layout">
      <div
        bind:this={filterPanel}
        class="catalog-filters"
        class:filters-open={filtersOpen}
        role={filtersOpen ? 'dialog' : undefined}
        aria-modal={filtersOpen ? 'true' : undefined}
        aria-label="Voice filters"
      >
        <div class="mb-4 flex items-center justify-between">
          <h2 class="font-semibold">Find a voice</h2>
          <button
            class="btn btn-icon catalog-mobile-only"
            aria-label="Close filters"
            onclick={() => (filtersOpen = false)}><X size={18} /></button
          >
        </div>
        <div class="space-y-4">
          <label class="filter-label"
            >Voice origin<select class="input mt-1 w-full" bind:value={origin}
              ><option value="">Any origin</option
              >{#each origins as value}<option {value}
                  >{voiceOriginLabel(value)}</option
                >{/each}</select
            ></label
          >
          <label class="filter-label"
            >Language<select class="input mt-1 w-full" bind:value={language}
              ><option value="">Any language</option
              >{#each languages as lang}<option value={lang}
                  >{voiceLanguageName(lang)} ({lang})</option
                >{/each}{#if language && !languages.includes(language)}<option
                  value={language}
                  >{voiceLanguageName(language)} ({language})</option
                >{/if}</select
            ></label
          >
          <label class="filter-label"
            >Accent<input
              class="input mt-1 w-full"
              placeholder="e.g. Scottish"
              bind:value={accent}
            /></label
          >
          <div class="grid grid-cols-2 gap-2">
            <label class="filter-label"
              >Presentation<select
                class="input mt-1 w-full"
                bind:value={category}
                ><option value="">Any</option
                >{#each page?.taxonomy.voice_category ?? [] as value}<option
                    {value}>{voiceFacetLabel(value)}</option
                  >{/each}</select
              ></label
            ><label class="filter-label"
              >Pitch<select class="input mt-1 w-full" bind:value={pitch}
                ><option value="">Any</option
                >{#each page?.taxonomy.pitch ?? [] as value}<option {value}
                    >{voiceFacetLabel(value)}</option
                  >{/each}</select
              ></label
            >
          </div>
          <label class="filter-label"
            >Texture<select class="input mt-1 w-full" bind:value={texture}
              ><option value="">Any texture</option
              >{#each page?.taxonomy.textures ?? [] as value}<option {value}
                  >{voiceFacetLabel(value)}</option
                >{/each}</select
            ></label
          >
          <label class="filter-label"
            >Suited to<select class="input mt-1 w-full" bind:value={useCase}
              ><option value="">Any use</option
              >{#each page?.taxonomy.use_cases ?? [] as value}<option {value}
                  >{voiceFacetLabel(value)}</option
                >{/each}</select
            ></label
          >
          <label class="filter-label"
            >Perceived age<select
              class="input mt-1 w-full"
              bind:value={perceivedAge}
              ><option value="">Any age</option
              >{#each page?.taxonomy.perceived_age ?? [] as value}<option
                  {value}>{voiceFacetLabel(value)}</option
                >{/each}</select
            ></label
          >
          <label class="filter-label"
            >Delivery<select
              class="input mt-1 w-full"
              bind:value={deliveryPreset}
              ><option value="">Any delivery</option
              >{#each page?.taxonomy.delivery_presets ?? [] as value}<option
                  {value}>{voiceFacetLabel(value)}</option
                >{/each}</select
            ></label
          >
          <label class="filter-label"
            >Tag<input
              class="input mt-1 w-full"
              placeholder="e.g. winter"
              maxlength="40"
              bind:value={tag}
            /></label
          >
          <details
            class="border-t border-[var(--line)] pt-3"
            open={Boolean(initialService)}
          >
            <summary class="cursor-pointer text-sm font-semibold"
              >Renderer compatibility</summary
            >
            <div class="mt-3 space-y-3">
              <button
                class="btn btn-sm"
                disabled={loading}
                onclick={reloadChoices}>Reload choices</button
              >
              <label class="filter-label"
                >Service<select
                  class="input mt-1 w-full"
                  value={selectedService?.id ?? service}
                  onchange={(event) => {
                    service = event.currentTarget.value;
                    model = '';
                  }}
                  ><option value="">Any service</option
                  >{#each services as item}<option value={item.id}
                      >{item.name}</option
                    >{/each}</select
                ></label
              ><label class="filter-label"
                >Model<select
                  class="input mt-1 w-full"
                  bind:value={model}
                  disabled={!service}
                  ><option value="">Any model</option
                  >{#each selectedService?.models ?? [] as item}<option
                      value={item}>{item}</option
                    >{/each}</select
                ></label
              ><label class="flex items-center gap-2 text-sm"
                ><input type="checkbox" bind:checked={readyOnly} />Ready to
                generate</label
              >
            </div>
          </details>
          <label class="flex items-center gap-2 text-sm"
            ><input type="checkbox" bind:checked={reviewedOnly} />Reviewed
            traits only</label
          >
          <button class="btn w-full" onclick={clearFilters}
            >Clear filters</button
          ><button
            class="btn btn-primary w-full catalog-mobile-only"
            onclick={() => (filtersOpen = false)}
            >Show {page?.total ?? 0} voices</button
          >
        </div>
      </div>
      {#if filtersOpen}<button
          class="filter-scrim catalog-mobile-only"
          aria-label="Dismiss filters"
          onclick={() => (filtersOpen = false)}
        ></button>{/if}
      <section class="min-w-0" aria-label="Voice results">
        <div class="mb-4 flex flex-wrap items-center justify-between gap-3">
          <p class="muted flex items-center gap-2 text-sm" role="status">
            {#if loading}<LoaderCircle
                size={15}
                class="animate-spin"
              />{/if}{page?.total ?? '…'}
            {page?.total === 1
              ? 'voice'
              : kind === 'managed'
                ? 'voices'
                : 'voice entries'}{collectionId ? ' in this collection' : ''}
          </p>
          <button
            class="btn btn-sm"
            aria-pressed={bulkMode}
            onclick={() => {
              bulkMode = !bulkMode;
              if (!bulkMode) bulkVoices = [];
            }}>{bulkMode ? 'Done organizing' : 'Organize voices'}</button
          >
          <label class="flex items-center gap-2 text-xs"
            >Sort<select class="input text-sm" bind:value={sort}
              ><option value="relevance">Best match</option><option value="name"
                >Name</option
              ><option value="recently_added">Recently added</option><option
                value="recently_updated">Recently updated</option
              ></select
            ></label
          >
        </div>
        {#if filterCount}<div class="mb-4 flex flex-wrap gap-2">
            {#each [language && voiceLanguageName(language), origin && voiceOriginLabel(origin), accent, category && voiceFacetLabel(category), pitch && `${voiceFacetLabel(pitch)} pitch`, useCase && voiceFacetLabel(useCase), texture, perceivedAge && voiceFacetLabel(perceivedAge), deliveryPreset && voiceFacetLabel(deliveryPreset), tag && `#${tag}`, kind !== defaultKind && kindLabels[kind], service && (services.find((item) => item.id === service)?.name ?? service), model, readyOnly && 'Ready', reviewedOnly && 'Reviewed'].filter(Boolean) as filter}<span
                class="catalog-chip">{filter}</span
              >{/each}
          </div>{/if}
        {#if page?.cursor_reset}<p class="mb-3 text-sm" role="status">
            The list changed, so it starts from the top again.
          </p>{/if}
        <div class="space-y-3" aria-busy={loading}>
          {#each voiceGroups as group (group.key)}
            {@const voice = group.voice}
            <article
              class="surface rounded-2xl border border-[var(--line)] p-4 sm:p-5"
            >
              <div class="flex items-start justify-between gap-3">
                <div class="min-w-0">
                  <button
                    class="max-w-full text-left text-lg font-semibold [overflow-wrap:anywhere] hover:text-[var(--accent)]"
                    onclick={(event) => openDetail(voice, event.currentTarget)}
                    >{voice.name}</button
                  >
                  {#if voice.description}<p
                      class="muted mt-1 line-clamp-2 text-sm"
                    >
                      {voice.description}
                    </p>{/if}
                </div>
                <span class="muted shrink-0 text-xs"
                  >{voice.kind === 'managed'
                    ? 'My voice'
                    : 'Service voice'}</span
                >
              </div>
              <p class="muted mt-2 break-words text-xs">
                {rendererLabel(voice)} · {readinessLabel(bestBinding(voice))}
              </p>
              {#if group.variants.length > 1}<label
                  class="mt-3 block text-xs font-semibold"
                  >Model for {voice.name}<select
                    class="input mt-1 w-full"
                    value={voice.key}
                    onchange={(event) =>
                      (selectedVariants[group.key] = event.currentTarget.value)}
                    >{#each group.variants as variant}<option
                        value={variant.key}
                        >{rendererLabel(variant)} · {readinessLabel(
                          bestBinding(variant)
                        )}</option
                      >{/each}</select
                  ><span class="muted mt-1 block font-normal"
                    >{group.variants.length} model variants loaded. Choose the service
                    and model for this speaker.</span
                  ></label
                >{/if}
              <div class="mt-3 flex flex-wrap gap-2">
                {#each voice.profile.languages.slice(0, 2) as lang}<span
                    class="catalog-chip"
                    >{voiceLanguageName(lang.language)}{lang.accent
                      ? ` · ${lang.accent}`
                      : ''}{lang.evidence?.status === 'requested'
                      ? ' · requested'
                      : ''}</span
                  >{/each}{#each traits(voice) as trait}<span
                    class="catalog-chip">{trait}</span
                  >{/each}
              </div>
              <div
                class="mt-4 flex flex-wrap items-center justify-between gap-3"
              >
                {#if bulkMode}<label
                    class="flex min-h-11 items-center gap-2 text-sm"
                    ><input
                      type="checkbox"
                      aria-label={`Select ${voice.name} for collection`}
                      checked={bulkVoices.some(
                        (item) => item.key === voice.key
                      )}
                      disabled={collectionBusy ||
                        !canEdit ||
                        (bulkVoices.length >= 200 &&
                          !bulkVoices.some((item) => item.key === voice.key))}
                      onchange={() => toggleBulk(voice)}
                    />Select</label
                  >{:else}
                  <label class="muted flex min-h-10 items-center gap-2 text-xs"
                    ><input
                      type="checkbox"
                      checked={compare.some((v) => v.key === voice.key)}
                      aria-label={`Compare ${voice.name}`}
                      disabled={compare.length >= 3 &&
                        !compare.some((v) => v.key === voice.key)}
                      onchange={() => toggleCompare(voice)}
                    />Compare</label
                  >{/if}
                <div class="flex flex-wrap gap-2">
                  {#if voice.origin === 'designed'}<button
                      class="btn btn-secondary btn-sm"
                      aria-label={`Redesign ${voice.name}`}
                      onclick={() => openDesigner(voice)}
                      ><WandSparkles size={14} />Redesign</button
                    >{/if}
                  {#if voice.preview_artifact_id}<button
                      class="btn btn-secondary btn-sm"
                      aria-expanded={playing === voice.key}
                      onclick={() =>
                        (playing = playing === voice.key ? '' : voice.key)}
                      ><Play size={14} />Listen</button
                    >{/if}<button
                    class="btn btn-secondary btn-sm"
                    onclick={(event) => openDetail(voice, event.currentTarget)}
                    >Details</button
                  >{#if onselect || onvoicepublished}<button
                      class="btn btn-sm btn-primary"
                      onclick={() => selectVoice(voice)}>Use voice</button
                    >{/if}
                </div>
              </div>
              {#if playing === voice.key && voice.preview_artifact_id}<div
                  class="mt-3"
                >
                  <AudioPlayer
                    src={`/api/v1/artifacts/${voice.preview_artifact_id}/content`}
                    label={`${voice.name} sample`}
                  />
                </div>{/if}
            </article>
          {:else}
            <div
              class="rounded-2xl border border-dashed border-[var(--line)] px-5 py-12 text-center"
            >
              <Library size={28} class="muted mx-auto" />
              <h3 class="mt-3 text-lg font-semibold">
                {loading
                  ? 'Finding voices…'
                  : narrowed
                    ? 'No voices match yet'
                    : kind === 'managed'
                      ? 'You have no voices of your own yet'
                      : 'No service offers voices yet'}
              </h3>
              {#if !loading}<p class="muted mx-auto mt-2 max-w-sm text-sm">
                  {#if narrowed}Try fewer filters, add a voice to this
                    collection, or design one for the role.
                  {:else if kind === 'managed'}Record or upload a sample of a
                    voice, or design one from a description. Voices that are
                    ready to use are under “{kindLabels.provider}”.
                  {:else}Voices come with a speech service. Connect one, or
                    record a voice of your own.{/if}
                </p>
                <div class="mt-5 flex flex-wrap justify-center gap-2">
                  {#if narrowed}<button
                      class="btn btn-secondary"
                      onclick={clearFilters}>Clear filters</button
                    >{:else if kind === 'managed'}<button
                      class="btn btn-secondary"
                      onclick={() => (kind = 'provider')}
                      >Show voices of {selectedService?.name ??
                        'the services'}</button
                    >{:else}<a
                      class="btn btn-secondary"
                      href="/providers?tab=speech">Connect a service</a
                    >{/if}{#if canEdit}<button
                      class="btn btn-primary"
                      onclick={() => openDesigner()}>Design a voice</button
                    >{/if}
                </div>{/if}
            </div>
          {/each}
        </div>
        {#if page?.next_cursor}<button
            class="btn mt-5 w-full"
            disabled={loading || JSON.stringify(parameters) !== shownFor}
            onclick={() => void load(page?.next_cursor ?? undefined)}
            >Load more voices</button
          >{/if}
      </section>
    </div>
  {/if}
  {#if compare.length && !samplesOpen}<button
      class="btn btn-primary fixed bottom-5 right-5 z-[75] shadow-xl"
      onclick={() => (comparisonOpen = true)}
      >Compare {compare.length}
      {compare.length === 1 ? 'voice' : 'voices'}</button
    >{/if}
</div>

{#if compare.length}{#key `${writeWorkspaceId ?? ''}:${sessionId ?? ''}`}<VoiceComparison
      open={comparisonOpen}
      voices={compare}
      {services}
      workspaceId={writeWorkspaceId}
      {sessionId}
      {canEdit}
      initialService={service}
      initialModel={model}
      onclose={() => (comparisonOpen = false)}
      onremove={(key) => {
        compare = compare.filter((voice) => voice.key !== key);
        if (!compare.length) comparisonOpen = false;
      }}
      oninspect={(voice) => {
        comparisonOpen = false;
        openDetail(voice);
        samplesOpen = voice.kind === 'managed';
      }}
    />{/key}{/if}

{#if designerOpen && canEdit && writeWorkspaceId}{#key writeWorkspaceId}<VoiceDesignDialog
      workspaceId={writeWorkspaceId}
      {canEdit}
      {services}
      {voices}
      initialVoiceId={redesignVoice?.id ?? ''}
      initialAccent={redesignVoice?.profile.languages[0]?.accent ?? accent}
      initialPitch={redesignVoice?.profile.pitch ?? pitch}
      initialCategory={redesignVoice?.voice_category ?? category}
      initialPrompt={redesignVoice?.description ||
        [
          query,
          accent && `${accent} accent`,
          category,
          pitch && `${pitch} pitch`,
          useCase && voiceFacetLabel(useCase)
        ]
          .filter(Boolean)
          .join(', ')}
      onclose={() => {
        designerOpen = false;
        redesignVoice = null;
      }}
      onsaved={async (voiceId, _providerVoiceId, warning) => {
        const targetCollectionId = collectionId;
        const warnings = warning ? [warning] : [];
        designerOpen = false;
        redesignVoice = null;
        try {
          await refreshAuxiliary();
          const result = await voiceLibraryApi.query(
            {
              query: voiceId,
              kind: 'managed',
              limit: 1
            },
            scope
          );
          if (!alive) return;
          const saved = result.items.find((v) => v.id === voiceId);
          const group = collections.find((c) => c.id === targetCollectionId);
          if (saved && group && canEdit && writeWorkspaceId) {
            try {
              const updated = await voiceLibraryApi.membership(
                group,
                saved.reference,
                true,
                writeWorkspaceId
              );
              saved.collections = [
                ...saved.collections.filter((c) => c.id !== updated.id),
                { id: updated.id, name: updated.name }
              ];
            } catch (caught) {
              warnings.push(
                `The voice was saved, but could not be added to ${group.name}: ${errorMessage(caught)}`
              );
            }
          }
          await refreshAuxiliary();
          await load();
          if (saved) openDetail(saved);
          notice = warnings.join(' ');
        } catch (caught) {
          error = `The voice was saved, but the library could not refresh: ${errorMessage(caught)}`;
        }
      }}
    />{/key}{/if}
{#if pendingClose && dirty}<div
    class="fixed inset-0 z-[90] grid place-items-center bg-black/40 p-4"
  >
    <div
      use:modalFocus={{ onclose: () => (pendingClose = null) }}
      role="dialog"
      aria-modal="true"
      aria-labelledby="voice-unsaved-title"
      class="compact-confirmation surface w-full max-w-md rounded-2xl p-5"
    >
      <h2 id="voice-unsaved-title" class="text-lg font-semibold">
        Keep your profile changes?
      </h2>
      <p class="muted mt-2 text-sm">
        Save the voice profile or discard the draft before leaving.
      </p>
      <DialogError message={pendingClose.error ?? ''} />
      <div class="mt-5 flex flex-wrap justify-end gap-2">
        <button class="btn btn-secondary" onclick={() => (pendingClose = null)}
          >Keep editing</button
        ><button
          class="btn btn-secondary"
          onclick={() => {
            editing = false;
            profileSettled();
          }}>Discard</button
        ><button
          class="btn btn-primary"
          disabled={saving}
          onclick={async () => {
            if (pendingClose) pendingClose.error = '';
            const saved = await save();
            if (!dirty) profileSettled();
            else if (!saved && pendingClose) pendingClose.error = error;
          }}>Save and continue</button
        >
      </div>
    </div>
  </div>{:else if pendingClose && samplesUnsaved && !pendingClose.keepsSamples}<ChoiceDialog
    title="Leave without saving?"
    description="A recording or a changed transcript in the sample tools has not been saved. If you leave now, it is lost."
    cancelLabel="Stay here"
    oncancel={() => (pendingClose = null)}
    choices={[
      {
        label: 'Discard',
        onselect: () => {
          const close = pendingClose?.action;
          pendingClose = null;
          close?.();
        }
      }
    ]}
  />{/if}

<style>
  .catalog-library .catalog-mobile-only {
    display: none;
  }
  .catalog-toolbar {
    display: grid;
    grid-template-columns: minmax(12rem, 1fr) minmax(10rem, 14rem) auto;
    gap: 0.75rem;
    align-items: stretch;
  }
  .catalog-layout {
    display: grid;
    grid-template-columns: 15rem minmax(0, 1fr);
    gap: 1.5rem;
  }
  .catalog-filters {
    align-self: start;
    padding: 1.1rem;
    border: 1px solid var(--line);
    border-radius: 1rem;
    background: var(--paper-strong);
  }
  .filter-label {
    display: block;
    font-size: 0.8125rem;
    font-weight: 600;
  }
  .catalog-chip {
    display: inline-flex;
    align-items: center;
    padding: 0.3rem 0.55rem;
    border-radius: 0.5rem;
    background: var(--accent-soft);
    color: var(--ink);
    font-size: 0.8125rem;
    overflow-wrap: anywhere;
  }
  @media (max-width: 1023px) {
    .catalog-library .catalog-mobile-only {
      display: inline-flex;
    }
    .catalog-toolbar {
      grid-template-columns: auto minmax(0, 1fr) auto;
    }
    .search-field {
      grid-column: 1 / -1;
    }
    .catalog-layout {
      display: block;
    }
    .catalog-filters {
      display: none;
    }
    .catalog-filters.filters-open {
      display: block;
      position: fixed;
      z-index: 82;
      inset: 0 0 0 auto;
      width: min(23rem, 92vw);
      overflow-y: auto;
      border-radius: 0;
      padding: 1.25rem;
      box-shadow: -10px 0 40px #0002;
    }
    .filter-scrim {
      position: fixed;
      z-index: 81;
      inset: 0;
      background: #0006;
    }
  }
</style>
