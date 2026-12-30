import assert from 'node:assert/strict';
import { Buffer } from 'node:buffer';
import { test } from 'node:test';
import { build } from 'esbuild';

const bundle = await build({
  entryPoints: ['src/lib/api.ts'],
  bundle: true,
  write: false,
  format: 'esm',
  platform: 'browser'
});
/** The module as one browser tab has it. */
const openTab = (name) =>
  import(
    `data:text/javascript;base64,${Buffer.from(`${bundle.outputFiles[0].text}\n// ${name}`).toString('base64')}`
  );
const { uploadFailure, uploadManagedFile, uploadXttsModelBundle, ApiError } =
  await openTab('first');

const MIB = 1024 * 1024;
const pause = async () => {};

/** A file large enough to go in chunks, without its bytes. */
const largeFile = (name, size = 40 * MIB) => ({
  name,
  size,
  lastModified: 1,
  type: '',
  slice: (start, end) => new Blob([new Uint8Array(end - start)])
});

/** The locks that browsers share between tabs; Node has them from 24.5 on only. */
function shareLocks(t) {
  const held = new Set();
  const locks = {
    async request(name, _options, use) {
      if (held.has(name)) return use(null);
      held.add(name);
      try {
        return await use({ name });
      } finally {
        held.delete(name);
      }
    }
  };
  const before = Object.getOwnPropertyDescriptor(globalThis, 'navigator');
  Object.defineProperty(globalThis, 'navigator', {
    configurable: true,
    value: { locks }
  });
  t.after(() => {
    if (before) Object.defineProperty(globalThis, 'navigator', before);
    else delete globalThis.navigator;
  });
}

const failure = (status, code) =>
  Response.json({ error: { code, message: code } }, { status });

/** A stand-in for the upload routes; `fail` answers a request first. */
function server(t, fail = () => undefined) {
  const uploads = new Map();
  const log = [];
  t.mock.method(globalThis, 'fetch', async (path, request) => {
    log.push(`${request.method} ${path}`);
    const failed = await fail(log.at(-1), request, uploads);
    if (failed) return failed;
    if (path.endsWith('/uploads/init')) {
      const size = JSON.parse(request.body).size_bytes;
      const id = `u${uploads.size + 1}`;
      const upload = {
        id,
        state: 'open',
        size_bytes: size,
        chunk_size: 8 * MIB,
        chunk_count: Math.ceil(size / (8 * MIB)),
        received: []
      };
      uploads.set(id, upload);
      return Response.json(upload, { status: 201 });
    }
    const [, id, rest] = /\/uploads\/([^/]+)(.*)/.exec(path);
    const upload = uploads.get(id);
    if (request.method === 'DELETE') {
      upload.state = 'canceled';
      return new Response(null, { status: 204 });
    }
    if (rest.startsWith('/chunks/')) {
      upload.received.push(Number(rest.split('/')[2]));
      return Response.json({});
    }
    if (rest === '/complete') {
      upload.state = 'completed';
      upload.result = { artifact_id: `artifact-${id}` };
      return Response.json(upload.result, { status: 201 });
    }
    return Response.json(upload);
  });
  return { log, uploads };
}

function keepInMemory(t) {
  const kept = new Map();
  const before = Object.getOwnPropertyDescriptor(globalThis, 'localStorage');
  Object.defineProperty(globalThis, 'localStorage', {
    configurable: true,
    value: {
      getItem: (key) => kept.get(key) ?? null,
      setItem: (key, value) => kept.set(key, value),
      removeItem: (key) => kept.delete(key)
    }
  });
  t.after(() => {
    if (before) Object.defineProperty(globalThis, 'localStorage', before);
    else delete globalThis.localStorage;
  });
  return kept;
}

const chunkPuts = (log) =>
  log.filter((line) => line.startsWith('PUT')).map((line) => line.slice(-1));

test('a chunk that fails twice is sent again', async (t) => {
  keepInMemory(t);
  let failures = 0;
  const { log } = server(t, (line) => {
    if (line.endsWith('/chunks/2') && failures < 2) {
      failures += 1;
      if (failures === 1) throw new TypeError('Failed to fetch');
      return failure(503, 'database_busy');
    }
    return undefined;
  });
  const result = await uploadManagedFile(
    largeFile('video.mp4'),
    'session',
    undefined,
    undefined,
    { pause }
  );
  assert.equal(result.artifact_id, 'artifact-u1');
  assert.deepEqual(chunkPuts(log), ['0', '1', '2', '2', '2', '3', '4']);
});

