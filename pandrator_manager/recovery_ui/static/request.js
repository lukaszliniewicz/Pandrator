export const UNREACHABLE = "manager_unreachable";

let csrf = "";
let sessionExpiredHandler = () => {};

export function setCsrf(value) {
  csrf = String(value || "");
}

export function hasCsrf() {
  return Boolean(csrf);
}

export function setSessionExpiredHandler(handler) {
  sessionExpiredHandler = handler;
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
  const error = /** @type {any} */ (new Error("The Manager is not answering.", { cause }));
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

export async function requestJson(path, options = {}) {
  const method = String(options.method || "GET").toUpperCase();
  const headers = new Headers(options.headers || {});
  if (!["GET", "HEAD"].includes(method)) {
    if (!csrf) {
      throw new Error("Open a fresh recovery link before making changes.");
    }
    headers.set("X-CSRF-Token", csrf);
    if (!headers.has("Idempotency-Key")) {
      headers.set("Idempotency-Key", idempotencyKey());
    }
    headers.set("Content-Type", "application/json");
  }
  const response = await send(path, { ...options, method, headers });
  const payload = await response.json().catch((cause) => {
    if (cause instanceof SyntaxError && !response.ok) return {};
    throw unreachable(cause);
  });
  if (!response.ok) {
    const envelope = payload.error || {};
    const authenticationExpired =
      response.status === 401 && envelope.code === "authentication_required";
    if (authenticationExpired) {
      csrf = "";
      sessionExpiredHandler();
    }
    const error = /** @type {any} */ (
      new Error(
        envelope.message ||
          (authenticationExpired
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
