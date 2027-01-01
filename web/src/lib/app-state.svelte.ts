import { isJobStatus } from './job-status';
import { errorMessage } from './errors';
import { remember, remembered } from './browser-storage';
import {
  ApiError,
  askServer,
  exchangeBootstrapToken,
  keepPageWhileStarting,
  renewCsrfTokenWith,
  setCsrfToken,
  tabId
} from './api';
import { appApi } from './domain-api';
import type {
  AuthStatus,
  JobRecord,
  LoadState,
  RuntimeCapabilities,
  SessionRecord
} from './api-models';
import {
  ChangeGatherer,
  InvalidationCoordinator,
  INVALIDATION_RESOURCES,
  invalidationBus,
  withLanguageVersions,
  type InvalidationBatch,
  type InvalidationResource,
  type PandratorServerEvent
} from './invalidation';
import { oneReading } from './one-reading';
import { ResourceState } from './resource-state.svelte';
import { ConnectionWatch } from './connection-watch';
import { SharedEvents, type StreamEvent } from './shared-events';
import { browserStorageKey, setBrowserIdentity } from './browser-identity';
import type { WorkspaceRecord } from './workspace-api';
import {
  activeProjectLink,
  clearProjectLink,
  projectLinkUrl
} from './project-link-context';

const DATA_CHANGED = 'data.changed';
const EVENT_TYPES = [
  DATA_CHANGED,
  'job.queued',
  'job.started',
  'job.reclaimed',
  'job.waiting_for_resource',
  'job.waiting_for_storage',
  'job.progress',
  'job.succeeded',
  'job.failed',
  'job.retry_scheduled',
  'job.cancel_requested',
  'job.canceled'
];

const KNOWN_INVALIDATIONS = new Set<string>(INVALIDATION_RESOURCES);

class AppState {
  authenticated = $state(false);
  instanceId = $state('');
  collaborationEnabled = $state(false);
  installationRevision = $state(0);
  publicLinksEnabled = $state(false);
  publicLinksConfigured = $state(false);
  linkContext = $state<ReturnType<typeof activeProjectLink>>(null);
  administratorPasswordConfigured = $state(false);
  canChangePassword = $state(false);
  workspaces = $state<WorkspaceRecord[]>([]);
  activeWorkspaceId = $state('');
  workspacesReady = $state(false);
  workspaceSwitching = $state(false);
  workspaceError = $state('');
  principal = $state<AuthStatus['principal']>(null);
  initialized = $state(false);
  loading = $state(true);
  snapshotLoading = $state(false);
  error = $state('');
  /** Why Pandrator could not say who is signed in; empty once it has. */
  unreachable = $state('');
  readonly sessionsResource = new ResourceState<SessionRecord[]>([]);
  readonly jobsResource = new ResourceState<JobRecord[]>([]);
  readonly capabilitiesResource = new ResourceState<RuntimeCapabilities>({});
  eventsHealthy = $state(false);
  securityWarning = $state('');
  sidebarCollapsed = $state(false);
  mobileSessionNavigation = $state<{
    sessionId: string;
    title: string;
    items: { href: string; label: string }[];
  } | null>(null);
  setupReturnVisible = $state(false);
  setupGuidance = $state('');
  private events?: SharedEvents;
  private eventCursor = '0';
  private unhealthyTimer?: number;
  /** Where the open page stands with the server, for the bar at its top. */
  connection = $state<'open' | 'away' | 'starting' | 'updated'>('open');
  private loadedVersion = '';
  private updated = false;
  /** Files of this page are gone from the server: only loading it again helps. */
  private outdated = false;
  private catchUp = false;
  private readonly watch = new ConnectionWatch({
    ask: () => this.lookAtServer(),
    report: (state) => {
      this.connection = state !== 'ready' ? state : this.openState();
    },
    recover: () => this.reopenEvents()
  });
  private resyncing = false;
  private authenticationRevision = 0;
  private invalidations = new InvalidationCoordinator((batch) =>
    this.flushInvalidations(batch)
  );
  private changes = new ChangeGatherer((batch) =>
    this.flushInvalidations(
      withLanguageVersions(batch, this.sessionsResource.value)
    )
  );
  private readonly readJobsAgain = oneReading(() => this.refreshJobs());
  private readonly readSessionsAgain = oneReading(() => this.refreshSessions());