test('a busy upload is waited for longer than a failure is retried', async (t) => {
  keepInMemory(t);
  let busy = 0;
  server(t, (line) => {
    if (line.endsWith('/chunks/0') && busy < 20) {
      busy += 1;
      return failure(409, 'upload_busy');
    }
    return undefined;
  });
  await uploadManagedFile(
    largeFile('video.mp4'),
    'session',
    undefined,
    undefined,
    { pause }
  );
  assert.equal(busy, 20);
});

test('the same file goes on where it stopped, also after a reload', async (t) => {
  const kept = keepInMemory(t);
  let away = true;
  const { log } = server(t, (line) => {
    if (away && line.endsWith('/chunks/3')) return failure(507, 'full');
    return undefined;
  });
  const file = largeFile('video.mp4');
  await assert.rejects(
    uploadManagedFile(file, 'session', undefined, undefined, { pause }),
    ApiError
  );
  assert.equal(kept.size, 1);
  away = false;
  log.length = 0;
  const progress = [];
  await uploadManagedFile(
    file,
    'session',
    (value) => progress.push(value),
    undefined,
    { pause }
  );
  assert.equal(log[0], 'GET /api/v1/uploads/u1');
  assert.deepEqual(chunkPuts(log), ['3', '4']);
  assert.equal(progress.at(-1), 1);
  assert.equal(kept.size, 0);
});

test('a remembered upload that is gone starts a new one', async (t) => {
  const kept = keepInMemory(t);
  const file = largeFile('video.mp4');
  kept.set(
    `pandrator.upload:${JSON.stringify([file.name, file.size, 1, { session_id: 'session' }])}`,
    'old'
  );
  const { log } = server(t, (line) =>
    line === 'GET /api/v1/uploads/old' ? failure(404, 'not_found') : undefined
  );
  await uploadManagedFile(file, 'session', undefined, undefined, { pause });
  assert.equal(log[1], 'POST /api/v1/uploads/init');
});

test('lost chunks are sent again before the upload is finished', async (t) => {
  keepInMemory(t);
  let lost = true;
  const { log } = server(t, (line, _request, uploads) => {
    if (lost && line.endsWith('/complete')) {
      lost = false;
      const upload = uploads.get('u1');
      upload.received = upload.received.filter((index) => index !== 1);
      return failure(409, 'upload_incomplete');
    }
    return undefined;
  });
  await uploadManagedFile(
    largeFile('video.mp4'),
    'session',
    undefined,
    undefined,
    { pause }
  );
  assert.deepEqual(chunkPuts(log), ['0', '1', '2', '3', '4', '1']);
});

test('a file the server rejects is not kept there', async (t) => {
  const kept = keepInMemory(t);
  const { log } = server(t, (line) =>
    line.endsWith('/complete') ? failure(422, 'validation_error') : undefined
  );
  await assert.rejects(
    uploadManagedFile(largeFile('bad.srt'), 'session', undefined, undefined, {
      pause
    }),
    /validation_error/
  );
  assert.equal(log.at(-1), 'DELETE /api/v1/uploads/u1');
  assert.equal(kept.size, 0);
});

test('cancel stops the chunks and removes the upload', async (t) => {
  const kept = keepInMemory(t);
  const controller = new AbortController();
  const { log, uploads } = server(t, (line) => {
    if (line.endsWith('/chunks/1')) {
      controller.abort();
      throw controller.signal.reason;
    }
    return undefined;
  });
  await assert.rejects(
    uploadManagedFile(largeFile('video.mp4'), 'session', undefined, undefined, {
      pause,
      signal: controller.signal
    }),
    { name: 'AbortError' }
  );
  assert.equal(log.at(-1), 'DELETE /api/v1/uploads/u1');
  assert.equal(uploads.get('u1').state, 'canceled');
  assert.equal(kept.size, 0);
});

