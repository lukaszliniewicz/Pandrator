import type { components, paths } from './api.generated';
import {
  activeProjectLink,
  projectLinkApiPath,
  projectLinkHeaders,
  projectLinkUrl
} from './project-link-context';

type ApiPath = keyof paths;
type HttpMethod = 'get' | 'put' | 'post' | 'delete' | 'patch';
type ApiMethod<P extends ApiPath> = {
  [M in HttpMethod]: paths[P][M] extends never | undefined ? never : M;
}[HttpMethod];
type ApiOperation<P extends ApiPath, M extends ApiMethod<P>> = NonNullable<
  paths[P][M]
>;
type OperationParameters<
  P extends ApiPath,
  M extends ApiMethod<P>,
  K extends 'path' | 'query' | 'header'
> =
  ApiOperation<P, M> extends { parameters: infer Parameters }
    ? K extends keyof Parameters
      ? Parameters[K]
      : never
    : never;
type OperationBody<P extends ApiPath, M extends ApiMethod<P>> =
  ApiOperation<P, M> extends {
    requestBody: { content: { 'application/json': infer Body } };
  }
    ? Body
    : never;
type RequestBody<P extends ApiPath, M extends ApiMethod<P>> = [
  OperationBody<P, M>
] extends [never]
  ? Record<string, unknown>
  : OperationBody<P, M>;

export type ApiSchema<Name extends keyof components['schemas']> =
  components['schemas'][Name];

export type TypedApiOptions<P extends ApiPath, M extends ApiMethod<P>> = Omit<
  RequestInit,
  'method' | 'body' | 'headers'
> & {
  path?: OperationParameters<P, M, 'path'>;
  query?: OperationParameters<P, M, 'query'> | URLSearchParams;
  headers?: HeadersInit;
  body?: RequestBody<P, M> | FormData | Blob | ArrayBuffer;
};

export type ServerState = 'ready' | 'starting' | 'away';

/** Whether Pandrator answers, asked without anything that could start work. */
export async function askServer(): Promise<{
  state: ServerState;
  version: string;
}> {
  try {
    const response = await fetch(projectLinkUrl('/api/v1/health'), {
      cache: 'no-store',
      signal: AbortSignal.timeout(5_000)
    });
    if (!response.ok) return { state: 'away', version: '' };
    const health = (await response.json()) as {
      ready?: boolean;
      version?: string;
    };
    return {
      state: health.ready === false ? 'starting' : 'ready',
      version: health.version ?? ''
    };
  } catch {
    return { state: 'away', version: '' };
  }
}

let csrfToken = '';

export class ApiError extends Error {
  status: number;
  code: string;
  details: unknown;
  requestId: string;

  constructor(
    status: number,
    code: string,
    message: string,
    details?: unknown,
    requestId = ''
  ) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
    this.details = details;
    this.requestId = requestId;
  }
}

/** The attempts whose answer has not arrived, by their key. */
const openAttempts = new Map<string, ApiMutationAttempt>();

/**
 * One user-confirmed mutation. While nobody knows whether the server has it,
 * the same request carries the same key, so it is done once. Once the server
 * has answered, the same button asks for the work again, under a new key.
 */
export class ApiMutationAttempt {
  private signature = '';
  private key = '';

  headersFor(target: string, body: unknown): Record<string, string> {
    const signature = JSON.stringify([target, body]);
    if (signature !== this.signature) {
      this.answered();
      this.signature = signature;
      this.key = createId();
      openAttempts.set(this.key, this);
    }
    return { 'Idempotency-Key': this.key };
  }

  answered() {
    openAttempts.delete(this.key);
    this.signature = '';
  }
}

/**
 * Whether the server has decided about a request that failed. After a lost
 * connection, a fault in the server or while it still works on the first copy
 * nobody knows.
 */
export function wasAnswered(error: unknown): boolean {
  return (
    error instanceof ApiError &&
    error.status >= 400 &&
    error.status < 500 &&
    error.code !== 'idempotency_in_progress'
  );
}

async function endingAttempt<T>(
  init: RequestInit,
  send: () => Promise<T>
): Promise<T> {
  const key = new Headers(init.headers).get('Idempotency-Key') ?? '';
  try {
    const result = await send();
    openAttempts.get(key)?.answered();
    return result;
  } catch (caught) {
    if (wasAnswered(caught)) openAttempts.get(key)?.answered();
    throw caught;
  }
}

export function setCsrfToken(value: string | null | undefined) {
  csrfToken = value ?? '';
}

