<script lang="ts">
  import { CheckCircle2, CircleAlert, X } from '@lucide/svelte';
  import { modalFocus } from './modal-focus';

  export type ManagerPlan = {
    id: string;
    digest: string;
    kind: string;
    desired?: Record<string, unknown>;
    tasks: Array<{
      id: string;
      label: string;
      kind: string;
      component_id?: string | null;
    }>;
    preflight?: Array<{
      code: string;
      status: 'pass' | 'warning' | 'error';
      message: string;
      details?: Record<string, unknown>;
    }>;
    warnings: string[];
    confirmations: Array<{
      key: string;
      kind: string;
      message: string;
      url?: string | null;
    }>;
    estimated_download_bytes: number;
    estimated_disk_bytes: number;
    impacts?: {
      release?: {
        product: string;
        version: string;
        channel: string;
        sequence: number;
        legacy_data?: { size_bytes: number; file_count: number } | null;
      };
    };
    application_impacts?: {
      managed_provider_bindings?: Array<{
        component_id: string;
        provider_id: string;
        service_id: string;
        label: string;
        selected_default: boolean;
        message: string;
      }>;
    };
  };

  let {
    plan,
    action,
    onclose,
    onconfirm
  }: {
    plan: ManagerPlan;
    /** What is about to happen, "Install Kokoro": the title and the button. */
    action: string;
    onclose: () => void;
    onconfirm: () => void;
  } = $props();

  const blocked = $derived(
    Boolean(plan.preflight?.some((check) => check.status === 'error'))
  );

  const formatBytes = (value: number) => {
    if (!Number.isFinite(value) || value < 0) return 'No estimate';
    if (value === 0) return '0 B';
    const units = ['B', 'KB', 'MB', 'GB', 'TB'];
    let amount = value;
    let unit = 0;
    while (amount >= 1024 && unit < units.length - 1) {
      amount /= 1024;
      unit += 1;
    }
    return `${amount >= 10 || unit === 0 ? amount.toFixed(0) : amount.toFixed(1)} ${units[unit]}`;
  };
</script>

<div
  class="fixed inset-0 z-[70] grid place-items-center bg-black/45 p-3 backdrop-blur-sm"
  role="presentation"
