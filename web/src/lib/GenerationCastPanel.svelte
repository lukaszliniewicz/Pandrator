<script lang="ts">
  import { onDestroy, onMount, untrack } from 'svelte';
  import { beforeNavigate, goto } from '$app/navigation';
  import DialogError from './DialogError.svelte';
  import { modalFocus } from './modal-focus';
  import { createId, apiJson } from './api';
  import {
    getTtsCompactCatalogue,
    getVoiceLibrary,
    speechCatalogueKey
  } from './tts-catalogue-cache';
  import { errorMessage } from './errors';
  import type { VoiceRecord, TtsService } from './api-models';
  import {
    voiceCategories,
    type Character,
    type Cast,
    type GenerationControls,
    type VoiceBinding
  } from './generation-controls';
  import CastVoiceField from './CastVoiceField.svelte';
  import DeliveryFields from './DeliveryFields.svelte';
  import { emptyDelivery } from './speech-inspector';
  import CastRecastDialog from './CastRecastDialog.svelte';
  import RecastVoiceAction from './RecastVoiceAction.svelte';
  import NewRecordingAction from './NewRecordingAction.svelte';
  import { previewRecast, type RecastPreview } from './generation-recast';
  import { changesVoices, invalidationBus, invalidates } from './invalidation';
  import { oneReading } from './one-reading';
  import { notifySessionFlowChange } from './session-flow';
  import { settledRefresh } from './settled-refresh';
  import { useProjectInterface } from './project-interface.svelte';
  const projectInterface = useProjectInterface();
  let {
    sessionId,
    service = '',
    model = '',
    busy = false,
    standalone = false,
    sessionVoice = '',
    initialOpen = false,
    onchanged
  }: {
    sessionId: string;
    service?: string;
    model?: string;
    busy?: boolean;
    standalone?: boolean;
    sessionVoice?: string;
    initialOpen?: boolean;
    onchanged?: (characters: Character[]) => void;
  } = $props();
  let loaded = $state(false);
  let pending = $state(false);
  let error = $state('');
  let message = $state('');
  let open = $state(untrack(() => initialOpen));
  let revision = $state(0);
  let retainedCast = $state<
    Record<string, { binding: VoiceBinding; model: string }>
  >({});
  let newerRecordings = $state<string[]>([]);
  let characters = $state<Character[]>([]);
  let cast = $state<Cast>({
    narrator: null,
    categories: {},
    characters: {},
    source_speakers: {}
  });
  let baseline = $state('');
  let unlockIds = $state<string[]>([]);
  let voices = $state<VoiceRecord[]>([]);
  let sourceLabel = $state('');
  let speakerSearch = $state('');
  let expandedCharacters = $state<string[]>([]);
  let pendingLeave = $state<(() => void) | null>(null);
  let leaveError = $state('');
  let allowLeave = false;
  let services = $state<TtsService[]>([]);
  let impact = $state<RecastPreview | null>(null);
  let impactError = $state('');
  let impactLoading = $state(false);
  let recastKeys = $state<string[] | null | undefined>(undefined);
  let impactController: AbortController | undefined;
  let impactFlowSerial = 0;
  let lastImpactKey = '';
  let lastImpactFlowSerial = -1;
  // What the comparison in flight is fetching, so a settle that becomes due
  // for the same thing leaves it running instead of starting it again.
  let impactInFlight = '';
  const impactIdentity = () =>
    `${sessionId}|${service}|${model}|${revision}|${impactFlowSerial}`;
  // The recast dialog runs its own preview; a panel refresh due while it is
  // open waits for the dialog to close instead of running beside it.
  let impactHeld = false;
  const impactRefresh = settledRefresh(
    (force?: boolean) => {
      if (recastKeys !== undefined) impactHeld = true;
      else void refreshImpact(force);
    },
    {
      settleMs: 750,
      onwait: () => {
        if (impactInFlight !== impactIdentity()) impactController?.abort();
        impactLoading = true;
        impactError = '';
      }
    }
  );
  const impactByKey = $derived(
    new Map((impact?.selectors ?? []).map((item) => [item.key, item]))
  );
  $effect(() => {
    void service;
    void model;
    void revision;
    const ready = loaded && open;
    untrack(() => {
      if (!ready) {
        lastImpactKey = '';
        lastImpactFlowSerial = -1;
      }
      impactRefresh.change(ready);
    });
  });
  async function refreshImpact(force = false) {
    const key = `${sessionId}|${service}|${model}|${revision}`;
    if (
      !force &&
      key === lastImpactKey &&
      impactFlowSerial === lastImpactFlowSerial
    ) {
      impactLoading = impactInFlight !== '';
      return;
    }
    lastImpactKey = key;
    lastImpactFlowSerial = impactFlowSerial;
    impactController?.abort();
    const controller = new AbortController();
    impactController = controller;
    impactInFlight = impactIdentity();
    impactLoading = true;
    impactError = '';
    try {
      const result = await previewRecast(sessionId, {}, controller.signal);
      if (!controller.signal.aborted && alive) impact = result;
    } catch (caught) {
      if (!controller.signal.aborted) {
        lastImpactKey = '';
        lastImpactFlowSerial = -1;
      }
      if (!controller.signal.aborted && alive)
        impactError = errorMessage(caught);
    } finally {
      const current = impactController === controller;
      if (current) impactInFlight = '';
      // A newer comparison that aborted this one has set its own guard; only
      // an abandoned fetch with no successor must not hold the guard.
      if (controller.signal.aborted && current) {
        lastImpactKey = '';
        lastImpactFlowSerial = -1;
      }
      if (!controller.signal.aborted && alive) impactLoading = false;
    }
  }
  async function reviewRecast(keys: string[] | null) {
    if (blocked || !draftState().valid) return;
    if (dirty && !(await save())) return;
    recastKeys = keys;
  }
  function closeRecast(started: boolean) {
    recastKeys = undefined;
    if (started || impactHeld) impactRefresh.now(true);
    impactHeld = false;
  }
  const selectedService = $derived(
    services.find((item) => item.id === service || item.name === service)
  );
  const suggestions = $derived(
    selectedService?.voice_catalogues?.[model] ??
      selectedService?.live_voices ??
      selectedService?.voices ??
      []
  );
  const rendererId = $derived(selectedService?.id ?? service);
  const inheritedSession = $derived(
    sessionVoice ? { voice: sessionVoice, service: rendererId, model } : null
  );
  function castSlot(bucket: string, member: string): string {
    return `cast:${JSON.stringify([bucket, member])}`;
  }
  function retainedAt(slot: string, binding?: VoiceBinding | null): boolean {
    const proof = retainedCast[slot];
    if (
      !proof ||
      !binding ||
      // Also an audio.cpp address of the person's own.
      (rendererId !== 'audio_cpp' &&
        selectedService?.adapter !== 'audio_cpp') ||
      proof.model !== model
    )
      return false;
    return (
      ['voice', 'voice_id', 'service', 'model', 'voice_description'] as const
    ).every((key) => (proof.binding[key] ?? '') === (binding[key] ?? ''));
  }
  const hasNewRecording = (slot: string, binding?: VoiceBinding | null) =>
    newerRecordings.includes(slot) && retainedAt(slot, binding);
  function retainedCharacter(character: Character): boolean {
    if (cast.characters[character.id])
      return retainedAt(
        castSlot('characters', character.id),
        cast.characters[character.id]
      );
    if (cast.categories[character.voice_category])
      return retainedAt(
        castSlot('categories', character.voice_category),
        cast.categories[character.voice_category]
      );
    return retainedAt('cast:narrator', cast.narrator);
  }
  onMount(() => {
    if (standalone) void load();
    const releaseGuard = projectInterface?.guard(async () => !dirty);
    const disconnect = invalidationBus.subscribe((batch) => {
      if (loaded && changesVoices(batch)) void readNewerRecordings();
      if (!loaded || !invalidates(batch, 'generation', sessionId)) return;
      const elsewhere =
        batch.everything ||
        batch.events.some((event) => event.type === 'data.changed');
      if (elsewhere) void readCastAgain();
      if (!open || dirty) return;
      if (
        !elsewhere &&
        !batch.events.some(
          (event) =>
            event.type === 'session.flow.changed' ||
            ['succeeded', 'failed', 'canceled', 'interrupted'].includes(
              String(event.status)
            )
        )
      )
        return;
      impactFlowSerial += 1;
      impactRefresh.settle(250);
    });
    return () => {
      disconnect();
      releaseGuard?.();
    };
  });
  beforeNavigate((event) => {
    if (!standalone || allowLeave || !dirty) return;
    event.cancel();
    if (!event.willUnload && event.to?.url) {
      const destination = event.to.url.href;
      leaveError = '';
      pendingLeave = () => {
        allowLeave = true;
        void goto(destination);
      };
    }
  });
  let alive = true;
  onDestroy(() => {
    alive = false;
    impactRefresh.cancel();
    impactController?.abort();
  });
  const dirty = $derived(
    loaded && JSON.stringify({ characters, cast }) !== baseline
  );
  const shownCharacters = $derived(
    characters.filter(
      (entry) =>
        expandedCharacters.includes(entry.id) ||
        `${entry.display_name} ${entry.aliases.join(' ')}`
          .toLowerCase()
          .includes(speakerSearch.trim().toLowerCase())
    )
  );
  const defaultVoices = $derived(
    loaded ? characters.filter((item) => !cast.characters[item.id]).length : 0
  );
  const invalidNames = $derived(
    characters.filter((item) => !item.display_name.trim()).length
  );
  function hasVoiceBinding(value: VoiceBinding | null | undefined) {
    return Boolean(
      value && (value.voice || value.voice_id || value.voice_description)
    );
  }
  const narratorStatus = $derived(
    hasVoiceBinding(cast.narrator)
      ? 'narrator override'
      : hasVoiceBinding(inheritedSession)
        ? 'project voice'
        : 'no narrator'
  );
  const hasConflict = $derived(message.includes('changed elsewhere'));
  const blocked = $derived(busy || pending);
  const path = $derived(
    `/sessions/${encodeURIComponent(sessionId)}/generation-controls`
  );
  export function draftState() {
    return {
      dirty,
      blocked,
      valid: characters.every((item) => Boolean(item.display_name.trim()))
    };
  }
  export async function saveChanges() {
    return save();
  }
  export function discardChanges() {
    if (!baseline) return;
    const saved = JSON.parse(baseline) as {
      characters: Character[];
      cast: Cast;
    };
    characters = saved.characters;
    cast = saved.cast;
    unlockIds = [];
    error = '';
    if (hasConflict) void readCastAgain();
    message = '';
  }
  const readControls = () =>
    apiJson<GenerationControls>(
      `${path}?include_retained=true&include_newer=true`
    );
  let loadRequest = 0;
  async function load(force = false) {
    const scope = { sessionId };
    const key = speechCatalogueKey(scope);
    const request = ++loadRequest;
    const current = () =>
      alive &&
      request === loadRequest &&
      key === speechCatalogueKey({ sessionId });
    pending = true;
    error = '';
    try {
      const [result, library, catalogue] = await Promise.all([
        readControls(),
        getVoiceLibrary(force, scope),
        getTtsCompactCatalogue(false, force, scope)
      ]);
      if (!current()) return;
      voices = library.items;
      services = catalogue.services;
      adopt(result);
      onchanged?.(result.characters);
    } catch (caught) {
      if (current()) error = errorMessage(caught);
    } finally {
      if (current()) pending = false;
    }
  }
  /** Somebody else changed the cast: read it while the panel stays in use. */
  const readCastAgain = oneReading(async () => {
    if (pending) return;
    const request = ++loadRequest;
    const id = sessionId;
    const result = await readControls();
    if (
      !alive ||
      pending ||
      request !== loadRequest ||
      id !== sessionId ||
      // Saved here in the meantime: the answer is from before that.
      result.revision <= revision
    )
      return;
    adopt(result);
    if (!dirty) onchanged?.(result.characters);
  });
  /** Somebody recorded one of the voices again. */
  const readNewerRecordings = oneReading(async () => {
    const id = sessionId;
    const result = await readControls();
    if (alive && id === sessionId && result.revision === revision)
      newerRecordings = result.newer_recordings ?? [];
  });
  /** Only the kept recording changes, so a draft of the cast stays as it is. */
  async function useNewRecording(slot: string) {
    pending = true;
    try {
      const result = await apiJson<GenerationControls>(path, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          expected_revision: revision,
          refresh_voices: [slot]
        })
      });
      if (!alive) return;
      revision = result.revision;
      newerRecordings = newerRecordings.filter((item) => item !== slot);
      notifySessionFlowChange(sessionId);
    } finally {
      pending = false;
    }
  }
  function adopt(result: GenerationControls) {
    if (!dirty) {
      revision = result.revision;
      newerRecordings = result.newer_recordings ?? [];
      characters = result.characters;
      cast = {
        narrator: result.cast.narrator ?? null,
        categories: result.cast.categories ?? {},
        characters: result.cast.characters ?? {},
        source_speakers: result.cast.source_speakers ?? {}
      };
      const saved = new Map<string, VoiceBinding>();
      if (cast.narrator) saved.set('cast:narrator', cast.narrator);
      for (const bucket of [
        'categories',
        'characters',
        'source_speakers'
      ] as const)
        for (const [member, binding] of Object.entries(cast[bucket]))
          saved.set(castSlot(bucket, member), binding);
      retainedCast = Object.fromEntries(
        Object.entries(result.retained_cast ?? {}).flatMap(([slot, proof]) => {
          const binding = saved.get(slot);
          return binding
            ? [[slot, { binding: { ...binding }, model: proof.model }]]
            : [];
        })
      );
      baseline = JSON.stringify({ characters, cast });
      unlockIds = [];
      loaded = true;
      if (hasConflict) message = '';
    } else if (revision !== result.revision)
      message =
        'The saved cast changed elsewhere. Your draft is preserved; discard it to load the newer version.';
  }
  function bindVoice(
    group: 'categories' | 'characters' | 'source_speakers',
    key: string,
    value: VoiceBinding | null
  ) {
    const entries = { ...cast[group] };
    if (value) entries[key] = value;
    else delete entries[key];
    cast = { ...cast, [group]: entries };
  }
  function addCharacter() {
    const id = `c-${createId()}`;
    expandedCharacters = [...expandedCharacters, id];
    characters = [
      ...characters,
      {
        id,
        display_name: '',
        aliases: [],
        voice_category: 'unspecified',
        delivery: emptyDelivery(),
        notes: '',
        locked: false,
        status: 'accepted',
        origin: 'manual'
      }
    ];
  }
  function removeCharacter(character: Character) {
    characters = characters.filter((item) => item.id !== character.id);
    bindVoice('characters', character.id, null);
  }
  async function save() {
    if (!draftState().valid) return false;
    pending = true;
    error = '';
    message = '';
    try {
      const result = await apiJson<GenerationControls>(path, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          expected_revision: revision,
          characters,
          cast,
          unlock_ids: unlockIds
        })
      });
      if (!alive) return false;
      revision = result.revision;
      characters = result.characters;
      cast = result.cast;
      unlockIds = [];
      baseline = JSON.stringify({ characters, cast });
      message =
        'Characters and cast saved. New generation requests use these assignments.';
      onchanged?.(characters);
      notifySessionFlowChange(sessionId);
      return true;
    } catch (caught) {
      if (alive) error = errorMessage(caught);
      return false;
    } finally {
      if (alive) pending = false;
    }
  }
