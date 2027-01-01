export const INVALIDATION_RESOURCES = [
  'jobs',
  'sessions',
  'workflow',
  'generation',
  'sources',
  'output',
  'voices'
] as const;

export type InvalidationResource = (typeof INVALIDATION_RESOURCES)[number];

export type PandratorServerEvent = {
  type: string;
  job_id?: string | null;
  job_kind?: string;
  session_id?: string | null;
  status?: string;
  progress?: number;
  detail?: string | null;
  created_at?: string;
  changed_entities?: InvalidationResource[];
  [key: string]: unknown;
};

export type InvalidationBatch = {
  resources: InvalidationResource[];
  session_ids: string[];
  job_ids: string[];
  events: PandratorServerEvent[];
  /** The page missed events: whatever a view shows may be old. */
  everything?: true;
  /**
   * Only the progress of running work, about once a second for hours. What a
   * job makes is announced with it, but settings, plans and sources stay.
   */
  progressOnly?: boolean;
};

const KNOWN_RESOURCES = new Set<string>(INVALIDATION_RESOURCES);

type InvalidationListener = (batch: InvalidationBatch) => void;

class InvalidationBus {
  private listeners = new Set<InvalidationListener>();

  publish(batch: InvalidationBatch) {
    for (const listener of this.listeners) listener(batch);
  }

  subscribe(listener: InvalidationListener) {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }
}

export const invalidationBus = new InvalidationBus();

function resourcesFor(event: PandratorServerEvent): InvalidationResource[] {
  const supplied = Array.isArray(event.changed_entities)
    ? event.changed_entities.filter((item): item is InvalidationResource =>
        KNOWN_RESOURCES.has(item)
      )
    : [];
  return supplied.length ? Array.from(new Set(supplied)) : ['jobs'];
}

export class InvalidationCoordinator {
  private timer?: number;
  private events: PandratorServerEvent[] = [];
  private resources = new Set<InvalidationResource>();
  private sessionIds = new Set<string>();
  private jobIds = new Set<string>();

  private readonly onFlush: (batch: InvalidationBatch) => void;
  private readonly delayMs: number;

  constructor(onFlush: (batch: InvalidationBatch) => void, delayMs = 160) {
    this.onFlush = onFlush;
    this.delayMs = delayMs;
  }

  enqueue(event: PandratorServerEvent) {
    this.events.push(event);
    for (const resource of resourcesFor(event)) this.resources.add(resource);
    if (event.session_id) this.sessionIds.add(String(event.session_id));
    if (event.job_id) this.jobIds.add(String(event.job_id));
    if (this.timer === undefined) {
      this.timer = window.setTimeout(() => this.flush(), this.delayMs);
    }
  }

  flush() {
    if (this.timer !== undefined) window.clearTimeout(this.timer);
    this.timer = undefined;
    if (!this.events.length) return;
    const batch: InvalidationBatch = {
      resources: Array.from(this.resources),
      session_ids: Array.from(this.sessionIds),
      job_ids: Array.from(this.jobIds),
      events: this.events,
      progressOnly: this.events.every((event) => event.type === 'job.progress')
    };
    this.events = [];
    this.resources.clear();
    this.sessionIds.clear();
    this.jobIds.clear();
    this.onFlush(batch);
  }

  dispose() {
    if (this.timer !== undefined) window.clearTimeout(this.timer);
    this.timer = undefined;
    this.events = [];
    this.resources.clear();
    this.sessionIds.clear();
    this.jobIds.clear();
  }
}

const GATHER_MS = 1_500;

/**
 * What other tabs, people and assistants change, joined for each project: a
 * change is passed on at once, those of the next moments follow in one piece.
 * A tab that nobody sees waits until it is looked at.
 */
export class ChangeGatherer {
  private waiting = new Map<string, PandratorServerEvent>();
  private timers = new Map<string, number>();
  private readonly onChange: (batch: InvalidationBatch) => void;

  constructor(onChange: (batch: InvalidationBatch) => void) {
    this.onChange = onChange;
  }

  add(event: PandratorServerEvent) {
    const project = event.session_id ?? '';
    const known = this.waiting.get(project)?.changed_entities ?? [];
    this.waiting.set(project, {
      ...event,
      changed_entities: Array.from(
        new Set([...known, ...(event.changed_entities ?? [])])
      )
    });
    if (!this.timers.has(project)) this.pass(project);
  }

  /** The tab is looked at again. */
  resume() {
    for (const project of Array.from(this.waiting.keys()))
      if (!this.timers.has(project)) this.pass(project);
  }

  private pass(project: string) {
    this.timers.delete(project);
    const event = this.waiting.get(project);
    if (!event || globalThis.document?.visibilityState === 'hidden') return;
    this.waiting.delete(project);
    this.timers.set(
      project,
      window.setTimeout(() => this.pass(project), GATHER_MS)
    );
    this.onChange({
      resources: event.changed_entities ?? [],
      session_ids: project ? [project] : [],
      job_ids: [],
      events: [event]
    });
  }

  dispose() {
    for (const timer of this.timers.values()) window.clearTimeout(timer);
    this.timers.clear();
    this.waiting.clear();
  }
}

type LanguageVersion = {
  id: string;
  translation_project?: {
    role: 'source' | 'branch';
    source_session_id: string;
  } | null;
};

/**
 * What the languages of a project have in common is announced under its source:
 * the open page of one language has to hear of it as well.
 */
export function withLanguageVersions(
  batch: InvalidationBatch,
  sessions: readonly LanguageVersion[]
): InvalidationBatch {
  const languages = sessions
    .filter(
      ({ id, translation_project: project }) =>
        project?.role === 'branch' &&
        batch.session_ids.includes(project.source_session_id) &&
        !batch.session_ids.includes(id)
    )
    .map(({ id }) => id);
  return languages.length
    ? { ...batch, session_ids: [...batch.session_ids, ...languages] }
    : batch;
}

export function invalidates(
  batch: InvalidationBatch,
  resource: InvalidationResource,
  sessionId?: string
) {
  if (!batch.resources.includes(resource)) return false;
  if (!sessionId) return true;
  return (
    batch.session_ids.length === 0 || batch.session_ids.includes(sessionId)
  );
}

/** A voice was changed, or a job that may have changed one has ended. */
export function changesVoices(batch: InvalidationBatch) {
  return (
    invalidates(batch, 'voices') &&
    batch.events.some(
      (event) =>
        !event.job_id ||
        ['job.succeeded', 'job.failed', 'job.canceled'].includes(event.type)
    )
  );
}
