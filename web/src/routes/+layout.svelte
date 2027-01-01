<script lang="ts">
  import { errorMessage } from '$lib/errors';
  import { remember, remembered } from '$lib/browser-storage';
  import '../app.css';
  import { page } from '$app/state';
  import { afterNavigate, goto, onNavigate } from '$app/navigation';
  import { onMount } from 'svelte';
  import type { Component, Snippet } from 'svelte';
  import {
    Activity,
    FileAudio,
    Boxes,
    Repeat2,
    ChevronLeft,
    ChevronRight,
    CodeXml,
    ExternalLink,
    Folders,
    Home,
    Languages,
    LibraryBig,
    LogOut,
    Menu,
    Mic2,
    Bell,
    Moon,
    Plug,
    SlidersHorizontal,
    ShieldAlert,
    Sun,
    X
  } from '@lucide/svelte';
  import { appState } from '$lib/app-state.svelte';
  import { clearProjectLink } from '$lib/project-link-context';
  import ConnectionBar from '$lib/ConnectionBar.svelte';
  import FailedActionBar from '$lib/FailedActionBar.svelte';
  import ManagerOperationBanner from '$lib/ManagerOperationBanner.svelte';
  import { modalFocus } from '$lib/modal-focus';
  import { stylesheetsSettled } from '$lib/stylesheets';
  import WorkWatcher from '$lib/WorkWatcher.svelte';

  let { children }: { children: Snippet } = $props();
  let password = $state('');
  let loginName = $state('');
  let WorkspaceSwitcher = $state<Component<{
    compact?: boolean;
    onnavigate?: () => void;
  }> | null>(null);
  let loginError = $state('');
  let theme = $state<'light' | 'dark'>('light');
  let mobileOpen = $state(false);
  let tabletRail = $state(false);

  const compactSidebar = $derived(appState.sidebarCollapsed || tabletRail);
  const renderSidebarLabels = $derived(
    !appState.sidebarCollapsed || tabletRail || mobileOpen
  );
  const mobileSession = $derived(
    appState.mobileSessionNavigation?.sessionId === page.params.id
      ? appState.mobileSessionNavigation
      : null
  );
  // A section's address may carry a folder or a language: compare the paths.
  const sectionShown = $derived(
    mobileSession?.items.find(
      (item) => item.href.split('?')[0] === page.url.pathname
    )?.href ?? ''
  );
  const applicationVersion = $derived(
    String(
      (appState.capabilities.application as { version?: unknown } | undefined)
        ?.version ?? ''
    ).trim()
  );

  const navigation = $derived(
    appState.projectLink
      ? [
          {
            href: `/sessions/${appState.projectLink.rootSessionId}`,
            label: 'Shared project',
            icon: Folders
          }
        ]
      : [
          { href: '/', label: 'Home', icon: Home },
          { href: '/sessions', label: 'Projects', icon: Folders },
          ...(appState.collaborationEnabled
            ? [{ href: '/shared', label: 'Shared with me', icon: Folders }]
            : []),
          { href: '/transcribe', label: 'Quick Transcribe', icon: FileAudio },
          { href: '/sources', label: 'Source library', icon: LibraryBig },
          { href: '/voices', label: 'Voices', icon: Mic2 },
          { href: '/sounds', label: 'Sounds & Music', icon: Bell },
          { href: '/models', label: 'Audio models', icon: Boxes },
          { href: '/pronunciations', label: 'Pronunciations', icon: Languages },
          { href: '/providers', label: 'Providers & services', icon: Plug },
          { href: '/rvc', label: 'RVC conversion', icon: Repeat2 },
          { href: '/activity', label: 'Activity & logs', icon: Activity },
          {
            href: '/settings',
            label: 'Application settings',
            icon: SlidersHorizontal
          }
        ]
  );

  function active(href: string) {
    return href === '/'
      ? page.url.pathname === '/'
      : page.url.pathname === href || page.url.pathname.startsWith(`${href}/`);
  }

  const SETTINGS_PAGES: Record<string, string> = {
    '/settings/account': 'Your account',
    '/settings/assistants': 'AI assistants',
    '/settings/users': 'Users',
    '/settings/workspaces': 'Workspaces & invitations',
    '/settings/collaboration': 'Collaboration'
  };
  /** Pages of a project that its navigation does not show. */
  const PROJECT_PAGES: Record<string, string> = {
    cleaning: 'Text cleaning',
    edit: 'Edit the recording',
    languages: 'Languages',
    sources: 'Sources',
    speech: 'Speech text',
    text: 'Text and subtitles',
    voice: 'Voice and audio'
  };
  /** What the tab says; null for the few pages that name themselves. */
  const pageName = $derived.by(() => {
    const path = page.url.pathname;
    if (path === '/password-reset' || path.startsWith('/shared/')) return null;
    if (path.startsWith('/share/'))
      return path.endsWith('/review') ? 'Review' : 'Shared project';
    if (!appState.authenticated || path === '/') return '';
    if (path.startsWith('/sessions/')) {
      const section =
        mobileSession?.items.find((item) => item.href.split('?')[0] === path)
          ?.label ?? PROJECT_PAGES[path.split('/')[3] ?? ''];
      return [mobileSession?.title, section].filter(Boolean).join(' · ');
    }
    return (
      SETTINGS_PAGES[path] ??
      navigation.find((item) => item.href !== '/' && active(item.href))
        ?.label ??
      ''
    );
  });

  async function login() {
    loginError = '';
    try {
      await appState.login(
        password,
        appState.collaborationEnabled ? loginName : undefined
      );
      password = '';
    } catch (caught) {
      loginError = errorMessage(caught);
    }
  }

  function toggleTheme() {
    theme = theme === 'light' ? 'dark' : 'light';
    document.documentElement.dataset.theme = theme;
    remember('pandrator-theme', theme);
  }
  function sidebarFocus(node: HTMLElement, enabled: boolean) {
    let focus: ReturnType<typeof modalFocus>;
    const update = (open: boolean) => {
      focus?.destroy?.();
      focus = open
        ? modalFocus(node, {
            onclose: () => (mobileOpen = false),
            initialFocus: '[aria-label="Close menu"]'
          })
        : undefined;
    };
    update(enabled);
    return { update, destroy: () => focus?.destroy?.() };
  }
  $effect(() => {
    if (mobileOpen) {
      const previous = document.body.style.overflow;
      document.body.style.overflow = 'hidden';
      return () => {
        document.body.style.overflow = previous;
      };
    }
  });

  $effect(() => {
    if (
      appState.collaborationEnabled &&
      !appState.projectLink &&
      !WorkspaceSwitcher
    )
      void import('$lib/WorkspaceSwitcher.svelte').then((module) => {
        WorkspaceSwitcher = module.default;
      });
  });
  onNavigate((navigation) => {
    const destination = navigation.to?.url;
    if (!appState.collaborationEnabled || !destination) return;
    const sessionId = /^\/sessions\/([^/]+)/.exec(destination.pathname)?.[1];
    const id =
      destination.pathname === '/sessions'
        ? destination.searchParams.get('workspace')
        : sessionId
          ? destination.searchParams.get('workspace') ||
            appState.workspaceForSession(sessionId)
          : undefined;
    if (
      !id ||
      id === appState.activeWorkspaceId ||
      !appState.workspaces.some((item) => item.id === id)
    )
      return;
    appState.workspaceSwitching = true;
    appState.selectWorkspace(id);
    mobileOpen = false;
    return () => {
      appState.workspaceSwitching = false;
    };
  });
  // Do not swap in the next page until its route stylesheets have loaded.
  onNavigate(() => stylesheetsSettled());
  afterNavigate(() => appState.adoptSessionWorkspace(page.params.id ?? ''));

  onMount(() => {
    // Chosen in app.html, before the first paint.
    theme =
      document.documentElement.dataset.theme === 'dark' ? 'dark' : 'light';
    appState.sidebarCollapsed = remembered('pandrator-sidebar') === 'collapsed';
    if (!page.url.pathname.startsWith('/share/')) void appState.initialize();
    const tabletQuery = matchMedia(
      '(min-width: 768px) and (max-width: 1023px)'
    );
    const updateTabletRail = () => (tabletRail = tabletQuery.matches);
    let identityCheck = 0;
    const refreshVisibleIdentity = () => {
      if (
        !appState.initialized ||
        page.url.pathname.startsWith('/share/') ||
        document.visibilityState !== 'visible' ||
        Date.now() - identityCheck < 1000
      )
        return;
      identityCheck = Date.now();
      void appState.refreshIdentity().catch(() => undefined);
    };
    window.addEventListener('focus', refreshVisibleIdentity);
    document.addEventListener('visibilitychange', refreshVisibleIdentity);
    const readWaitingChanges = () => appState.readWaitingChanges();
    document.addEventListener('visibilitychange', readWaitingChanges);
    updateTabletRail();
    tabletQuery.addEventListener('change', updateTabletRail);
    return () => {
      tabletQuery.removeEventListener('change', updateTabletRail);
      window.removeEventListener('focus', refreshVisibleIdentity);
      document.removeEventListener('visibilitychange', refreshVisibleIdentity);
      document.removeEventListener('visibilitychange', readWaitingChanges);
    };
  });

  $effect(() => {
    remember(
      'pandrator-sidebar',
      appState.sidebarCollapsed ? 'collapsed' : 'expanded'
    );
  });
