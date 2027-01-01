<script lang="ts">
  import { untrack } from 'svelte';
  import { X } from '@lucide/svelte';
  import type { TtsService } from './api-models';
  import CredentialStorageFields, {
    type CredentialBackendProfile
  } from './CredentialStorageFields.svelte';
  import DialogError from './DialogError.svelte';
  import { FormActions } from './form-actions.svelte';
  import LocalModelPicker from './LocalModelPicker.svelte';
  import { modalDialog } from './modal-dialog';
  import ParameterLabel from './ParameterLabel.svelte';
  import SettingField from './SettingField.svelte';
  import { changedFields } from './service-changes';
  import { numberPresentation, settingLabel } from './settings-fields';
  import { sharedKeyNote } from './shared-keys';

  let {
    service,
    saved,
    elsewhere = false,
    backends,
    builtinDefaults,
    reread,
    onsave,
    onclose
  }: {
    service: TtsService;
    /** What has been saved for it, if anything. */
    saved: Partial<TtsService> | undefined;
    /** Opened to use it at another address than the Manager's. */
    elsewhere?: boolean;
    backends: CredentialBackendProfile[];
    builtinDefaults: Record<string, unknown>;
    /** Loads the services again after somebody else has changed them. */
    reread: () => Promise<unknown>;
    /** Saves what was changed; an error it throws is shown here. */
    onsave: (changes: Partial<TtsService>) => Promise<void>;
    onclose: () => void;
  } = $props();

  const SERVICE_SETTING_KEYS: Record<string, string[]> = {
    xtts: [
      'temperature',
      'length_penalty',
      'repetition_penalty',
      'top_k',
      'top_p',
      'do_sample',
      'num_beams',
      'enable_text_splitting',
      'stream_chunk_size',
      'gpt_cond_len',
      'gpt_cond_chunk_len',
      'max_ref_len',
      'sound_norm_refs',
      'overlap_wav_len'
    ],
    voxcpm: [
      'voxcpm_cfg_value',
      'voxcpm_inference_timesteps',
      'voxcpm_normalize',
      'voxcpm_denoise',
      'voxcpm_retry_badcase',
      'voxcpm_retry_badcase_max_times',
      'voxcpm_retry_badcase_ratio_threshold',
      'voxcpm_min_len',
      'voxcpm_max_len'
    ],
    fishs2: [
      'fishs2_temperature',
      'fishs2_top_p',
      'fishs2_max_new_tokens',
      'fishs2_top_k',
      'fishs2_min_tokens_before_end',
      'fishs2_n_threads',
      'fishs2_verbose'
    ],
    voxtral: [
      'voxtral_max_frames',
      'voxtral_euler_steps',
      'voxtral_chunk',
      'voxtral_max_chunk_chars',
      'voxtral_chunk_silence_ms',
      'voxtral_strip_quotes',
      'voxtral_strip_diacritics',
      'voxtral_level_audio'
    ],
    chatterbox: [
      'chatterbox_temperature',
      'chatterbox_repetition_penalty',
      'chatterbox_min_p',
      'chatterbox_top_p',
      'chatterbox_top_k',
      'chatterbox_exaggeration',
      'chatterbox_cfg_weight',
      'chatterbox_norm_loudness'
    ],
    silero: ['silero_stress_mode', 'silero_sample_rate'],
    openai: ['openai_audio_instructions'],
    gemini: ['openai_audio_instructions'],
    azure_speech_mai_voice_2: [
      'azure_speech_style',
      'azure_speech_style_degree',
      'azure_speech_output_format'
    ]
  };

  const SECRET_LABELS: Record<string, string> = {
    vertex_ai: 'Google service-account JSON',
    elevenlabs: 'ElevenLabs API key',
    azure_speech_mai_voice_2: 'Azure Speech key'
  };
  type CredentialBackend = 'database' | 'environment' | 'keyring' | 'file';

  // The dialog keeps what it was opened with, whatever is read meanwhile.
  const opened = untrack(() => $state.snapshot(service) as TtsService);
  const before = untrack(() => $state.snapshot(saved) as Partial<TtsService>);
  const id = $props.id();
  const actions = new FormActions(() => reread());
  const kind = opened.id.toLowerCase().replaceAll('-', '_');
  const settingKeys = SERVICE_SETTING_KEYS[kind] ?? [];
  const listed = (opened.model_catalog ?? []).map((item) => item.id);
  const firstBackend = (): CredentialBackend => {
    const reference = String(before?.secret_ref ?? '');
    if (opened.credential_backend) return opened.credential_backend;
    if (reference.startsWith('env:')) return 'environment';
    if (reference.startsWith('keyring:')) return 'keyring';
    return reference.startsWith('file') ? 'file' : 'database';
  };
  const existingBackend = firstBackend();
  const lines = (value: string) => [
    ...new Set(
      value
        .split(/[\n,;]+/)
        .map((line) => line.trim())
        .filter(Boolean)
    )
  ];

  const opensElsewhere = untrack(() => elsewhere);
  let mode = $state(
    opensElsewhere ? 'external' : (opened.connection_mode ?? 'external')
  );
  const addressBefore = String(
    before?.api_base ??
      (opened.connection_mode === 'managed_local' ? '' : opened.api_base) ??
      ''
  );
  let address = $state(opensElsewhere ? '' : addressBefore);
  let vertexProject = $state(String(opened.vertex_project ?? ''));
  let vertexLocation = $state(String(opened.vertex_location ?? ''));
  let backend = $state<CredentialBackend>(existingBackend);
  const referenceBefore =
    opened.credential_reference ??
    (existingBackend === 'environment'
      ? String(before?.secret_ref ?? '').slice('env:'.length)
      : '');
  let reference = $state(referenceBefore);
  let secret = $state('');
  let deletePrevious = $state(false);
  let removeKey = $state(false);
  const ownBefore = (before?.models ?? opened.models ?? []).filter(
    (model) => !listed.includes(model)
  );
  let ownText = $state(ownBefore.join('\n'));
  const modelBefore = opened.default_model || opened.models?.[0] || '';
  let model = $state(modelBefore);
  let settings = $state<Record<string, unknown>>({
    ...(opened.settings ?? {})
  });

  const choices = $derived([
    ...new Set([...listed, ...lines(ownText), model].filter(Boolean))
  ]);
  const grouped = (opened.model_catalog ?? []).some((item) =>
    Boolean(item.family ?? item.catalogue_info?.family)
  );
  const loadedModels = (opened.model_catalog ?? [])
    .filter((item) => item.loaded === true)
    .map((item) => item.id);

  function setServiceSetting(key: string, value: unknown) {
    settings = { ...settings, [key]: value };
  }

  // Only what was changed: the rest keeps coming from this version's catalogue.
  function changes(): Partial<TtsService> {
    const own = lines(ownText);
    const gone = ownBefore.filter((item) => !own.includes(item));
    const added = own.filter((item) => !ownBefore.includes(item));
    const changed: Partial<TtsService> = {};
    if (mode !== (opened.connection_mode ?? 'external'))
      changed.connection_mode = mode;
    if (address.trim() && address.trim() !== addressBefore)
      changed.api_base = address.trim();
    if (mode === 'managed_local')
      changed.managed_service_id = opened.managed_service_id;
    if (model !== modelBefore) changed.default_model = model;
    Object.assign(
      changed,
      changedFields(
        { settings: opened.settings ?? {} },
        { settings: $state.snapshot(settings) }
      )
    );
    if (gone.length || added.length)
      changed.models = [
        ...(saved?.models ?? ownBefore).filter(
          (item) => !gone.includes(item) && !added.includes(item)
        ),
        ...added
      ];
    if (kind === 'vertex_ai')
      Object.assign(
        changed,
        changedFields(
          {
            vertex_project: String(opened.vertex_project ?? ''),
            vertex_location: String(opened.vertex_location ?? '')
          },
          {
            vertex_project: vertexProject.trim(),
            vertex_location: vertexLocation.trim()
          }
        )
      );
    if (removeKey) return { ...changed, clear_api_key: true };
    const keyChanged =
      backend !== existingBackend ||
      reference.trim() !== referenceBefore.trim() ||
      deletePrevious ||
      Boolean(secret.trim());
    if (!keyChanged) return changed;
    return {
      ...changed,
      credential_backend: backend,
      credential_reference: reference.trim() || null,
      delete_previous_credential: deletePrevious,
      ...(secret.trim() ? { api_key: secret.trim() } : {})
    };
  }

  const save = () =>
    actions.run('save', async () => {
      if (
        mode === 'external' &&
        opened.connection_mode === 'managed_local' &&
        !address.trim()
      )
        throw new Error('Enter the address of the service.');
      await onsave(changes());
    });
