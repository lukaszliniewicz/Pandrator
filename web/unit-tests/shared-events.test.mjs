import assert from 'node:assert/strict';
import { test } from 'node:test';
import { SharedEvents } from '../src/lib/shared-events.ts';
import {
  ChangeGatherer,
  withLanguageVersions
} from '../src/lib/invalidation.ts';
import { oneReading } from '../src/lib/one-reading.ts';

const settle = async () => {
  for (let round = 0; round < 5; round += 1)
    await new Promise((resolve) => setImmediate(resolve));
};

/** The locks of one browser, as far as the page uses them. */
function browserLocks() {
  const held = new Map();
  const queues = new Map();
  const aborted = () => new DOMException('The lock was taken.', 'AbortError');
  const grant = (name, entry) => {
    const lock = { reject: entry.reject };
    held.set(name, lock);
    Promise.resolve(entry.work()).then((value) => {
      if (held.get(name) !== lock) return;
      held.delete(name);
      entry.resolve(value);
      next(name);
    });
  };
  const next = (name) => {
    const entry = queues.get(name)?.shift();
    if (entry) grant(name, entry);
  };
  return {
    request: (name, options, work) =>
      new Promise((resolve, reject) => {
        const entry = { work, resolve, reject };
        queueMicrotask(() => {
          if (options.steal) {
            held.get(name)?.reject(aborted());
            grant(name, entry);
          } else if (held.has(name)) {
            const queue = queues.get(name) ?? [];
            queues.set(name, queue);
            queue.push(entry);
            options.signal?.addEventListener('abort', () => {
              const place = queue.indexOf(entry);
              if (place < 0) return;
              queue.splice(place, 1);
              reject(aborted());
            });
          } else grant(name, entry);
        });
      })
  };
}

/** A server whose streams answer when the test says so. */
function browser(t, { shared = true } = {}) {
  const streams = [];
  const channels = new Set();
  const views = [];
  let looking;
  const values = {
    navigator: shared ? { locks: browserLocks() } : {},
    // Each tab has a document of its own; the one that acts is `looking`.
    document: {
      get visibilityState() {
        return looking?.visibility;
      },
      addEventListener: (_type, listener) => looking.seen.add(listener),
      removeEventListener: (_type, listener) => {
        for (const view of views) view.seen.delete(listener);
      }
    },
    BroadcastChannel: class {
      constructor(name) {
        this.name = name;
        channels.add(this);
      }
      postMessage(data) {
        for (const other of [...channels])
          if (other !== this && other.name === this.name)
            other.onmessage?.({ data: structuredClone(data) });
      }
      close() {
        channels.delete(this);
      }
    },
    EventSource: class {
      closed = false;
      listeners = new Map();
      lastEventId = '';
      constructor(url) {
        this.url = url;
        this.after = new URL(url, 'http://localhost').searchParams.get('after');
        streams.push(this);
      }
      addEventListener(type, listener) {
        this.listeners.set(type, listener);
      }
      close() {
        this.closed = true;
      }
      send(type, data = {}, id = this.lastEventId) {
        if (this.closed) return;
        this.lastEventId = id;
        this.listeners.get(type)?.({
          data: JSON.stringify(data),
          lastEventId: id
        });
      }
      /** One whole answer: job events by number, a change by its project. */
      answer(cursor, ...news) {
        this.onopen();
        for (const item of news)
          if (typeof item === 'number')
            this.send('job.progress', { job: item }, `${item}.srv.0`);
          else this.send('data.changed', { session_id: item });
        this.send('stream.cursor', {}, cursor);
        if (!this.closed) this.onerror();
      }
    }
  };
  for (const [key, value] of Object.entries(values)) {
    const previous = Object.getOwnPropertyDescriptor(globalThis, key);
    Object.defineProperty(globalThis, key, {
      configurable: true,
      writable: true,
      value
    });
    t.after(() =>
      previous
        ? Object.defineProperty(globalThis, key, previous)
        : delete globalThis[key]
    );
  }
  const open = () => streams.filter((stream) => !stream.closed);
  const as = async (view, work) => {
    looking = view;
    work();
    await settle();
  };
  return {
    streams,
    open,
    channels,
    async tab(cursor = '10.srv.0', { hidden = false, name = 'alice' } = {}) {
      const view = {
        heard: [],
        told: [],
        seen: new Set(),
        visibility: hidden ? 'hidden' : 'visible'
      };
      views.push(view);
      view.events = new SharedEvents(
        name,
        (after) => `/api/v1/events?after=${after}`,
        ['job.progress', 'data.changed'],
        {
          opened: () => view.told.push('opened'),
          lost: () => view.told.push('lost'),
          reset: () => view.told.push('reset'),
          ended: () => view.told.push('ended'),
          event: ({ data }) => {
            const { job, session_id } = JSON.parse(data);
            view.heard.push(job ?? session_id);
          }
        }
      );
      view.start = (from) => as(view, () => view.events.start(from));
      view.look = () =>
        as(view, () => {
          view.visibility = 'visible';
          for (const listener of [...view.seen]) listener();
        });
      view.close = () => as(view, () => view.events.close());
      view.end = () => as(view, () => view.events.end());
      await view.start(cursor);
      return view;
    }
  };
}

