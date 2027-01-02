import { runtimeState, snapshot, terminalStates } from "./store.js";
import { requestJson } from "./request.js";
import { byId, redraw, setNotice, setText, text, updateButton } from "./dom.js";
import { rowOf } from "./models.js";
import {
  renderApplication,
  renderCatalogue,
  renderNetwork,
  setManagerHealth,
  showMessage,
  showPlan,
  stateLabel,
} from "./app.js";

let cancelledOperationId = "";
let failedOperation = null;
let failedOperationTasks = [];
// What has been closed stays closed when the page is loaded again.
const FAILURE_KEY = "pandrator-manager.dismissed-failure";
const SPEECH_CHECK_KEY = "pandrator-manager.dismissed-speech-check";
/** @type {Map<string, string>} */
const dismissed = new Map();

function dismissedOperation(key) {
  if (!dismissed.has(key)) {
    let stored = "";
    try {
      stored = window.localStorage.getItem(key) || "";
    } catch {
      // Without storage a panel comes back after a reload.
    }
    dismissed.set(key, stored);
  }
  return dismissed.get(key);
}

function dismiss(key, operationId) {
  dismissed.set(key, operationId);
  try {
    window.localStorage.setItem(key, operationId);
  } catch {
    // It is then closed until the page is loaded again.
  }
}

export async function dismissFailedOperation() {
  dismiss(FAILURE_KEY, failedOperation?.id || "");
  renderOperationFailure();
  // An earlier one may still have to be finished.
  await updateFailureContext();
  renderOperationFailure();
}

/** The sentence spoken at the end of an installation: null without one. */
export function speechCheckOf(operation) {
  const check =
    operation?.state === "succeeded" ? operation.recovery?.speech_check : null;
  return ["spoken", "failed"].includes(check?.status) ? check : null;
}

export function dismissSpeechCheck() {
  byId("speech-check-audio").pause();
  dismiss(SPEECH_CHECK_KEY, snapshot.operations[0]?.id || "");
  renderSpeechCheck();
}

const deviceNames = {
  cuda: "the graphics card",
  vulkan: "the graphics card",
  metal: "the graphics card",
  cpu: "the processor",
};

export function renderSpeechCheck() {
  const operation = snapshot.operations[0];
  const check = speechCheckOf(operation);
  const panel = byId("speech-check");
  const visible = Boolean(
    check && dismissedOperation(SPEECH_CHECK_KEY) !== operation.id,
  );
  panel.classList.toggle("hidden", !visible);
  if (!visible) return;
  const spoken = check.status === "spoken";
  setText(
    byId("speech-check-title"),
    spoken ? "Hear your new voice" : "The new voice could not be tried",
  );
  setText(
    byId("speech-check-text"),
    spoken ? `“${check.text}”` : check.reason || "No reason was given.",
  );
  setText(
    byId("speech-check-detail"),
    spoken
      ? [
          rowOf(check.model)?.name || check.model,
          check.voice ? `voice ${check.voice}` : "",
          `spoken on ${deviceNames[check.device] || check.device} in ${Math.max(1, Math.round(check.seconds || 0))} s, loading the model included`,
        ]
          .filter(Boolean)
          .join(", ")
      : "Everything is installed.",
  );
  setNotice(
    byId("speech-check-device"),
    check.device_changed_from
      ? "Your graphics card cannot be used by audio.cpp, so speech runs on the processor. You can change it under Programs that run the models."
      : "",
  );
  const audio = byId("speech-check-audio");
  audio.classList.toggle("hidden", !spoken);
  if (spoken && audio.getAttribute("src") !== check.audio_url)
    audio.setAttribute("src", check.audio_url);
}

export function focusSpeechCheck() {
  renderSpeechCheck();
  const panel = byId("speech-check");
  if (panel.classList.contains("hidden")) return;
  window.requestAnimationFrame(() => {
    panel.scrollIntoView({ behavior: "smooth", block: "center" });
    panel.focus({ preventScroll: true });
  });
}

let activeComponentsOf = "";

/** What the running operation changes, so that the page does not call it installed. */
export async function updateActiveComponents() {
  const operation = runtimeState.activeOperation;
  if (!operation) {
    activeComponentsOf = "";
    runtimeState.activeComponents = new Set();
    return;
  }
  if (activeComponentsOf === operation.id) return;
  try {
    const { items } = await requestJson(
      `/v1/operations/${encodeURIComponent(operation.id)}/tasks`,
    );
    runtimeState.activeComponents = new Set(
      (items || []).map((item) => item.task?.component_id).filter(Boolean),
    );
    activeComponentsOf = operation.id;
  } catch (error) {
    if (error.code === "authentication_required") throw error;
    // The next reading asks again; until then the page shows what is stored.
  }
}