type CsrfRenewal = {
  /** Names the signed-in account, or is empty when nobody is signed in. */
  account: () => string;
  /** Ask the server who is signed in now and adopt the answer. */
  renew: () => Promise<void>;
};
let csrfRenewal: CsrfRenewal | undefined;

/** Let the holder of the browser identity renew a token that was replaced. */
export function renewCsrfTokenWith(renewal: CsrfRenewal) {
  csrfRenewal = renewal;
}

/**
 * Another sign-in in this browser replaces the CSRF token that the open tabs
 * share, and the server then refuses a write before it does any work. Take the
 * new token and repeat the write once, with the same idempotency key, but only
 * for the account that asked for it.
 */
async function withCurrentCsrfToken<T>(send: () => Promise<T>): Promise<T> {
  const account = csrfRenewal?.account();
  try {
    return await send();
  } catch (caught) {
    if (
      !csrfRenewal ||
      !account ||
      activeProjectLink() ||
      !(caught instanceof ApiError) ||
      caught.status !== 403 ||
      caught.code !== 'csrf_failed'
    )
      throw caught;
    try {
      await csrfRenewal.renew();
    } catch {
      throw caught;
    }
    const current = csrfRenewal.account();
    if (current === account) return send();
    throw new ApiError(
      caught.status,
      caught.code,
      current
        ? 'Somebody else has signed in to Pandrator in this browser, so this change was not saved.'
        : 'You are signed out of Pandrator, so this change was not saved. Sign in again.',
      caught.details,
      caught.requestId
    );
  }
}

/**
 * A random UUID. Browsers offer crypto.randomUUID only over HTTPS and on
 * localhost, and Pandrator is also opened over plain HTTP on a home network.
 */
export function createId(): string {
  if (typeof globalThis.crypto?.randomUUID === 'function') {
    return globalThis.crypto.randomUUID();
  }
  const bytes = globalThis.crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  return Array.from(bytes, (value) => value.toString(16).padStart(2, '0'))
    .join('')
    .replace(/^(.{8})(.{4})(.{4})(.{4})(.{12})$/, '$1-$2-$3-$4-$5');
}

function interpolatePath(
  template: string,
  parameters?: Record<string, unknown>
) {
  if (!parameters) return template;
  return template.replace(/\{([^}]+)\}/g, (_match, key: string) => {
    const value = parameters[key];
    if (value === undefined || value === null) {
      throw new Error(`Missing API path parameter: ${key}`);
    }
    return encodeURIComponent(String(value));
  });
}

function appendQuery(
  path: string,
  query?: Record<string, unknown> | URLSearchParams
) {
  if (!query) return path;
  const values =
    query instanceof URLSearchParams ? query : new URLSearchParams();
  if (!(query instanceof URLSearchParams)) {
    for (const [key, value] of Object.entries(query)) {
      if (value === undefined || value === null) continue;
      if (Array.isArray(value)) {
        for (const item of value) values.append(key, String(item));
      } else {
        values.set(key, String(value));
      }
    }
  }
  const suffix = values.toString();
  return suffix ? `${path}?${suffix}` : path;
}

function serializeBody(body: unknown, headers: Headers) {
  if (body === undefined || body === null) return undefined;
  if (
    body instanceof FormData ||
    body instanceof Blob ||
    body instanceof ArrayBuffer ||
    typeof body === 'string'
  ) {
    return body;
  }
  if (!headers.has('Content-Type'))
    headers.set('Content-Type', 'application/json');
  return JSON.stringify(body);
}

const XHR_NETWORK_ERROR_MESSAGE =
  'The upload was interrupted. Check your connection and the free disk space, then try again.';

// A server that has just started answers every API request with 503
// `starting` while it gets ready (an upgrade can take minutes). Its own page
// shows the progress and opens the app when it is ready, and after an
// upgrade only a reload loads the new app, so a page that opens then reloads
// into that page. A page that was open before may hold something typed: it
// stays, waits and offers the reload if the version has changed.
const STARTING_RELOAD_INTERVAL_MS = 30_000;
let startingReloadAt = Number.NEGATIVE_INFINITY;

let pageStays: (() => boolean) | undefined;

export function keepPageWhileStarting(stays: () => boolean) {
  pageStays = stays;
}

function reloadIntoStartupPage() {
  if (typeof window === 'undefined' || pageStays?.()) return;
  const now = Date.now();
  if (now - startingReloadAt < STARTING_RELOAD_INTERVAL_MS) return;
  startingReloadAt = now;
  window.location.reload();
}

function errorFromPayload(status: number, payload: unknown, requestId = '') {
  const error = errorFields(payload);
  if (status === 503 && error.code === 'starting') reloadIntoStartupPage();
  return new ApiError(
    status,
    String(error.code ?? 'request_failed'),
    String(error.message ?? `Request failed (${status})`),
    error.details,
    String(error.request_id ?? requestId)
  );
}