test('eight tabs have one stream, and all of them hear it', async (t) => {
  const { tab, open } = browser(t);
  const tabs = [];
  for (let index = 0; index < 8; index += 1) tabs.push(await tab());
  assert.equal(open().length, 1);
  open()[0].answer('12.srv.1', 11, 12, 'book');
  for (const { heard, told } of tabs) {
    assert.deepEqual(heard, [11, 12, 'book']);
    assert.ok(told.includes('opened'));
  }
  open()[0].answer('12.srv.1');
  assert.deepEqual(tabs[0].heard, [11, 12, 'book']);
});

test('the tab that comes into view takes the lead from its own cursor', async (t) => {
  const { tab, open } = browser(t);
  const first = await tab();
  const second = await tab('10.srv.0', { hidden: true });
  assert.equal(open().length, 2, 'a hidden tab reads once by itself');
  open()[1].answer('10.srv.0');
  assert.equal(open().length, 1);
  open()[0].answer('11.srv.0', 11);
  await second.look();
  assert.equal(open().length, 1);
  assert.equal(open()[0].after, '11.srv.0');
  open()[0].answer('12.srv.0', 12);
  assert.deepEqual(first.heard, [11, 12]);
  assert.deepEqual(second.heard, [11, 12]);
});

test('the rest go on when the leading tab closes', async (t) => {
  const { tab, open } = browser(t);
  const first = await tab();
  const leader = await tab();
  open()[0].answer('11.srv.0', 11);
  await leader.close();
  assert.equal(open().length, 1);
  assert.equal(open()[0].after, '11.srv.0');
  open()[0].answer('12.srv.0', 12);
  assert.deepEqual(first.heard, [11, 12]);
  assert.deepEqual(leader.heard, [11]);
});

test('a tab that missed something reads it, and hears nothing twice', async (t) => {
  const { tab, open } = browser(t);
  // Its page was read before the events 11 and 12 and the change of "book".
  const late = await tab('10.srv.0', { hidden: true });
  open()[0].answer('10.srv.0');
  const leader = await tab('12.srv.1');
  open()[0].answer('13.srv.2', 13, 'film');
  assert.deepEqual(late.heard, []);
  const own = open().find((stream) => stream.after === '10.srv.0');
  // What the leading tab says meanwhile waits for its own answer.
  open()
    .find((stream) => stream !== own)
    .answer('14.srv.2', 14);
  own.answer('13.srv.2', 11, 12, 13, 'book', 'film');
  assert.deepEqual(late.heard, [11, 12, 13, 'book', 'film']);
  assert.equal(open().length, 1);
  open()[0].answer('15.srv.2', 15);
  open()
    .find((stream) => stream.after === '13.srv.2')
    .answer('15.srv.2', 14, 15);
  assert.deepEqual(late.heard, [11, 12, 13, 'book', 'film', 14, 15]);
  assert.deepEqual(leader.heard, [13, 'film', 14, 15]);
});

test('a tab that is ahead drops what it has had', async (t) => {
  const { tab, open } = browser(t);
  const leader = await tab('10.srv.0');
  const ahead = await tab('10.srv.0', { hidden: true });
  open()[1].answer('12.srv.1', 11, 12, 'book');
  open()[0].answer('13.srv.1', 11, 12, 13, 'book');
  assert.deepEqual(ahead.heard, [11, 12, 'book', 13]);
  assert.deepEqual(leader.heard, [11, 12, 13, 'book']);
});

test('after a restart each tab finds out that it has to read everything', async (t) => {
  const { tab, open } = browser(t);
  const other = await tab();
  const leader = await tab();
  open()[0].onopen();
  open()[0].send('stream.reset', { reason: 'server_restarted' }, '10.new.0');
  assert.equal(open().length, 0);
  assert.equal(leader.told.at(-1), 'reset');
  await leader.start('10.new.0');
  open()[0].answer('10.new.1', 'book');
  const own = open().find((stream) => stream.after === '10.srv.0');
  own.onopen();
  own.send('stream.reset', { reason: 'server_restarted' }, '10.new.1');
  assert.equal(other.told.at(-1), 'reset');
  await other.start('10.new.1');
  open()
    .find((stream) => stream.after === '10.new.1' && stream.url)
    .answer('10.new.1');
  open()[0].answer('10.new.2', 'film');
  assert.deepEqual(other.heard, ['film']);
  assert.deepEqual(leader.heard, ['book', 'film']);
});

test('a normal end is no fault, a stream that fails is one for all tabs', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const { tab, open } = browser(t);
  const follower = await tab();
  const leader = await tab();
  open()[0].answer('10.srv.0');
  t.mock.timers.tick(2_900);
  open()[0].answer('10.srv.0');
  assert.ok(!leader.told.includes('lost'));
  // The server takes the connection and never answers.
  t.mock.timers.tick(3_000);
  assert.equal(leader.told.at(-1), 'lost');
  assert.equal(follower.told.at(-1), 'lost');
  open()[0].answer('10.srv.0');
  assert.equal(leader.told.at(-1), 'opened');
  assert.equal(follower.told.at(-1), 'opened');
  // The next attempt finds nobody.
  open()[0].onerror();
  assert.equal(leader.told.at(-1), 'lost');
  assert.equal(follower.told.at(-1), 'lost');
});