// What a first installation went on without, and why; empty otherwise.
export function leftOutMessage(operation) {
  return Object.entries(operation.recovery?.left_out || {})
    .map(([id, error]) => {
      const label =
        snapshot.components.find((item) => item.definition?.id === id)
          ?.definition.label || stateLabel(id);
      return `${label} was not installed: ${error?.message || "no reason was given"}`;
    })
    .join(" ");
}

/** A start that failed while the operation itself was kept; null otherwise. */
export function failedStart(operation) {
  const failed = operation?.recovery?.failed_start;
  return failed && typeof failed === "object" ? failed : null;
}

export function failedStartMessage(operation) {
  const failed = failedStart(operation);
  return failed?.explanation || failed?.message || "Pandrator did not start.";
}

export function joinNames(names) {
  return names.length > 1
    ? `${names.slice(0, -1).join(", ")} and ${names.at(-1)}`
    : names[0] || "";
}

/** Whether an installation went on without an engine that failed. */
export function wentOnWithout(operation) {
  return (
    operation?.state === "succeeded" &&
    Object.keys(operation.recovery?.left_out || {}).length > 0
  );
}

export function renderActivity() {
  const events = snapshot.activity
    .filter(
      (event) =>
        event.event_type.startsWith("application.") ||
        event.event_type.startsWith("runtime.action") ||
        ["service.failed", "service.restore_failed"].includes(event.event_type),
    )
    .map((event) => ({
      label: activityLabel(event),
      created_at: event.created_at,
      error: event.payload?.error || event.payload?.reason || "",
    }));
  const operations = snapshot.operations.map((operation) => ({
    label: `${stateLabel(operation.kind)} · ${stateLabel(operation.state)} · ${Math.round(Number(operation.progress || 0) * 100)}%`,
    created_at: operation.created_at,
    error: [
      operation.error_message,
      leftOutMessage(operation),
      failedStart(operation) ? failedStartMessage(operation) : "",
    ]
      .filter(Boolean)
      .join(" "),
  }));
  const combined = [...events, ...operations]
    .sort(
      (first, second) =>
        new Date(second.created_at || 0).getTime() -
        new Date(first.created_at || 0).getTime(),
    )
    .slice(0, 14);
  const root = byId("activity");
  redraw(root, combined, () => {
    for (const item of combined) {
      const row = document.createElement("div");
      row.className = "activity-row";
      const copy = document.createElement("div");
      copy.append(text("div", item.label));
      if (item.error) copy.append(text("div", item.error, "problem"));
      const timestamp = document.createElement("time");
      timestamp.dateTime = item.created_at || "";
      timestamp.textContent = item.created_at
        ? new Date(item.created_at).toLocaleString()
        : "";
      row.append(copy, timestamp);
      root.append(row);
    }
    if (!combined.length)
      root.append(
        text(
          "p",
          "No installations or service actions yet. Choose a setup under Install & launch; progress and completed actions will appear here.",
          "muted",
        ),
      );
  });
}

const operationTitles = {
  install: "Installing",
  update: "Applying the changes",
  repair: "Repairing",
  remove: "Removing",
  uninstall: "Uninstalling Pandrator",
};

const failureTitles = {
  install: "The installation did not finish",
  update: "The changes were not applied",
  repair: "The repair did not finish",
  remove: "The removal did not finish",
  uninstall: "Pandrator was not uninstalled",
};

const cancelledTitles = {
  install: "The installation was cancelled",
  update: "The changes were cancelled",
  repair: "The repair was cancelled",
  remove: "The removal was cancelled",
};

/** Nobody can be asked about the end of a removal: the Manager goes with it. */
/** @param {string} kept Where the projects stay, if they do. */
export function renderRemoval(kept = "") {
  setManagerHealth("connecting", "Pandrator is being removed");
  byId("operation-title").textContent = "Pandrator is being removed";
  byId("operation-detail").textContent =
    "This takes a few minutes, and you can close this page. If Pandrator is still there afterwards, open the Manager again: it says what was in the way.";
  byId("operation-progress").removeAttribute("value");
  setNotice(
    byId("operation-note"),
    `${kept} The file you downloaded to install Pandrator is not removed.`.trim(),
  );
  byId("cancel-operation").classList.add("hidden");
  byId("operation-failure").classList.add("hidden");
  showMessage("");
}

let announcedPhase = "";

/**
 * Read out what is being done when that changes, and not every few seconds how
 * far it is, which stands after a colon or in brackets.
 */
function announce(title, detail) {
  const phase = `${title}. ${detail.split(/[:(]/)[0].trim()}`;
  if (phase === announcedPhase) return;
  announcedPhase = phase;
  setText(byId("operation-announcement"), title ? phase : "");
}

