// One event stream for all tabs of a browser.
//
// The tabs of one account choose a leading tab with a Web Lock. It has the
// EventSource and passes on over a BroadcastChannel what it hears. A tab that
// comes into view takes the lead, since browsers slow hidden tabs down. Each tab
// keeps its own cursor and reads the stream once by itself wherever the leading
// tab's news does not join on to it, so nothing is lost when the lead changes.
// Without locks (Pandrator over plain HTTP on a home network) or without a
// channel every tab has a stream of its own.

/** The last job event and the last change of the server's list that a tab has. */
type Cursor = { job: number; feed: string; change: number };

export type StreamEvent = { type: string; data: string };
/** `job` is the number of a job event. A change has none, only its answer has. */
type PassedEvent = StreamEvent & { job?: number };

type Message =
  | { kind: 'news'; after: string; cursor: string; events: PassedEvent[] }
  | { kind: 'lost' }
  | { kind: 'ended' };

export type StreamListener = {
  /** The stream answers. */
  opened(): void;
  /** It does not, or no longer. */
  lost(): void;
  event(event: StreamEvent): void;
  /** The server cannot tell what was missed: read everything, then start again. */
  reset(): void;
  /** Another tab signed out or in with another account. */
  ended(): void;
};

/** What people and assistants save; every other event is that of a job. */
const DATA_CHANGED = 'data.changed';

/** Longer than the server lets a browser wait between two answers. */
const OVERDUE_MS = 3_000;

function readCursor(text: string): Cursor {
  const [job, feed = '', change = ''] = String(text).split('.');
  return { job: Number(job) || 0, feed, change: Number(change) || 0 };
}

function writeCursor({ job, feed, change }: Cursor) {
  return feed ? `${job}.${feed}.${change}` : String(job);
}

/** Whether a tab at `own` has had everything up to `other`. */
function covers(own: Cursor, other: Cursor) {
  return (
    own.job >= other.job &&
    (!other.feed || (own.feed === other.feed && own.change >= other.change))
  );
}

function later(own: Cursor, other: Cursor): Cursor {
  const job = Math.max(own.job, other.job);
  if (!other.feed) return { ...own, job };
  const change =
    own.feed === other.feed ? Math.max(own.change, other.change) : other.change;
  return { job, feed: other.feed, change };
}

export class SharedEvents {
  private cursor = readCursor('0');
  private source?: EventSource;
  private channel?: BroadcastChannel;
  private closed = false;
  private leading = false;
  /** The lead that was asked for last; the answer to an earlier one is ignored. */
  private asked?: AbortController;
  private giveUpLead?: () => void;
  /** What the leading tab has heard since its last message, and from where on. */
  private unsent: PassedEvent[] = [];
  private unsentAfter = this.cursor;
  /** The answer ended as it should: the browser asks again by itself. */
  private answered = false;
  private overdue?: ReturnType<typeof setTimeout>;

  readonly name: string;
  private readonly address: (cursor: string) => string;
  private readonly types: readonly string[];
  private readonly tell: StreamListener;

  constructor(
    name: string,
    address: (cursor: string) => string,
    types: readonly string[],
    tell: StreamListener
  ) {
    this.name = name;
    this.address = address;
    this.types = types;
    this.tell = tell;
  }

  /** Go on from this cursor; a tab that has joined the others stays with them. */
  start(cursor: string) {
    this.cursor = readCursor(cursor);
    if (this.channel || !this.join()) this.read();
  }

  /** Hear nothing until the next start. */
  pause() {
    this.source?.close();
    this.source = undefined;
    this.answered = false;
    clearTimeout(this.overdue);
  }

  /** Leave the other tabs to themselves. */
  close() {
    this.closed = true;
    this.pause();
    this.asked?.abort();
    this.giveUpLead?.();
    this.channel?.close();
    if (typeof document !== 'undefined')
      document.removeEventListener('visibilitychange', this.seen);
  }

  /** This account is no longer signed in here: the same holds for the other tabs. */
  end() {
    this.send({ kind: 'ended' });
    this.close();
  }

