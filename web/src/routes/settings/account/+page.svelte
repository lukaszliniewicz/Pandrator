<script lang="ts" module>
  /** With several accounts the page is built anew after a change of password, while the
   * workspaces are read again: the new one goes on showing what was done. */
  let confirmed = { account: '', text: '' };
  function takeConfirmed(account: string) {
    const text = confirmed.account === account ? confirmed.text : '';
    confirmed = { account: '', text: '' };
    return text;
  }
</script>

<script lang="ts">
  import { apiTimestamp } from '$lib/run-metrics';
  import { ArrowLeft, LoaderCircle } from '@lucide/svelte';
  import { onDestroy } from 'svelte';
  import { accountApi } from '$lib/account-api';
  import { accountAccess, type AccountAccess } from '$lib/account-access';
  import { ApiError } from '$lib/api';
  import { appState } from '$lib/app-state.svelte';
  import { timeSince } from '$lib/assistant-work';
  import { errorMessage } from '$lib/errors';

  let access = $state<AccountAccess[]>([]);
  let loading = $state(true);
  let loadError = $state('');
  let asking = $state('');
  let withdrawing = $state('');
  let withdrawError = $state('');

  let current = $state('');
  let password = $state('');
  let confirmation = $state('');
  let withdrawAll = $state(false);
  let saving = $state(false);
  let formError = $state('');
  const account = () => appState.principal?.user_id ?? '';
  let saved = $state(takeConfirmed(account()));
  /** How much work of this person the change would stop, once the server said so. */
  let underWay = $state(0);
  let active = true;

  onDestroy(() => {
    active = false;
    current = password = confirmation = '';
  });

  async function load() {
    loading = true;
    loadError = '';
    try {
      const [clients, tokens] = await Promise.all([
        accountApi.assistants(),
        accountApi.tokens()
      ]);
      if (active) access = accountAccess(clients.items, tokens.items);
    } catch (caught) {
      if (active) loadError = errorMessage(caught);
    } finally {
      if (active) loading = false;
    }
  }

  async function withdraw(item: AccountAccess) {
    withdrawing = item.key;
    withdrawError = '';
    try {
      await (item.kind === 'assistant'
        ? accountApi.withdrawAssistant(item.id)
        : accountApi.withdrawToken(item.id));
      asking = '';
    } catch (caught) {
      // Already withdrawn somewhere else: the list says so after reading.
      if (!(caught instanceof ApiError && caught.status === 404))
        withdrawError = `${item.name} still has access: ${errorMessage(caught)}`;
    } finally {
      withdrawing = '';
      await load();
    }
  }

  async function savePassword(stopWork = false) {
    if (saving) return;
    formError = '';
    saved = '';
    if (password !== confirmation) {
      formError = 'The two new passwords are not the same.';
      return;
    }
    saving = true;
    const mine = account();
    try {
      const answer = await accountApi.changePassword({
        current_password: current,
        new_password: password,
        withdraw_access: withdrawAll,
        ...(stopWork ? { stop_work: true } : {})
      });
      underWay = 0;
      current = password = confirmation = '';
      saved = answer.access_withdrawn
        ? 'Your password is changed. Other browsers are signed out. Assistants, tokens and the links you shared no longer work.'
        : 'Your password is changed. Other browsers are signed out; assistants, tokens and the links you shared go on working.';
      confirmed = { account: mine, text: saved };
      withdrawAll = false;
      await appState.refreshIdentity();
      if (!active) return;
      takeConfirmed(mine);
      await load();
    } catch (caught) {
      underWay = 0;
      if (caught instanceof ApiError && caught.code === 'work_under_way')
        underWay =
          Number((caught.details as { jobs?: number } | null)?.jobs) || 1;
      else formError = errorMessage(caught);
    } finally {
      saving = false;
    }
  }

  void load();
</script>