export function renderActiveOperation() {
  const panel = byId("active-operation");
  const operation = runtimeState.activeOperation;
  const running = Boolean(operation && !terminalStates.has(operation.state));
  panel.classList.toggle("hidden", !running);
  if (!running) {
    announce("", "");
    return;
  }
  const cancelling = cancelledOperationId === operation.id;
  const undoing = operation.state === "rolling_back";
  const title = cancelling
    ? "Cancelling"
    : operationTitles[operation.kind] || stateLabel(operation.kind);
  const detail = undoing
    ? "Putting back what was there before."
    : operation.recovery?.detail || stateLabel(operation.state);
  setText(byId("operation-title"), title);
  setText(byId("operation-detail"), detail);
  announce(title, detail);
  byId("operation-progress").value = Number(operation.progress || 0);
  updateButton(byId("cancel-operation"), { disabled: cancelling || undoing });
}

export function focusActiveOperation() {
  renderApplication();
  renderCatalogue();
  renderNetwork();
  renderActiveOperation();
  const panel = byId("active-operation");
  window.requestAnimationFrame(() => {
    panel.scrollIntoView({ behavior: "smooth", block: "center" });
    panel.focus({ preventScroll: true });
  });
}

export function failedTask() {
  return (
    [...failedOperationTasks]
      .reverse()
      .find((task) => task.error && Object.keys(task.error).length) ||
    [...failedOperationTasks]
      .reverse()
      .find(
        (task) =>
          task.task?.kind === "start_application" &&
          task.result &&
          task.result.started === false,
      )
  );
}

/** What the failure panel says about a failed operation. */
export function failureOf(operation) {
  const startFailure = failedStart(operation);
  if (startFailure) {
    return {
      title:
        operation.kind === "install"
          ? "Pandrator was installed but did not start"
          : "Pandrator did not start",
      message: failedStartMessage(operation),
      original: [startFailure.message, leftOutMessage(operation)]
        .filter(Boolean)
        .join("\n"),
      code: startFailure.code || "",
      retry: startFailure.retry !== false,
    };
  }
  if (wentOnWithout(operation)) {
    const leftOut = operation.recovery.left_out;
    const names = Object.keys(leftOut).map(
      (id) =>
        snapshot.components.find((item) => item.definition?.id === id)
          ?.definition.label || stateLabel(id),
    );
    const errors = Object.values(leftOut);
    const reasons = [
      ...new Set(errors.map((error) => error?.explanation || error?.message)),
    ].filter(Boolean);
    return {
      title: `${joinNames(names)} ${names.length === 1 ? "was" : "were"} not installed`,
      message: `Everything else is installed. ${reasons.join(" ")}`.trim(),
      original: errors.map((error) => error?.message).join("\n"),
      code: errors[0]?.code || "",
      retry: true,
    };
  }
  const { explanation, retry } = operation.recovery?.failure || {};
  const titles =
    operation.state === "cancelled" ? cancelledTitles : failureTitles;
  // What is half undone is undone first: the Manager refuses a new attempt.
  const halfUndone = operation.state === "recovery_required";
  const undone = halfUndone ? operation.recovery?.rollback_errors || [] : [];
  return {
    title:
      titles[operation.kind] || `${stateLabel(operation.kind)} did not finish`,
    message:
      explanation ||
      operation.error_message ||
      "The Manager stopped safely, but no error message was recorded.",
    original: [
      operation.error_message,
      ...undone.map((item) => item.error?.message),
    ]
      .filter(Boolean)
      .join("\n"),
    code: operation.error_code || "",
    retry: Boolean(retry) && !halfUndone,
    left: undone.map((item) => item.explanation).filter(Boolean),
    finishUndo:
      halfUndone &&
      (operation.recovery?.actions || []).includes("finish_undo"),
  };
}

export function renderOperationFailure() {
  const panel = byId("operation-failure");
  if (
    !failedOperation ||
    failedOperation.id === dismissedOperation(FAILURE_KEY)
  ) {
    panel.classList.add("hidden");
    return;
  }
  const task = failedTask();
  const failure = failureOf(failedOperation);
  setText(byId("failure-title"), failure.title);
  setText(byId("failure-message"), failure.message);
  setText(byId("failure-original"), failure.original || "none recorded");
  const left = failure.left || [];
  byId("failure-left").classList.toggle("hidden", !left.length);
  byId("failure-left-list").replaceChildren(
    ...left.map((sentence) => text("li", sentence)),
  );
  for (const [id, offered] of [
    ["retry-failed", failure.retry],
    ["finish-undo", failure.finishUndo],
  ]) {
    byId(id).classList.toggle("hidden", !offered);
    updateButton(byId(id), {
      disabled: Boolean(runtimeState.activeOperation),
    });
  }
  setText(byId("failure-code"), failure.code || task?.error?.code || "unknown");
  setText(byId("failure-operation-id"), failedOperation.id);
  setText(
    byId("failure-task"),
    task
      ? `${task.task?.label || stateLabel(task.task?.id)} (${task.task?.id})`
      : "No failed task was retained",
  );
  panel.classList.remove("hidden");
}

