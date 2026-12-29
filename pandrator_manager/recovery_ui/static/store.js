import { requestJson } from "./request.js";

/** @type {any} */
export const snapshot = {
  status: null,
  application: null,
  network: null,
  components: [],
  services: [],
  operations: [],
  activity: [],
  releases: { items: [], current: {} },
  computer: null,
  measurements: null,
  autostart: null,
};

/** @type {any} */
export const runtimeState = {
  activeOperation: null,
  activeComponents: new Set(),
  setupGoal: "",
  updates: null,
  updatesAskedAt: 0,
};

export const terminalStates = new Set([
  "succeeded",
  "failed",
  "cancelled",
  "recovery_required",
]);

export const SOURCES = {
  status: ["/v1/status", (answer) => answer],
  application: ["/v1/application", (answer) => answer],
  network: ["/v1/network", (answer) => answer],
  components: ["/v1/components", (answer) => answer.items || []],
  services: ["/v1/services", (answer) => answer.items || []],
  operations: ["/v1/operations", (answer) => answer.items || []],
  activity: ["/v1/activity?limit=80", (answer) => answer.items || []],
  releases: ["/v1/releases", (answer) => answer],
};

/** After this a part of the page keeps what it showed before. */
export const READ_TIMEOUT_MS = 30_000;

let refreshTimer = null;
let pollingStopped = false;

export function replaceSnapshot(next) {
  Object.assign(snapshot, next);
}

export function stopPolling() {
  pollingStopped = true;
  if (refreshTimer !== null) window.clearTimeout(refreshTimer);
  refreshTimer = null;
}

export function resumePolling() {
  pollingStopped = false;
}

export function isPollingStopped() {
  return pollingStopped;
}

export function schedulePoll(callback) {
  if (pollingStopped) return;
  refreshTimer = window.setTimeout(callback, 2500);
}

export async function readSnapshot() {
  const names = Object.keys(SOURCES);
  const read = (path) =>
    requestJson(path, { signal: AbortSignal.timeout(READ_TIMEOUT_MS) });
  const [computer, autostart, ...rawAnswers] = await Promise.all([
    read("/v1/computer").catch(() => null),
    read("/v1/autostart").catch(() => null),
    ...names.map((name) =>
      read(SOURCES[name][0]).then(
        (answer) => ({ value: SOURCES[name][1](answer) }),
        (error) => ({ error }),
      ),
    ),
  ]);
  /** @type {Array<{value?: any, error?: any}>} */
  const answers = rawAnswers;
  const failed = answers.map((answer) => answer.error).filter(Boolean);
  const expired = failed.find(
    (error) => error.code === "authentication_required",
  );
  if (expired) throw expired;
  const needed = snapshot.status ? ["status", "operations"] : names;
  for (const name of needed) {
    const { error } = answers[names.indexOf(name)];
    if (error) throw error;
  }
  const next = { ...snapshot };
  names.forEach((name, index) => {
    if (!answers[index].error) next[name] = answers[index].value;
  });
  if (computer) {
    next.computer = computer.computer || null;
    next.measurements = computer.measurements || null;
  }
  if (autostart) next.autostart = autostart;
  return { next, problem: failed[0]?.message || "" };
}
