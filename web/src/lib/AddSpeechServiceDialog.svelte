<script lang="ts">
  import { onDestroy } from 'svelte';
  import { X } from '@lucide/svelte';
  import { speechServiceApi } from './admin-api';
  import type { TtsDiscovery, TtsService } from './api-models';
  import DialogError from './DialogError.svelte';
  import { FormActions } from './form-actions.svelte';
  import { modalDialog } from './modal-dialog';
  import {
    discoveredRecordFrom,
    replacedDiscoveryRecord
  } from './tts-service-records';

  let {
    records,
    workspaceId,
    onadd,
    onclose
  }: {
    /** The services saved so far: one of them may be the one at this address. */
    records: readonly TtsService[];
    workspaceId?: string;
    /** Saves the service; an error it throws is shown here. */
    onadd: (record: TtsService) => Promise<void>;
    onclose: () => void;
  } = $props();

  const id = $props.id();
  const actions = new FormActions();
  let address = $state('http://127.0.0.1:8000');
  let key = $state('');
  let found = $state<TtsDiscovery | null>(null);
  let name = $state('');
  let model = $state('');
  let voice = $state('');
  let text = $state('Hello, this is how I sound.');
  let recording = $state('');
  let heard = $state(false);

  const replaced = $derived(found && replacedDiscoveryRecord(records, found));
  const count = (number: number, one: string) =>
    `${number} ${one}${number === 1 ? '' : 's'}`;

  function clearRecording() {
    if (recording) URL.revokeObjectURL(recording);
    recording = '';
  }

  // What was found belongs to the address and key that were tried.
  function changed() {
    found = null;
    heard = false;
    clearRecording();
    actions.error = '';
  }

  const tryIt = () =>
    actions.run('try', async () => {
      changed();
      const answer = await speechServiceApi.discover(
        {
          base_url: address.trim(),
          ...(key.trim() ? { api_key: key.trim() } : {})
        },
        workspaceId
      );
      const record = discoveredRecordFrom(records, answer);
      found = answer;
      name = record.name;
      model = answer.default_model || answer.models?.[0] || '';
      voice = answer.default_voice || answer.voices?.[0] || '';
    });

  const listen = () =>
    actions.run('listen', async () => {
      if (!found) return;
      clearRecording();
      const audio = await speechServiceApi.discoverySample(
        {
          base_url: found.api_base ?? address.trim(),
          ...(key.trim() ? { api_key: key.trim() } : {}),
          speech_path: found.speech_path ?? '/v1/audio/speech',
          adapter: found.adapter as 'openai_compatible' | 'generic_json',
          provider: found.provider ?? 'openai',
          request_fields: found.request_fields as Record<string, string>,
          request_defaults: found.request_defaults,
          model,
          voice,
          text: text.trim()
        },
        workspaceId
      );
      recording = URL.createObjectURL(audio);
      heard = true;
    });

  const add = () =>
    actions.run('add', async () => {
      if (!found) return;
      const record = discoveredRecordFrom(records, found);
      await onadd({
        ...record,
        name: name.trim() || record.name,
        default_model: model || record.default_model,
        default_voice: voice || record.default_voice,
        ...(key.trim() ? { api_key: key.trim() } : {})
      });
    });

  onDestroy(clearRecording);
</script>

<dialog
  use:modalDialog={{
    onclose: () => {
      if (!actions.busy('add')) onclose();
    }
  }}
  aria-labelledby={`${id}-title`}
  class="add-service"
