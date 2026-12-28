<script lang="ts">
  import { errorMessage } from './errors';
  import {
    ArrowLeft,
    Bot,
    CheckCircle2,
    ChevronDown,
    CircleAlert,
    Pencil,
    Play,
    Plus,
    RefreshCw,
    Settings2,
    Trash2,
    X
  } from '@lucide/svelte';
  import { credentialApi, providerApi } from './admin-api';
  import { onDestroy, onMount } from 'svelte';
  import GuidedTour from './GuidedTour.svelte';
  import CredentialStorageFields, {
    type CredentialBackendProfile
  } from './CredentialStorageFields.svelte';
  import { modalFocus } from './modal-focus';

  type CredentialBackend = 'database' | 'environment' | 'keyring' | 'file';
  type InputModality = 'text' | 'image' | 'audio' | 'video' | 'pdf';
  type OutputModality = 'text' | 'image' | 'audio';
  type Provider = {
    id: string;
    provider_key: string;
    label: string;
    base_url?: string;
    secret_ref?: string;
    enabled: boolean;
    options_json: Record<string, unknown>;
    revision: number;
    credential_configured: boolean;
    credential_source: string;
    credential_backend?: CredentialBackend;
    credential_reference?: string;
    previous_credential_retained?: boolean;
  };
  type ProviderProfile = {
    id: string;
    label: string;
    provider_key: string;
    base_url: string;
    secret_ref: string;
    description: string;
    options?: Record<string, unknown>;
  };
  type Model = {
    id: string;
    provider_id: string;
    model_id: string;
    is_active: boolean;
    is_default: boolean;
    default_temperature: number | null;
    default_reasoning_effort: string | null;
    input_cost_per_million: number | null;
    cached_input_cost_per_million: number | null;
    output_cost_per_million: number | null;
    context_window_tokens: number;
    max_output_tokens: number | null;
    input_modalities: InputModality[];
    output_modalities: OutputModality[];
    supports_audio_input: boolean;
    options_json: Record<string, unknown>;
    revision: number;
  };
  type RequestOptionRow = {
    id: string;
    key: string;
    value: string;
    type: 'text' | 'number' | 'boolean';
  };

  let {
    onback,
    workspaceId,
    workspaceName = 'your projects'
  }: {
    onback: () => void;
    workspaceId?: string;
    workspaceName?: string;
  } = $props();
  let canManage = $state(false);
  let active = true;
  let loadGeneration = 0;
  onDestroy(() => {
    active = false;
    loadGeneration += 1;
  });
  let providers = $state<Provider[]>([]);
  let profiles = $state<ProviderProfile[]>([]);
  let credentialBackends = $state<CredentialBackendProfile[]>([]);
  let models = $state<Record<string, Model[]>>({});
  let error = $state('');
  let notice = $state('');
  let loading = $state(false);
  let tourOpen = $state(false);
  let expandedProviders = $state<Record<string, boolean>>({});

  let providerModal = $state(false);
  let editingProvider = $state<Provider | null>(null);
  let providerProfileId = $state('custom-openai');
  let providerLabel = $state('');
  let providerKey = $state('openai');
  let providerUrl = $state('');
  let providerApiKey = $state('');
  let providerCredentialBackend = $state<CredentialBackend>('database');
  let providerExistingCredentialBackend = $state<CredentialBackend>('database');
  let providerCredentialReference = $state('');
  let deletePreviousCredential = $state(false);
  let removeProviderApiKey = $state(false);
  let providerEnabled = $state(true);
  let providerMetadata = $state<Record<string, unknown>>({});
  let requestOptionRows = $state<RequestOptionRow[]>([]);

  let addModelProvider = $state<string | null>(null);
  let modelId = $state('');
  let edit = $state<Model | null>(null);
  let temperature = $state<number | null>(null);
  let reasoning = $state('');
  let inputCost = $state<number | null>(null);
  let cachedCost = $state<number | null>(null);
  let outputCost = $state<number | null>(null);
  let contextWindow = $state('262144');
  let maxOutputTokens = $state<number | null>(null);
  let inputModalities = $state<InputModality[]>(['text']);
  let outputModalities = $state<OutputModality[]>(['text']);
  let deletingModel = $state<Model | null>(null);
  let deletingProvider = $state<Provider | null>(null);
  let replacementModelRecordId = $state('');

  const allModels = $derived(Object.values(models).flat());
  const selectedProviderProfile = $derived(
    profiles.find((item) => item.id === providerProfileId)
  );
  const isVertexProvider = $derived(
    providerKey.trim().toLowerCase() === 'vertex_ai'
  );
  const providerKeys = [
    'openai',
    'anthropic',
    'gemini',
    'openrouter',
    'ollama',
    'groq',
    'mistral',
    'vertex_ai',
    'azure',
    'bedrock'
  ];
  const requestOptionKeys = [
    'organization',
    'vertex_project',
    'vertex_location',
    'api_version',
    'region_name',
    'aws_region_name',
    'deployment_id'
  ];
  const inputModalityOptions: InputModality[] = [
    'text',
    'image',
    'audio',
    'video',
    'pdf'
  ];
  const outputModalityOptions: OutputModality[] = ['text', 'image', 'audio'];
  const tourSteps = [
    {
      section: 'Connections',
      title: 'Profiles are editable starting points',
      body: 'Choose a LiteLLM profile, then adjust its display name, provider adapter, URL, API key, and advanced request options.'
    },
    {
      section: 'Models',
      title: 'One record per canonical model',
      body: 'Discovery adds new IDs without removing manual models or their temperature, reasoning, and cost settings.'
    },
    {
      section: 'Defaults',
      title: 'Default model',
      body: 'Projects use the selected default unless they choose another model. Blank optional values are omitted; zero temperature is sent explicitly.'
    }
  ];

  function report(caught: unknown) {
    error = errorMessage(caught);
    notice = '';
  }

  async function load() {
    if (!active) return;
    const generation = ++loadGeneration;
    const scope = workspaceId;
    loading = true;
    try {
      const providerResult = await providerApi.list<Provider>(scope);
      if (!active || generation !== loadGeneration) return;
      providers = providerResult.items;
      canManage = providerResult.can_manage === true;
      const [entries, profileResult, backendResult] = await Promise.all([
        Promise.all(
          providers.map(
            async (provider) =>
              [
                provider.id,
                (await providerApi.models<Model>(provider.id, scope)).items
              ] as const
          )
        ),
        canManage
          ? providerApi.profiles<ProviderProfile>()
          : Promise.resolve({ items: [] }),
        canManage
          ? credentialApi.backends<CredentialBackendProfile>()
          : Promise.resolve({ items: [] })
      ]);
      if (!active || generation !== loadGeneration) return;
      profiles = profileResult.items;
      credentialBackends = backendResult.items.filter((item) =>
        (providerResult.credential_backends ?? ['database']).includes(item.id)
      );
      models = Object.fromEntries(entries);
      error = '';
    } catch (caught) {
      if (active && generation === loadGeneration) report(caught);
    } finally {
      if (active && generation === loadGeneration) loading = false;
    }
  }

  function applyProfile(profileId: string) {
    providerProfileId = profileId;
    const profile = profiles.find((item) => item.id === profileId);
    if (!profile) return;
    providerLabel = profile.label;
    providerKey = profile.provider_key;
    providerUrl = profile.base_url ?? '';
    if (!editingProvider) {
      providerCredentialBackend = 'database';
      providerExistingCredentialBackend = 'database';
      providerCredentialReference = '';
      deletePreviousCredential = false;
    }
    setStructuredOptions({
      ...(profile.options ?? {}),
      profile_id: profile.id
    });
  }

  const rowId = () => Math.random().toString(36).slice(2);
  function setStructuredOptions(options: Record<string, unknown>) {
    const requestOptions =
      options.request_options && typeof options.request_options === 'object'
        ? (options.request_options as Record<string, unknown>)
        : {};
    providerMetadata = Object.fromEntries(
      Object.entries(options).filter(
        ([key]) => !['request_options', 'profile_id'].includes(key)
      )
    );
    requestOptionRows = Object.entries(requestOptions).map(([key, value]) => ({
      id: rowId(),
      key,
      value: String(value ?? ''),
      type:
        typeof value === 'boolean'
          ? 'boolean'
          : typeof value === 'number'
            ? 'number'
            : 'text'
    }));
  }

  function addRequestOption() {
    requestOptionRows = [
      ...requestOptionRows,
      { id: rowId(), key: '', value: '', type: 'text' }
    ];
  }
  function removeRequestOption(id: string) {
    requestOptionRows = requestOptionRows.filter((row) => row.id !== id);
  }
  function setRequestOption(key: string, value: string) {
    const existing = requestOptionRows.find((row) => row.key.trim() === key);
    if (existing) existing.value = value;
    else
      requestOptionRows = [
        ...requestOptionRows,
        { id: rowId(), key, value, type: 'text' }
      ];
  }
  function readVertexProjectFromCredentials() {
    const value = providerApiKey.trim();
    if (!value) return;
    const payload = JSON.parse(value);
    if (
      !payload ||
      payload.type !== 'service_account' ||
      !payload.project_id ||
      !payload.client_email ||
      !payload.private_key ||
      !payload.token_uri
    ) {
      throw new Error(
        'Paste a complete Google service-account JSON key. For user or federated credentials, configure Application Default Credentials instead.'
      );
    }
    setRequestOption('vertex_project', String(payload.project_id));
    if (!requestOptionRows.some((row) => row.key.trim() === 'vertex_location'))
      setRequestOption('vertex_location', 'global');
  }
  function requestOptionsValue() {
    return Object.fromEntries(
      requestOptionRows
        .filter((row) => row.key.trim())
        .map((row) => [
          row.key.trim(),
          row.type === 'number'
            ? Number(row.value)
            : row.type === 'boolean'
              ? row.value === 'true'
              : row.value
        ])
    );
  }

  function openNewProvider() {
    editingProvider = null;
    providerApiKey = '';
    removeProviderApiKey = false;
    providerCredentialBackend = 'database';
    providerExistingCredentialBackend = 'database';
    providerCredentialReference = '';
    deletePreviousCredential = false;
    providerEnabled = true;
    applyProfile(
      profiles.some((item) => item.id === 'custom-openai')
        ? 'custom-openai'
        : (profiles[0]?.id ?? '')
    );
    providerModal = true;
  }

  function openProvider(provider: Provider) {
    editingProvider = provider;
    providerProfileId = String(provider.options_json?.profile_id ?? '');
    providerLabel = provider.label;
    providerKey = provider.provider_key;
    providerUrl = provider.base_url ?? '';
    providerApiKey = '';
    providerCredentialBackend =
      provider.credential_backend ??
      (provider.secret_ref?.startsWith('env:')
        ? 'environment'
        : provider.secret_ref?.startsWith('keyring:')
          ? 'keyring'
          : provider.secret_ref?.startsWith('file')
            ? 'file'
            : 'database');
    providerExistingCredentialBackend = providerCredentialBackend;
    providerCredentialReference =
      provider.credential_reference ??
      (provider.secret_ref?.startsWith('env:')
        ? provider.secret_ref.slice(4)
        : '');
    deletePreviousCredential = false;
    removeProviderApiKey = false;
    providerEnabled = provider.enabled;
    setStructuredOptions(provider.options_json ?? {});
    providerModal = true;
  }

  async function saveProvider() {
    if (!providerLabel.trim()) {
      error = 'A display name is required.';
      return;
    }
    if (!providerKey.trim()) {
      error = 'A LiteLLM provider adapter is required.';
      return;
    }
    if (isVertexProvider && providerApiKey.trim()) {
      try {
        readVertexProjectFromCredentials();
      } catch {
        error =
          'Vertex credentials must be a complete, valid Google service-account JSON key.';
        return;
      }
    }
    const options: Record<string, unknown> = {
      ...providerMetadata,
      ...(providerProfileId ? { profile_id: providerProfileId } : {}),
      ...(requestOptionRows.some((row) => row.key.trim())
        ? { request_options: requestOptionsValue() }
        : {})
    };
    const credential = removeProviderApiKey
      ? { clear_api_key: true }
      : {
          credential_backend: providerCredentialBackend,
          credential_reference: providerCredentialReference.trim() || null,
          delete_previous_credential: deletePreviousCredential,
          ...(providerApiKey.trim() ? { api_key: providerApiKey.trim() } : {})
        };
    const common = {
      provider_key: providerKey.trim(),
      label: providerLabel.trim(),
      enabled: providerEnabled,
      base_url: providerUrl.trim() || null,
      options
    };
    try {
      if (editingProvider) {
        const updated = await providerApi.update<Provider>(
          editingProvider.id,
          editingProvider.revision,
          { ...common, ...credential },
          workspaceId
        );
        notice =
          updated.previous_credential_retained &&
          providerCredentialBackend !== providerExistingCredentialBackend
            ? `Updated ${providerLabel.trim()}. The previous credential was retained.`
            : `Updated ${providerLabel.trim()}.`;
      } else {
        const created = await providerApi.create<Provider>(
          {
            ...common,
            ...(removeProviderApiKey ? {} : credential)
          },
          workspaceId
        );
        expandedProviders[created.id] = true;
        notice = `Added ${providerLabel.trim()}. Models remain inactive until you activate one.`;
      }
      providerModal = false;
      await load();
    } catch (caught) {
      report(caught);
    }
  }

  function openSettings(model: Model) {
    edit = model;
    temperature = model.default_temperature ?? null;
    reasoning = model.default_reasoning_effort ?? '';
    inputCost = model.input_cost_per_million ?? null;
    cachedCost = model.cached_input_cost_per_million ?? null;
    outputCost = model.output_cost_per_million ?? null;
    contextWindow = String(model.context_window_tokens || 262144);
    maxOutputTokens = model.max_output_tokens ?? null;
    inputModalities = model.input_modalities?.length
      ? [...model.input_modalities]
      : ['text'];
    outputModalities = model.output_modalities?.length
      ? [...model.output_modalities]
      : ['text'];
  }

  function toggleInputModality(modality: InputModality, checked: boolean) {
    inputModalities = checked
      ? Array.from(new Set([...inputModalities, modality]))
      : inputModalities.filter((item) => item !== modality);
  }

  function toggleOutputModality(modality: OutputModality, checked: boolean) {
    outputModalities = checked
      ? Array.from(new Set([...outputModalities, modality]))
      : outputModalities.filter((item) => item !== modality);
  }

  // Known at once, before every connection has been read again: opening the
  // settings a second time must start from what was just saved.
  function takeSaved(saved: Model) {
    models[saved.provider_id] = (models[saved.provider_id] ?? []).map((item) =>
      item.id === saved.id ? saved : item
    );
  }

  async function saveModel() {
    if (!edit) return;
    try {
      const saved = await providerApi.updateModel<Model>(
        edit.provider_id,
        edit.id,
        edit.revision,
        {
          default_temperature: temperature,
          default_reasoning_effort: reasoning.trim() || null,
          input_cost_per_million: inputCost,
          cached_input_cost_per_million: cachedCost,
          output_cost_per_million: outputCost,
          context_window_tokens: Math.max(
            4096,
            Number(contextWindow) || 262144
          ),
          max_output_tokens: maxOutputTokens,
          input_modalities: inputModalities,
          output_modalities: outputModalities
        },
        workspaceId
      );
      takeSaved(saved);
      edit = null;
      notice = 'Model defaults saved.';
      await load();
    } catch (caught) {
      report(caught);
    }
  }

  async function makeDefault(model: Model) {
    try {
      await providerApi.updateModel<Model>(
        model.provider_id,
        model.id,
        model.revision,
        { is_default: true },
        workspaceId
      );
      notice = `${model.model_id} is now the default for ${workspaceName}.`;
      await load();
    } catch (caught) {
      report(caught);
    }
  }

  const suggestedEnvironment = $derived(
    profiles
      .find((item) => item.id === providerProfileId)
      ?.secret_ref?.startsWith('env:')
      ? profiles
          .find((item) => item.id === providerProfileId)!
          .secret_ref.slice(4)
      : ''
  );

  async function setActive(model: Model, active: boolean) {
    try {
      await providerApi.updateModel<Model>(
        model.provider_id,
        model.id,
        model.revision,
        { is_active: active },
        workspaceId
      );
      notice = `${model.model_id} is now ${active ? 'available' : 'hidden'} in workflow selectors.`;
      await load();
    } catch (caught) {
      report(caught);
    }
  }

  async function createModel(providerId: string) {
    if (!modelId.trim()) {
      error = 'A canonical model ID is required.';
      return;
    }
    try {
      await providerApi.createModel<Model>(
        providerId,
        {
          model_id: modelId.trim(),
          is_active: false,
          is_default: false
        },
        workspaceId
      );
      modelId = '';
      addModelProvider = null;
      notice =
        'Model added as inactive. Activate it when you are ready to use it.';
      await load();
    } catch (caught) {
      report(caught);
    }
  }

  function requestModelDelete(model: Model) {
    deletingModel = model;
    replacementModelRecordId = model.is_default
      ? (allModels.find((item) => item.is_active && item.id !== model.id)?.id ??
        '')
      : '';
  }

  async function removeModel() {
    if (!deletingModel) return;
    try {
      await providerApi.removeModel(
        deletingModel.provider_id,
        deletingModel.id,
        replacementModelRecordId || null,
        workspaceId
      );
      deletingModel = null;
      notice = 'Model removed.';
      await load();
    } catch (caught) {
      report(caught);
    }
  }

  function requestProviderDelete(provider: Provider) {
    deletingProvider = provider;
    const ownsDefault = (models[provider.id] ?? []).some(
      (item) => item.is_default
    );
    replacementModelRecordId = ownsDefault
      ? (allModels.find(
          (item) => item.is_active && item.provider_id !== provider.id
        )?.id ?? '')
      : '';
  }

  async function removeProvider() {
    if (!deletingProvider) return;
    try {
      await providerApi.remove(
        deletingProvider.id,
        replacementModelRecordId || null,
        workspaceId
      );
      deletingProvider = null;
      notice = 'Provider removed.';
      await load();
    } catch (caught) {
      report(caught);
    }
  }

  async function refresh(providerId: string) {
    try {
      const result = await providerApi.refreshModels<{
        added: string[];
        detected: string[];
        source: 'endpoint' | 'provider_catalog' | 'preserved';
        endpoint?: string;
        warning?: string;
      }>(providerId, workspaceId);
      if (result.warning) {
        notice = result.warning;
      } else if (result.added.length) {
        const origin =
          result.source === 'endpoint'
            ? 'the configured endpoint'
            : 'the provider catalogue';
        notice = `Discovered ${result.added.length} new model${result.added.length === 1 ? '' : 's'} from ${origin}.`;
      } else if (result.detected.length) {
        notice = `The ${result.source === 'endpoint' ? 'endpoint' : 'provider'} catalogue is already up to date.`;
      } else {
        notice = 'No models were returned; existing models were preserved.';
      }
      await load();
    } catch (caught) {
      report(caught);
    }
  }

  async function refreshAll() {
    for (const provider of providers.filter((item) => item.enabled))
      await refresh(provider.id);
  }

  async function testProvider(providerId: string) {
    const selected =
      models[providerId]?.find((item) => item.is_active && item.is_default) ??
      models[providerId]?.find((item) => item.is_active);
    if (!selected) {
      error = 'Activate a model before testing this provider.';
      return;
    }
    try {
      const result = await providerApi.test<{ model: string }>(
        providerId,
        {
          model_id: selected.model_id
        },
        workspaceId
      );
      error = '';
      notice = `Connection succeeded with ${result.model}.`;
    } catch (caught) {
      report(caught);
    }
  }

  onMount(load);
