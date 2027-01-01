export const UNREACHABLE = "manager_unreachable";

let csrf = "";
let sessionExpiredHandler = () => {};
/** @type {() => Promise<boolean>} */
let resumeSession = async () => false;

export function setCsrf(value) {
  csrf = String(value || "");
}

export function hasCsrf() {
  return Boolean(csrf);
}

export function setSessionExpiredHandler(handler) {
  sessionExpiredHandler = handler;
}

let changeListener = () => {};

/** Called when the page asks for something to be changed. */
export function setChangeListener(listener) {
  changeListener = listener;
}

/** How to take up the browser's session again: true when it is still there. */
export function setSessionResumer(resume) {
  resumeSession = resume;
}

export function idempotencyKey() {
  if (typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  const value = crypto.getRandomValues(new Uint8Array(16));
  value[6] = (value[6] & 0x0f) | 0x40;
  value[8] = (value[8] & 0x3f) | 0x80;
  const hex = Array.from(value, (item) =>
    item.toString(16).padStart(2, "0"),
  ).join("");
  return [
    hex.slice(0, 8),
    hex.slice(8, 12),
    hex.slice(12, 16),
    hex.slice(16, 20),
    hex.slice(20),
  ].join("-");
}

export function unreachable(cause) {
  const error = /** @type {any} */ (
    new Error("The Manager is not answering.", { cause })
  );
  error.code = UNREACHABLE;
  return error;
}

export async function send(path, options) {
  try {
    return await fetch(path, options);
  } catch (cause) {
    throw unreachable(cause);
  }
}

async function attempt(path, options) {
  const response = await send(path, options);
  if (response.status === 304)
    return { response, payload: {}, envelope: {}, expired: false };
  const payload = await response.json().catch((cause) => {
    if (cause instanceof SyntaxError && !response.ok) return {};
    throw unreachable(cause);
  });
  const envelope = payload.error || {};
  return {
    response,
    payload,
    envelope,
    expired:
      response.status === 401 && envelope.code === "authentication_required",
  };
}

/**
 * `onResponse` sees the headers. A request with `If-None-Match` resolves to
 * null when nothing has changed.
 */
export async function requestJson(path, options = {}) {
  const method = String(options.method || "GET").toUpperCase();
  const headers = new Headers(options.headers || {});
  const changes = !["GET", "HEAD"].includes(method);
  if (changes) {
    if (!csrf && !(await resumeSession())) {
      throw new Error("Open a fresh recovery link before making changes.");
    }
    headers.set("X-CSRF-Token", csrf);
    if (!headers.has("Idempotency-Key")) {
      headers.set("Idempotency-Key", idempotencyKey());
    }
    headers.set("Content-Type", "application/json");
    changeListener();
  }
  let answer = await attempt(path, { ...options, method, headers });
  if (answer.expired && changes) {
    // Another tab has renewed the session. The key makes sure it happens once.
    // Another request of this page may have done so already.
    const refused = headers.get("X-CSRF-Token");
    if (csrf === refused) await resumeSession().catch(() => false);
    if (csrf && csrf !== refused) {
      headers.set("X-CSRF-Token", csrf);
      answer = await attempt(path, { ...options, method, headers });
    }
  }
  const { response, payload, envelope, expired } = answer;
  if (response.status === 304 && headers.has("If-None-Match")) return null;
  options.onResponse?.(response);
  if (!response.ok) {
    if (expired) {
      csrf = "";
      sessionExpiredHandler();
    }
    const error = /** @type {any} */ (
      new Error(
        envelope.message ||
          (expired
            ? "This browser authorization expired or was revoked. Open Pandrator Manager again from Pandrator, the tray icon, or the launcher."
            : `Manager returned HTTP ${response.status}.`),
      )
    );
    error.code = envelope.code || "";
    error.details = envelope.details || {};
    throw error;
  }
  return payload;
}