</script>

<svelte:window
  onbeforeunload={(event) => {
    if (dirty) event.preventDefault();
  }}
/>

{#if error}<p
    data-testid="cast-error"
    role="alert"
    class="text-sm text-[var(--danger)]"
  >
    {error}
    <button
      type="button"
      class="underline underline-offset-2"
      disabled={pending}
      onclick={() => void load(true)}>Retry loading cast</button
    >
  </p>{/if}
{#if message}<p data-testid="cast-message" role="status" class="text-sm muted">
    {message}
  </p>{/if}
{#if loaded && !open && (dirty || hasConflict || invalidNames > 0)}
  <div data-testid="cast-collapsed-hint" class="muted text-xs">
    {#if dirty}Unsaved character or cast changes. Open Characters and cast to
      save or discard.{:else if hasConflict}The saved cast changed elsewhere.
      Open Characters and cast to review.{:else}Some characters need a name.
      Open Characters and cast to review.{/if}
    <button
      type="button"
      class="underline underline-offset-2"
      onclick={() => (open = true)}
    >
      Review cast changes
    </button>
  </div>
{/if}

<details
  data-testid="cast-disclosure"
  bind:open
  class="speech-controls border-t border-[var(--line)] pt-4 sm:rounded-xl sm:border sm:p-4"
  ontoggle={(event) => {
    if (event.currentTarget.open && !loaded && !pending) void load();
  }}
>
  <summary data-testid="cast-summary" class="cursor-pointer font-semibold"
    >Speakers &amp; cast voices <span class="muted ml-2 text-xs"
      >{#if !loaded}Open to load the cast{:else}{characters.length}
        {characters.length === 1 ? 'character' : 'characters'} ·
        {narratorStatus}{#if defaultVoices > 0}
          · {defaultVoices}
          {defaultVoices === 1
            ? 'uses a default voice'
            : 'use default voices'}{/if}{#if invalidNames > 0}
          · {invalidNames} need{invalidNames === 1 ? 's' : ''} a name{/if}{#if dirty}
          · unsaved changes{/if}{#if hasConflict}
          · update available{/if}{/if}</span
    ></summary
  >
  <div class="mt-4 space-y-4">
    <p class="muted text-sm">
      A speaker is a person or character in this project; a cast voice is how
      they sound. Names and aliases keep manual assignments and AI analysis
      connected to the same identity. Assign speakers to words in
      <a
        class="underline"
        href={`/sessions/${sessionId}/generation?mode=editing`}>Editing</a
      >.
    </p>
    {#if loaded}
      <div class="grid gap-4 sm:grid-cols-2">
        <div>
          <CastVoiceField
            {sessionId}
            label="Narrator voice"
            value={cast.narrator}
            retained={retainedAt('cast:narrator', cast.narrator)}
            inherited={inheritedSession}
            {voices}
            {suggestions}
            service={rendererId}
            {model}
            disabled={blocked}
            onchange={(value) => (cast = { ...cast, narrator: value })}
          />
          <RecastVoiceAction
            impact={impactByKey.get('narrator')}
            {dirty}
            disabled={blocked || !draftState().valid}
            onclick={() => void reviewRecast(['narrator'])}
          />
          <NewRecordingAction
            {sessionId}
            speaker="narrator"
            offered={hasNewRecording('cast:narrator', cast.narrator)}
            disabled={blocked}
            onuse={() => useNewRecording('cast:narrator')}
          />
        </div>
        <p class="muted text-xs self-center">
          Dialogue uses an assigned character voice, a source speaker
          assignment, or a dialogue fallback. Remaining parts use the narrator,
          then the project voice. All voices in a run use its selected service
          and model.
        </p>
      </div>
      <div
        class="flex flex-wrap items-center justify-between gap-2 border-t border-[var(--line)] pt-4"
      >
        <h4 class="font-semibold">
          Speakers <span class="muted text-xs"
            >{characters.length}
            {characters.length === 1 ? 'entry' : 'entries'}</span
          >
        </h4>
        <button class="btn" disabled={blocked} onclick={addCharacter}
          >Add speaker</button
        >
      </div>
      {#if !characters.length}<p class="muted text-sm">
          Add a speaker here or directly from selected speech text. AI speaker
          analysis can also propose names; review them here before generation.
        </p>{/if}
      {#if characters.length > 5}<label class="block text-sm"
          >Find speaker<input
            class="input mt-1 w-full"
            type="search"
            bind:value={speakerSearch}
            placeholder="Name or alias"
          /></label
        >{/if}
      {#each shownCharacters as character (character.id)}
        {@const protectedEntry =
          character.locked && !unlockIds.includes(character.id)}
        <article class="rounded-xl border border-[var(--line)] p-3 space-y-3">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <h4 class="font-semibold">
              {character.display_name || 'New character'}
            </h4>
            <span class="muted text-xs"
              >{character.status === 'proposed'
                ? 'Proposed · review identity'
                : character.voice_category === 'unspecified'
                  ? 'Presentation unspecified'
                  : character.voice_category}{protectedEntry
                ? ' · protected'
                : ''}</span
            >
          </div>
          <fieldset
            disabled={blocked || protectedEntry}
            class="grid gap-3 sm:grid-cols-2"
          >
            <label class="text-sm font-medium"
              >Speaker name<input
                class="input mt-1 w-full"
                maxlength="255"
                bind:value={character.display_name}
              /></label
            >
            <label class="text-sm font-medium"
              >Voice presentation <span class="muted font-normal text-xs"
                >optional</span
              >
              <select
                class="input mt-1 w-full"
                bind:value={character.voice_category}
                >{#each voiceCategories as category}<option value={category}
                    >{category === 'unspecified'
                      ? 'Unspecified'
                      : category}</option
                  >{/each}</select
              ></label
            >
          </fieldset>
          <CastVoiceField
            {sessionId}
            label={`Voice for ${character.display_name || 'this character'}`}
            value={cast.characters[character.id]}
            retained={retainedCharacter(character)}
            inherited={cast.categories[character.voice_category] ??
              cast.narrator ??
              inheritedSession}
            inheritedLabel={cast.categories[character.voice_category]
              ? `${character.voice_category === 'unspecified' ? 'Unknown speaker' : character.voice_category} dialogue default`
              : cast.narrator
                ? 'Narrator'
                : 'Project voice'}
            {voices}
            {suggestions}
            service={rendererId}
            {model}
            disabled={blocked}
            onchange={(value) => bindVoice('characters', character.id, value)}
          />
          <RecastVoiceAction
            impact={impactByKey.get(`character:${character.id}`)}
            {dirty}
            disabled={blocked || !draftState().valid}
            onclick={() => void reviewRecast([`character:${character.id}`])}
          />
          <NewRecordingAction
            {sessionId}
            speaker={`character:${character.id}`}
            offered={hasNewRecording(
              castSlot('characters', character.id),
              cast.characters[character.id]
            )}
            disabled={blocked}
            onuse={() => useNewRecording(castSlot('characters', character.id))}
          />
          <details class="border-t border-[var(--line)] pt-2">
            <summary class="cursor-pointer py-2 text-sm"
              >Character delivery defaults</summary
            >
            <div class="mt-2 space-y-3">
              <p class="muted text-xs">
                Directions for this character throughout this project. Text
                directions can add to them. Enable delivery directions in Voice
                &amp; audio to use them for future audio.
              </p>
              <DeliveryFields
                value={character.delivery ?? {}}
                label="Character delivery default"
                disabled={blocked || protectedEntry}
                onchange={(field, value) => {
                  character.delivery = {
                    ...emptyDelivery(),
                    ...character.delivery,
                    [field]: value
                  };
                }}
              />
              {#if protectedEntry}<p class="muted text-xs">
                  Unlock the character under identity and protection to edit its
                  defaults.
                </p>{/if}
            </div>
          </details>
          <details
            open={expandedCharacters.includes(character.id)}
            ontoggle={(event) => {
              expandedCharacters = event.currentTarget.open
                ? [...new Set([...expandedCharacters, character.id])]
                : expandedCharacters.filter((id) => id !== character.id);
            }}
            class="border-t border-[var(--line)] pt-2"
          >
            <summary class="cursor-pointer py-2 text-sm"
              >Aliases, notes &amp; protection</summary
            >
            <div class="mt-3 space-y-3">
              <div class="flex flex-wrap justify-between gap-2">
                <span class="muted text-xs"
                  >{character.status === 'proposed'
                    ? 'Proposed · needs review'
                    : 'Accepted'} · {character.id}</span
                >
                {#if protectedEntry}<button
                    class="btn text-xs"
                    disabled={blocked}
                    onclick={() => (unlockIds = [...unlockIds, character.id])}
                    >Unlock for editing</button
                  >{:else}<button
                    class="btn text-xs"
                    disabled={blocked}
                    onclick={() => removeCharacter(character)}
                    >Remove character</button
                  >{/if}
              </div>
              <fieldset
                disabled={blocked || protectedEntry}
                class="grid gap-3 sm:grid-cols-2"
              >
                <label class="text-sm sm:col-span-2"
                  >Aliases <span class="muted text-xs"
                    >Separate with commas</span
                  ><input
                    class="input mt-1 w-full"
                    value={character.aliases.join(', ')}
                    onchange={(event) =>
                      (character.aliases = event.currentTarget.value
                        .split(',')
                        .map((item) => item.trim())
                        .filter(Boolean))}
                  /></label
                >
                <label class="text-sm sm:col-span-2"
                  >Identity notes<textarea
                    class="input mt-1 w-full"
                    rows="2"
                    maxlength="2000"
                    bind:value={character.notes}></textarea></label
                >
                <label class="flex items-center gap-2 text-sm"
                  ><input
                    type="checkbox"
                    bind:checked={character.locked}
                  />Protect this identity</label
                >
                {#if character.status === 'proposed'}<button
                    class="btn"
                    onclick={() => (character.status = 'accepted')}
                    >Accept identity</button
                  >{/if}
              </fieldset>
            </div>
          </details>
        </article>
      {/each}
      <details class="rounded-xl border border-[var(--line)] p-3">
        <summary class="cursor-pointer text-sm font-semibold"
          >Dialogue fallback voices</summary
        >
        <p class="muted my-3 text-xs">
          Used when a dialogue speaker has no individual assignment. Unknown
          remains separate from androgynous.
        </p>
        <div class="grid gap-4 sm:grid-cols-2">
          {#each voiceCategories as category}
            <div>
              <CastVoiceField
                {sessionId}
                label={`${category === 'unspecified' ? 'Unknown speaker' : category[0].toUpperCase() + category.slice(1)} dialogue default`}
                value={cast.categories[category]}
                retained={cast.categories[category]
                  ? retainedAt(
                      castSlot('categories', category),
                      cast.categories[category]
                    )
                  : retainedAt('cast:narrator', cast.narrator)}
                inherited={cast.narrator ?? inheritedSession}
                inheritedLabel={cast.narrator ? 'Narrator' : 'Project voice'}
                {voices}
                {suggestions}
                service={rendererId}
                {model}
                disabled={blocked}
                onchange={(value) => bindVoice('categories', category, value)}
              />
              <RecastVoiceAction
                impact={impactByKey.get(`category:${category}`)}
                {dirty}
                disabled={blocked || !draftState().valid}
                onclick={() => void reviewRecast([`category:${category}`])}
              />
              <NewRecordingAction
                {sessionId}
                speaker={`category:${category}`}
                offered={hasNewRecording(
                  castSlot('categories', category),
                  cast.categories[category]
                )}
                disabled={blocked}
                onuse={() => useNewRecording(castSlot('categories', category))}
              />
            </div>
          {/each}
        </div>
      </details>
      <details class="text-sm">
        <summary class="cursor-pointer">Source speaker assignments</summary>
        <div class="mt-3 space-y-3">
          {#each Object.keys(cast.source_speakers) as speaker}<div>
              <CastVoiceField
                {sessionId}
                label={`Source speaker ${speaker}`}
                value={cast.source_speakers[speaker]}
                retained={retainedAt(
                  castSlot('source_speakers', speaker),
                  cast.source_speakers[speaker]
                )}
                {voices}
                {suggestions}
                service={rendererId}
                {model}
                disabled={blocked}
                onchange={(value) =>
                  bindVoice('source_speakers', speaker, value)}
              /><RecastVoiceAction
                impact={impactByKey.get(`source:${speaker}`)}
                {dirty}
                disabled={blocked || !draftState().valid}
                onclick={() => void reviewRecast([`source:${speaker}`])}
              />
              <NewRecordingAction
                {sessionId}
                speaker={`source:${speaker}`}
                offered={hasNewRecording(
                  castSlot('source_speakers', speaker),
                  cast.source_speakers[speaker]
                )}
                disabled={blocked}
                onuse={() =>
                  useNewRecording(castSlot('source_speakers', speaker))}
              />
            </div>{/each}
          <label class="block"
            >Source speaker label<input
              class="input mt-1 w-full"
              bind:value={sourceLabel}
              placeholder="SPEAKER_01"
            /></label
          >
          <CastVoiceField
            {sessionId}
            label="Assign a voice to this source label"
            {voices}
            {suggestions}
            service={rendererId}
            {model}
            disabled={blocked || !sourceLabel.trim()}
            wholeText
            onchange={(value) => {
              if (value) {
                bindVoice('source_speakers', sourceLabel.trim(), value);
                sourceLabel = '';
              }
            }}
          />
        </div>
      </details>
      <div class="flex flex-wrap items-center gap-2">
        {#if impact?.selectors.some((item) => item.affected_count > item.missing_count)}
          <button
            class="btn btn-primary"
            disabled={blocked || !draftState().valid}
            onclick={() => void reviewRecast(null)}
            >{dirty
              ? 'Save & regenerate changed voices…'
              : 'Regenerate changed voices…'}</button
          >
        {/if}
        <button
          class="btn btn-primary"
          disabled={blocked ||
            !dirty ||
            characters.some((item) => !item.display_name.trim())}
          onclick={() => void save()}>Save characters and cast</button
        ><button class="btn" disabled={blocked} onclick={() => void load(true)}
          >Refresh cast</button
        >{#if dirty}<span class="text-xs text-[var(--warning)]"
            >Unsaved character or cast changes</span
          ><button
            class="btn"
            disabled={blocked}
            onclick={() => {
              loaded = false;
              baseline = '';
              void load();
            }}>Discard cast changes</button
          >{/if}
      </div>
      {#if impactLoading}<p role="status" class="muted text-xs">
          Comparing the saved cast with current recordings…
        </p>{/if}
      {#if impactError}<p class="muted text-xs">
          Recording comparison unavailable: {impactError}
          <button class="underline" onclick={() => impactRefresh.now(true)}
            >Retry comparison</button
          >
        </p>{/if}
    {:else}<p class="muted text-sm">
        {pending
          ? 'Loading characters and voices…'
          : 'Open this panel to load the cast.'}
      </p>{/if}
  </div>
</details>

{#if recastKeys !== undefined}
  <CastRecastDialog
    {sessionId}
    initialKeys={recastKeys}
    onclose={() => closeRecast(false)}
    onstarted={(run) => {
      message = `${run.label} queued. Existing audio remains available in history.`;
      closeRecast(true);
    }}
  />
{/if}

{#if pendingLeave}<div
    class="fixed inset-0 z-[90] grid place-items-center bg-black/45 p-4"
  >
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby="cast-unsaved-title"
      use:modalFocus={{ onclose: () => (pendingLeave = null) }}
      class="compact-confirmation surface w-full max-w-md rounded-2xl p-5"
    >
      <h2 id="cast-unsaved-title" class="text-lg font-semibold">
        Keep your cast changes?
      </h2>
      <p class="muted mt-2 text-sm">
        Save your character identities and voice assignments before leaving.
      </p>
      <DialogError message={leaveError} />
      <div class="mt-5 flex flex-wrap justify-end gap-2">
        <button class="btn btn-secondary" onclick={() => (pendingLeave = null)}
          >Keep editing</button
        ><button
          class="btn btn-secondary"
          disabled={blocked}
          onclick={() => {
            const leave = pendingLeave;
            pendingLeave = null;
            discardChanges();
            leave?.();
          }}>Discard</button
        ><button
          class="btn btn-primary"
          disabled={blocked || !draftState().valid}
          onclick={async () => {
            leaveError = '';
            if (await save()) {
              const leave = pendingLeave;
              pendingLeave = null;
              leave?.();
            } else leaveError = error;
          }}>Save and continue</button
        >
      </div>
    </div>
  </div>{/if}