  /** Join the other tabs; false where a tab has to read by itself first. */
  private join() {
    if (
      typeof document === 'undefined' ||
      typeof BroadcastChannel === 'undefined' ||
      !navigator.locks
    )
      return false;
    // Listen before reading, so that nothing falls between the two.
    this.channel = new BroadcastChannel(this.name);
    this.channel.onmessage = (event: MessageEvent<Message>) =>
      this.hear(event.data);
    document.addEventListener('visibilitychange', this.seen);
    const visible = document.visibilityState === 'visible';
    this.lead(visible);
    return visible;
  }

  private readonly seen = () => {
    if (document.visibilityState === 'visible' && !this.leading)
      this.lead(true);
  };

  /** Ask for the lead: at once, or when the tab that has it is gone. */
  private lead(atOnce: boolean) {
    this.asked?.abort();
    const asked = new AbortController();
    this.asked = asked;
    const current = () => !this.closed && this.asked === asked;
    navigator.locks
      .request(
        this.name,
        atOnce ? { steal: true } : { signal: asked.signal },
        () => {
          if (!current()) return;
          this.leading = true;
          this.read();
          return new Promise<void>((resolve) => (this.giveUpLead = resolve));
        }
      )
      .catch(() => {
        if (!current()) return;
        if (this.leading) {
          // Another tab came into view and reads from here on.
          this.leading = false;
          this.pause();
          this.lead(false);
        } else {
          // No locks after all.
          this.channel?.close();
          this.channel = undefined;
          this.read();
        }
      });
  }

  private send(message: Message) {
    this.channel?.postMessage(message);
  }

  /** What the leading tab passes on. */
  private hear(message: Message) {
    if (this.closed) return;
    // The leading tab too: another one signed out.
    if (message.kind === 'ended') {
      this.close();
      this.tell.ended();
      return;
    }
    if (this.leading) return;
    // While this tab reads by itself, its own answer comes first.
    if (this.source) return;
    if (message.kind === 'lost') {
      this.tell.lost();
      return;
    }
    if (!covers(this.cursor, readCursor(message.after))) {
      this.read();
      return;
    }
    const had = this.cursor;
    const cursor = readCursor(message.cursor);
    this.cursor = later(had, cursor);
    this.tell.opened();
    const changes = !covers({ ...had, job: cursor.job }, cursor);
    for (const { job, ...event } of message.events)
      if (job === undefined ? changes : job > had.job) this.tell.event(event);
  }

  /** Open the stream. A tab that follows closes it again after one answer. */
  private read() {
    this.pause();
    this.unsent = [];
    this.unsentAfter = this.cursor;
    const source = new EventSource(this.address(writeCursor(this.cursor)));
    this.source = source;
    const listen = (
      type: string,
      work: (event: MessageEvent<string>) => void
    ) =>
      source.addEventListener(type, (event) => {
        if (this.source === source) work(event as MessageEvent<string>);
      });
    source.onopen = () => {
      if (this.source !== source) return;
      this.answered = false;
      clearTimeout(this.overdue);
      this.tell.opened();
    };
    source.onerror = () => {
      if (this.source !== source) return;
      if (this.answered) {
        this.answered = false;
        this.overdue = setTimeout(() => this.lose(), OVERDUE_MS);
      } else this.lose();
    };
    for (const type of this.types)
      listen(type, ({ data, lastEventId }) => {
        this.cursor = later(this.cursor, readCursor(lastEventId));
        // A change has no number of its own: what it shows is that of the event before it.
        const job =
          type === DATA_CHANGED ? undefined : readCursor(lastEventId).job;
        this.unsent.push({ type, data, job });
        this.tell.event({ type, data });
      });
    listen('stream.reset', () => {
      this.pause();
      this.tell.reset();
    });
    listen('stream.cursor', ({ lastEventId }) => {
      this.answered = true;
      this.cursor = later(this.cursor, readCursor(lastEventId));
      if (this.channel && !this.leading) {
        this.pause();
        return;
      }
      this.send({
        kind: 'news',
        after: writeCursor(this.unsentAfter),
        cursor: writeCursor(this.cursor),
        events: this.unsent
      });
      this.unsent = [];
      this.unsentAfter = this.cursor;
    });
  }

  private lose() {
    clearTimeout(this.overdue);
    if (this.leading) this.send({ kind: 'lost' });
    this.tell.lost();
  }
}