  get sessions() {
    return this.collaborationEnabled && this.activeWorkspaceId
      ? this.sessionsResource.value.filter(
          (item) => item.workspace_id === this.activeWorkspaceId
        )
      : this.sessionsResource.value;
  }

  get sessionsState(): LoadState {
    return this.sessionsResource.status;
  }

  get jobs() {
    return this.jobsResource.value;
  }

  get capabilities() {
    return this.capabilitiesResource.value;
  }

  get isAdministrator() {
    return (
      this.authenticated &&
      this.principal?.kind !== 'project_link' &&
      this.principal?.role === 'administrator' &&
      this.principal.scopes.includes('app.admin')
    );
  }

  get activeWorkspace() {
    return this.workspaces.find((item) => item.id === this.activeWorkspaceId);
  }

  canManageWorkspace(workspaceId?: string) {
    if (this.projectLink) return false;
    if (!this.collaborationEnabled) return this.authenticated;
    return Boolean(
      workspaceId &&
      this.workspaces
        .find((item) => item.id === workspaceId)
        ?.allowed_actions.includes('manage')
    );
  }

  get identityKey() {
    const identity = `${this.instanceId}:${this.principal?.user_id ?? ''}:${this.principal?.auth_revision ?? 0}`;
    return this.projectLink
      ? `${identity}:link:${this.projectLink.id}`
      : identity;
  }

  get projectLink() {
    return this.linkContext;
  }

  get contentKey() {
    return `${this.identityKey}:${this.collaborationEnabled ? this.activeWorkspaceId : 'solo'}`;
  }

  async refreshWorkspaces(deferReady = false) {
    if (this.projectLink) {
      this.workspacesReady = true;
      return;
    }
    if (!this.collaborationEnabled || !this.authenticated) return;
    const revision = this.authenticationRevision;
    this.workspaceError = '';
    try {
      const { workspaceApi } = await import('./workspace-api');
      const result = await workspaceApi.list();
      if (revision !== this.authenticationRevision || !this.authenticated)
        return;
      this.workspaces = result.items;
      const requested =
        location.pathname === '/sessions'
          ? new URLSearchParams(location.search).get('workspace')
          : null;
      const selected =
        requested ||
        this.activeWorkspaceId ||
        remembered(browserStorageKey('active-workspace'));
      this.activeWorkspaceId =
        result.items.find((item) => item.id === selected)?.id ??
        result.items.find((item) => item.kind === 'personal')?.id ??
        '';
      if (!deferReady) this.workspacesReady = true;
      this.adoptSessionWorkspace(location.pathname.split('/')[2] ?? '');
    } catch (caught) {
      if (revision === this.authenticationRevision)
        this.workspaceError = errorMessage(caught);
      throw caught;
    }
  }

  selectWorkspace(id: string) {
    if (
      !this.workspaces.some((item) => item.id === id && item.state === 'active')
    )
      return;
    this.activeWorkspaceId = id;
    remember(browserStorageKey('active-workspace'), id);
    this.mobileSessionNavigation = null;
  }

  workspaceForSession(sessionId: string) {
    return this.sessionsResource.value.find((item) => item.id === sessionId)
      ?.workspace_id;
  }

  adoptSessionWorkspace(sessionId: string) {
    if (!this.collaborationEnabled) return;
    const item = this.sessionsResource.value.find(
      (item) => item.id === sessionId
    );
    if (item?.workspace_id) this.selectWorkspace(item.workspace_id);
  }