test('signing out in one tab ends the sharing for that account only', async (t) => {
  const { tab, open, channels } = browser(t);
  const other = await tab();
  const guest = await tab('10.srv.0', { name: 'alice:link:1' });
  const leaving = await tab();
  await leaving.end();
  assert.deepEqual(other.told, ['ended']);
  assert.ok(!guest.told.includes('ended'));
  assert.equal(channels.size, 1);
  assert.equal(open().length, 1, 'only the stream of the guest is left');
});

test('the leading tab hears that another one signed out', async (t) => {
  const { tab, open } = browser(t);
  const leaving = await tab();
  const leader = await tab();
  await leaving.end();
  assert.equal(leader.told.at(-1), 'ended');
  assert.equal(open().length, 0);
});

test('a change is no job event, whatever number the event before it had', async (t) => {
  const { tab, open } = browser(t);
  const follower = await tab('12.srv.0');
  const leader = await tab('10.srv.0');
  // Number 12 was an event of a kind that the page does not know.
  const stream = open()[0];
  stream.onopen();
  stream.send('data.changed', { session_id: 'a' }, '12.srv.0');
  stream.send('stream.cursor', {}, '12.srv.1');
  assert.deepEqual(leader.heard, ['a']);
  assert.deepEqual(follower.heard, ['a']);
});

test('without locks every tab has a stream of its own', async (t) => {
  const { tab, open } = browser(t, { shared: false });
  const tabs = [await tab(), await tab('10.srv.0', { hidden: true })];
  assert.equal(open().length, 2);
  for (const stream of open()) stream.answer('11.srv.0', 11);
  assert.equal(open().length, 2);
  for (const { heard } of tabs) assert.deepEqual(heard, [11]);
});

test('what others change is passed on at once, then once in 1.5 seconds', (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  globalThis.window ??= globalThis;
  const seen = [];
  const gatherer = new ChangeGatherer(({ session_ids, resources }) =>
    seen.push([session_ids.join(), resources.join()])
  );
  const change = (session_id, ...changed_entities) =>
    gatherer.add({ type: 'data.changed', session_id, changed_entities });
  change('book', 'workflow');
  change('film', 'sources');
  assert.deepEqual(seen, [
    ['book', 'workflow'],
    ['film', 'sources']
  ]);
  change('book', 'generation');
  t.mock.timers.tick(1_000);
  change('book', 'generation', 'output');
  assert.equal(seen.length, 2);
  t.mock.timers.tick(500);
  assert.deepEqual(seen.slice(2), [['book', 'generation,output']]);
  t.mock.timers.tick(1_500);
  change(null, 'voices');
  assert.deepEqual(seen.slice(3), [['', 'voices']]);
  gatherer.dispose();
});

test('a tab that nobody sees reads when it is looked at', (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  globalThis.window ??= globalThis;
  globalThis.document = { visibilityState: 'hidden' };
  t.after(() => delete globalThis.document);
  const seen = [];
  const gatherer = new ChangeGatherer((batch) => seen.push(batch.resources));
  const change = (entity) =>
    gatherer.add({
      type: 'data.changed',
      session_id: 'book',
      changed_entities: [entity]
    });
  change('workflow');
  change('sources');
  t.mock.timers.tick(10_000);
  assert.deepEqual(seen, []);
  globalThis.document.visibilityState = 'visible';
  gatherer.resume();
  assert.deepEqual(seen, [['workflow', 'sources']]);
  gatherer.dispose();
});

test('a reading asked for while one is under way follows it once', async () => {
  const answers = [];
  const read = oneReading(
    () => new Promise((resolve, reject) => answers.push({ resolve, reject }))
  );
  const first = read();
  void read();
  void read();
  assert.equal(answers.length, 1);
  answers[0].reject(new Error('The server went away.'));
  await settle();
  assert.equal(answers.length, 2);
  answers[1].resolve();
  await first;
  assert.equal(answers.length, 2);
  void read();
  assert.equal(answers.length, 3);
});

test('a change of what the languages of a project share reaches each of them', () => {
  const version = (id, role, source_session_id) => ({
    id,
    translation_project: { role, source_session_id }
  });
  const sessions = [
    version('film', 'source', 'film'),
    version('film-de', 'branch', 'film'),
    version('film-pl', 'branch', 'film'),
    version('talk-de', 'branch', 'talk'),
    { id: 'book', translation_project: null }
  ];
  const batch = (...session_ids) => ({
    resources: ['workflow'],
    session_ids,
    job_ids: [],
    events: []
  });
  assert.deepEqual(withLanguageVersions(batch('film'), sessions).session_ids, [
    'film',
    'film-de',
    'film-pl'
  ]);
  // One language is no news for the others, and a batch for everything stays one.
  for (const same of [batch('film-de'), batch('book'), batch()])
    assert.equal(withLanguageVersions(same, sessions), same);
});
