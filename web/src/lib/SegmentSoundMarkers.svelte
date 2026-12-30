<script lang="ts">
  import { Bell, Pencil } from '@lucide/svelte';
  import {
    soundPlacementLabel,
    type ProjectSoundCue
  } from './project-sounds-api';
  import { soundAudioUrl } from './sound-api';
  import AudioPlayer from './AudioPlayer.svelte';
  let {
    cues,
    beside = false,
    onedit
  }: {
    cues: ProjectSoundCue[];
    /**
     * In the line of a passage's buttons. The sounds arrive a moment after the
     * passage, and there they push nothing away from under the pointer.
     */
    beside?: boolean;
    onedit?: (cue: ProjectSoundCue) => void;
  } = $props();
  let opened = $state('');
  const shown = $derived(cues.find((cue) => cue.logical_id === opened));
</script>

{#if cues.length}<div
    class={beside ? 'contents' : 'my-2 flex flex-wrap gap-2'}
    role="group"
    aria-label="Segment sound effects"
  >
    {#each cues as cue (cue.logical_id)}<button
        class="flex max-w-64 items-center gap-1 rounded-lg border border-[var(--line)] px-2 py-1 text-xs"
        title={`${cue.sound.name} · ${soundPlacementLabel(cue.anchor)} · ${cue.playback.mode}${!cue.included ? ' · Excluded' : ''}${cue.placement_status === 'needs_placement' ? ' · Needs placement' : ''}`}
        aria-expanded={opened === cue.logical_id}
        onclick={() =>
          (opened = opened === cue.logical_id ? '' : cue.logical_id)}
        ><Bell size={13} class="shrink-0" /><span class="truncate"
          >{cue.sound.name}</span
        >{#if cue.placement_status === 'needs_placement'}<span class="muted"
            >· Pending</span
          >{/if}{#if !cue.included}<span class="muted">· Excluded</span
          >{/if}</button
      >{/each}
    {#if shown}<div
        class="basis-full space-y-2 rounded-lg border border-[var(--line)] p-2 text-xs"
      >
        <p class="muted">
          {soundPlacementLabel(shown.anchor)} · {shown.playback.mode}
        </p>
        {#if shown.anchor.resolution?.reason}<p class="muted">
            {shown.anchor.resolution.reason}
          </p>{/if}
        {#if shown.sound.artifact_id}<div class="max-w-80">
            <AudioPlayer
              src={soundAudioUrl(shown.sound.artifact_id)}
              label={shown.sound.name}
              compact
              preload="none"
            />
          </div>{/if}
        {#if onedit}<button
            class="flex items-center gap-1 text-[var(--accent)]"
            onclick={() => onedit?.(shown)}><Pencil size={13} />Edit cue</button
          >{/if}
      </div>{/if}
  </div>{/if}
