<script lang="ts">
  import { ArrowLeft, LoaderCircle } from '@lucide/svelte';
  import { onMount } from 'svelte';
  import CopyLine from '$lib/CopyLine.svelte';
  import McpLocalPathsPanel from '$lib/McpLocalPathsPanel.svelte';
  import { timeSince } from '$lib/assistant-work';
  import {
    assistantName,
    assistantsApi,
    type AssistantConnection
  } from '$lib/assistants-api';
  import { errorMessage } from '$lib/errors';

  let connection = $state<AssistantConnection | null>(null);
  let error = $state('');
  let chosen = $state('');
  let reading = false;

  const program = $derived(
    connection?.programs.find((item) => item.id === chosen) ??
      connection?.programs[0]
  );

  async function load() {
    if (reading) return;
    reading = true;
    try {
      connection = await assistantsApi.connection();
      error = '';
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      reading = false;
    }
  }

  onMount(() => {
    void load();
    // Somebody who has just connected an assistant sees it arrive here.
    const timer = window.setInterval(() => {
      if (document.visibilityState === 'visible') void load();
    }, 10_000);
    return () => window.clearInterval(timer);
  });
</script>

<div class="mx-auto max-w-3xl">
  <a
    class="muted inline-flex items-center gap-2 text-sm hover:underline"
    href="/settings"
  >
    <ArrowLeft size={15} /> Application settings
  </a>
  <h1 class="mt-4 text-3xl font-semibold">AI assistants</h1>
  <p class="mt-3 leading-relaxed">
    Claude, Codex and other assistants can work in Pandrator for you: correct
    and translate subtitles, prepare a book for its voices, find the speakers,
    make recordings and check them. The model you already use does the work, so
    Pandrator needs no key for it.
  </p>

  {#if error}<p
      role="alert"
      class="mt-5 rounded-xl bg-[var(--danger-soft)] p-3 text-sm"
    >
      {error}
      <button class="underline" onclick={() => void load()}>Try again</button>
    </p>{/if}

  {#if !connection && !error}<p
      class="muted mt-6 flex items-center gap-2 text-sm"
      role="status"
    >
      <LoaderCircle class="animate-spin" size={16} /> Looking how this installation
      can be reached…
    </p>{/if}

  {#if connection}
    <section class="surface mt-6 rounded-2xl p-5 sm:p-6">
      <h2 class="text-xl font-semibold">Connect one</h2>
      {#if connection.here && !connection.ready}
        <p class="mt-3 text-sm" role="status">{connection.reason}</p>
      {:else if connection.here && program}
        <div
          class="mt-4 flex flex-wrap gap-2"
          role="group"
          aria-label="Your program"
        >
          {#each connection.programs as item (item.id)}<button
              class="mode-choice rounded-lg border border-[var(--line)] px-3 py-1.5 text-sm"
              class:chosen={item.id === program.id}
              aria-pressed={item.id === program.id}
              onclick={() => (chosen = item.id)}>{item.name}</button
            >{/each}
        </div>
        <p class="mt-5 mb-2 text-sm">
          {#if program.kind === 'command'}Run this line once in a terminal:{:else}Add
            this to <code class="[overflow-wrap:anywhere]">{program.file}</code
            >, beside what is there already:{/if}
        </p>
        <CopyLine text={program.text} label={`the text for ${program.name}`} />
        {#if program.after}<p class="muted mt-2 text-sm">
            {program.after}
          </p>{/if}
        <p class="mt-4 text-sm">
          Then ask it for something, for example: “Look at my project in
          Pandrator and correct the subtitles.”
        </p>
      {:else if connection.remote}
        <p class="mt-3 text-sm">
          Run these lines in a terminal on the computer where your assistant is.
          The third one opens a page here on which you allow the connection. The
          last one prints the entry for Claude Code and says where it goes; for
          another program write <code>codex</code>, <code>opencode</code>,
          <code>claude-desktop</code>, <code>cursor</code>,
          <code>vscode</code> or <code>antigravity</code> in its place.
        </p>
        <ol class="mt-4 space-y-3">
          {#each connection.remote.steps as step, index}<li>
              <CopyLine text={step} label={`line ${index + 1}`} />
            </li>{/each}
        </ol>
      {/if}
    </section>

    <section class="surface mt-6 rounded-2xl p-5 sm:p-6">
      <h2 class="text-xl font-semibold">Who has called</h2>
      {#if connection.calls.length}
        <ul class="mt-3 divide-y divide-[var(--line)] text-sm">
          {#each connection.calls as call (`${call.name}/${call.version}`)}<li
              class="flex flex-wrap justify-between gap-x-4 py-2"
            >
              <span class="font-semibold [overflow-wrap:anywhere]"
                >{assistantName(call.name)}</span
              ><span class="muted">{timeSince(call.at)}</span>
            </li>{/each}
        </ul>
      {:else}<p class="muted mt-3 text-sm">
          No assistant has called yet. The first call appears here by itself.
        </p>{/if}
      <p class="muted mt-3 text-sm">
        What has access to your account, and how to withdraw it: <a
          class="underline"
          href="/settings/account">Your account</a
        >.
      </p>
    </section>

    {#if connection.folders}<McpLocalPathsPanel />{/if}
  {/if}
</div>

<style>
  .chosen {
    border-color: var(--accent);
    background: var(--accent-soft);
    font-weight: 600;
  }
</style>