</script>

<dialog
  use:modalDialog={{
    onclose: () => {
      if (!actions.busy()) onclose();
    }
  }}
  aria-labelledby={`${id}-title`}
  class="service-settings"
>
  <header
    class="flex shrink-0 items-start justify-between gap-4 border-b border-[var(--line)] px-5 py-4 sm:px-7"
  >
    <h2 id={`${id}-title`} class="text-2xl font-semibold">{opened.name}</h2>
    <button
      onclick={onclose}
      disabled={actions.busy()}
      class="btn btn-icon btn-secondary"
      aria-label="Close service settings"><X size={18} /></button
    >
  </header>
  <div class="modal-scroll px-5 pb-6 pt-5 sm:px-7">
    {#if opened.manager_component_id}<label
        class="mb-4 block text-sm font-semibold"
        >Where it runs<select bind:value={mode} class="input mt-1.5 w-full"
          ><option value="external">At the address below</option><option
            value="managed_local"
            disabled={!opened.manager_available ||
              opened.manager_component_state !== 'present'}
            >On this computer, looked after by Pandrator</option
          ></select
        ></label
      >{/if}
    {#if mode === 'external'}<label class="block text-sm font-semibold"
        >Address<input
          bind:value={address}
          autocomplete="off"
          spellcheck="false"
          class="input mt-1.5 w-full"
        />{#if kind === 'elevenlabs'}<small class="muted mt-1 block font-normal"
            >ElevenLabs' own address. Pandrator adds the rest.</small
          >{/if}</label
      >{/if}
    {#if kind === 'vertex_ai'}<div class="mt-4 grid gap-3 sm:grid-cols-2">
        <label class="block text-sm font-semibold"
          >Google Cloud project<input
            bind:value={vertexProject}
            placeholder="Taken from the JSON when empty"
            class="input mt-1.5 w-full"
          /></label
        ><label class="block text-sm font-semibold"
          >Vertex location<input
            bind:value={vertexLocation}
            placeholder="us-central1"
            class="input mt-1.5 w-full"
          /></label
        >
      </div>{/if}
    {#if !removeKey}<div class="mt-4">
        <CredentialStorageFields
          {backends}
          bind:backend
          bind:reference
          bind:secret
          bind:deletePrevious
          configured={Boolean(opened.credential_configured)}
          currentSource={opened.credential_source ?? 'none'}
          {existingBackend}
          suggestedEnvironment={opened.api_key_env ?? ''}
          secretLabel={SECRET_LABELS[kind] ?? 'API key'}
          multiline={kind === 'vertex_ai'}
          note={sharedKeyNote(kind, undefined)}
        />
      </div>{/if}
    {#if opened.credential_configured || before?.secret_ref}<label
        class="mt-3 flex items-center gap-2 text-sm"
        ><input
          type="checkbox"
          bind:checked={removeKey}
          class="accent-[var(--accent)]"
        />
        Remove the key from this service{#if ['database', 'keyring'].includes(opened.credential_source ?? '')},
          and from Pandrator if nothing else uses it{/if}</label
      >{/if}
    {#if grouped}<div class="mt-5">
        <LocalModelPicker
          id={`${id}-model`}
          label="Default model"
          value={model}
          catalog={opened.model_catalog ?? []}
          listedIds={choices}
          loadedIds={loadedModels}
          modelVoiceModes={opened.model_voice_modes ?? {}}
          onchange={(value) => (model = value)}
        />
      </div>{:else}<label class="mt-5 block text-sm font-semibold"
        >Default model{#if choices.length}<select
            bind:value={model}
            class="input mt-1.5 w-full"
            >{#each choices as item}<option value={item}>{item}</option
              >{/each}</select
          >{:else}<input
            bind:value={model}
            placeholder="Model ID"
            class="input mt-1.5 w-full"
          />{/if}</label
      >{/if}
    <label class="mt-4 block text-sm font-semibold"
      >{listed.length ? 'Further models' : 'Models'}<textarea
        bind:value={ownText}
        rows="3"
        spellcheck="false"
        class="input mt-1.5 w-full font-mono"></textarea><small
        class="muted mt-1 block font-normal"
        >{listed.length
          ? 'For a model that is not in the list yet: one ID or Azure deployment name per line.'
          : 'One ID or Azure deployment name per line.'}</small
      ></label
    >
    {#if settingKeys.length}<details
        class="mt-5 border-t border-[var(--line)] pt-4"
        open
      >
        <summary class="cursor-pointer text-sm font-semibold"
          >How it speaks</summary
        >
        <div class="provider-default-grid mt-4">
          {#each settingKeys as key}
            {#if key.startsWith('fishs2_') && !['fishs2_temperature', 'fishs2_top_p'].includes(key)}
              {@const meta = numberPresentation(key)}
              <label class="block text-xs font-semibold">
                <ParameterLabel
                  section="tts"
                  name={key}
                  label={settingLabel(key)}
                  compact
                />
                {#if key === 'fishs2_verbose'}
                  <select
                    class="input mt-1.5 w-full"
                    value={settings[key] == null ? '' : String(settings[key])}
                    onchange={(event) =>
                      setServiceSetting(
                        key,
                        event.currentTarget.value === ''
                          ? null
                          : event.currentTarget.value === 'true'
                      )}
                  >
                    <option value="">Backend default</option>
                    <option value="false">Off</option>
                    <option value="true">On</option>
                  </select>
                {:else}
                  <input
                    class="input mt-1.5 w-full"
                    type="number"
                    min={meta.min}
                    max={meta.max}
                    step={meta.step}
                    value={(settings[key] as number) ?? ''}
                    placeholder="Backend default"
                    oninput={(event) =>
                      setServiceSetting(
                        key,
                        event.currentTarget.value === ''
                          ? null
                          : event.currentTarget.valueAsNumber
                      )}
                  />
                {/if}
              </label>
            {:else}<SettingField
                section="tts"
                keyName={key}
                value={settings[key] ?? builtinDefaults[key]}
                onchange={(value) => setServiceSetting(key, value)}
                compact
              />{/if}
          {/each}
        </div>
        {#if kind === 'fishs2'}<p class="muted mt-3 text-xs">
            These settings reach the FishS2 wrapper. Its API does not apply
            speed, volume, latency or chunk-length overrides; use text delivery
            cues or audio processing for those effects.
          </p>{/if}
      </details>{/if}
  </div>
  <footer class="shrink-0 border-t border-[var(--line)] px-5 py-4 sm:px-7">
    <DialogError message={actions.error} />
    <div class="flex flex-wrap justify-end gap-2" class:mt-3={actions.error}>
      <button
        onclick={onclose}
        disabled={actions.busy()}
        class="btn btn-secondary">Cancel</button
      ><button
        onclick={save}
        disabled={actions.busy()}
        aria-busy={actions.busy()}
        class="btn btn-primary"
        >{actions.busy()
          ? 'Saving…'
          : backend !== existingBackend && !removeKey
            ? 'Move the key and save'
            : 'Save'}</button
      >
    </div>
  </footer>
</dialog>

<style>
  .service-settings {
    width: min(48rem, calc(100vw - 2rem));
    max-height: calc(100dvh - 2rem);
    margin: auto;
    border: 1px solid var(--line);
    border-radius: 1.25rem;
    background: var(--paper);
    color: var(--ink);
    overflow: hidden;
  }
  .service-settings[open] {
    display: flex;
    flex-direction: column;
  }
  .service-settings::backdrop {
    background: rgb(0 0 0 / 45%);
  }
  .provider-default-grid {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 0.8rem;
  }
  @media (max-width: 620px) {
    .provider-default-grid {
      grid-template-columns: minmax(0, 1fr);
    }
  }
</style>