>
  <div
    use:modalFocus={{ onclose }}
    class="surface flex max-h-[92vh] w-full max-w-2xl flex-col overflow-hidden rounded-3xl"
    role="dialog"
    aria-modal="true"
    aria-labelledby="manager-plan-title"
  >
    <header
      class="flex items-start justify-between gap-4 border-b border-[var(--line)] px-5 py-4 sm:px-7"
    >
      <div>
        <h2 id="manager-plan-title" class="mt-1 text-2xl font-semibold">
          {action}
        </h2>
      </div>
      <button
        class="btn btn-icon btn-secondary"
        aria-label="Close plan"
        onclick={onclose}><X size={18} /></button
      >
    </header>
    <div class="modal-scroll p-5 sm:p-7">
      <div class="grid gap-3 sm:grid-cols-2">
        <div class="rounded-xl border border-[var(--line)] p-3">
          <div class="muted text-xs">
            {plan.kind === 'update'
              ? 'Additional download'
              : 'Download estimate'}
          </div>
          <strong class="mt-1 block text-sm"
            >{formatBytes(plan.estimated_download_bytes)}</strong
          >
        </div>
        <div class="rounded-xl border border-[var(--line)] p-3">
          <div class="muted text-xs">
            {plan.kind === 'update'
              ? 'Additional disk required'
              : 'Disk estimate'}
          </div>
          <strong class="mt-1 block text-sm"
            >{formatBytes(plan.estimated_disk_bytes)}</strong
          >
        </div>
      </div>
      {#if plan.impacts?.release}
        <div class="mt-3 rounded-xl border border-[var(--line)] p-3 text-sm">
          <strong
            >{plan.impacts.release.product}
            {plan.impacts.release.version}</strong
          >
          <span class="muted ml-1"
            >· {plan.impacts.release.channel} · sequence {plan.impacts.release
              .sequence}</span
          >
          {#if plan.impacts.release.legacy_data}
            <div class="muted mt-1 text-xs">
              Legacy data reconciliation: {plan.impacts.release.legacy_data
                .file_count} file(s), {formatBytes(
                plan.impacts.release.legacy_data.size_bytes
              )}; sources retained through activation.
            </div>
          {/if}
        </div>
      {/if}
      <h3 class="mt-5 text-sm font-semibold">Tasks</h3>
      <ol class="mt-2 space-y-2">
        {#each plan.tasks as task, index}
          <li
            class="flex gap-3 rounded-xl border border-[var(--line)] p-3 text-sm"
          >
            <span class="muted">{index + 1}</span><span>{task.label}</span>
          </li>
        {/each}
      </ol>
      {#if plan.preflight?.length}
        <h3 class="mt-5 text-sm font-semibold">Host preflight</h3>
        <ul class="mt-2 space-y-2">
          {#each plan.preflight as check}
            <li
              class="flex items-start gap-2 rounded-xl border border-[var(--line)] p-3 text-sm"
            >
              {#if check.status === 'pass'}<CheckCircle2
                  class="mt-0.5 shrink-0 text-[var(--success)]"
                  size={15}
                />{:else}<CircleAlert
                  class={`mt-0.5 shrink-0 ${check.status === 'error' ? 'text-[var(--danger)]' : 'text-[var(--warning)]'}`}
                  size={15}
                />{/if}
              <span
                ><strong>{check.code}</strong><span class="muted ml-1"
                  >{check.message}</span
                ></span
              >
            </li>
          {/each}
        </ul>
      {/if}
      {#if plan.warnings.length}<div
          class="mt-4 rounded-xl border border-[var(--warning)]/40 bg-[var(--warning-soft)] p-3 text-sm"
        >
          {plan.warnings.join(' ')}
        </div>{/if}
      {#if plan.confirmations.length}
        <h3 class="mt-5 text-sm font-semibold">Required confirmations</h3>
        <ul class="mt-2 space-y-2">
          {#each plan.confirmations as confirmation}
            <li class="rounded-xl border border-[var(--line)] p-3 text-sm">
              {confirmation.message}{#if confirmation.url}<a
                  class="ml-1 text-[var(--accent)] underline"
                  href={confirmation.url}
                  target="_blank"
                  rel="noreferrer">Review terms</a
                >{/if}
            </li>
          {/each}
        </ul>
      {/if}
      {#if plan.application_impacts?.managed_provider_bindings?.length}
        <h3 class="mt-5 text-sm font-semibold">Pandrator provider impact</h3>
        <ul class="mt-2 space-y-2">
          {#each plan.application_impacts.managed_provider_bindings as impact}
            <li
              class="rounded-xl border border-[var(--warning)]/40 bg-[var(--warning-soft)] p-3 text-sm"
            >
              <strong>{impact.label}</strong>{#if impact.selected_default}<span
                  class="ml-1 font-semibold">(current default)</span
                >{/if}
              <div class="muted mt-1 text-xs">{impact.message}</div>
            </li>
          {/each}
        </ul>
      {/if}
    </div>
    <footer
      class="flex flex-wrap items-center justify-end gap-2 border-t border-[var(--line)] px-5 py-4 sm:px-7"
    >
      {#if blocked}<p
          id="manager-plan-blocked"
          class="mr-auto text-sm text-[var(--danger)]"
        >
          This cannot start until the problem marked in red is solved.
        </p>{/if}
      <button class="btn btn-secondary" onclick={onclose}>Cancel</button>
      <button
        class={`btn ${plan.kind === 'remove' ? 'btn-secondary text-[var(--danger)]' : 'btn-primary'}`}
        disabled={blocked}
        aria-describedby={blocked ? 'manager-plan-blocked' : undefined}
        onclick={onconfirm}>{action}</button
      >
    </footer>
  </div>
</div>