<div class="mx-auto max-w-3xl">
  <a
    class="muted inline-flex items-center gap-2 text-sm hover:underline"
    href="/settings"
  >
    <ArrowLeft size={15} /> Application settings
  </a>
  <h1 class="mt-4 text-3xl font-semibold">Your account</h1>
  {#if appState.principal?.display_name || appState.principal?.login_name}<p
      class="muted mt-2 text-sm"
    >
      Signed in as {appState.principal.display_name ||
        appState.principal.login_name}
    </p>{/if}

  <section class="surface mt-6 rounded-2xl p-5 sm:p-6">
    <h2 class="text-xl font-semibold">Assistants and tokens</h2>
    <p class="muted mt-2 text-sm leading-relaxed">
      These may use Pandrator as you. Whatever is not yours, or not needed any
      more, can be withdrawn; it then stops working at once.
    </p>
    {#if withdrawError || loadError}<p
        role="alert"
        class="mt-4 rounded-xl bg-[var(--danger-soft)] p-3 text-sm"
      >
        {withdrawError || loadError}
        {#if loadError}<button class="underline" onclick={() => void load()}
            >Try again</button
          >{/if}
      </p>{/if}
    {#if loading && !access.length}
      <p class="muted mt-5 flex items-center gap-2 text-sm" role="status">
        <LoaderCircle class="animate-spin" size={16} /> Reading the list…
      </p>
    {:else if !access.length && !loadError}
      <p class="mt-5 text-sm">
        Nothing has access beside your own sign-in.
        <a class="underline" href="/settings/assistants">Connect an assistant</a
        >
      </p>
    {:else}
      <ul class="mt-4 divide-y divide-[var(--line)]">
        {#each access as item (item.key)}
          <li class="flex flex-wrap items-center gap-x-4 gap-y-2 py-3">
            <div class="min-w-0 flex-1 basis-64 text-sm">
              <strong class="font-semibold [overflow-wrap:anywhere]"
                >{item.name}</strong
              >
              <span class="muted">· {item.detail}</span>
              <p class="muted mt-0.5">
                {item.rights}. {item.lastUsedAt
                  ? `Last used ${timeSince(item.lastUsedAt)}.`
                  : 'Never used.'}{item.expiresAt
                  ? ` Ends on ${new Date(apiTimestamp(item.expiresAt)).toLocaleDateString()}.`
                  : ''}
              </p>
            </div>
            {#if asking === item.key}
              <button
                class="btn btn-secondary"
                disabled={Boolean(withdrawing)}
                onclick={() => (asking = '')}>Keep</button
              >
              <button
                class="btn btn-primary"
                disabled={Boolean(withdrawing)}
                onclick={() => void withdraw(item)}
                >{withdrawing === item.key
                  ? 'Withdrawing…'
                  : 'Withdraw access'}</button
              >
            {:else}
              <button
                class="btn btn-secondary"
                aria-label={`Withdraw the access of ${item.name}`}
                onclick={() => (asking = item.key)}>Withdraw</button
              >
            {/if}
          </li>
        {/each}
      </ul>
    {/if}
  </section>

  {#if appState.canChangePassword}
    <section class="surface mt-6 rounded-2xl p-5 sm:p-6">
      <h2 class="text-xl font-semibold">Password</h2>
      <p class="muted mt-2 text-sm leading-relaxed">
        At least 15 characters. A few unrelated words work well. You stay signed
        in here; every other browser has to sign in again.
      </p>
      {#if saved}<p
          role="status"
          class="mt-4 rounded-xl bg-[var(--accent-soft)] p-3 text-sm"
        >
          {saved}
        </p>{/if}
      <form
        class="mt-5 max-w-md space-y-4"
        onsubmit={(event) => {
          event.preventDefault();
          void savePassword();
        }}
      >
        <input
          class="sr-only"
          type="text"
          autocomplete="username"
          value={appState.principal?.login_name ?? ''}
          tabindex="-1"
          aria-hidden="true"
          readonly
        />
        <label class="block text-sm font-semibold"
          >Your password now
          <input
            class="input mt-2 w-full"
            type="password"
            bind:value={current}
            maxlength="1024"
            autocomplete="current-password"
            required
            disabled={saving}
          />
        </label>
        <label class="block text-sm font-semibold"
          >New password
          <input
            class="input mt-2 w-full"
            type="password"
            bind:value={password}
            minlength="15"
            maxlength="1024"
            autocomplete="new-password"
            required
            disabled={saving}
          />
        </label>
        <label class="block text-sm font-semibold"
          >The new password again
          <input
            class="input mt-2 w-full"
            type="password"
            bind:value={confirmation}
            minlength="15"
            maxlength="1024"
            autocomplete="new-password"
            required
            disabled={saving}
          />
        </label>
        <label class="flex items-start gap-3 text-sm">
          <input
            class="mt-1"
            type="checkbox"
            bind:checked={withdrawAll}
            disabled={saving}
          />
          <span
            >End the access of all assistants, tokens and links you shared too.
            Do this if somebody else may know your password.</span
          >
        </label>
        {#if formError}<p class="text-sm text-[var(--danger)]" role="alert">
            {formError}
          </p>{/if}
        {#if underWay}
          <div
            class="rounded-xl bg-[var(--accent-soft)] p-4 text-sm"
            role="alert"
          >
            <p>
              {underWay === 1
                ? 'Something of yours is still running or waiting its turn. It stops'
                : `${underWay} things of yours are still running or waiting their turn. They stop`}
              when the password changes, and you would have to start
              {underWay === 1 ? 'it' : 'them'} again. Your password is not changed
              yet.
            </p>
            <div class="mt-3 flex flex-wrap gap-2">
              <button
                class="btn btn-secondary"
                type="button"
                disabled={saving}
                onclick={() => (underWay = 0)}>Change it later</button
              >
              <button
                class="btn btn-primary"
                type="button"
                disabled={saving}
                onclick={() => void savePassword(true)}
                >{saving ? 'Saving…' : 'Stop the work and change it'}</button
              >
            </div>
          </div>
        {:else}<button class="btn btn-primary" type="submit" disabled={saving}
            >{saving ? 'Saving…' : 'Change password'}</button
          >{/if}
      </form>
    </section>
  {/if}
</div>