</script>

{#if !canManage}
  <section class="mx-auto max-w-6xl" aria-label="Approved LLM providers">
    <h2 class="text-2xl font-semibold">LLM connections and models</h2>
    <p class="muted mt-2 text-sm">
      Models available to {workspaceName}. Workspace managers manage these
      connections.
    </p>
    {#if error}<p
        role="alert"
        class="mt-4 rounded-xl border border-[var(--line)] p-3 text-sm"
      >
        {error}
      </p>{/if}
    {#if loading}<p class="muted mt-5" role="status">
        Loading available models…
      </p>
    {:else if !error && !providers.length}<p class="muted mt-5">
        No approved LLM connections are available in this workspace.
      </p>
    {:else}<div class="mt-5 grid gap-4 md:grid-cols-2">
        {#each providers as provider (provider.id)}
          <article class="rounded-2xl border border-[var(--line)] p-5">
            <h3 class="font-semibold">{provider.label}</h3>
            <ul class="mt-3 space-y-2 text-sm">
              {#each models[provider.id] ?? [] as model (model.id)}
                <li class="flex flex-wrap items-center gap-2">
                  <span>{model.model_id}</span>{#if model.is_default}<span
                      class="muted text-xs">Default</span
                    >{/if}
                </li>
              {:else}<li class="muted">No active models.</li>{/each}
            </ul>
          </article>
        {/each}
      </div>{/if}
  </section>
{:else}
  <div class="mx-auto max-w-6xl">
    <button onclick={onback} class="btn btn-quiet mb-6"
      ><ArrowLeft size={16} /> Workspace</button
    >
    <header class="mb-7 flex flex-wrap items-end justify-between gap-5">
      <div>
        <h1 class="mt-2 text-4xl font-semibold">LLM connections and models</h1>
        <p class="muted mt-3 max-w-3xl">
          Configure LiteLLM adapters, endpoints, API keys, catalogues, optional
          request parameters, and fallback pricing in one place.
        </p>
      </div>
      <div class="flex flex-wrap gap-2">
        <button onclick={() => (tourOpen = true)} class="btn btn-secondary"
          >Tour</button
        ><button
          onclick={refreshAll}
          disabled={!providers.length || loading}
          class="btn btn-secondary"
          ><RefreshCw size={16} /> Refresh catalogues</button
        ><button onclick={openNewProvider} class="btn btn-primary"
          ><Plus size={17} /> Add provider</button
        >
      </div>
    </header>

    {#if error}<div
        role="alert"
        class="mb-4 flex items-start gap-2 rounded-xl border border-red-400/40 bg-red-500/10 px-4 py-3 text-sm"
      >
        <CircleAlert class="mt-0.5 shrink-0" size={16} /><span>{error}</span>
      </div>{/if}
    {#if notice}<div
        role="status"
        class="mb-4 flex items-center gap-2 rounded-xl border border-[var(--line)] bg-[var(--accent-soft)] px-4 py-3 text-sm"
      >
        <CheckCircle2 size={16} />{notice}
      </div>{/if}

    <div class="space-y-5">
      {#each providers as provider}
        <section
          class:opacity-60={!provider.enabled}
          class="surface overflow-hidden rounded-[1.5rem]"
        >
          <header class="provider-header border-b border-[var(--line)] p-5">
            <button
              onclick={() =>
                (expandedProviders[provider.id] =
                  !expandedProviders[provider.id])}
              class="provider-summary flex min-w-0 items-center gap-3 text-left"
              aria-expanded={Boolean(expandedProviders[provider.id])}
              ><ChevronDown
                class={`muted shrink-0 transition-transform ${expandedProviders[provider.id] ? 'rotate-180' : ''}`}
                size={18}
              />
              <div
                class="grid size-10 shrink-0 place-items-center rounded-xl bg-[var(--accent-soft)] text-[var(--accent)]"
              >
                <Bot size={19} />
              </div>
              <div class="min-w-0">
                <div class="flex flex-wrap items-center gap-2">
                  <h2 class="font-semibold">{provider.label}</h2>
                  <span
                    class="rounded-full bg-[var(--accent-soft)] px-2 py-0.5 text-[.65rem] font-bold uppercase text-[var(--accent)]"
                    >{provider.enabled ? 'Enabled' : 'Disabled'}</span
                  ><span
                    class="rounded-full border border-[var(--line)] px-2 py-0.5 text-[.65rem] font-bold uppercase"
                    >{provider.credential_configured
                      ? `Key: ${provider.credential_source}`
                      : 'No key'}</span
                  ><span class="muted text-[.68rem]"
                    >{models[provider.id]?.filter((item) => item.is_active)
                      .length ?? 0}/{models[provider.id]?.length ?? 0} models active</span
                  >
                </div>
                <p class="muted mt-1 truncate text-xs">
                  LiteLLM: {provider.provider_key}{provider.base_url
                    ? ` · ${provider.base_url}`
                    : ' · provider-managed endpoint'}
                </p>
              </div></button
            >
            <div class="provider-actions flex flex-wrap gap-2">
              <button
                onclick={() => testProvider(provider.id)}
                disabled={!provider.enabled ||
                  !models[provider.id]?.some((item) => item.is_active)}
                class="btn btn-sm btn-secondary"
                title={`Test ${provider.label}`}
                aria-label={`Test ${provider.label}`}
                ><Play size={14} /><span class="action-label">Test</span
                ></button
              ><button
                onclick={() => refresh(provider.id)}
                disabled={!provider.enabled}
                class="btn btn-sm btn-secondary"
                title={`Discover models for ${provider.label}`}
                aria-label={`Discover models for ${provider.label}`}
                ><RefreshCw size={14} /><span class="action-label"
                  >Discover</span
                ></button
              ><button
                onclick={() => openProvider(provider)}
                class="btn btn-sm btn-secondary"
                title={`Edit ${provider.label}`}
                aria-label={`Edit ${provider.label}`}
                ><Pencil size={14} /><span class="action-label">Edit</span
                ></button
              ><button
                onclick={() => {
                  addModelProvider = provider.id;
                  modelId = '';
                }}
                class="btn btn-sm btn-secondary"
                title={`Add a model to ${provider.label}`}
                aria-label={`Add a model to ${provider.label}`}
                ><Plus size={14} /><span class="action-label">Add model</span
                ></button
              ><button
                onclick={() => requestProviderDelete(provider)}
                aria-label={`Delete ${provider.label}`}
                class="btn btn-sm btn-secondary text-red-500"
                ><Trash2 size={15} /></button
              >
            </div>
          </header>
          {#if expandedProviders[provider.id]}<div>
              {#each models[provider.id] ?? [] as model}
                <div
                  class="flex flex-wrap items-center gap-4 border-b border-[var(--line)] px-5 py-4 last:border-0"
                >
                  <div class="min-w-0 flex-1">
                    <div class="flex flex-wrap items-center gap-2">
                      <span class="truncate font-mono text-sm font-semibold"
                        >{model.model_id}</span
                      ><span
                        class="rounded-full border border-[var(--line)] px-2 py-0.5 text-[.65rem] font-bold uppercase"
                        class:bg-[var(--accent-soft)]={model.is_active}
                        class:text-[var(--accent)]={model.is_active}
                        >{model.is_active ? 'Active' : 'Inactive'}</span
                      >{#if model.is_default}<span
                          class="rounded-full bg-[var(--accent-soft)] px-2 py-0.5 text-[.65rem] font-bold uppercase text-[var(--accent)]"
                          >Default model</span
                        >{/if}
                      {#if model.supports_audio_input}<span
                          class="rounded-full bg-violet-500/10 px-2 py-0.5 text-[.65rem] font-bold uppercase text-violet-700"
                          >Audio input declared</span
                        >{/if}
                    </div>
                    <p class="muted mt-1 text-xs">
                      Temperature {model.default_temperature ?? 'omit'} · Reasoning
                      {model.default_reasoning_effort || 'omit'} · Input ${model.input_cost_per_million ??
                        '—'} / cached ${model.cached_input_cost_per_million ??
                        model.input_cost_per_million ??
                        '—'} / output ${model.output_cost_per_million ?? '—'}
                    </p>
                    <p class="muted mt-1 text-[.68rem] capitalize">
                      Inputs {(model.input_modalities ?? ['text']).join(', ')} · outputs
                      {(model.output_modalities ?? ['text']).join(', ')}
                    </p>
                  </div>
                  <div class="flex flex-wrap gap-2">
                    <button
                      onclick={() => setActive(model, !model.is_active)}
                      disabled={model.is_default}
                      class="btn btn-sm btn-secondary"
                      >{model.is_active ? 'Deactivate' : 'Activate'}</button
                    >{#if !model.is_default}<button
                        onclick={() => makeDefault(model)}
                        class="btn btn-sm btn-secondary">Make default</button
                      >{/if}<button
                      onclick={() => openSettings(model)}
                      aria-label={`Settings for ${model.model_id}`}
                      class="btn btn-sm btn-icon btn-secondary"
                      ><Settings2 size={16} /></button
                    ><button
                      onclick={() => requestModelDelete(model)}
                      aria-label={`Delete ${model.model_id}`}
                      class="btn btn-sm btn-icon btn-secondary text-red-500"
                      ><Trash2 size={16} /></button
                    >
                  </div>
                </div>
              {:else}<div class="muted p-6 text-sm">
                  No models yet. Add one manually or discover the endpoint
                  catalogue.
                </div>{/each}
            </div>{/if}
        </section>
      {:else}
        <div class="surface rounded-3xl p-10 text-center">
          <Bot class="mx-auto text-[var(--accent)]" size={28} />
          <h2 class="mt-3 font-semibold">Connect your first LLM provider</h2>
          <p class="muted mx-auto mt-2 max-w-lg text-sm">
            Start from a cloud, local, or OpenAI-compatible LiteLLM profile.
            Nothing is contacted until you test or refresh it.
          </p>
          <button onclick={openNewProvider} class="btn btn-primary mt-5"
            ><Plus size={16} /> Add provider</button
          >
        </div>
      {/each}
    </div>
  </div>

  {#if providerModal}
    <div class="fixed inset-0 z-50 grid place-items-center bg-black/40 p-5">
      <div
        use:modalFocus={{ onclose: () => (providerModal = false) }}
        class="surface max-h-[94vh] w-full max-w-2xl overflow-y-auto rounded-3xl p-7"
        role="dialog"
        aria-modal="true"
        aria-labelledby="provider-title"
      >
        <header class="flex items-start justify-between gap-4">
          <div>
            <h2 id="provider-title" class="mt-1 text-2xl font-semibold">
              {editingProvider
                ? `Edit ${editingProvider.label}`
                : 'Connect a provider'}
            </h2>
          </div>
          <button
            onclick={() => (providerModal = false)}
            aria-label="Close provider settings"
            class="btn btn-icon btn-secondary"><X size={18} /></button
          >
        </header>
        <div class="mt-6 grid gap-4 sm:grid-cols-2">
          <label class="text-sm font-semibold sm:col-span-2"
            >Starting profile<select
              value={providerProfileId}
              onchange={(event) => applyProfile(event.currentTarget.value)}
              class="field"
              ><option value="">Manual configuration</option
              >{#each profiles as profile}<option value={profile.id}
                  >{profile.label}</option
                >{/each}</select
            >{#if selectedProviderProfile}<small
                class="muted mt-1 block font-normal"
                >{selectedProviderProfile.description}</small
              >{/if}</label
          >
          <label class="text-sm font-semibold"
            >Display name<input
              bind:value={providerLabel}
              class="field"
            /></label
          >
          <label class="text-sm font-semibold"
            >LiteLLM provider<input
              bind:value={providerKey}
              list="litellm-providers"
              class="field"
            /><datalist id="litellm-providers"
              >{#each providerKeys as key}<option value={key}
                ></option>{/each}</datalist
            ></label
          >
          <label class="text-sm font-semibold sm:col-span-2"
            >API base URL<input
              bind:value={providerUrl}
              placeholder="Provider default, or http://127.0.0.1:1234/v1"
              class="field"
            /><small class="muted mt-1 block font-normal"
              >Leave blank when the LiteLLM adapter owns endpoint discovery.</small
            ></label
          >
          <div class="sm:col-span-2">
            <CredentialStorageFields
              backends={credentialBackends}
              bind:backend={providerCredentialBackend}
              bind:reference={providerCredentialReference}
              bind:secret={providerApiKey}
              bind:deletePrevious={deletePreviousCredential}
              configured={Boolean(editingProvider?.credential_configured)}
              currentSource={editingProvider?.credential_source ?? 'none'}
              existingBackend={providerExistingCredentialBackend}
              {suggestedEnvironment}
              secretLabel={isVertexProvider
                ? 'Google service-account JSON'
                : 'API key'}
              multiline={isVertexProvider}
              onsecretblur={() => {
                if (isVertexProvider) {
                  try {
                    readVertexProjectFromCredentials();
                  } catch {
                    /* Keep a manually entered project when the credential is incomplete. */
                  }
                }
              }}
            />
          </div>
          {#if editingProvider?.credential_configured || editingProvider?.secret_ref}<label
              class="flex items-center gap-2 text-sm sm:col-span-2"
              ><input
                type="checkbox"
                bind:checked={removeProviderApiKey}
                onchange={() => {
                  if (removeProviderApiKey) {
                    providerApiKey = '';
                    deletePreviousCredential = false;
                  }
                }}
                class="accent-[var(--accent)]"
              />
              Remove this provider's credential reference{#if ['database', 'keyring'].includes(editingProvider?.credential_source ?? '')}
                and stored value{/if}</label
            >{/if}
          <label
            class="flex items-center gap-3 rounded-xl border border-[var(--line)] p-3 text-sm font-semibold sm:col-span-2"
            ><input
              type="checkbox"
              bind:checked={providerEnabled}
              class="accent-[var(--accent)]"
            /><span
              ><span class="block">Provider enabled</span><small
                class="muted font-normal"
                >Disabled providers remain configured but cannot be selected by
                new runs.</small
              ></span
            ></label
          >
          <details
            class="rounded-xl border border-[var(--line)] p-4 sm:col-span-2"
          >
            <summary class="cursor-pointer text-sm font-semibold"
              >Advanced LiteLLM request options</summary
            >
            <p class="muted mt-4 text-xs">
              Add only endpoint-specific options such as organization, API
              version, <code>vertex_project</code>,
              <code>vertex_location</code>, or AWS region. Pandrator controls
              the model, messages, credential, timeout, temperature, and
              reasoning fields.
            </p>
            <div class="mt-4 space-y-2">
              {#each requestOptionRows as row (row.id)}<div
                  class="grid gap-2 sm:grid-cols-[minmax(9rem,.8fr)_7rem_1fr_auto]"
                >
                  <input
                    bind:value={row.key}
                    list="request-option-keys"
                    aria-label="Request option name"
                    placeholder="Option name"
                    class="subfield"
                  /><select
                    bind:value={row.type}
                    aria-label="Request option type"
                    class="subfield"
                    ><option value="text">Text</option><option value="number"
                      >Number</option
                    ><option value="boolean">Boolean</option></select
                  >{#if row.type === 'boolean'}<select
                      bind:value={row.value}
                      aria-label={`${row.key || 'Request option'} value`}
                      class="subfield"
                      ><option value="true">True</option><option value="false"
                        >False</option
                      ></select
                    >{:else}<input
                      bind:value={row.value}
                      type={row.type === 'number' ? 'number' : 'text'}
                      aria-label={`${row.key || 'Request option'} value`}
                      placeholder="Value"
                      class="subfield"
                    />{/if}<button
                    type="button"
                    onclick={() => removeRequestOption(row.id)}
                    aria-label="Remove request option"
                    class="btn btn-icon btn-quiet"><Trash2 size={14} /></button
                  >
                </div>{/each}
            </div>
            <datalist id="request-option-keys"
              >{#each requestOptionKeys as key}<option value={key}
                ></option>{/each}</datalist
            ><button
              type="button"
              onclick={addRequestOption}
              class="btn btn-sm btn-secondary mt-3"
              ><Plus size={13} /> Add request option</button
            >
          </details>
        </div>
        <footer class="mt-6 flex justify-end gap-2">
          <button
            onclick={() => (providerModal = false)}
            class="btn btn-secondary">Cancel</button
          ><button onclick={saveProvider} class="btn btn-primary"
            >{editingProvider &&
            providerCredentialBackend !== providerExistingCredentialBackend
              ? 'Verify move and save'
              : editingProvider
                ? 'Save provider'
                : 'Create provider'}</button
          >
        </footer>
      </div>
    </div>
  {/if}

  {#if addModelProvider}<div
      class="fixed inset-0 z-50 grid place-items-center bg-black/35 p-5"
    >
      <div
        use:modalFocus={{ onclose: () => (addModelProvider = null) }}
        class="surface max-h-[94vh] w-full max-w-md overflow-y-auto rounded-3xl p-7"
        role="dialog"
        aria-modal="true"
        aria-labelledby="add-model-title"
      >
        <h2 id="add-model-title" class="text-xl font-semibold">Add model</h2>
        <label class="mt-5 block text-sm font-semibold"
          >Canonical model ID<input
            bind:value={modelId}
            placeholder="Model ID exposed by the endpoint"
            class="field"
          /></label
        >
        <div class="mt-5 flex justify-end gap-2">
          <button
            onclick={() => (addModelProvider = null)}
            class="btn btn-secondary">Cancel</button
          ><button
            onclick={() => createModel(addModelProvider!)}
            class="btn btn-primary">Add model</button
          >
        </div>
      </div>
    </div>{/if}

  {#if edit}<div
      class="fixed inset-0 z-50 grid place-items-center bg-black/35 p-5"
    >
      <div
        use:modalFocus={{ onclose: () => (edit = null) }}
        class="surface max-h-[94vh] w-full max-w-xl overflow-y-auto rounded-3xl p-7"
        role="dialog"
        aria-modal="true"
        aria-labelledby="model-settings-title"
      >
        <div class="flex justify-between">
          <div>
            <h2
              id="model-settings-title"
              class="mt-1 font-mono text-xl font-semibold"
            >
              {edit.model_id}
            </h2>
          </div>
          <button
            onclick={() => (edit = null)}
            aria-label="Close model settings"
            class="btn btn-icon btn-secondary"><X size={18} /></button
          >
        </div>
        <div class="mt-6 grid gap-4 sm:grid-cols-2">
          <label class="text-sm font-semibold"
            >Temperature<input
              bind:value={temperature}
              type="number"
              step="any"
              placeholder="Omit"
              class="field font-normal"
            /><small class="muted mt-1 block font-normal"
              >Blank omits it; 0 is sent explicitly.</small
            ></label
          ><label class="text-sm font-semibold"
            >Reasoning effort<input
              bind:value={reasoning}
              list="reasoning-values"
              placeholder="Omit or custom"
              class="field font-normal"
            /><datalist id="reasoning-values"
              ><option value="minimal"></option><option value="low"
              ></option><option value="medium"></option><option value="high"
              ></option></datalist
            ></label
          ><label class="text-sm font-semibold"
            >Input USD / million<input
              bind:value={inputCost}
              type="number"
              min="0"
              step="any"
              class="field font-normal"
            /></label
          ><label class="text-sm font-semibold"
            >Cached input USD / million<input
              bind:value={cachedCost}
              type="number"
              min="0"
              step="any"
              placeholder="Use input rate"
              class="field font-normal"
            /></label
          ><label class="text-sm font-semibold sm:col-span-2"
            >Output USD / million<input
              bind:value={outputCost}
              type="number"
              min="0"
              step="any"
              class="field font-normal"
            /></label
          ><label class="text-sm font-semibold"
            >Context window (tokens)<input
              bind:value={contextWindow}
              type="number"
              min="4096"
              step="1"
              class="field font-normal"
            /><small class="muted mt-1 block font-normal"
              >Research budgeting defaults unknown models to 262,144.</small
            ></label
          ><label class="text-sm font-semibold"
            >Output reservation for context planning<input
              bind:value={maxOutputTokens}
              type="number"
              min="1"
              step="1"
              placeholder="Optional"
              class="field font-normal"
            /><small class="muted mt-1 block font-normal"
              >Reserves context space for safe input partitioning; it is not a
              generation request cap.</small
            ></label
          >
          <fieldset
            class="rounded-xl border border-[var(--line)] p-4 sm:col-span-2"
          >
            <legend class="px-1 text-sm font-semibold">Input modalities</legend>
            <p class="muted mb-3 text-xs">
              Declare only formats the exact model accepts. Audio-enabled models
              can be offered as bounded subtitle evidence witnesses.
            </p>
            <div class="flex flex-wrap gap-2">
              {#each inputModalityOptions as modality}
                <label
                  class="inline-flex items-center gap-2 rounded-lg border border-[var(--line)] px-3 py-2 text-xs font-semibold capitalize"
                >
                  <input
                    type="checkbox"
                    checked={inputModalities.includes(modality)}
                    disabled={inputModalities.length === 1 &&
                      inputModalities.includes(modality)}
                    onchange={(event) =>
                      toggleInputModality(
                        modality,
                        event.currentTarget.checked
                      )}
                    class="accent-[var(--accent)]"
                  />
                  {modality}
                </label>
              {/each}
            </div>
          </fieldset>
          <fieldset
            class="rounded-xl border border-[var(--line)] p-4 sm:col-span-2"
          >
            <legend class="px-1 text-sm font-semibold">Output modalities</legend
            >
            <div class="flex flex-wrap gap-2">
              {#each outputModalityOptions as modality}
                <label
                  class="inline-flex items-center gap-2 rounded-lg border border-[var(--line)] px-3 py-2 text-xs font-semibold capitalize"
                >
                  <input
                    type="checkbox"
                    checked={outputModalities.includes(modality)}
                    disabled={outputModalities.length === 1 &&
                      outputModalities.includes(modality)}
                    onchange={(event) =>
                      toggleOutputModality(
                        modality,
                        event.currentTarget.checked
                      )}
                    class="accent-[var(--accent)]"
                  />
                  {modality}
                </label>
              {/each}
            </div>
          </fieldset>
        </div>
        <button onclick={saveModel} class="btn btn-primary mt-6 w-full"
          >Save model defaults</button
        >
      </div>
    </div>{/if}

  {#if deletingModel}<div
      class="fixed inset-0 z-50 grid place-items-center bg-black/35 p-5"
    >
      <div
        use:modalFocus={{ onclose: () => (deletingModel = null) }}
        class="surface max-h-[94vh] w-full max-w-md overflow-y-auto rounded-3xl p-7"
        role="alertdialog"
        aria-modal="true"
        aria-labelledby="remove-model-title"
      >
        <h2 id="remove-model-title" class="text-xl font-semibold">
          Remove {deletingModel.model_id}?
        </h2>
        {#if deletingModel.is_default}<label
            class="mt-5 block text-sm font-semibold"
            >Replacement default model<select
              bind:value={replacementModelRecordId}
              class="field"
              ><option value="">Choose a replacement</option
              >{#each allModels.filter((item) => item.is_active && item.id !== deletingModel?.id) as model}<option
                  value={model.id}
                  >{providers.find((item) => item.id === model.provider_id)
                    ?.label} · {model.model_id}</option
                >{/each}</select
            ></label
          >{:else}<p class="muted mt-3 text-sm">
            Its settings are removed; completed run snapshots remain unchanged.
          </p>{/if}
        <div class="mt-6 flex justify-end gap-2">
          <button
            onclick={() => (deletingModel = null)}
            class="btn btn-secondary">Cancel</button
          ><button
            onclick={removeModel}
            disabled={deletingModel.is_default && !replacementModelRecordId}
            class="btn btn-primary">Remove model</button
          >
        </div>
      </div>
    </div>{/if}

  {#if deletingProvider}<div
      class="fixed inset-0 z-50 grid place-items-center bg-black/35 p-5"
    >
      <div
        use:modalFocus={{ onclose: () => (deletingProvider = null) }}
        class="surface max-h-[94vh] w-full max-w-md overflow-y-auto rounded-3xl p-7"
        role="alertdialog"
        aria-modal="true"
        aria-labelledby="remove-provider-title"
      >
        <h2 id="remove-provider-title" class="text-xl font-semibold">
          Remove {deletingProvider.label}?
        </h2>
        <p class="muted mt-3 text-sm">
          The provider and its model records will be removed. Completed run
          snapshots remain unchanged.
        </p>
        {#if (models[deletingProvider.id] ?? []).some((item) => item.is_default)}<label
            class="mt-5 block text-sm font-semibold"
            >Replacement default model<select
              bind:value={replacementModelRecordId}
              class="field"
              ><option value="">Choose a replacement</option
              >{#each allModels.filter((item) => item.is_active && item.provider_id !== deletingProvider?.id) as model}<option
                  value={model.id}
                  >{providers.find((item) => item.id === model.provider_id)
                    ?.label} · {model.model_id}</option
                >{/each}</select
            ></label
          >{/if}
        <div class="mt-6 flex justify-end gap-2">
          <button
            onclick={() => (deletingProvider = null)}
            class="btn btn-secondary">Cancel</button
          ><button
            onclick={removeProvider}
            disabled={(models[deletingProvider.id] ?? []).some(
              (item) => item.is_default
            ) && !replacementModelRecordId}
            class="btn btn-primary">Remove provider</button
          >
        </div>
      </div>
    </div>{/if}

  <GuidedTour tourId="models" steps={tourSteps} bind:open={tourOpen} />
{/if}

<style>
  .field {
    margin-top: 0.4rem;
    width: 100%;
    border: 1px solid var(--line);
    border-radius: 0.75rem;
    background: var(--paper);
    padding: 0.68rem 0.78rem;
    font-weight: 400;
  }
  .subfield {
    width: 100%;
    min-height: 2.35rem;
    border: 1px solid var(--line);
    border-radius: 0.65rem;
    background: var(--paper);
    padding: 0.5rem 0.65rem;
    font-size: 0.75rem;
    font-weight: 400;
    color: var(--ink);
  }
  .provider-header {
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto;
    align-items: center;
    gap: 1rem;
  }
  .provider-summary {
    width: 100%;
  }
  .provider-actions {
    justify-content: flex-end;
  }
  @media (max-width: 960px) {
    .provider-header {
      grid-template-columns: minmax(0, 1fr);
      align-items: start;
    }
    .provider-actions {
      width: 100%;
    }
  }
  @media (max-width: 520px) {
    .provider-actions .btn {
      width: 2.25rem;
      padding-left: 0.5rem;
      padding-right: 0.5rem;
    }
    .provider-actions .action-label {
      display: none;
    }
  }
</style>
