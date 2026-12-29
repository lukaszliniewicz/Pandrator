<script lang="ts">
  import { onMount, onDestroy } from 'svelte';
  import { appState } from './app-state.svelte';
  import WorkspaceSpeechServices from './WorkspaceSpeechServices.svelte';
  import { speechCatalogueKey } from './tts-catalogue-cache';
  import ChoiceDialog from './ChoiceDialog.svelte';
  import DialogError from './DialogError.svelte';
  import { errorMessage } from './errors';
  import { FormActions } from './form-actions.svelte';
  import {
    CheckCircle2,
    ExternalLink,
    Settings2,
    Trash2,
    X
  } from '@lucide/svelte';
  import { credentialApi, settingApi, speechRecognitionApi } from './admin-api';
  import type {
    SttCatalogue,
    SttService,
    SttSettingsValue
  } from './api-models';
  import CredentialStorageFields, {
    type CredentialBackendProfile
  } from './CredentialStorageFields.svelte';
  import { modalFocus } from './modal-focus';
  import { changedFields, withChanges } from './service-changes';

  let {
    workspaceId,
    workspaceName = 'your projects'
  }: { workspaceId?: string; workspaceName?: string } = $props();
  let alive = true;
  let loaded = $state(false);
  let loadRequest = 0;
  onDestroy(() => {
    alive = false;
  });
  type CredentialBackend = 'database' | 'environment' | 'keyring' | 'file';

  let payload = $state<SttCatalogue>({
    services: [],
    profiles: [],
    value: {},
    revision: 0
  });
  let credentialBackends = $state<CredentialBackendProfile[]>([]);
  let editing = $state<SttService | null>(null);
  let editingBefore: SttService | null = null;
  let editingApiKey = $state('');
  let editingCredentialBackend = $state<CredentialBackend>('database');
  let editingExistingCredentialBackend = $state<CredentialBackend>('database');
  let editingCredentialReference = $state('');
  let deletePreviousCredential = $state(false);
  let removeCredential = $state(false);
  let removing = $state<SttService | null>(null);
  let resetting = $state<SttService | null>(null);
  let loadError = $state('');
  const page = new FormActions(reread);
  const form = new FormActions(reread);

  const serviceId = (value: unknown) =>
    String(value ?? '')
      .trim()
      .toLowerCase()
      .replaceAll('-', '_');

  async function load() {
    const scope = { workspaceId };
    const key = speechCatalogueKey(scope);
    const request = ++loadRequest;
    const current = () =>
      alive &&
      key === speechCatalogueKey({ workspaceId }) &&
      request === loadRequest;
    try {
      const catalogue = await speechRecognitionApi.catalogue(scope);
      if (!current()) return;
      payload = catalogue;
      loaded = true;
      if (catalogue.can_manage) {
        const backends =
          await credentialApi.backends<CredentialBackendProfile>();
        if (!current()) return;
        credentialBackends = backends.items.filter(
          (backend) =>
            !appState.collaborationEnabled || backend.id === 'database'
        );
      }
      loadError = '';
    } catch (caught) {
      if (current()) loadError = errorMessage(caught);
    }
  }
  async function reread() {
    await load();
    if (loadError) throw new Error(loadError);
  }

  const records = $derived(payload.value.provider_configs ?? []);
  const others = (id: unknown) =>
    records.filter((item) => serviceId(item.id) !== serviceId(id));
  const savedRecord = (id: unknown) =>
    records.find((item) => serviceId(item.id) === serviceId(id));

  // Once saved it is saved: reading the page again has an error of its own.
  async function persist(configs: SttService[]) {
    const saved = await settingApi.put<SttSettingsValue>(
      'services.stt',
      payload.revision,
      { ...payload.value, provider_configs: configs },
      payload.workspace_id ?? workspaceId
    );
    payload = { ...payload, value: saved.value, revision: saved.revision };
    await load();
  }

  // What says where a key goes would move or drop the one that is there.
  const withoutCredential = (service: SttService) => {
    const record = { ...service };
    delete record.credential_backend;
    delete record.credential_reference;
    delete record.credential_configured;
    delete record.credential_source;
    return record;
  };

  // Starts from the profile; of what was saved, only where the key is stays.
  const useProfile = (profile: SttService) =>
    (resetting ? form : page).run(profile.id, async () => {
      const sibling =
        profile.id === 'azure_mai_transcribe_2_5'
          ? savedRecord('azure_mai_transcribe_2')
          : undefined;
      const existing = savedRecord(profile.id);
      await persist([
        ...others(profile.id),
        {
          ...withoutCredential(profile),
          api_base:
            (existing ? undefined : sibling?.api_base) ?? profile.api_base,
          secret_ref: existing?.secret_ref ?? profile.secret_ref
        }
      ]);
      resetting = null;
      const service = payload.services.find(
        (item) => serviceId(item.id) === serviceId(profile.id)
      );
      if (service && !service.credential_configured) openSettings(service);
    });

  function openSettings(service: SttService) {
    form.error = '';
    editing = { ...service, settings: { ...(service.settings ?? {}) } };
    editingBefore = $state.snapshot(editing) as SttService;
    editingApiKey = '';
    editingCredentialBackend =
      service.credential_backend === 'environment' ||
      service.credential_backend === 'keyring' ||
      service.credential_backend === 'file'
        ? service.credential_backend
        : 'database';
    editingExistingCredentialBackend = editingCredentialBackend;
    editingCredentialReference = String(service.credential_reference ?? '');
    deletePreviousCredential = false;
    removeCredential = false;
  }

  function setEditingSetting(key: string, value: unknown) {
    if (!editing) return;
    editing = {
      ...editing,
      settings: { ...(editing.settings ?? {}), [key]: value }
    };
  }

  const saveEditing = () =>
    form.run('save', async () => {
      if (!editing) return;
      const before = withoutCredential(editingBefore ?? editing);
      const after = withoutCredential($state.snapshot(editing) as SttService);
      const saved = savedRecord(editing.id);
      const record = withChanges(
        saved ? withoutCredential(saved) : before,
        changedFields(before, after)
      );
      const keyChanged =
        editingCredentialBackend !== editingExistingCredentialBackend ||
        editingCredentialReference.trim() !==
          String(editingBefore?.credential_reference ?? '').trim() ||
        deletePreviousCredential ||
        Boolean(editingApiKey.trim());
      const credential = removeCredential
        ? { clear_api_key: true }
        : keyChanged
          ? {
              credential_backend: editingCredentialBackend,
              credential_reference: editingCredentialReference.trim() || null,
              delete_previous_credential: deletePreviousCredential,
              ...(editingApiKey.trim() ? { api_key: editingApiKey.trim() } : {})
            }
          : {};
      await persist([...others(editing.id), { ...record, ...credential }]);
      editing = null;
    });

  const removeService = (service: SttService) =>
    form.run('remove', async () => {
      await persist(others(service.id));
      removing = null;
    });

  const timestampLabel = (service: SttService) =>
    service.word_timestamps === true
      ? 'Word timestamps'
      : service.word_timestamps === 'conditional' ||
          service.word_timestamps === 'unverified'
        ? 'Word timing checked at runtime'
        : 'No word timestamps';

  onMount(load);
