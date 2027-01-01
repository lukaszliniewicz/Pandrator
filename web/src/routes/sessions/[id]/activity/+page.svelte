<script lang="ts">
  import { onMount } from 'svelte';
  import { page } from '$app/state';
  import JobListView from '$lib/JobListView.svelte';
  import { JobList } from '$lib/job-list.svelte';

  // The layout builds this page again for another project.
  const list = new JobList(page.params.id);
  onMount(() => list.follow());
</script>

<div>
  <h2 class="text-2xl font-semibold">Project activity</h2>
  <p class="muted mt-2">
    Jobs, complete logs, errors, progress, and costs for this workspace.
  </p>
  <div class="mt-6"><JobListView {list} /></div>
</div>