test('two uploads of the same file at once do not share one', async (t) => {
  keepInMemory(t);
  const { uploads } = server(t);
  const file = largeFile('video.mp4');
  await Promise.all([
    uploadManagedFile(file, 'session', undefined, undefined, { pause }),
    uploadManagedFile(file, 'session', undefined, undefined, { pause })
  ]);
  assert.equal(uploads.size, 2);
});

test('stopping an upload leaves the same one in another tab alone', async (t) => {
  const kept = keepInMemory(t);
  shareLocks(t);
  const other = await openTab('second');
  const file = largeFile('video.mp4');
  const controller = new AbortController();
  const { uploads } = server(t, async (line, request) => {
    if (line.endsWith('/uploads/u1/chunks/1'))
      await assert.rejects(
        other.uploadManagedFile(file, 'session', undefined, undefined, {
          pause,
          signal: controller.signal
        })
      );
    if (line.endsWith('/uploads/u2/chunks/1')) {
      controller.abort();
      throw request.signal.reason;
    }
    return undefined;
  });
  const result = await uploadManagedFile(
    file,
    'session',
    (value) => {
      if (value < 1) assert.equal([...kept.values()][0], 'u1');
    },
    undefined,
    { pause }
  );
  assert.deepEqual(result, { artifact_id: 'artifact-u1' });
  assert.equal(uploads.get('u2').state, 'canceled');
  assert.equal(kept.size, 0);
});

test('a small file is not stopped halfway, since the server keeps it', async (t) => {
  const controller = new AbortController();
  t.mock.method(globalThis, 'fetch', async (_path, request) => {
    controller.abort();
    assert.equal(request.signal?.aborted ?? false, false);
    return Response.json({ artifact_id: 'small' }, { status: 201 });
  });
  const small = new File(['text'], 'book.txt');
  assert.deepEqual(
    await uploadManagedFile(small, 'session', undefined, undefined, {
      signal: controller.signal
    }),
    { artifact_id: 'small' }
  );
});

test('an XTTS model goes in four uploads and is installed from them', async (t) => {
  const kept = keepInMemory(t);
  const { log } = server(t);
  const sent = [];
  class Request {
    upload = { addEventListener: () => {} };
    listeners = {};
    status = 201;
    responseText = '{"id":"narrator"}';
    open(method, url) {
      sent.push(`${method} ${url}`);
    }
    setRequestHeader() {}
    getResponseHeader() {
      return '';
    }
    addEventListener(name, listener) {
      this.listeners[name] = listener;
    }
    send(body) {
      sent.push(JSON.parse(body));
      this.listeners.load();
    }
  }
  globalThis.XMLHttpRequest = Request;
  t.after(() => delete globalThis.XMLHttpRequest);
  const files = [
    largeFile('config.json', 10),
    largeFile('model.pth', 20 * MIB),
    largeFile('speakers_xtts.pth', 10),
    largeFile('vocab.json', 10)
  ];
  const progress = [];
  const installed = await uploadXttsModelBundle(
    'narrator',
    files,
    'team',
    (value) => progress.push(value),
    () => progress.push('transferred'),
    { pause }
  );
  assert.equal(installed.id, 'narrator');
  assert.deepEqual(sent, [
    'POST /api/v1/services/tts/xtts/models?workspace_id=team',
    { model_id: 'narrator', upload_ids: ['u1', 'u2', 'u3', 'u4'] }
  ]);
  assert.equal(log.filter((line) => line.endsWith('/complete')).length, 0);
  assert.equal(progress.at(-1), 'transferred');
  assert.equal(progress.at(-2), 1);
  assert.equal(kept.size, 0);
});

test('after a failure only a large file that was not refused is said to go on', () => {
  const lost = new TypeError('Failed to fetch');
  assert.match(uploadFailure(lost, largeFile('film.mp4')), /Try again with/);
  assert.match(
    uploadFailure(new ApiError(502, 'http_error', 'Broken'), largeFile('a')),
    /kept for a day/
  );
  assert.equal(uploadFailure(lost, largeFile('small.txt', MIB)), '');
  for (const status of [422, 507])
    assert.equal(
      uploadFailure(new ApiError(status, 'x', 'No'), largeFile('film.mp4')),
      ''
    );
});
