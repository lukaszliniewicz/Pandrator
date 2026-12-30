<script lang="ts">
  import { onMount } from 'svelte';
  import { ApiError } from './api';
  import { settingApi } from './admin-api';
  import DialogError from './DialogError.svelte';
  import { errorMessage } from './errors';

  const KEY = 'network.allowed_addresses';
  let revision = $state(0);
  let saved = $state('');
  let text = $state('');
  let loaded = $state(false);
  let busy = $state(false);
  let error = $state('');
  let message = $state('');

  const lines = (value: string) =>
    value
      .split('\n')
      .map((line) => line.trim())
      .filter(Boolean);

  function take(result: { revision: number; value: string[] }) {
    revision = result.revision;
    saved = text = result.value.join('\n');
  }

  async function load() {
    error = '';
    try {
      take(await settingApi.get<string[]>(KEY));
      loaded = true;
    } catch (caught) {
      // Nothing is allowed until somebody saves the first address.
      if (caught instanceof ApiError && caught.status === 404) loaded = true;
      else error = errorMessage(caught);
    }
  }

  async function save() {
    busy = true;
    error = message = '';
    try {
      take(await settingApi.put<string[]>(KEY, revision, lines(text)));
      message = 'Saved. It counts from the next request on.';
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      busy = false;
    }
  }

  onMount(() => void load());
</script>

<section
  class="surface mt-6 rounded-2xl p-6"
  aria-labelledby="allowed-addresses"
>
  <h2 id="allowed-addresses" class="text-xl font-semibold">
    Services in your own network
  </h2>
  <p class="muted mt-3 text-sm leading-relaxed">
    The owner's own workspace can use speech services and language models at any
    address. All other workspaces reach only the internet, so that nobody can
    look around in this network through Pandrator. If they are to use a service
    on this server or beside it, write down its address and port.
  </p>
  {#if loaded}
    <label class="mt-4 block text-sm font-semibold"
      >Allowed addresses, one on each line<textarea
        class="input mt-1.5 min-h-24 w-full resize-y font-normal"
        spellcheck="false"
        placeholder="192.168.1.20:11434"
        disabled={busy}
        bind:value={text}
        oninput={() => (message = '')}></textarea></label
    >
    <button
      class="btn btn-secondary mt-3"
      onclick={save}
      disabled={busy || lines(text).join('\n') === saved}
      >{busy ? 'Saving…' : 'Save addresses'}</button
    >
  {:else if !error}<p class="muted mt-4 text-sm">Loading…</p>{/if}
  <DialogError message={error} />
  {#if error && !loaded}<button class="btn btn-secondary mt-3" onclick={load}
      >Try again</button
    >{/if}
  {#if message}<p role="status" class="muted mt-3 text-sm">{message}</p>{/if}
</section>
