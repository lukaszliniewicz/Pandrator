<script lang="ts">
  import { onDestroy, tick } from 'svelte';
  import { ApiError } from './api';
  import ChoiceDialog from './ChoiceDialog.svelte';
  import DialogError from './DialogError.svelte';
  import { FormActions } from './form-actions.svelte';
  import { previewRecast } from './generation-recast';

  let {
    sessionId,
    speaker,
    offered,
    disabled,
    onuse
  }: {
    sessionId: string;
    /** The speaker as the comparison with the recordings names it. */
    speaker: string;
    /** The library has another recording of the voice than the project keeps. */
    offered: boolean;
    disabled: boolean;
    onuse: () => Promise<void>;
  } = $props();

  // How many recorded passages use the voice; known before anything is asked.
  let passages = $state<number | null>(null);
  let used = $state(false);
  let confirmation = $state<HTMLElement>();
  const actions = new FormActions();
  const counting = new AbortController();
  onDestroy(() => counting.abort());

  const ask = () =>
    actions.run('ask', async () => {
      try {
        const { selectors } = await previewRecast(
          sessionId,
          {},
          counting.signal
        );
        const own = selectors.find((item) => item.key === speaker);
        passages = own ? own.affected_count - own.missing_count : 0;
      } catch (caught) {
        // Without a speech plan nothing has been recorded yet.
        if (
          !(caught instanceof ApiError) ||
          caught.code !== 'revision_conflict'
        )
          throw caught;
        passages = 0;
      }
    });

  const use = () =>
    actions.run('use', async () => {
      await onuse();
      used = true;
      passages = null;
      await tick();
      confirmation?.focus();
    });
</script>

{#if offered}<button
    type="button"
    class="btn mt-2 text-xs"
    {disabled}
    aria-busy={actions.busy('ask')}
    onclick={ask}>Use the new recording of this voice</button
  >{#if passages === null}<DialogError message={actions.error} />{/if}
{:else if used}<p
    bind:this={confirmation}
    tabindex="-1"
    class="muted mt-2 text-xs"
  >
    The project now uses the new recording.
  </p>{/if}
{#if passages !== null}<ChoiceDialog
    title="Use the new recording of this voice?"
    description={passages
      ? `${passages} recorded ${passages === 1 ? 'passage' : 'passages'} will be marked as changed. The audio stays until you record ${passages === 1 ? 'it' : 'them'} again.`
      : 'Nothing has been recorded with this voice yet.'}
    choices={[
      {
        label: 'Use the new recording',
        primary: true,
        onselect: () => void use()
      }
    ]}
    busy={actions.busy('use')}
    error={actions.error}
    oncancel={() => {
      passages = null;
      actions.error = '';
    }}
  />{/if}