function errorFields(payload: unknown): {
  code?: unknown;
  message?: unknown;
  details?: unknown;
  request_id?: unknown;
} {
  const envelope =
    payload && typeof payload === 'object'
      ? (payload as { error?: unknown }).error
      : undefined;
  return envelope && typeof envelope === 'object'
    ? (envelope as {
        code?: unknown;
        message?: unknown;
        details?: unknown;
        request_id?: unknown;
      })
    : {};
}

async function errorFromResponse(response: Response) {
  const payload: unknown = await response.json().catch(() => undefined);
  return errorFromPayload(
    response.status,
    payload,
    response.headers.get('X-Request-ID') ?? ''
  );
}

function authorizeRequest(headers: Headers, isMutation: boolean) {
  if (csrfToken && isMutation) headers.set('X-CSRF-Token', csrfToken);
  projectLinkHeaders(headers, isMutation);
}

export function apiResponse(path: string, init: RequestInit = {}) {
  return endingAttempt(init, () => sendRequest(path, init));
}

async function sendRequest(path: string, init: RequestInit) {
  const headers = new Headers(init.headers);
  const method = String(init.method ?? 'GET').toUpperCase();
  const isMutation = !['GET', 'HEAD', 'OPTIONS'].includes(method);
  if (isMutation && !headers.has('Idempotency-Key')) {
    headers.set('Idempotency-Key', createId());
  }
  const body = serializeBody(init.body, headers);
  const url = projectLinkApiPath(
    path.startsWith('/api/v1') ? path : `/api/v1${path}`
  );
  const request = {
    ...init,
    method,
    body,
    headers,
    credentials: init.credentials ?? 'same-origin'
  };
  return withCurrentCsrfToken(async () => {
    authorizeRequest(headers, isMutation);
    let response: Response;
    try {
      response = await fetch(url, request);
    } catch (caught) {
      // Chromium can interrupt localhost reads during a network change. Retry
      // one safe read; writes and deliberate cancellation must remain explicit.
      if (
        !['GET', 'HEAD'].includes(method) ||
        !(caught instanceof TypeError) ||
        init.signal?.aborted
      )
        throw caught;
      await new Promise((resolve) => setTimeout(resolve, 250));
      init.signal?.throwIfAborted();
      response = await fetch(url, request);
    }
    if (!response.ok) throw await errorFromResponse(response);
    return response;
  });
}

export async function apiJson<T>(
  path: string,
  init: RequestInit = {}
): Promise<T> {
  return endingAttempt(init, async () => {
    const response = await sendRequest(path, init);
    if (response.status === 204) return undefined as T;
    return (await response.json()) as T;
  });
}

export type UploadProgressCallback = (fraction: number) => void;
export type UploadTransferCompleteCallback = () => void;

/**
 * Send a JSON-response request with a browser-visible upload progress stream.
 *
 * XHR is used here because fetch does not expose request-body transfer events
 * in the browsers supported by the application. The request keeps the same
 * mutation headers and credential defaults as apiResponse, and deliberately
 * leaves the XHR timeout at its browser default (zero / no timeout).
 */
export function apiJsonUpload<T>(
  path: string,
  init: RequestInit = {},
  onProgress?: UploadProgressCallback,
  onTransferComplete?: UploadTransferCompleteCallback
): Promise<T> {
  const headers = new Headers(init.headers);
  const method = String(init.method ?? 'GET').toUpperCase();
  const isMutation = !['GET', 'HEAD', 'OPTIONS'].includes(method);
  if (isMutation && !headers.has('Idempotency-Key')) {
    headers.set('Idempotency-Key', createId());
  }
  const body = serializeBody(init.body, headers);
  const url = projectLinkApiPath(
    path.startsWith('/api/v1') ? path : `/api/v1${path}`
  );

  const send = () =>
    new Promise<T>((resolve, reject) => {
      authorizeRequest(headers, isMutation);
      const xhr = new XMLHttpRequest();
      const credentials = init.credentials ?? 'same-origin';
      let transferComplete = false;
      const markTransferComplete = () => {
        if (transferComplete) return;
        transferComplete = true;
        onProgress?.(1);
        onTransferComplete?.();
      };
      const rejectNetworkError = () =>
        reject(new ApiError(0, 'network_error', XHR_NETWORK_ERROR_MESSAGE));

      xhr.open(method, url, true);
      xhr.withCredentials = credentials === 'include';
      headers.forEach((value, key) => xhr.setRequestHeader(key, value));
      xhr.upload.addEventListener('progress', (event) => {
        if (!event.lengthComputable || event.total <= 0) return;
        onProgress?.(Math.max(0, Math.min(1, event.loaded / event.total)));
      });
      xhr.upload.addEventListener('load', markTransferComplete);
      xhr.addEventListener('load', () => {
        if (xhr.status < 200 || xhr.status >= 300) {
          let payload: unknown;
          try {
            payload = xhr.responseText
              ? JSON.parse(xhr.responseText)
              : undefined;
          } catch {
            payload = undefined;
          }
          reject(
            errorFromPayload(
              xhr.status,
              payload,
              xhr.getResponseHeader('X-Request-ID') ?? ''
            )
          );
          return;
        }
        if (xhr.status === 204) {
          resolve(undefined as T);
          return;
        }
        try {
          resolve(JSON.parse(xhr.responseText) as T);
        } catch (caught) {
          reject(caught);
        }
      });
      xhr.addEventListener('error', rejectNetworkError);
      xhr.addEventListener('abort', rejectNetworkError);
      xhr.send(body as XMLHttpRequestBodyInit | null);
    });
  return endingAttempt(init, () => withCurrentCsrfToken(send));
}

