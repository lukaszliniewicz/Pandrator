<script lang="ts">
  import { ChevronRight } from '@lucide/svelte';
  import { appState } from './app-state.svelte';
  import type { ReadinessKind } from './readiness.svelte';

  let { kind }: { kind: ReadinessKind } = $props();

  type Way = { title: string; text: string; href: string; then: string };
  const WAYS: Record<ReadinessKind, Way[]> = {
    speech: [
      {
        title: 'A voice on this computer',
        text: 'Free, and your text stays here. Small voices do well without a graphics card, large ones need one.',
        href: '/providers?tab=local#component-audio_cpp',
        then: 'Choose a voice model and install it.'
      },
      {
        title: 'An account with a speech service',
        text: 'ElevenLabs, OpenAI or Google. You need an API key; they charge by length, and your text is sent to them.',
        href: '/providers?tab=external',
        then: 'Open a service, enter your API key and test it.'
      },
      {
        title: 'A speech server you already have',
        text: 'For example Kokoro or Chatterbox on another computer. You need its address.',
        href: '/providers?tab=external',
        then: 'Enter the address of your server and test it.'
      }
    ],
    transcription: [
      {
        title: 'An engine on this computer',
        text: 'Free, and your recordings stay here.',
        href: '/providers?tab=local#component-crispasr',
        then: 'Install CrispASR, the transcription engine.'
      },
      {
        title: 'An account with a transcription service',
        text: 'You need an API key; they charge by length, and your recordings are sent to them.',
        href: '/providers?tab=external&service=stt',
        then: 'Open a transcription service, enter your API key and test it.'
      }
    ],
    language_model: [
      {
        title: 'An account or your own server',
        text: 'For example OpenAI, Anthropic, Google or OpenRouter with an API key, or Ollama and LM Studio without one.',
        href: '/providers?tab=llm',
        then: 'Connect a language model and test it.'
      }
    ]
  };
</script>

<ul class="divide-y divide-[var(--line)] border-t border-[var(--line)]">
  {#each WAYS[kind] as way (way.title)}
    <li>
      <a
        href={way.href}
        class="way flex items-center gap-4 py-3.5"
        onclick={() => appState.showSetupReturn(way.then)}
      >
        <span class="min-w-0 flex-1"
          ><strong class="block text-sm">{way.title}</strong><span
            class="muted mt-0.5 block text-sm leading-relaxed">{way.text}</span
          ></span
        >
        <ChevronRight size={18} class="shrink-0" />
      </a>
    </li>
  {/each}
</ul>

<style>
  .way:hover strong {
    color: var(--accent);
  }
</style>