</script>

{#if !loaded}
  <p class="muted" role="status">
    {loadError || 'Loading transcription connections…'}
  </p>
{:else if !payload.can_manage}
  <WorkspaceSpeechServices {workspaceId} {workspaceName} kind="stt" />
{:else}
  <section>
    <div class="flex flex-wrap items-start justify-between gap-4">
      <div>
        <h2 class="mt-1 text-2xl font-semibold">Recognition connections</h2>
        <p class="muted mt-2 max-w-3xl text-sm">
          Configure timed speech-to-text services for dubbing and subtitle
          workflows. Pandrator requires genuine word timings; it never invents
          them when a provider omits them.
        </p>
      </div>
    </div>

    <DialogError message={page.error || loadError} />

    {#if payload.services.length}
      <div class="mt-6 grid gap-4 lg:grid-cols-2">
        {#each payload.services as service}
          <article class="surface p-5">
            <div class="flex items-start justify-between gap-4">
              <div class="min-w-0">
                <div class="flex flex-wrap items-center gap-2">
                  <h3 class="font-semibold">{service.name}</h3>
                  {#if service.credential_configured}
                    <span class="status-pill ready"
                      ><CheckCircle2 size={13} /> Connected</span
                    >{:else}<span class="status-pill">Credential needed</span
                    >{/if}
                </div>
                <p class="muted mt-2 break-all text-xs">{service.api_base}</p>
                <div class="muted mt-3 flex flex-wrap gap-x-4 gap-y-1 text-xs">
                  <span>{service.model}</span><span
                    >{timestampLabel(service)}</span
                  ><span
                    >{service.diarization
                      ? 'Diarization'
                      : 'Single-speaker timing'}</span
                  >
                </div>
              </div>
              <div class="flex shrink-0 gap-2">
                <button
                  class="btn btn-icon btn-secondary"
                  aria-label={`Edit ${service.name}`}
                  onclick={() => openSettings(service)}
                  ><Settings2 size={17} /></button
                ><button
                  class="btn btn-icon btn-secondary"
                  aria-label={`Remove ${service.name}`}
                  onclick={() => {
                    form.error = '';
                    removing = service;
                  }}><Trash2 size={17} /></button
                >
              </div>
            </div>
          </article>
        {/each}
      </div>
    {:else}
      <div class="surface muted mt-6 p-6 text-sm">
        No cloud recognizer is connected yet. Choose one below.
      </div>
    {/if}

    <details class="surface mt-6 p-5" open={!payload.services.length}>
      <summary class="cursor-pointer font-semibold"
        >Services Pandrator already knows</summary
      >
      <div class="mt-4 grid gap-4 lg:grid-cols-2">
        {#each payload.profiles as profile}
          <div class="rounded-xl border border-[var(--line)] p-4">
            <div class="flex items-start justify-between gap-4">
              <div>
                <div class="font-semibold">{profile.name}</div>
                <p class="muted mt-1 text-xs leading-relaxed">
                  {profile.description}
                </p>
              </div>
              <button
                class="btn btn-sm btn-secondary shrink-0"
                disabled={page.busy()}
                aria-busy={page.busy(profile.id)}
                onclick={() => {
                  if (!savedRecord(profile.id)) return void useProfile(profile);
                  form.error = '';
                  resetting = profile;
                }}>{savedRecord(profile.id) ? 'Reset' : 'Set up'}</button
              >
            </div>
            <div class="muted mt-3 flex flex-wrap gap-x-4 gap-y-1 text-xs">
              <span>{profile.model}</span><span>{timestampLabel(profile)}</span>
            </div>
            {#if profile.source_url}<a
                class="mt-3 inline-flex items-center gap-1 text-xs font-semibold text-[var(--accent)]"
                href={profile.source_url}
                target="_blank"
                rel="noreferrer">Documentation <ExternalLink size={12} /></a
              >{/if}
          </div>
        {/each}
      </div>
    </details>
  </section>

  {#if editing}
    <div
      class="fixed inset-0 z-50 grid place-items-center bg-black/40 p-2 sm:p-5"
    >
      <div
        class="surface modal-panel flex w-full max-w-2xl flex-col"
        role="dialog"
        aria-modal="true"
        aria-labelledby="recognition-settings-title"
        use:modalFocus={{
          onclose: () => {
            if (!form.busy()) editing = null;
          }
        }}
      >
        <div class="modal-scroll p-5 sm:p-7">
          <div class="flex items-start justify-between gap-4">
            <div>
              <h2
                id="recognition-settings-title"
                class="mt-1 text-2xl font-semibold"
              >
                {editing.name}
              </h2>
            </div>
            <button
              class="btn btn-icon btn-secondary"
              aria-label="Close recognition settings"
              onclick={() => (editing = null)}><X size={19} /></button
            >
          </div>

          <label class="mt-6 block text-sm font-semibold"
            >Base URL<input
              bind:value={editing.api_base}
              class="input mt-1.5 w-full"
            /></label
          ><label class="mt-4 block text-sm font-semibold"
            >Model<input
              bind:value={editing.model}
              class="input mt-1.5 w-full"
            /></label
          >
          {#if serviceId(editing.id).startsWith('azure_mai_transcribe_')}
            <label class="mt-4 block text-sm font-semibold"
              >Transcript style<select
                value={editing.settings?.stt_transcribe_style === 'verbatim'
                  ? 'verbatim'
                  : 'readability'}
                onchange={(event) =>
                  setEditingSetting(
                    'stt_transcribe_style',
                    event.currentTarget.value
                  )}
                class="input mt-1.5 w-full"
                ><option value="readability">Readable transcript</option><option
                  value="verbatim">Verbatim · preserve fillers</option
                ></select
              ></label
            >
            <fieldset class="mt-5 rounded-2xl border border-[var(--line)] p-4">
              <legend class="px-1 text-sm font-semibold">Long recordings</legend
              >
              <p class="muted mt-1 text-xs leading-relaxed">
                Files beyond the chunk limit are split without removing audio.
                Pandrator prefers a long silence near each boundary, then falls
                back to the lowest-energy window.
              </p>
              <div class="mt-4 grid gap-4 sm:grid-cols-3">
                <label class="text-xs font-semibold"
                  >Maximum chunk (minutes)<input
                    class="input mt-1.5 w-full"
                    type="number"
                    min="10"
                    max="110"
                    step="5"
                    value={Number(
                      editing.settings?.stt_cloud_max_chunk_seconds ?? 5400
                    ) / 60}
                    oninput={(event) =>
                      setEditingSetting(
                        'stt_cloud_max_chunk_seconds',
                        Number(event.currentTarget.value) * 60
                      )}
                  /></label
                ><label class="text-xs font-semibold"
                  >Boundary search (minutes)<input
                    class="input mt-1.5 w-full"
                    type="number"
                    min="1"
                    max="15"
                    step="1"
                    value={Number(
                      editing.settings?.stt_cloud_chunk_search_seconds ?? 300
                    ) / 60}
                    oninput={(event) =>
                      setEditingSetting(
                        'stt_cloud_chunk_search_seconds',
                        Number(event.currentTarget.value) * 60
                      )}
                  /></label
                ><label class="text-xs font-semibold"
                  >Preferred silence (seconds)<input
                    class="input mt-1.5 w-full"
                    type="number"
                    min="0.5"
                    max="10"
                    step="0.25"
                    value={Number(
                      editing.settings?.stt_cloud_min_silence_ms ?? 1500
                    ) / 1000}
                    oninput={(event) =>
                      setEditingSetting(
                        'stt_cloud_min_silence_ms',
                        Number(event.currentTarget.value) * 1000
                      )}
                  /></label
                >
              </div>
            </fieldset>
          {/if}
          <div class="mt-5">
            <CredentialStorageFields
              backends={credentialBackends}
              bind:backend={editingCredentialBackend}
              bind:reference={editingCredentialReference}
              bind:secret={editingApiKey}
              bind:deletePrevious={deletePreviousCredential}
              configured={Boolean(editing.credential_configured)}
              currentSource={editing.credential_source ?? 'none'}
              existingBackend={editingExistingCredentialBackend}
              suggestedEnvironment={editing.api_key_env ?? ''}
              secretLabel={serviceId(editing.id).startsWith(
                'azure_mai_transcribe_'
              )
                ? 'Azure Speech key'
                : 'OpenAI API key'}
            />
          </div>
          {#if editing.credential_configured || editing.secret_ref}
            <label class="mt-3 flex items-center gap-2 text-sm"
              ><input
                type="checkbox"
                bind:checked={removeCredential}
                class="accent-[var(--accent)]"
              /> Remove this connection's credential reference</label
            >
          {/if}
        </div>
        <footer
          class="shrink-0 border-t border-[var(--line)] px-5 py-4 sm:px-7"
        >
          <DialogError message={form.error} />
          <div class="flex justify-end gap-2" class:mt-3={form.error}>
            <button
              class="btn btn-secondary"
              disabled={form.busy()}
              onclick={() => (editing = null)}>Cancel</button
            ><button
              class="btn btn-primary"
              disabled={form.busy()}
              aria-busy={form.busy()}
              onclick={saveEditing}>{form.busy() ? 'Saving…' : 'Save'}</button
            >
          </div>
        </footer>
      </div>
    </div>
  {/if}

  {#if removing}
    {@const service = removing}
    <ChoiceDialog
      title={`Remove ${service.name}?`}
      description="Its settings go too, and its key if Pandrator keeps it and nothing else uses it."
      choices={[
        {
          label: 'Remove',
          primary: true,
          onselect: () => void removeService(service)
        }
      ]}
      busy={form.busy()}
      error={form.error}
      oncancel={() => (removing = null)}
    />
  {/if}
  {#if resetting}
    {@const profile = resetting}
    <ChoiceDialog
      title={`Reset ${profile.name}?`}
      description="Its address, model and settings go back to what Pandrator suggests. Its key stays."
      choices={[
        {
          label: 'Reset',
          primary: true,
          onselect: () => void useProfile(profile)
        }
      ]}
      busy={form.busy()}
      error={form.error}
      oncancel={() => (resetting = null)}
    />
  {/if}
{/if}