  private applyIdentity(status: AuthStatus) {
    const next = status.authenticated ? (status.principal ?? null) : null;
    this.linkContext = activeProjectLink();
    if (
      this.principal?.user_id !== next?.user_id ||
      this.principal?.kind !== next?.kind ||
      this.principal?.auth_revision !== next?.auth_revision
    ) {
      this.authenticationRevision += 1;
      this.disconnectEvents();
      this.sessionsResource.reset([]);
      this.jobsResource.reset([]);
      this.capabilitiesResource.reset({});
      this.workspaces = [];
      this.activeWorkspaceId = '';
      this.workspacesReady = false;
      this.workspaceSwitching = false;
      this.mobileSessionNavigation = null;
    }
    this.instanceId = status.instance_id ?? this.instanceId;
    this.collaborationEnabled = Boolean(
      status.installation?.collaboration_enabled
    );
    this.installationRevision = status.installation?.revision ?? 0;
    this.publicLinksEnabled = Boolean(status.public_links?.enabled);
    this.publicLinksConfigured = Boolean(status.public_links?.configured);
    this.administratorPasswordConfigured = Boolean(status.initialized);
    this.canChangePassword = Boolean(status.can_change_password);
    setBrowserIdentity(
      this.instanceId,
      this.projectLink ? `link:${this.projectLink.id}` : (next?.user_id ?? ''),
      next?.auth_revision ?? 0
    );
    this.authenticated = status.authenticated;
    // The same person keeps the same object. A new one would wake everything
    // that asks who is signed in, each time the window is looked at again.
    if (JSON.stringify(this.principal) !== JSON.stringify(next))
      this.principal = next;
    this.securityWarning = String(status.security_warning ?? '');
    setCsrfToken(status.csrf_token);
  }

  async refreshIdentity() {
    const revision = this.authenticationRevision;
    const before = this.identityKey;
    const wasCollaboration = this.collaborationEnabled;
    const status = await appApi.authStatus();
    if (revision !== this.authenticationRevision) return;
    this.applyIdentity(status);
    if (
      this.authenticated &&
      (before !== this.identityKey ||
        (!wasCollaboration && this.collaborationEnabled))
    ) {
      await this.synchronizeAuthenticatedState(this.authenticationRevision);
    }
    if (!this.authenticated) {
      this.disconnectEvents();
      this.authenticationRevision += 1;
      this.snapshotLoading = false;
      this.sessionsResource.reset([]);
      this.jobsResource.reset([]);
      this.capabilitiesResource.reset({});
    }
  }

  async initialize() {
    if (this.initialized) return;
    this.loading = true;
    this.unreachable = '';
    try {
      const refusal = await this.exchangeBootstrapLink();
      let status: AuthStatus;
      try {
        status = await appApi.authStatus();
      } catch (caught) {
        this.unreachable =
          caught instanceof ApiError
            ? caught.message
            : 'Check that Pandrator is running and that this computer is connected to it.';
        return;
      }
      this.applyIdentity(status);
      this.initialized = true;
      this.authenticationRevision += 1;
      if (this.authenticated) {
        void this.synchronizeAuthenticatedState(this.authenticationRevision);
      } else this.error = refusal;
    } finally {
      this.loading = false;
    }
  }

  /**
   * Sign in with the one-time token of a link opened by the Manager. Returns
   * why the server refused it: the browser can be signed in all the same.
   */
  private async exchangeBootstrapLink(): Promise<string> {
    const token = new URLSearchParams(location.hash.slice(1)).get('bootstrap');
    if (!token) return '';
    let refusal = '';
    try {
      await exchangeBootstrapToken(token);
    } catch (caught) {
      refusal = errorMessage(caught);
      // The server has not answered for the token yet, so keep it in the
      // address for Try again or for the reload after the start.
      if (!(caught instanceof ApiError) || caught.status >= 500) return refusal;
    }
    // Keep the state: SvelteKit finds the page to go back to in it.
    history.replaceState(
      history.state,
      '',
      location.pathname + location.search
    );
    return refusal;
  }

