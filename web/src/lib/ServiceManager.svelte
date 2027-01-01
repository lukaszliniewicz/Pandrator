<script lang="ts">
  import { onMount, onDestroy } from 'svelte';
  import { SvelteSet } from 'svelte/reactivity';
  import { ExternalLink, Library, Plus, RefreshCw } from '@lucide/svelte';
  import AddSpeechServiceDialog from './AddSpeechServiceDialog.svelte';
  import {
    credentialApi,
    managerApi,
    settingApi,
    speechServiceApi
  } from './admin-api';
  import type {
    TtsCatalogue,
    TtsService,
    TtsSettingsValue
  } from './api-models';
  import { appState } from './app-state.svelte';
  import ChoiceDialog from './ChoiceDialog.svelte';
  import type { CredentialBackendProfile } from './CredentialStorageFields.svelte';
  import DialogError from './DialogError.svelte';
  import { errorMessage } from './errors';
  import { FormActions } from './form-actions.svelte';
  import { fetchTtsServiceDetail } from './speech-catalogue-api';
  import {
    speechServiceState,
    withEarlierAnswers
  } from './speech-service-state';
  import SpeechServiceCard from './SpeechServiceCard.svelte';
  import SpeechServiceSettings from './SpeechServiceSettings.svelte';
  import { speechCatalogueKey } from './tts-catalogue-cache';
  import {
    connectionModeRecord,
    editedRecord,
    profileRecord,
    recordById,
    removeRecord,
    saveRecord
  } from './tts-service-records';
  import WorkspaceSpeechServices from './WorkspaceSpeechServices.svelte';

  let {
    workspaceId,
    workspaceName = 'your projects'
  }: { workspaceId?: string; workspaceName?: string } = $props();

  type ServicePayload = TtsCatalogue & {
    services: TtsService[];
    profiles: TtsService[];
    value: TtsSettingsValue;
    revision: number;
    default_value: Record<string, unknown>;
    default_service: string;
    default_revision: number;
    builtin_defaults: Record<string, unknown>;
  };

  let alive = true;
  let loaded = $state(false);
  let loadError = $state('');
  let loadRequest = 0;
  let payload = $state<ServicePayload>({
    services: [],
    profiles: [],
    value: {},
    revision: 0,
    default_value: {},
    default_service: '',
    default_revision: 0,
    builtin_defaults: {}
  });
  let credentialBackends = $state<CredentialBackendProfile[]>([]);
  let adding = $state(false);
  let editing = $state<TtsService | null>(null);
  // The settings were opened to give a service of the Manager another address.
  let elsewhere = $state(false);
  let removing = $state<TtsService | null>(null);
  let resetting = $state<TtsService | null>(null);
  const testing = new SvelteSet<string>();
  const page = new FormActions(reread);
  const question = new FormActions(reread);
  onDestroy(() => {
    alive = false;
  });

  const scope = $derived(payload.workspace_id ?? workspaceId);
  const records = $derived(payload.value.provider_configs ?? []);
  const savedRecord = (service: TtsService) => recordById(records, service.id);
  const isDefault = (service: TtsService) =>
    [service.id, service.name]
      .map((value) => String(value ?? '').toLowerCase())
      .includes(String(payload.default_service ?? '').toLowerCase());
  const needsKey = (service: TtsService) =>
    speechServiceState(service).kind === 'key';
  const byManager = (service: TtsService) =>
    service.connection_mode === 'managed_local';
  const installed = (service: TtsService) =>
    byManager(service) &&
    ['present', 'degraded'].includes(service.manager_component_state ?? '');
  // A local service is here once it is installed or has an address of its own.
  const shown = $derived(
    payload.services.filter(
      (service) =>
        service.kind !== 'local' ||
        Boolean(savedRecord(service)) ||
        installed(service)
    )
  );
  const groups = $derived([
    {
      id: 'ready',
      label: 'Your services',
      items: shown.filter(
        (service) => !byManager(service) && !needsKey(service)
      )
    },
    {
      id: 'key',
      label: 'Need your key',
      items: shown.filter((service) => !byManager(service) && needsKey(service))
    },
    {
      id: 'manager',
      label: 'Run by the Manager',
      items: shown.filter(byManager)
    }
  ]);

  async function load() {
    const read = { workspaceId };
    const key = speechCatalogueKey(read);
    const request = ++loadRequest;
    const current = () =>
      alive &&
      key === speechCatalogueKey({ workspaceId }) &&
      request === loadRequest;
    try {
      const catalogue = await speechServiceApi.catalogueAs<ServicePayload>(
        false,
        read
      );
      if (!current()) return;
      payload = {
        ...catalogue,
        services: withEarlierAnswers(catalogue.services, payload.services)
      };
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

  // Once saved it is saved: reading the page again has an error of its own.
  async function persist(configs: TtsService[]) {
    const saved = await settingApi.put<TtsSettingsValue>(
      'services.tts',
      payload.revision,
      { ...payload.value, provider_configs: configs },
      scope
    );
    payload = { ...payload, value: saved.value, revision: saved.revision };
    await load();
  }

  // Saving a service starts its test anew: an answer to an earlier one is about
  // settings it no longer has.
  const tests = new Map<string, symbol>();

  async function test(serviceId: string, saved = false) {
    const service = recordById(payload.services, serviceId);
    if (!service || (testing.has(service.id) && !saved)) return;
    const mine = Symbol(service.id);
    tests.set(service.id, mine);
    const current = () => alive && tests.get(service.id) === mine;
    testing.delete(service.id);
    if (!payload.can_refresh || needsKey(service)) return;
    testing.add(service.id);
    const shows = (answer: TtsService) => {
      if (current())
        payload.services = payload.services.map((item) =>
          item.id === service.id ? answer : item
        );
    };
    try {
      const answer = await fetchTtsServiceDetail(service.id, {
        refresh: true,
        workspaceId: scope
      });
      shows(answer.service);
    } catch (caught) {
      const reason = errorMessage(caught);
      shows({
        ...service,
        online: false,
        availability_reason: reason,
        catalogue: service.catalogue && { ...service.catalogue, error: reason }
      });
    } finally {
      if (current()) testing.delete(service.id);
    }
  }

  async function add(record: TtsService) {
    await persist(saveRecord(records, record));
    adding = false;
    void test(record.id, true);
  }

  async function saveSettings(
    service: TtsService,
    changes: Partial<TtsService>
  ) {
    await persist(saveRecord(records, editedRecord(records, service, changes)));
    editing = null;
    void test(service.id, true);
  }

  const setUp = (profile: TtsService) =>
    (resetting ? question : page).run(profile.id, async () => {
      await persist(saveRecord(records, profileRecord(records, profile)));
      resetting = null;
      const service = recordById(payload.services, profile.id);
      if (service && needsKey(service)) openSettings(service);
      else void test(profile.id, true);
    });

  const remove = (service: TtsService) =>
    question.run('remove', async () => {
      await persist(removeRecord(records, service.id));
      removing = null;
    });

  const makeDefault = (service: TtsService) =>
    page.run('default', async () => {
      const { provider_configs: _legacyProviders, ...defaults } =
        payload.default_value ?? {};
      await settingApi.put<Record<string, unknown>>(
        'defaults.tts',
        payload.default_revision,
        { ...defaults, service: service.id },
        scope
      );
      await load();
    });

  function openSettings(service: TtsService, otherAddress = false) {
    elsewhere = otherAddress;
    editing = service;
  }

  const useManagers = (service: TtsService) =>
    page.run('mode', async () => {
      await persist(
        saveRecord(
          records,
          connectionModeRecord(records, service, 'managed_local')
        )
      );
      void test(service.id);
    });

  const runLocalCopy = (service: TtsService, action: 'start' | 'stop') =>
    page.run('runtime', async () => {
      if (!service.managed_service_id) return;
      await managerApi.runtime(action, [service.managed_service_id]);
      await load();
    });

  onMount(load);
</script>

{#if !loaded}
  <p class="muted" role="status">
    {loadError || 'Loading speech services…'}
  </p>
{:else if !payload.can_manage}
  <WorkspaceSpeechServices {workspaceId} {workspaceName} kind="tts" />
{:else}
  <section>
    <div class="flex flex-wrap items-end justify-between gap-4">
      <div>
        <h2 class="text-2xl font-semibold">Other speech services</h2>
        <p class="muted mt-2 max-w-2xl text-sm">
          Services online, on another computer, or ones you start yourself, for {workspaceName}.
          What Pandrator installs on this computer is under Local.
        </p>
      </div>
      <div class="flex flex-wrap gap-2">
        <a href="/voices?view=prebuilt" class="btn btn-secondary"
          ><Library size={15} /> Voices</a
        ><button
          onclick={() => shown.forEach((service) => void test(service.id))}
          disabled={!payload.can_refresh || testing.size > 0}
          class="btn btn-secondary"><RefreshCw size={16} /> Test all</button
        >{#if appState.isAdministrator}<button
            onclick={() => (adding = true)}
            class="btn btn-primary"
            ><Plus size={16} /> Add a speech service</button
          >{/if}
      </div>
    </div>
    <DialogError message={page.error || loadError} />
    <div class="mt-6 space-y-7">
      {#each groups as group (group.id)}
        {#if group.items.length}<section
            aria-labelledby={`speech-services-${group.id}`}
          >
            <h3
              id={`speech-services-${group.id}`}
              class="mb-3 text-sm font-semibold"
            >
              {group.label}
            </h3>
            <div class="grid grid-cols-1 gap-3 md:grid-cols-2">
              {#each group.items as service (service.id)}
                <SpeechServiceCard
                  {service}
                  removable={Boolean(savedRecord(service)) &&
                    !installed(service)}
                  isDefault={isDefault(service)}
                  testing={testing.has(service.id)}
                  working={page.busy()}
                  canTest={Boolean(payload.can_refresh)}
                  onsettings={() => openSettings(service)}
                  ondefault={() => makeDefault(service)}
                  ontest={() => test(service.id)}
                  onremove={() => {
                    question.error = '';
                    removing = service;
                  }}
                  onruntime={(action) => runLocalCopy(service, action)}
                  onelsewhere={() => openSettings(service, true)}
                  onmanager={() => useManagers(service)}
                />
              {/each}
            </div>
          </section>{/if}
      {/each}
    </div>
    {#if payload.profiles?.length}<details
        class="mt-6 rounded-2xl border border-[var(--line)] p-4"
      >
        <summary class="cursor-pointer font-semibold"
          >Services Pandrator already knows</summary
        >
        <div class="mt-4 grid gap-2 md:grid-cols-2">
          {#each payload.profiles as profile (profile.id)}
            {@const saved = recordById(records, profile.id)}
            <div class="rounded-xl border border-[var(--line)] p-3">
              <div class="text-sm font-semibold">{profile.name}</div>
              <div class="muted mt-1 text-xs">{profile.description}</div>
              <div class="mt-3 flex gap-2">
                <button
                  onclick={() => {
                    if (!saved) return void setUp(profile);
                    question.error = '';
                    resetting = profile;
                  }}
                  disabled={page.busy()}
                  aria-busy={page.busy(profile.id)}
                  class="btn btn-sm btn-secondary"
                  >{saved ? 'Reset' : 'Set up'}</button
                >{#if profile.source_url}<a
                    href={profile.source_url}
                    target="_blank"
                    rel="noreferrer"
                    class="btn btn-sm btn-quiet"
                    >Project <ExternalLink size={12} /></a
                  >{/if}
              </div>
            </div>{/each}
        </div>
      </details>{/if}
  </section>

  {#if adding}<AddSpeechServiceDialog
      {records}
      workspaceId={scope}
      onadd={add}
      onclose={() => (adding = false)}
    />{/if}
  {#if editing}
    {@const service = editing}
    <SpeechServiceSettings
      {service}
      saved={savedRecord(service)}
      {elsewhere}
      backends={credentialBackends}
      builtinDefaults={payload.builtin_defaults ?? {}}
      {reread}
      onsave={(changes) => saveSettings(service, changes)}
      onclose={() => (editing = null)}
    />
  {/if}
  {#if removing}
    {@const service = removing}
    <ChoiceDialog
      title={`Remove ${service.name}?`}
      description="Its settings go too, and its key if Pandrator keeps it and nothing else uses it. Recordings made with it stay."
      choices={[
        { label: 'Remove', primary: true, onselect: () => void remove(service) }
      ]}
      busy={question.busy()}
      error={question.error}
      oncancel={() => (removing = null)}
    />
  {/if}
  {#if resetting}
    {@const profile = resetting}
    <ChoiceDialog
      title={`Reset ${profile.name}?`}
      description="Its address, models and settings go back to what Pandrator suggests. Its key stays."
      choices={[
        { label: 'Reset', primary: true, onselect: () => void setUp(profile) }
      ]}
      busy={question.busy()}
      error={question.error}
      oncancel={() => (resetting = null)}
    />
  {/if}
{/if}
