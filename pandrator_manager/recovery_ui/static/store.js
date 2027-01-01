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

/** @type {Record<string, [string, (answer: any) => any]>} */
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

/** While something is under way, and while nothing is. */
export const BUSY_POLL_MS = 2_500;
export const IDLE_POLL_MS = 15_000;

/** The component list is large: kept until the Manager says it changed. */
let knownComponents = { tag: "", items: /** @type {any[]} */ ([]) };

async function readComponents() {
  let tag = "";
  const answer = await requestJson(SOURCES.components[0], {
    signal: AbortSignal.timeout(READ_TIMEOUT_MS),
    headers: knownComponents.tag
      ? { "If-None-Match": knownComponents.tag }
      : {},
    onResponse: (response) => {
      tag = response.headers.get("ETag") || "";
    },
  });
  if (answer === null) return knownComponents.items;
  const items = SOURCES.components[1](answer);
  knownComponents = { tag, items };
  return items;
}

export function replaceSnapshot(next) {
  Object.assign(snapshot, next);
}

export function stopPolling() {
  pollingStopped = true;
  pausePolling();
}

export function resumePolling() {
  pollingStopped = false;
}

export function isPollingStopped() {
  return pollingStopped;
}

export function pausePolling() {
  if (refreshTimer !== null) window.clearTimeout(refreshTimer);
  refreshTimer = null;
}

export function schedulePoll(callback, delay = BUSY_POLL_MS) {
  pausePolling();
  if (pollingStopped) return;
  refreshTimer = window.setTimeout(callback, delay);
}

/** Brings the next look forward, if one is waiting. */
export function hurryPoll(callback) {
  if (refreshTimer !== null) schedulePoll(callback);
}

export async function readSnapshot() {
  const names = Object.keys(SOURCES);
  const read = (path) =>
    requestJson(path, { signal: AbortSignal.timeout(READ_TIMEOUT_MS) });
  const [computer, autostart, ...rawAnswers] = await Promise.all([
    read("/v1/computer").catch(() => null),
    read("/v1/autostart").catch(() => null),
    ...names.map((name) =>
      (name === "components"
        ? readComponents()
        : read(SOURCES[name][0]).then(SOURCES[name][1])
      ).then(
        (value) => ({ value }),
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