  async login(password: string, loginName?: string) {
    const result = await appApi.login(password, loginName);
    setCsrfToken(result.csrf_token);
    this.applyIdentity(await appApi.authStatus());
    if (!this.authenticated)
      throw new Error(
        'The sign-in session is no longer valid. Please sign in again.'
      );
    this.error = '';
    this.authenticationRevision += 1;
    await this.synchronizeAuthenticatedState(this.authenticationRevision);
  }

  async logout() {
    const leavingLink = Boolean(this.projectLink);
    if (this.projectLink) {
      const { publicLinkApi } = await import('./public-link-api');
      await publicLinkApi.leave(this.projectLink.id);
      clearProjectLink();
    } else await appApi.logout();
    this.suspendIdentity();
    if (leavingLink) await this.initialize();
  }

  suspendIdentity() {
    this.disconnectEvents();
    this.initialized = false;
    this.authenticated = false;
    this.linkContext = null;
    this.principal = null;
    this.workspaces = [];
    this.activeWorkspaceId = '';
    this.workspacesReady = false;
    this.mobileSessionNavigation = null;
    setBrowserIdentity(this.instanceId, '', 0);
    setCsrfToken(null);
    this.authenticationRevision += 1;
    this.snapshotLoading = false;
    this.sessionsResource.reset([]);
    this.jobsResource.reset([]);
    this.capabilitiesResource.reset({});
  }

  async refresh() {
    const revision = this.authenticationRevision;
    const [sessions, jobs, capabilities] = await Promise.all([
      appApi.sessions(),
      appApi.jobs(40, { compact: true }),
      appApi.capabilities()
    ]);
    if (revision !== this.authenticationRevision || !this.authenticated) return;
    this.sessionsResource.replace(sessions.items, sessions.items.length === 0);
    this.jobsResource.replace(jobs.items, jobs.items.length === 0);
    this.capabilitiesResource.replace(capabilities);
  }

  async refreshSessions() {
    await this.sessionsResource.load(
      async () => (await appApi.sessions()).items,
      { force: true, empty: (items) => items.length === 0 }
    );
  }

  async refreshJobs() {
    await this.jobsResource.load(
      async () => (await appApi.jobs(40, { compact: true })).items,
      {
        force: true,
        empty: (items) => items.length === 0
      }
    );
  }

  async refreshCapabilities() {
    await this.capabilitiesResource.load(() => appApi.capabilities(true), {
      force: true
    });
  }

  upsertSession(record: SessionRecord) {
    const sessions = [
      {
        ...this.sessionsResource.value.find((item) => item.id === record.id),
        ...record
      },
      ...this.sessionsResource.value.filter((item) => item.id !== record.id)
    ].sort((left, right) => right.updated_at.localeCompare(left.updated_at));
    this.sessionsResource.replace(sessions);
  }

  showSetupReturn(guidance: string) {
    this.setupGuidance = guidance;
    this.setupReturnVisible = true;
  }

  private async loadEventSnapshot(authenticationRevision?: number) {
    const snapshot = await appApi.eventSnapshot();
    if (
      authenticationRevision !== undefined &&
      (!this.authenticated ||
        authenticationRevision !== this.authenticationRevision)
    )
      return false;
    this.sessionsResource.replace(
      snapshot.sessions.items,
      snapshot.sessions.items.length === 0
    );
    this.jobsResource.replace(
      snapshot.jobs.items,
      snapshot.jobs.items.length === 0
    );
    this.capabilitiesResource.replace(snapshot.capabilities);
    this.eventCursor = String(snapshot.event_cursor ?? snapshot.cursor ?? 0);
    const { version = '' } = (snapshot.capabilities.application ?? {}) as {
      version?: string;
    };
    this.loadedVersion ||= version;
    this.updated = Boolean(version) && version !== this.loadedVersion;
    return true;
  }

  async retryWorkspaceLoad() {
    await this.synchronizeAuthenticatedState(this.authenticationRevision);
  }