export async function typedApiJson<
  P extends ApiPath,
  M extends ApiMethod<P>,
  Response
>(
  path: P,
  method: M,
  options: TypedApiOptions<P, M> = {} as TypedApiOptions<P, M>
): Promise<Response> {
  const { path: pathParameters, query, headers, body, ...init } = options;
  const resolvedPath = appendQuery(
    interpolatePath(
      path,
      pathParameters as Record<string, unknown> | undefined
    ),
    query as Record<string, unknown> | URLSearchParams | undefined
  );
  return apiJson<Response>(resolvedPath, {
    ...init,
    method: method.toUpperCase(),
    headers,
    body: body as BodyInit | null | undefined
  });
}

export async function exchangeBootstrapToken(token: string) {
  const result = await typedApiJson<
    '/api/v1/auth/bootstrap',
    'post',
    { authenticated: boolean; csrf_token: string }
  >('/api/v1/auth/bootstrap', 'post', { body: { token } });
  setCsrfToken(result.csrf_token);
  return result;
}

export async function uploadManagedFile(
  file: File,
  sessionId?: string,
  onProgress?: (fraction: number) => void,
  workspaceId?: string,
  options: { attachToSession?: boolean } = {}
) {
  if (file.size <= 32 * 1024 * 1024) {
    const form = new FormData();
    if (sessionId) form.set('session_id', sessionId);
    if (workspaceId) form.set('workspace_id', workspaceId);
    if (options.attachToSession === false)
      form.set('attach_to_session', 'false');
    form.set('file', file);
    const result = await typedApiJson<
      '/api/v1/uploads',
      'post',
      Record<string, unknown>
    >('/api/v1/uploads', 'post', {
      body: form,
      query: new URLSearchParams({
        ...(sessionId ? { session_id: sessionId } : {}),
        ...(workspaceId ? { workspace_id: workspaceId } : {})
      })
    });
    onProgress?.(1);
    return result;
  }
  const upload = await typedApiJson<
    '/api/v1/uploads/init',
    'post',
    { id: string; chunk_size: number; chunk_count: number }
  >('/api/v1/uploads/init', 'post', {
    body: {
      filename: file.name,
      size_bytes: file.size,
      mime_type: file.type || null,
      session_id: sessionId || null,
      ...(workspaceId ? { workspace_id: workspaceId } : {}),
      ...(options.attachToSession === false
        ? { attach_to_session: false }
        : {}),
      sha256: null,
      chunk_size: 8 * 1024 * 1024
    }
  });
  for (let index = 0; index < upload.chunk_count; index += 1) {
    const start = index * upload.chunk_size;
    const body = file.slice(
      start,
      Math.min(file.size, start + upload.chunk_size)
    );
    await typedApiJson<
      '/api/v1/uploads/{uploadId}/chunks/{index}',
      'put',
      Record<string, unknown>
    >('/api/v1/uploads/{uploadId}/chunks/{index}', 'put', {
      path: { uploadId: upload.id, index },
      headers: { 'Content-Type': 'application/octet-stream' },
      body
    });
    onProgress?.((index + 1) / upload.chunk_count);
  }
  return typedApiJson<
    '/api/v1/uploads/{uploadId}/complete',
    'post',
    Record<string, unknown>
  >('/api/v1/uploads/{uploadId}/complete', 'post', {
    path: { uploadId: upload.id }
  });
}
