<script lang="ts">
  import ChoiceDialog from './ChoiceDialog.svelte';

  let {
    onsave,
    ondiscard,
    oncancel,
    busy = false,
    error = '',
    saveLabel = 'Save',
    description = 'Your changes have not been saved. A failed save keeps this editor open.'
  }: {
    onsave: () => void;
    ondiscard: () => void;
    oncancel: () => void;
    busy?: boolean;
    error?: string;
    saveLabel?: string;
    description?: string;
  } = $props();
</script>

<ChoiceDialog
  title="Save your changes?"
  {description}
  {busy}
  {error}
  {oncancel}
  cancelLabel="Keep editing"
  choices={[
    { label: 'Discard changes', onselect: ondiscard },
    {
      label: busy ? 'Saving…' : saveLabel,
      onselect: onsave,
      primary: true
    }
  ]}
/>
