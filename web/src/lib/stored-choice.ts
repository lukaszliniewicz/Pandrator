import { tick } from 'svelte';

/**
 * Act on a choice in a select, then show what is stored. Svelte writes a
 * select only when its value changes, so a choice that was refused or taken
 * back would stay on the screen as if it were in use.
 */
export async function choose(
  picker: HTMLSelectElement,
  act: (value: string) => unknown,
  stored: () => string | null | undefined
) {
  try {
    await act(picker.value);
  } finally {
    await tick();
    picker.value = stored() ?? '';
  }
}
