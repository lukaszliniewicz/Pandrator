<script lang="ts">
  import { untrack } from 'svelte';
  import { page } from '$app/state';
  import { appState } from './app-state.svelte';
  import { NOTICE_TITLES, workNotices } from './work-notices.svelte';
  import { WorkWatch, workProgress, type WorkNotice } from './work-watch';

  /** The page's own name; null where the page sets the title of the tab itself. */
  let { name }: { name: string | null } = $props();

  const watch = new WorkWatch();
  let timer: number | undefined;
  // What ended while nobody looked stands in the title until somebody does.
  let missed = $state<WorkNotice['state'] | null>(null);
  const progress = $derived(workProgress(appState.jobs));
  const title = $derived(
    [
      missed ? NOTICE_TITLES[missed] : progress === null ? '' : `${progress} %`,
      name,
      'Pandrator'
    ]
      .filter(Boolean)
      .join(' · ')
  );

  const lookedAt = () =>
    document.visibilityState === 'visible' && document.hasFocus();

  function look() {
    window.clearTimeout(timer);
    const { notices, again } = watch.look(appState.jobs);
    if (again !== null) timer = window.setTimeout(look, again + 50);
    if (lookedAt()) return;
    for (const notice of notices) {
      missed = notice.state;
      workNotices.tell(notice);
    }
  }

  $effect(() => {
    // Another account's work is not this one's.
    void appState.identityKey;
    untrack(() => {
      watch.reset();
      missed = null;
    });
  });
  $effect(() => {
    void appState.jobs;
    untrack(look);
    return () => window.clearTimeout(timer);
  });
</script>

<svelte:window onfocus={() => (missed = null)} />
<svelte:head
  >{#if name !== null && !page.error}<title>{title}</title>{/if}</svelte:head
>
