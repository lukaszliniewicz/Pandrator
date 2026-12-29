<script lang="ts">
  import { choose } from './stored-choice';
  import type { SpeechPlanState } from './session-flow';
  let {
    plan,
    disabled = false,
    label = 'Generate from speech plan',
    onselect
  }: {
    plan: SpeechPlanState | null;
    disabled?: boolean;
    label?: string;
    onselect: (id: string) => Promise<unknown>;
  } = $props();
</script>

<label class="block text-sm font-semibold"
  >{label}
  <select
    class="input mt-2 w-full font-medium"
    value={plan?.selected_revision_id ?? ''}
    disabled={disabled || !plan?.items.length}
    onchange={(event) =>
      choose(event.currentTarget, onselect, () => plan?.selected_revision_id)}
  >
    {#if !plan?.items.length}<option value=""
        >Prepare a speech plan first</option
      >{/if}
    {#each plan?.items ?? [] as item (item.id)}
      <option value={item.id}
        >{item.repair_batch
          ? `Automatic repair · ${item.repair_batch.applied_count} accepted`
          : `v${item.revision_number} · ${item.reviewed ? 'Reviewed' : item.origin === 'manual' ? 'Edited' : 'Automatic'}`}
        · {item.active_segment_count} blocks{item.is_repair_checkpoint
          ? ' · selected checkpoint'
          : ''}{item.id === plan?.latest_revision_id
          ? ' · latest'
          : ''}{!item.compatible ? ' · different text' : ''}</option
      >
    {/each}
  </select>
</label>
