<script lang="ts">
  import TextDiff from './TextDiff.svelte';
  import { otherChanges, type ReviewChange } from './subtitle-review-changes';

  let {
    changes,
    easy,
    disabled = false,
    nowOf,
    mayPutBack,
    onputback,
    ongoto,
    ondiscard
  }: {
    changes: ReviewChange[];
    /** Those whose place still reads as it did when they were made. */
    easy: ReviewChange[];
    disabled?: boolean;
    /** What the version on the screen says there; undefined without a place. */
    nowOf: (change: ReviewChange) => string | undefined;
    mayPutBack: (change: ReviewChange) => boolean;
    onputback: (changes: ReviewChange[]) => void;
    ongoto: (change: ReviewChange) => void;
    ondiscard: () => void;
  } = $props();

  function place(change: ReviewChange) {
    const { start_ms } = (change.before ?? change.after)!;
    const seconds = Math.max(0, start_ms || 0) / 1000;
    const name = change.unit === 'passage' ? 'Spoken passage' : 'Subtitle';
    return `${name} ${change.number} at ${Math.floor(seconds / 60)}:${(seconds % 60).toFixed(1).padStart(4, '0')}`;
  }
</script>

<section
  aria-labelledby="own-changes-title"
  class="mx-5 my-3 rounded-xl border border-[var(--warning)]/40 bg-[var(--warning-soft)] p-3 text-sm sm:mx-7"
>
  <div class="flex flex-wrap items-center gap-2">
    <h3 id="own-changes-title" class="mr-auto font-semibold">
      {changes.length === 1
        ? 'One change of yours is not in this version yet'
        : `${changes.length} changes of yours are not in this version yet`}
    </h3>
    {#if easy.length > 1}<button
        type="button"
        class="btn btn-sm btn-secondary"
        {disabled}
        onclick={() => onputback(easy)}
        >{easy.length === changes.length
          ? 'Put all back'
          : `Put ${easy.length} back that nobody else touched`}</button
      >{/if}
    <button
      type="button"
      class="btn btn-sm btn-quiet"
      {disabled}
      onclick={ondiscard}>Drop them</button
    >
  </div>
  <ul class="mt-2 max-h-56 space-y-2 overflow-auto">
    {#each changes as change (`${change.unit}:${change.id}`)}
      {@const now = nowOf(change)}
      <li
        class="flex flex-wrap items-start gap-3 rounded-lg border border-[var(--line)] bg-[var(--paper)] p-2.5"
      >
        <div class="min-w-0 flex-1 basis-60">
          <p class="muted text-xs font-semibold">{place(change)}</p>
          {#if change.kind === 'deleted'}
            <p class="mt-1">
              You removed or divided it: <q>{change.before?.text}</q>
            </p>
          {:else if change.kind === 'added'}
            <p class="mt-1">You added: <q>{change.after?.text}</q></p>
          {:else}
            {#if change.before?.text !== change.after?.text}<div class="mt-1">
                <TextDiff
                  before={change.before?.text ?? ''}
                  after={change.after?.text ?? ''}
                  view="after"
                />
              </div>{/if}
            {#each otherChanges(change) as line}<p class="mt-1">
                {line}
              </p>{/each}
            {#if now !== undefined && now !== change.before?.text}<p
                class="mt-1 text-xs"
              >
                The newer version says: <q>{now}</q>
              </p>{/if}
          {/if}
        </div>
        {#if mayPutBack(change)}<button
            type="button"
            class="btn btn-sm btn-secondary"
            {disabled}
            aria-label={`Put back: ${place(change)}`}
            onclick={() => onputback([change])}>Put back</button
          >{/if}
        {#if now !== undefined}<button
            type="button"
            class="btn btn-sm btn-quiet"
            aria-label={`Show: ${place(change)}`}
            onclick={() => ongoto(change)}>Show</button
          >{/if}
      </li>
    {/each}
  </ul>
</section>
