import { runtimeState, snapshot, terminalStates } from "./store.js";
import { requestJson } from "./request.js";
import {
  byId,
  clear,
  renderApplication,
  renderCatalogue,
  renderNetwork,
  setManagerHealth,
  showMessage,
  showPlan,
  stateLabel,
  text,
} from "./app.js";

let cancelledOperationId = "";
let failedOperation = null;
let failedOperationTasks = [];
let dismissedFailureOperationId = "";

export function dismissFailedOperation() {
  dismissedFailureOperationId = failedOperation?.id || "";
  renderOperationFailure();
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
  const root = byId("activity");
  clear(root);
  const events = snapshot.activity
    .filter(
      (event) =>
        event.event_type.startsWith("application.") ||
        event.event_type.startsWith("runtime.action"),
    )
    .map((event) => ({
      label: activityLabel(event),
      created_at: event.created_at,
      error: event.payload?.error || "",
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
  if (!combined.length) {
    root.append(
      text(
        "p",
        "No installations or service actions yet. Choose a setup under Install & launch; progress and completed actions will appear here.",
        "muted",
      ),
    );
  }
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
export function renderRemoval() {
  setManagerHealth("connecting", "Pandrator is being removed");
  byId("operation-title").textContent = "Pandrator is being removed";
  byId("operation-detail").textContent =
    "This takes a few minutes, and you can close this page. If Pandrator is still there afterwards, open the Manager again: it says what was in the way.";
  byId("operation-progress").removeAttribute("value");
  byId("operation-note").classList.add("hidden");
  byId("cancel-operation").classList.add("hidden");
  byId("operation-failure").classList.add("hidden");
  showMessage("");
}

export function renderActiveOperation() {
  const panel = byId("active-operation");
  if (!runtimeState.activeOperation || terminalStates.has(runtimeState.activeOperation.state)) {
    panel.classList.add("hidden");
    document.body.classList.remove("operation-running");
    return;
  }
  panel.classList.remove("hidden");
  document.body.classList.add("operation-running");
  const cancelling = cancelledOperationId === runtimeState.activeOperation.id;
  const undoing = runtimeState.activeOperation.state === "rolling_back";
  byId("operation-title").textContent = cancelling
    ? "Cancelling"
    : operationTitles[runtimeState.activeOperation.kind] || stateLabel(runtimeState.activeOperation.kind);
  byId("operation-detail").textContent = undoing
    ? "Putting back what was there before."
    : runtimeState.activeOperation.recovery?.detail || stateLabel(runtimeState.activeOperation.state);
  byId("operation-progress").value = Number(runtimeState.activeOperation.progress || 0);
  byId("cancel-operation").disabled = cancelling || undoing;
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
  return {
    title:
      titles[operation.kind] || `${stateLabel(operation.kind)} did not finish`,
    message:
      explanation ||
      operation.error_message ||
      "The Manager stopped safely, but no error message was recorded.",
    original: operation.error_message || "",
    code: operation.error_code || "",
    retry: Boolean(retry),
  };
}

export function renderOperationFailure() {
  const panel = byId("operation-failure");
  if (!failedOperation || failedOperation.id === dismissedFailureOperationId) {
    panel.classList.add("hidden");
    return;
  }
  const task = failedTask();
  const failure = failureOf(failedOperation);
  byId("failure-title").textContent = failure.title;
  byId("failure-message").textContent = failure.message;
  byId("failure-original").textContent = failure.original || "none recorded";
  byId("retry-failed").classList.toggle("hidden", !failure.retry);
  byId("retry-failed").disabled = Boolean(runtimeState.activeOperation);
  byId("failure-code").textContent =
    failure.code || task?.error?.code || "unknown";
  byId("failure-operation-id").textContent = failedOperation.id;
  byId("failure-task").textContent = task
    ? `${task.task?.label || stateLabel(task.task?.id)} (${task.task?.id})`
    : "No failed task was retained";
  panel.classList.remove("hidden");
}

export async function updateFailureContext() {
  const latest = snapshot.operations[0] || null;
  const selected =
    latest &&
    (["failed", "recovery_required"].includes(latest.state) ||
      (latest.state === "cancelled" && latest.recovery?.failure?.retry) ||
      wentOnWithout(latest) ||
      Boolean(failedStart(latest)))
      ? latest
      : null;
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