</script>

<WorkWatcher name={pageName} />

<FailedActionBar />

{#if page.url.pathname === '/password-reset' || page.url.pathname.startsWith('/share/')}
  {@render children()}
{:else if appState.loading}
  <main class="grid min-h-screen place-items-center">
    <div class="section-label">Preparing Pandrator…</div>
  </main>
{:else if appState.unreachable}
  <main class="grid min-h-screen place-items-center p-6">
    <section class="surface w-full max-w-md rounded-2xl p-7" role="alert">
      <h1 class="text-2xl font-semibold">Pandrator cannot be reached</h1>
      <p class="muted mt-3">{appState.unreachable}</p>
      <button
        class="btn btn-primary mt-5"
        onclick={() => void appState.initialize()}>Try again</button
      >
    </section>
  </main>
{:else if !appState.authenticated && appState.projectLink}
  <main class="grid min-h-screen place-items-center p-6">
    <section class="surface max-w-lg rounded-2xl p-7">
      <h1 class="text-2xl font-semibold">Shared access has ended</h1>
      <p class="muted mt-3">
        Open the complete link again, or ask the owner for a new link if it
        expired or was revoked.
      </p>
      <button
        class="btn btn-secondary mt-4"
        onclick={() => {
          clearProjectLink();
          location.href = '/';
        }}>Return to sign in</button
      >
    </section>
  </main>
{:else if !appState.authenticated}
  <main class="grid min-h-screen place-items-center p-6">
    <form
      onsubmit={(event) => {
        event.preventDefault();
        login();
      }}
      class="surface w-full max-w-md rounded-[2rem] p-9"
    >
      <div class="mb-7 flex items-center gap-4">
        <img
          src="/pandrator-logo.webp"
          alt="Pandrator"
          width="128"
          height="128"
          class="size-12 rounded-2xl border border-[var(--line)] object-cover"
        />
        <div>
          <h1 class="mt-1 text-2xl font-semibold">Open your workspace</h1>
        </div>
      </div>
      {#if appState.securityWarning}<div
          role="alert"
          class="mb-5 flex items-start gap-2 rounded-xl border border-[var(--warning)]/40 bg-[var(--warning-soft)] p-3 text-xs leading-relaxed"
        >
          <ShieldAlert class="mt-0.5 shrink-0" size={16} /><span
            >{appState.securityWarning}</span
          >
        </div>{/if}
      {#if appState.collaborationEnabled}<label
          class="mb-4 block text-sm font-semibold"
          >Login name<input
            bind:value={loginName}
            autocomplete="username"
            required
            class="input mt-2 w-full"
          /></label
        >{/if}
      <label class="text-sm font-semibold"
        >{appState.collaborationEnabled ? 'Password' : 'Owner password'}<input
          bind:value={password}
          type="password"
          autocomplete="current-password"
          class="input mt-2 w-full"
        /></label
      >
      {#if loginError || appState.error}<p
          class="mt-3 text-sm text-[var(--danger)]"
        >
          {loginError || appState.error}
        </p>{/if}
      <button
        class="mt-6 w-full rounded-xl bg-[var(--action-bg)] px-4 py-3 font-semibold text-white"
        >Sign in</button
      >
    </form>
  </main>
{:else}
  <div
    class="app-shell min-h-screen md:grid"
    style={`grid-template-columns:${compactSidebar ? '5rem' : '14rem'} minmax(0,1fr);--sidebar-offset:${compactSidebar ? '5rem' : '14rem'}`}
  >
    <header
      class="mobile-app-header fixed inset-x-0 top-0 z-40 flex h-16 items-center gap-3 border-b border-[var(--line)] bg-[var(--paper-strong)] px-3 md:hidden"
    >
      <button
        onclick={() => (mobileOpen = true)}
        class="grid size-11 shrink-0 place-items-center rounded-xl hover:bg-[var(--accent-soft)]"
        aria-label="Open navigation"
        aria-expanded={mobileOpen}
        aria-controls="app-navigation"><Menu size={22} /></button
      >
      {#if mobileSession}
        <div class="min-w-0 flex-1">
          <div class="muted truncate text-xs">{mobileSession.title}</div>
          <select
            aria-label="Project section"
            class="block w-full min-w-0 bg-transparent py-1 text-base font-semibold"
            value={sectionShown}
            onchange={(event) => {
              const destination = event.currentTarget.value;
              event.currentTarget.value = sectionShown;
              void goto(destination);
            }}
          >
            {#each mobileSession.items as item}<option value={item.href}
                >{item.label}</option
              >{/each}
          </select>
        </div>
      {:else}
        <a href="/" class="flex min-h-11 items-center gap-2 font-semibold"
          ><img
            src="/pandrator-logo.webp"
            alt=""
            width="28"
            height="28"
            class="rounded-lg"
          />Pandrator</a
        >
      {/if}
    </header>
    {#if mobileOpen}<button
        class="fixed inset-0 z-40 bg-black/35 md:hidden"
        onclick={() => (mobileOpen = false)}
        aria-label="Close navigation"
      ></button>{/if}
    <aside
      id="app-navigation"
      use:sidebarFocus={mobileOpen}
      role={mobileOpen ? 'dialog' : undefined}
      aria-modal={mobileOpen ? 'true' : undefined}
      aria-label={mobileOpen ? 'Main navigation' : undefined}
      class:collapsed={appState.sidebarCollapsed}
      class:tablet-rail={tabletRail}
      class:mobile-open={mobileOpen}
      class="app-sidebar fixed inset-y-0 left-0 z-50 flex w-[14rem] flex-col border-r border-[var(--line)] bg-[var(--paper-strong)] px-3 py-4 md:h-[100svh]"
    >
      <div class="sidebar-brand mb-5 flex items-center gap-3 px-2">
        <img
          src="/pandrator-logo.webp"
          alt="Pandrator"
          width="128"
          height="128"
          class="size-11 shrink-0 rounded-2xl border border-[var(--line)] object-cover"
        />{#if renderSidebarLabels}<div class="sidebar-label min-w-0 flex-1">
            <div class="font-semibold">Pandrator</div>
            <a
              href="https://github.com/lukaszliniewicz/Pandrator"
              target="_blank"
              rel="noreferrer"
              class="muted mt-0.5 inline-flex items-center gap-1 text-xs hover:text-[var(--accent)]"
              >View on GitHub <ExternalLink size={11} /></a
            >
          </div>
          <button
            onclick={() => (mobileOpen = false)}
            class="grid size-11 shrink-0 place-items-center md:hidden"
            aria-label="Close menu"><X size={19} /></button
          >{/if}
      </div>
      {#if appState.collaborationEnabled && !appState.projectLink && WorkspaceSwitcher}<WorkspaceSwitcher
          compact={!renderSidebarLabels}
          onnavigate={() => (mobileOpen = false)}
        />{/if}
      <nav class="sidebar-nav min-h-0 flex-1 space-y-1 overflow-y-auto">
        {#each navigation as item}{@const Icon = item.icon}<a
            href={item.href}
            onclick={() => (mobileOpen = false)}
            class:active={active(item.href)}
            title={compactSidebar ? item.label : undefined}
            class="nav-item flex items-center gap-3 rounded-xl px-3 py-2.5 text-sm font-semibold"
            ><Icon class="shrink-0" size={19} />{#if renderSidebarLabels}<span
                class="sidebar-label">{item.label}</span
              >{/if}</a
          >{/each}
      </nav>
      <div class="space-y-1 border-t border-[var(--line)] pt-3">
        {#if appState.collaborationEnabled && renderSidebarLabels}<p
            class="sidebar-label muted truncate px-3 pb-2 text-xs"
          >
            {appState.principal?.display_name} · {appState.isAdministrator
              ? 'Administrator'
              : appState.projectLink
                ? 'Link visitor'
                : 'User'}
          </p>{/if}
        <button
          onclick={toggleTheme}
          aria-label={theme === 'light' ? 'Dark mode' : 'Light mode'}
          title={theme === 'light' ? 'Dark mode' : 'Light mode'}
          class="nav-item flex w-full items-center gap-3 rounded-xl px-3 py-2.5 text-sm font-semibold"
          >{#if theme === 'light'}<Moon size={19} />{:else}<Sun
              size={19}
            />{/if}{#if renderSidebarLabels}<span class="sidebar-label"
              >{theme === 'light' ? 'Dark mode' : 'Light mode'}</span
            >{/if}</button
        >
        <button
          onclick={async () => {
            await appState.logout();
            await goto('/');
          }}
          aria-label={appState.projectLink
            ? 'Leave shared project'
            : 'Sign out'}
          title={appState.projectLink ? 'Leave shared project' : 'Sign out'}
          class="nav-item flex w-full items-center gap-3 rounded-xl px-3 py-2.5 text-sm font-semibold"
          ><LogOut class="shrink-0" size={19} />{#if renderSidebarLabels}<span
              class="sidebar-label"
              >{appState.projectLink
                ? 'Leave shared project'
                : 'Sign out'}</span
            >{/if}</button
        >
        <button
          onclick={() =>
            (appState.sidebarCollapsed = !appState.sidebarCollapsed)}
          aria-label={appState.sidebarCollapsed
            ? 'Expand sidebar'
            : 'Collapse sidebar'}
          title={appState.sidebarCollapsed
            ? 'Expand sidebar'
            : 'Collapse sidebar'}
          aria-expanded={!appState.sidebarCollapsed}
          class="sidebar-preference nav-item hidden w-full items-center gap-3 rounded-xl px-3 py-2.5 text-sm font-semibold md:flex"
          >{#if appState.sidebarCollapsed}<ChevronRight
              size={19}
            />{:else}<ChevronLeft size={19} /><span>Collapse sidebar</span
            >{/if}</button
        >
      </div>
    </aside>
    <div
      class="content-column flex min-h-screen min-w-0 flex-col md:col-start-2"
    >
      <main
        class="min-w-0 flex-1 px-3 pb-12 pt-20 sm:px-6 md:pt-9 lg:px-8 xl:px-10"
      >
        {#if appState.collaborationEnabled && appState.activeWorkspace && (page.url.pathname === '/' || page.url.pathname === '/sessions')}<p
            class="section-label mb-3"
          >
            {appState.activeWorkspace.kind === 'personal'
              ? 'My workspace · private'
              : `${appState.activeWorkspace.name} · shared`}
          </p>{/if}
        <ConnectionBar />
        {#if appState.securityWarning}<div
            role="alert"
            class="mb-5 flex items-start gap-2 rounded-xl border border-[var(--warning)]/40 bg-[var(--warning-soft)] p-3 text-xs leading-relaxed"
          >
            <ShieldAlert class="mt-0.5 shrink-0" size={16} /><span
              >{appState.securityWarning}</span
            >
          </div>{/if}
        {#if appState.projectLink}<div
            class="mb-4 rounded-xl bg-[var(--accent-soft)] p-3 text-sm"
            role="status"
          >
            <strong>Shared project access · {appState.projectLink.label}</strong
            >
            <p>
              Project edits are saved directly. Installation administration and
              private workspace libraries are outside this link's access.
            </p>
          </div>{/if}
        {#key appState.identityKey}{#if appState.isAdministrator}<ManagerOperationBanner
            />{/if}{/key}
        {#if appState.collaborationEnabled && (!appState.workspacesReady || appState.workspaceSwitching)}
          <section class="surface rounded-2xl p-6" aria-live="polite">
            <p>{appState.workspaceError || 'Loading your workspaces…'}</p>
            {#if appState.workspaceError}<button
                class="btn btn-secondary mt-3"
                onclick={() =>
                  appState.retryWorkspaceLoad().catch(() => undefined)}
                >Try again</button
              >{/if}
          </section>
        {:else}{#key page.url.pathname === '/settings/account' ? (appState.principal?.user_id ?? '') : page.url.pathname === '/settings/workspaces' || page.url.pathname === '/settings/collaboration' || page.url.pathname.startsWith('/shared') ? appState.identityKey : appState.contentKey}{@render children()}{/key}{/if}
      </main>
      <footer
        class="app-footer mx-3 flex flex-wrap items-center justify-between gap-3 border-t border-[var(--line)] py-5 text-xs sm:mx-6 lg:mx-8 xl:mx-10"
      >
        <span class="muted"
          >Pandrator{applicationVersion ? ` v${applicationVersion}` : ''} · created
          by Łukasz Liniewicz</span
        ><a
          href="https://github.com/lukaszliniewicz/Pandrator"
          target="_blank"
          rel="noreferrer"
          class="inline-flex items-center gap-1.5 font-semibold text-[var(--accent)]"
          ><CodeXml size={14} /> Source on GitHub</a
        >
      </footer>
    </div>
  </div>
  {#if appState.setupReturnVisible}
    <aside
      class="surface fixed bottom-5 right-5 z-40 w-[min(30rem,calc(100vw-2rem))] rounded-2xl p-5"
    >
      <div class="flex items-start gap-3">
        <SlidersHorizontal
          class="mt-0.5 shrink-0 text-[var(--accent)]"
          size={18}
        />
        <div class="min-w-0 flex-1">
          <div class="font-semibold">Return to setup</div>
          <p class="muted mt-1 text-sm leading-relaxed">
            {appState.setupGuidance}
          </p>
          <div class="mt-4 flex flex-wrap gap-2">
            <a href="/?setup=1" class="btn btn-primary">Continue setup</a
            ><button
              onclick={() => (appState.setupReturnVisible = false)}
              class="btn btn-secondary">Dismiss</button
            >
          </div>
        </div>
      </div>
    </aside>
  {/if}
{/if}

<style>
  .app-sidebar {
    visibility: hidden;
    transform: translateX(-105%);
    transition:
      transform 0.18s ease,
      width 0.18s ease;
  }
  .app-sidebar.mobile-open {
    visibility: visible;
    transform: translateX(0);
  }
  .nav-item {
    color: var(--muted);
  }
  .nav-item:hover,
  .nav-item.active {
    color: var(--ink);
    background: var(--accent-soft);
  }
  .sidebar-nav {
    scrollbar-color: transparent transparent;
  }
  .sidebar-nav::-webkit-scrollbar-track,
  .sidebar-nav::-webkit-scrollbar-thumb {
    background: transparent;
  }
  .app-sidebar:hover .sidebar-nav,
  .app-sidebar:focus-within .sidebar-nav {
    scrollbar-color: color-mix(in srgb, var(--accent) 45%, var(--line))
      transparent;
  }
  .app-sidebar:hover .sidebar-nav::-webkit-scrollbar-thumb,
  .app-sidebar:focus-within .sidebar-nav::-webkit-scrollbar-thumb {
    background: color-mix(in srgb, var(--accent) 45%, var(--line));
  }
  @media (min-width: 768px) {
    .app-sidebar {
      visibility: visible;
      transform: none;
    }
    .app-sidebar.collapsed:not(.tablet-rail) {
      width: 5rem;
    }
    .app-sidebar.collapsed:not(.tablet-rail) .sidebar-brand,
    .app-sidebar.collapsed:not(.tablet-rail) .nav-item {
      justify-content: center;
      gap: 0;
      padding-left: 0;
      padding-right: 0;
    }
    .content-column {
      min-height: 100svh;
    }
  }
  @media (min-width: 768px) and (max-width: 1023px) {
    .app-sidebar.tablet-rail {
      width: 5rem;
      overflow-x: hidden;
      box-shadow: none;
    }
    .app-sidebar.tablet-rail:hover,
    .app-sidebar.tablet-rail:focus-within {
      width: 14rem;
      box-shadow: var(--shadow);
    }
    .app-sidebar.tablet-rail:not(:hover):not(:focus-within) {
      --workspace-details-opacity: 0;
      --workspace-select-font-size: 0px;
      --workspace-select-appearance: none;
      --workspace-select-icon-display: grid;
      --workspace-link-label-max: 0px;
      --workspace-link-gap: 0px;
      --workspace-link-justify: center;
    }
    .app-sidebar.tablet-rail:not(:hover):not(:focus-within) .sidebar-brand,
    .app-sidebar.tablet-rail:not(:hover):not(:focus-within) .nav-item {
      justify-content: center;
      gap: 0;
      padding-left: 0;
      padding-right: 0;
    }
    .app-sidebar.tablet-rail:not(:hover):not(:focus-within) .sidebar-label {
      width: 0;
      overflow: hidden;
      opacity: 0;
      pointer-events: none;
      white-space: nowrap;
    }
    .app-sidebar.tablet-rail .sidebar-label {
      transition: opacity 0.12s ease;
    }
    .app-sidebar.tablet-rail .sidebar-preference {
      display: none;
    }
  }
  @media (prefers-reduced-motion: reduce) {
    .app-sidebar {
      transition: none;
    }
  }
</style>