  private async synchronizeAuthenticatedState(authenticationRevision: number) {
    this.snapshotLoading = true;
    try {
      const [loaded] = await Promise.all([
        this.loadEventSnapshot(authenticationRevision),
        this.collaborationEnabled
          ? this.refreshWorkspaces(true)
          : Promise.resolve()
      ]);
      if (loaded) {
        if (this.collaborationEnabled)
          this.adoptSessionWorkspace(location.pathname.split('/')[2] ?? '');
        if (this.collaborationEnabled) this.workspacesReady = true;
        this.connectEvents(this.eventCursor);
      }
    } catch (caught) {
      if (authenticationRevision !== this.authenticationRevision) return;
      this.error = errorMessage(caught);
      if (this.collaborationEnabled) this.workspaceError = this.error;
      this.eventsHealthy = false;
      this.watch.start();
    } finally {
      if (authenticationRevision === this.authenticationRevision)
        this.snapshotLoading = false;
    }
  }

  private patchJob(event: PandratorServerEvent) {
    if (!event.job_id) return;
    const jobId = String(event.job_id);
    const index = this.jobs.findIndex((job) => job.id === jobId);
    const existing = index >= 0 ? this.jobs[index] : undefined;
    const next: JobRecord = {
      ...(existing ?? {
        id: jobId,
        kind: String(event.job_kind ?? 'background'),
        status: isJobStatus(event.status) ? event.status : 'queued',
        progress: Number(event.progress ?? 0),
        created_at: String(event.created_at ?? new Date().toISOString())
      }),
      ...(event.job_kind ? { kind: String(event.job_kind) } : {}),
      ...(event.session_id !== undefined
        ? { session_id: event.session_id }
        : {}),
      ...(isJobStatus(event.status) ? { status: event.status } : {}),
      ...(event.progress !== undefined
        ? { progress: Number(event.progress) }
        : {}),
      ...(event.detail !== undefined ? { progress_detail: event.detail } : {})
    };
    const jobs =
      index >= 0
        ? this.jobs.map((job, jobIndex) => (jobIndex === index ? next : job))
        : [next, ...this.jobs].slice(0, 40);
    this.jobsResource.replace(jobs, jobs.length === 0);
  }

  private flushInvalidations(batch: InvalidationBatch) {
    const refreshJobSnapshot = batch.events.some((event) =>
      [
        'job.succeeded',
        'job.failed',
        'job.retry_scheduled',
        'job.waiting_for_storage',
        'job.canceled'
      ].includes(event.type)
    );
    if (refreshJobSnapshot && batch.resources.includes('jobs')) {
      void this.readJobsAgain();
    }
    if (batch.resources.includes('sessions')) {
      void this.readSessionsAgain();
    }
    invalidationBus.publish(batch);
  }

  /** Asks whether Pandrator answers, and notices when it is another version. */
  private async lookAtServer() {
    const { state, version } = await askServer();
    if (version && this.loadedVersion && version !== this.loadedVersion)
      this.pageIsOutdated();
    return state;
  }

  private openState() {
    return this.updated || this.outdated ? 'updated' : 'open';
  }

  private markEventsHealthy() {
    if (this.unhealthyTimer) window.clearTimeout(this.unhealthyTimer);
    this.unhealthyTimer = undefined;
    // The browser opened the stream again by itself: an update may lie between.
    if (this.watch.watching && !this.catchUp) void this.lookAtServer();
    this.watch.stop();
    this.connection = this.openState();
    this.eventsHealthy = true;
    if (this.catchUp) {
      // Views that wait for events were told nothing during the gap.
      this.catchUp = false;
      invalidationBus.publish({
        events: [{ type: 'session.flow.changed' }],
        resources: [...INVALIDATION_RESOURCES],
        session_ids: [],
        job_ids: [],
        everything: true
      });
    }
  }

  private deferEventsUnhealthy() {
    // The browser reports each attempt that fails: the first one counts.
    this.unhealthyTimer ??= window.setTimeout(() => {
      this.unhealthyTimer = undefined;
      this.eventsHealthy = false;
      this.watch.start();
    }, 3000);
  }

  /** The server has newer files than the ones this page was opened with. */
  pageIsOutdated() {
    this.outdated = true;
    if (this.connection === 'open') this.connection = 'updated';
  }