export async function updateFailureContext() {
  const latest = snapshot.operations[0];
  const needsReading =
    latest &&
    dismissedOperation(FAILURE_KEY) !== latest.id &&
    (["failed", "recovery_required"].includes(latest.state) ||
      (latest.state === "cancelled" && latest.recovery?.failure?.retry) ||
      wentOnWithout(latest) ||
      Boolean(failedStart(latest)));
  // What is half undone waits for a person, whatever has worked since.
  const selected =
    (needsReading && latest) ||
    snapshot.operations.find((operation) => failureOf(operation).finishUndo) ||
    null;
  if (!selected) {
    failedOperation = null;
    failedOperationTasks = [];
    return;
  }
  if (failedOperation?.id === selected.id && failedOperationTasks.length) {
    failedOperation = selected;
    return;
  }
  failedOperation = selected;
  failedOperationTasks = [];
  try {
    const payload = await requestJson(
      `/v1/operations/${encodeURIComponent(selected.id)}/tasks`,
    );
    failedOperationTasks = payload.items || [];
  } catch (error) {
    if (error.code === "authentication_required") throw error;
    // The operation-level error is still useful if task detail is unavailable.
  }
}

export async function retryFailedOperation() {
  if (!failedOperation) return;
  try {
    const plan = await requestJson(
      `/v1/operations/${encodeURIComponent(failedOperation.id)}/retry`,
      { method: "POST", body: "{}" },
    );
    showPlan(plan, "Try again");
  } catch (error) {
    showMessage(error.message, true);
  }
}

/** Put back the rest of what was there before, which did not work at first. */
export async function finishUndoing() {
  if (!failedOperation) return;
  try {
    runtimeState.activeOperation = await requestJson(
      `/v1/operations/${encodeURIComponent(failedOperation.id)}/finish-undo`,
      { method: "POST", body: "{}" },
    );
    renderOperationFailure();
    focusActiveOperation();
  } catch (error) {
    showMessage(error.message, true);
  }
}

export function issueSummary() {
  if (!failedOperation) return "";
  const task = failedTask();
  const failure = failureOf(failedOperation);
  return [
    `Pandrator Manager ${snapshot.status?.manager_version || "unknown"}`,
    `Operation: ${failedOperation.id}`,
    `Kind/state: ${failedOperation.kind} / ${failedOperation.state}`,
    `Task: ${task?.task?.id || "unknown"}`,
    `Error: ${failure.code || task?.error?.code || "unknown"}`,
    failure.original || task?.error?.message || "",
  ]
    .filter(Boolean)
    .join("\n");
}

export function activityLabel(event) {
  const action = event.payload?.action;
  const service = event.service_id || event.payload?.service_id;
  const labels = {
    "application.action_requested": `${stateLabel(action)} Pandrator requested`,
    "application.started": "Pandrator started",
    "application.stopped": "Pandrator stopped",
    "application.restarted": "Pandrator restarted",
    "application.launch_ready": "Pandrator browser sign-in prepared",
    "application.network_updated": "Pandrator network access updated",
    "application.action_failed": `${stateLabel(action)} Pandrator failed`,
    "runtime.action_requested": `${stateLabel(action)} ${service || "service"} requested`,
    "runtime.action_completed": `${stateLabel(action)} ${service || "service"} completed`,
    "runtime.action_failed": `${stateLabel(action)} ${service || "service"} failed`,
    "service.failed": `${service || "A service"} stopped and could not be started again`,
    "service.restore_failed": `${service || "A service"} did not start with the Manager`,
  };
  return labels[event.event_type] || stateLabel(event.event_type);
}

export function focusOperationFailure() {
  renderOperationFailure();
  const panel = byId("operation-failure");
  if (panel.classList.contains("hidden")) return;
  window.requestAnimationFrame(() => {
    panel.scrollIntoView({ behavior: "smooth", block: "center" });
    panel.focus({ preventScroll: true });
  });
}

export async function cancelOperation() {
  if (!runtimeState.activeOperation) return;
  const id = runtimeState.activeOperation.id;
  cancelledOperationId = id;
  renderActiveOperation();
  try {
    await requestJson(
      `/v1/operations/${encodeURIComponent(runtimeState.activeOperation.id)}/cancel`,
      {
        method: "POST",
        body: JSON.stringify({}),
      },
    );
  } catch (error) {
    if (cancelledOperationId === id) cancelledOperationId = "";
    renderActiveOperation();
    showMessage(error.message, true);
  }
}