>
  <header class="flex items-start justify-between gap-4 px-5 pt-5 sm:px-7">
    <h2 id={`${id}-title`} class="text-2xl font-semibold">
      Add a speech service
    </h2>
    <button
      type="button"
      onclick={onclose}
      disabled={actions.busy('add')}
      aria-label="Close"
      class="btn btn-icon btn-secondary"><X size={19} /></button
    >
  </header>
  <div class="modal-scroll px-5 pb-5 sm:px-7">
    <form
      onsubmit={(event) => {
        event.preventDefault();
        void tryIt();
      }}
    >
      <label class="mt-5 block text-sm font-semibold"
        >Address<input
          bind:value={address}
          oninput={changed}
          required
          minlength="8"
          autocomplete="off"
          spellcheck="false"
          class="field"
        /></label
      >
      <label class="mt-4 block text-sm font-semibold"
        >API key, if the service asks for one<input
          bind:value={key}
          oninput={changed}
          type="password"
          autocomplete="new-password"
          class="field"
        /></label
      >
      <button
        class="btn mt-4"
        class:btn-primary={!found}
        class:btn-secondary={found}
        aria-busy={actions.busy('try')}
        disabled={actions.busy()}
        >{actions.busy('try')
          ? 'Trying…'
          : found
            ? 'Try again'
            : 'Try it'}</button
      >
    </form>

    <div role="status">
      {#if found}
        <h3
          class="mt-6 border-t border-[var(--line)] pt-5 font-semibold"
          id={`${id}-found`}
        >
          Found {found.name ?? 'a speech service'}
        </h3>
        <p class="muted mt-1 text-sm">
          {count(found.models?.length ?? 0, 'model')}, {count(
            found.voices?.length ?? 0,
            'voice'
          )}.
        </p>
        {#if found.route_assumed}<p class="mt-2 text-sm">
            It did not say how to ask it for speech, so Pandrator will ask the
            way OpenAI's service is asked. Hear a sample first to be sure that
            this works.
          </p>{/if}
        {#if replaced}<p class="mt-2 text-sm">
            This replaces the saved settings of {replaced.name}. Its key stays,
            unless you entered a new one.
          </p>{/if}
      {/if}
    </div>

    {#if found}
      <section aria-labelledby={`${id}-found`}>
        <label class="mt-4 block text-sm font-semibold"
          >Name<input
            bind:value={name}
            maxlength="160"
            autocomplete="off"
            class="field"
          /></label
        >
        <div class="mt-4 grid gap-4 sm:grid-cols-2">
          <label class="block text-sm font-semibold"
            >Model{#if found.models?.length}<select
                bind:value={model}
                class="field"
                >{#each found.models as item}<option value={item}>{item}</option
                  >{/each}</select
              >{:else}<input
                bind:value={model}
                autocomplete="off"
                class="field"
              />{/if}</label
          >
          <label class="block text-sm font-semibold"
            >Voice{#if found.voices?.length}<select
                bind:value={voice}
                class="field"
                >{#each found.voices as item}<option value={item}>{item}</option
                  >{/each}</select
              >{:else}<input
                bind:value={voice}
                autocomplete="off"
                class="field"
              />{/if}</label
          >
        </div>
        <label class="mt-4 block text-sm font-semibold"
          >Sample sentence<input
            bind:value={text}
            maxlength="300"
            class="field"
          /></label
        >
        <div class="mt-3 flex flex-wrap items-center gap-3">
          <button
            type="button"
            class="btn btn-secondary"
            aria-busy={actions.busy('listen')}
            disabled={actions.busy() || !text.trim()}
            onclick={listen}
            >{actions.busy('listen')
              ? 'Speaking…'
              : heard
                ? 'Speak again'
                : 'Hear a sample'}</button
          >
          {#if recording}<audio
              controls
              autoplay
              src={recording}
              aria-label="Sample"
              class="h-10 min-w-0 flex-1"
            ></audio>{/if}
        </div>
      </section>
    {/if}
  </div>
  <footer class="border-t border-[var(--line)] px-5 py-4 sm:px-7">
    <DialogError message={actions.error} />
    <div class="flex flex-wrap justify-end gap-2" class:mt-3={actions.error}>
      <button
        type="button"
        onclick={onclose}
        disabled={actions.busy('add')}
        class="btn btn-secondary">Cancel</button
      >
      <button
        type="button"
        class="btn"
        class:btn-primary={found}
        class:btn-secondary={!found}
        aria-busy={actions.busy('add')}
        disabled={!found || actions.busy()}
        onclick={add}
        >{actions.busy('add')
          ? 'Saving…'
          : replaced
            ? 'Replace'
            : found?.route_assumed && !heard
              ? 'Add as OpenAI-compatible'
              : 'Add'}</button
      >
    </div>
  </footer>
</dialog>

<style>
  .add-service {
    width: min(36rem, calc(100vw - 2rem));
    max-height: calc(100dvh - 2rem);
    margin: auto;
    border: 1px solid var(--line);
    border-radius: 1.25rem;
    background: var(--paper);
    color: var(--ink);
    overflow: hidden;
  }
  .add-service[open] {
    display: flex;
    flex-direction: column;
  }
  .add-service::backdrop {
    background: rgb(0 0 0 / 45%);
  }
  .field {
    margin-top: 0.4rem;
    width: 100%;
    min-width: 0;
    border: 1px solid var(--line);
    border-radius: 0.72rem;
    background: var(--paper);
    padding: 0.65rem 0.72rem;
    font-weight: 400;
    color: var(--ink);
  }
</style>