  /** An open page waits for a server that is starting; true when it does. */
  waitForServer(): boolean {
    if (!this.initialized || !this.authenticated) return false;
    this.eventsHealthy = false;
    this.connection = 'starting';
    this.watch.start();
    return true;
  }

  /** After a gap: ask who is signed in, read what changed, open the stream. */
  private async reopenEvents() {
    const before = this.events;
    await this.refreshIdentity();
    if (!this.authenticated || this.eventsHealthy || this.events !== before)
      return;
    const revision = this.authenticationRevision;
    if (this.collaborationEnabled && !this.workspacesReady) {
      await this.synchronizeAuthenticatedState(revision);
      return;
    }
    before?.pause();
    if (!(await this.loadEventSnapshot(revision))) return;
    this.error = '';
    this.catchUp = true;
    this.connectEvents(this.eventCursor);
  }

  /** The server cannot tell what this page missed: read everything again. */
  private async resynchronizeEvents() {
    if (this.resyncing) return;
    this.resyncing = true;
    try {
      if (await this.loadEventSnapshot(this.authenticationRevision)) {
        this.catchUp = true;
        this.connectEvents(this.eventCursor);
      }
    } catch {
      this.eventsHealthy = false;
      this.watch.start();
    } finally {
      this.resyncing = false;
    }
  }

  /** Another tab has signed out, or in with another account. */
  private async followSignOut() {
    this.events = undefined;
    this.eventsHealthy = false;
    const revision = this.authenticationRevision;
    try {
      await this.refreshIdentity();
      if (this.authenticated && revision === this.authenticationRevision)
        await this.synchronizeAuthenticatedState(revision);
    } catch {
      this.watch.start();
    }
  }

  /** Nobody is signed in any more, or somebody else: true for all tabs. */
  private disconnectEvents() {
    this.events?.end();
    this.events = undefined;
    if (this.unhealthyTimer) window.clearTimeout(this.unhealthyTimer);
    this.watch.stop();
    this.unhealthyTimer = undefined;
    this.eventsHealthy = false;
    this.invalidations.dispose();
    this.changes.dispose();
  }

  private connectEvents(cursor: string) {
    const name = `pandrator-events:${this.identityKey}`;
    if (this.events?.name !== name) {
      this.events?.close();
      this.events = new SharedEvents(
        name,
        (after) =>
          projectLinkUrl(`/api/v1/events?after=${encodeURIComponent(after)}`),
        EVENT_TYPES,
        {
          opened: () => this.markEventsHealthy(),
          lost: () => this.deferEventsUnhealthy(),
          event: (event) => this.receive(event),
          reset: () => void this.resynchronizeEvents(),
          ended: () => void this.followSignOut()
        }
      );
    }
    this.events.start(cursor);
  }

  /** The tab came into view: what others changed meanwhile is read now. */
  readWaitingChanges() {
    this.changes.resume();
  }

  private receive({ type, data }: StreamEvent) {
    this.markEventsHealthy();
    const detail: PandratorServerEvent = { type };
    try {
      const parsed = JSON.parse(data || '{}') as unknown;
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
        for (const [key, value] of Object.entries(parsed)) detail[key] = value;
        if (Array.isArray(detail.changed_entities)) {
          detail.changed_entities = detail.changed_entities.filter(
            (value): value is InvalidationResource =>
              typeof value === 'string' && KNOWN_INVALIDATIONS.has(value)
          );
        } else {
          delete detail.changed_entities;
        }
      }
    } catch {
      /* retain the event type if an older server sent no JSON */
    }
    if (type === DATA_CHANGED) {
      // What this page changed itself it has read already.
      if (detail.from !== tabId) this.changes.add(detail);
      return;
    }
    this.patchJob(detail);
    this.invalidations.enqueue(detail);
  }
}

export const appState = new AppState();
keepPageWhileStarting(() => appState.waitForServer());
renewCsrfTokenWith({
  account: () => (appState.authenticated ? appState.identityKey : ''),
  renew: () => appState.refreshIdentity()
});
