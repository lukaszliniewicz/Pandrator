"use strict";

let csrf = "";
let snapshot = {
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
};
// Kept apart from the snapshot: asked for every half hour, not at every poll.
let updates = null;
let updatesAskedAt = 0;
const UPDATES_INTERVAL_MS = 30 * 60 * 1000;
const WHATS_NEW = "https://github.com/lukaszliniewicz/Pandrator/releases";
let selectedPlan = null;
let selectedPlanTitle = "";
let selectedPlanAttempt = null;
let planSubmitting = false;
let activeOperation = null;
let refreshInFlight = null;
let refreshQueued = false;
let refreshTimer = null;
let pollingStopped = false;
/** The operation this page asked to cancel, until it has ended. */
let cancelledOperationId = "";
let catalogueSignature = "";
let selectionInitialized = false;
let setupGoal = "";
let applicationBusy = false;
let managerUpdateBusy = false;
let managerUpdateAnswered = false;
let networkBusy = false;
let networkDirty = false;
let networkInitialized = false;
let networkPreviousMode = "local";
let activeManagerTab = "install";
let pendingInstallOperationId = "";
let pendingPostInstallAccess = null;
let finishingInstall = false;
let failedOperation = null;
let failedOperationTasks = [];
let dismissedFailureOperationId = "";

const componentState = new Map();
const componentNodes = new Map();
const sectionState = new Map();
const runtimeBusy = new Set();

const terminalStates = new Set([
  "succeeded",
  "failed",
  "cancelled",
  "recovery_required",
]);

const sectionPresentation = {
  text_to_speech: {
    title: "Text to speech",
    description: "Create speech from text using cloning or ready-made voices.",
  },
  speech_to_text: {
    title: "Speech to text",
    description: "Transcribe recordings and identify words or speakers.",
  },
  speech_to_speech: {
    title: "Speech to speech",
    description: "Convert an existing recording into another trained voice.",
  },
  compatibility: {
    title: "Older engines",
    description:
      "Kept for existing projects. New projects use the models above.",
  },
  training: {
    title: "Training tools",
    description: "Advanced tools for creating custom local models.",
  },
};

const byId = (id) => document.getElementById(id);

function clear(node) {
  while (node.firstChild) node.removeChild(node.firstChild);
}

function text(tag, value, className = "") {
  const node = document.createElement(tag);
  node.textContent = String(value ?? "");
  if (className) node.className = className;
  return node;
}

function blockManagerAccess(message) {
  pollingStopped = true;
  if (refreshTimer !== null) window.clearTimeout(refreshTimer);
  csrf = "";
  setManagerHealth("error", "Authorization required");
  setApplicationState("Authorization required", "degraded");
  byId("application-detail").textContent =
    "Reopen the Manager from Pandrator, the tray icon, or the launcher to authorize this browser.";
  byId("application-primary").textContent = "Authorization required";
  byId("application-maintenance-detail").textContent =
    "Authorize this browser to view installation details.";
  byId("status").textContent = "Authorization required.";
  clear(byId("components"));
  byId("components").append(
    text("p", "Authorize this browser to view providers and models.", "muted"),
  );
  byId("guided-setup").classList.add("hidden");
  byId("selection-bar").classList.add("hidden");
  byId("application-more").classList.add("hidden");
  for (const control of document.querySelectorAll(
    "main button, main input, main select",
  )) {
    if (!control.classList.contains("manager-tab")) control.disabled = true;
  }
  if (byId("plan-dialog").open) closePlan({ force: true });
  showMessage(message, true);
}

function setManagerHealth(state, label) {
  const health = byId("manager-health");
  health.dataset.state = state;
  health.setAttribute("aria-label", label);
  byId("manager-health-text").textContent = label;
  byId("manager-health-tooltip").textContent = label;
}

function activateManagerTab(name, { focus = false } = {}) {
  const selected = document.querySelector(`.manager-tab[data-tab="${name}"]`);
  if (!selected) return;
  activeManagerTab = name;
  for (const tab of document.querySelectorAll(".manager-tab")) {
    const active = tab === selected;
    tab.setAttribute("aria-selected", String(active));
    tab.tabIndex = active ? 0 : -1;
  }
  for (const panel of document.querySelectorAll(".tab-panel")) {
    panel.hidden = panel.dataset.panel !== name;
  }
  if (focus) selected.focus();
}

function handleManagerTabKeydown(event) {
  const tabs = [...document.querySelectorAll(".manager-tab")];
  const current = tabs.indexOf(event.currentTarget);
  if (current < 0) return;
  let next;
  if (event.key === "ArrowRight") next = (current + 1) % tabs.length;
  else if (event.key === "ArrowLeft") {
    next = (current - 1 + tabs.length) % tabs.length;
  } else if (event.key === "Home") next = 0;
  else if (event.key === "End") next = tabs.length - 1;
  else return;
  event.preventDefault();
  activateManagerTab(tabs[next].dataset.tab, { focus: true });
}

function openNetworkSettings() {
  activateManagerTab("maintenance", { focus: true });
  const details = byId("network-details");
  details.open = true;
  details.scrollIntoView({ behavior: "smooth", block: "start" });
}

function openSoftwareMaintenance() {
  activateManagerTab("maintenance");
  const panel = byId("software-maintenance");
  panel.focus({ preventScroll: true });
  panel.scrollIntoView({ behavior: "smooth", block: "start" });
}

function makeButton(label, action, className = "button secondary") {
  const node = text("button", label, className);
  node.type = "button";
  node.addEventListener("click", action);
  return node;
}

function showMessage(message, error = false) {
  const node = byId("message");
  node.textContent = message;
  node.className = `message${error ? " error" : ""}`;
  if (!message) node.classList.add("hidden");
}

function idempotencyKey() {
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

function privateHttpWorkstation() {
  const hostname = location.hostname.toLowerCase();
  const loopback =
    hostname === "localhost" ||
    hostname === "::1" ||
    hostname === "[::1]" ||
    hostname.startsWith("127.");
  return location.protocol === "http:" && !loopback;
}

function chooseRememberedBrowser() {
  if (!privateHttpWorkstation()) return Promise.resolve(true);
  const dialog = byId("trust-browser-dialog");
  const remember = byId("remember-browser");
  const closeBtn = byId("close-trust-browser");
  dialog.returnValue = "";

  const onBackdropClick = (event) => {
    if (event.target === dialog) {
      dialog.close("cancel");
    }
  };
  const onCloseClick = () => {
    dialog.close("cancel");
  };

  dialog.addEventListener("click", onBackdropClick);
  closeBtn?.addEventListener("click", onCloseClick);

  dialog.showModal();
  return new Promise((resolve) => {
    dialog.addEventListener(
      "close",
      () => {
        dialog.removeEventListener("click", onBackdropClick);
        closeBtn?.removeEventListener("click", onCloseClick);
        if (dialog.returnValue === "continue") {
          resolve(Boolean(remember.checked));
        } else if (dialog.returnValue === "session") {
          resolve(false);
        } else {
          resolve(null);
        }
      },
      { once: true },
    );
  });
}

function sessionDate(value) {
  const date = new Date(Number(value) * 1000);
  return Number.isNaN(date.getTime())
    ? "an unknown time"
    : date.toLocaleString();
}

function renderBrowserSession(payload) {
  const menu = byId("session-menu");
  if (!payload?.session) {
    menu.classList.add("hidden");
    return;
  }
  const session = payload.session;
  const count = Number(payload.active_session_count || 1);
  const remembered = Boolean(session.remembered);
  const summaryLabel = remembered ? "Browser remembered" : "Browser authorized";
  const summary = byId("session-summary");
  summary.setAttribute("aria-label", summaryLabel);
  summary.title = summaryLabel;
  byId("session-summary-label").textContent = summaryLabel;
  const idleDays = Math.max(
    1,
    Math.round(
      Number(payload.policy?.remembered_idle_ttl_seconds || 0) / 86400,
    ),
  );
  byId("session-detail").textContent = remembered
    ? `Authorization renews when used and expires after ${idleDays} day${
        idleDays === 1 ? "" : "s"
      } of inactivity, or by ${sessionDate(
        session.absolute_expires_at,
      )} at the latest. ${count} authorized browser${
        count === 1 ? "" : "s"
      } in total.`
    : `This authorization ends when the browser closes or by ${sessionDate(
        session.expires_at,
      )}.`;
  const note = byId("session-security-note");
  const insecure = Boolean(payload.policy?.insecure_private_http);
  note.textContent = insecure
    ? "This is a trusted-network HTTP session. Prefer HTTPS for long-lived remote access."
    : "";
  note.classList.toggle("hidden", !insecure);
  menu.classList.remove("hidden");
}

async function resumeBrowserSession() {
  const response = await fetch("/v1/session", {
    headers: { Accept: "application/json" },
  });
  const payload = await response.json().catch(() => ({}));
  if (response.ok) {
    csrf = payload.csrf_token;
    renderBrowserSession(payload);
    return true;
  }
  return false;
}

async function establishBrowserSession() {
  const params = new URLSearchParams(location.hash.slice(1));
  const token = params.get("token");
  if (!token) {
    if (await resumeBrowserSession()) return;
    throw new Error(
      "This browser is not authorized for Pandrator Manager. Open the manager again from Pandrator, the tray icon, or the launcher.",
    );
  }
  history.replaceState(null, "", "/recovery");
  const remember = await chooseRememberedBrowser();
  if (remember === null) {
    throw new Error(
      "Browser authorization was cancelled. Open the manager again to authorize this browser.",
    );
  }
  const response = await fetch("/v1/recovery/exchange", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ token, remember }),
  });
  if (!response.ok) {
    if (await resumeBrowserSession()) return;
    throw new Error("The recovery link is invalid or expired.");
  }
  const payload = await response.json();
  csrf = payload.csrf_token;
  renderBrowserSession(payload);
}

/** The request got no answer at all: no connection, or it broke off. */
const UNREACHABLE = "manager_unreachable";

function unreachable(cause) {
  const error = new Error("The Manager is not answering.", { cause });
  error.code = UNREACHABLE;
  return error;
}

async function send(path, options) {
  try {
    return await fetch(path, options);
  } catch (cause) {
    throw unreachable(cause);
  }
}

async function requestJson(path, options = {}) {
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
    // An error page is not JSON; an answer that broke off is no answer.
    if (cause instanceof SyntaxError && !response.ok) return {};
    throw unreachable(cause);
  });
  if (!response.ok) {
    const envelope = payload.error || {};
    const authenticationExpired =
      response.status === 401 && envelope.code === "authentication_required";
    if (authenticationExpired) {
      csrf = "";
      renderBrowserSession(null);
    }
    const error = new Error(
      envelope.message ||
        (authenticationExpired
          ? "This browser authorization expired or was revoked. Open Pandrator Manager again from Pandrator, the tray icon, or the launcher."
          : `Manager returned HTTP ${response.status}.`),
    );
    error.code = envelope.code || "";
    error.details = envelope.details || {};
    throw error;
  }
  return payload;
}

function bytes(value) {
  if (!value) return "not available";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let amount = Number(value);
  let index = 0;
  while (amount >= 1024 && index < units.length - 1) {
    amount /= 1024;
    index += 1;
  }
  return `${amount >= 10 || index === 0 ? amount.toFixed(0) : amount.toFixed(1)} ${units[index]}`;
}

function stateLabel(value) {
  return String(value || "unknown").replaceAll("_", " ");
}

function componentStateLabel(value) {
  return (
    {
      present: "Installed",
      absent: "Not installed",
      degraded: "Needs repair",
      unknown: "Not detected",
    }[value] || stateLabel(value)
  );
}

function serviceFor(component) {
  return snapshot.services.find(
    (service) =>
      service.id === component.definition.service_key ||
      service.component_id === component.definition.id,
  );
}

function serviceRuntimeState(service, inspectionState = "present") {
  if (!service) {
    return inspectionState === "degraded"
      ? { state: "degraded", label: "Needs repair", running: false }
      : {
          state: "unavailable",
          label: "Status unavailable",
          running: false,
        };
  }
  const health = service.health?.state || "unknown";
  if (service.process) {
    const states = {
      healthy: { state: "running", label: "Running" },
      starting: { state: "starting", label: "Starting" },
      degraded: {
        state: "degraded",
        label: "Running with warnings",
      },
      unhealthy: {
        state: "unhealthy",
        label: "Not responding",
      },
      failed: { state: "failed", label: "Failed" },
    };
    return {
      ...(states[health] || {
        state: "starting",
        label: "Starting",
      }),
      running: true,
    };
  }
  if (service.desired_running) {
    return health === "failed"
      ? { state: "failed", label: "Failed", running: false }
      : { state: "restarting", label: "Restarting", running: false };
  }
  if (inspectionState === "degraded") {
    return { state: "degraded", label: "Needs repair", running: false };
  }
  if (health === "failed") {
    return { state: "failed", label: "Failed", running: false };
  }
  return { state: "stopped", label: "Stopped", running: false };
}

function componentRuntimeState(component) {
  const definition = component.definition;
  const inspectionState = component.inspection.state;
  if (
    !definition.service_key ||
    !["present", "degraded"].includes(inspectionState)
  ) {
    return {
      state: inspectionState,
      label: componentStateLabel(inspectionState),
      action: null,
      actionLabel: "",
      serviceId: "",
    };
  }
  const service = serviceFor(component);
  const presentation = serviceRuntimeState(service, inspectionState);
  const supported = new Set(definition.supported_actions || []);
  const wantsToRun = Boolean(
    service && (service.process || service.desired_running),
  );
  let action = null;
  if (wantsToRun && supported.has("stop")) {
    action = "stop";
  } else if (
    service &&
    inspectionState === "present" &&
    supported.has("start")
  ) {
    action = "start";
  }
  return {
    ...presentation,
    action,
    actionLabel: action === "stop" ? "Stop" : action === "start" ? "Start" : "",
    serviceId: service?.id || definition.service_key,
  };
}

function runtimeControlFor(service, component) {
  if (!service) return null;
  const inspectionState = component?.inspection.state || "present";
  const supported = new Set(
    component?.definition.supported_actions || ["start", "stop"],
  );
  const wantsToRun = Boolean(service.process || service.desired_running);
  let action = null;
  if (service.id === "pandrator.mcp") {
    action = wantsToRun ? "restart" : "start";
  } else if (wantsToRun && supported.has("stop")) {
    action = "stop";
  } else if (inspectionState === "present" && supported.has("start")) {
    action = "start";
  }
  return {
    action,
    actionLabel:
      action === "restart"
        ? "Restart"
        : action === "stop"
          ? "Stop"
          : action === "start"
            ? "Start"
            : "",
    serviceId: service.id,
  };
}

function selectable(component) {
  const state = component.inspection.state;
  const supported = new Set(component.definition.supported_actions || []);
  return (
    (["absent", "unknown"].includes(state) && supported.has("install")) ||
    (state === "degraded" && supported.has("repair"))
  );
}

function controlsFor(component) {
  const id = component.definition.id;
  let state = componentState.get(id);
  if (state) return state;

  const desired = component.desired || {};
  const options = { ...(desired.options || {}) };
  const definitions = component.definition.install_options || [];
  let quantization = desired.quantization || null;
  for (const option of definitions) {
    if (option.state_field === "quantization") {
      quantization ||= option.default;
    } else if (!options[option.key]) {
      options[option.key] = option.default;
    }
  }
  if (component.definition.id === "audio_cpp") {
    const raw =
      options.models ?? component.inspection.resolved?.options?.models;
    options.models = Array.isArray(raw)
      ? [...new Set(raw.map(String).filter(Boolean))]
      : [];
  }
  const choices = component.compute_choices || [];
  const preferredCompute =
    desired.compute ||
    component.inspection.resolved?.compute ||
    choices.find((choice) => choice.value === "auto")?.value ||
    choices.find((choice) => choice.available)?.value ||
    "cpu";
  state = {
    selected: false,
    expanded: false,
    compute: preferredCompute,
    quantization,
    options,
  };
  componentState.set(id, state);
  return state;
}

function selectedOptionValue(state, option) {
  return option.state_field === "quantization"
    ? state.quantization || option.default
    : state.options[option.key] || option.default;
}

function setSelectedOptionValue(state, option, value) {
  if (option.state_field === "quantization") {
    state.quantization = value;
  } else {
    state.options[option.key] = value;
  }
}

function requirementsMet(choice, values) {
  const requirements = choice.requires || {};
  return Object.entries(requirements).every(([key, allowed]) =>
    (allowed || []).includes(values[key]),
  );
}

function refreshOptionAvailability(component) {
  const nodes = componentNodes.get(component.definition.id);
  if (!nodes) return;
  const state = controlsFor(component);
  const definitions = component.definition.install_options || [];

  // Two passes are enough for the current shallow option dependencies and make
  // a CustomVoice selection immediately move Qwen to its valid 1.7B size.
  for (let pass = 0; pass < 2; pass += 1) {
    const values = Object.fromEntries(
      definitions.map((option) => [
        option.key,
        selectedOptionValue(state, option),
      ]),
    );
    for (const option of definitions) {
      const select = nodes.optionSelects.get(option.key);
      if (!select) continue;
      let currentAvailable = false;
      let firstAvailable = "";
      for (const choice of option.choices || []) {
        const optionNode = [...select.options].find(
          (candidate) => candidate.value === choice.value,
        );
        const available = requirementsMet(choice, values);
        if (optionNode) optionNode.disabled = !available;
        if (available && !firstAvailable) firstAvailable = choice.value;
        if (available && choice.value === select.value) {
          currentAvailable = true;
        }
      }
      if (!currentAvailable && firstAvailable) {
        select.value = firstAvailable;
        setSelectedOptionValue(state, option, firstAvailable);
      }
    }
  }
}

function selectionChanged(component, selected) {
  setupGoal = "manual";
  const state = controlsFor(component);
  const pandrator = snapshot.components.find(
    (item) => item.definition.id === "pandrator",
  );
  if (
    component.definition.id === "pandrator" &&
    !selected &&
    snapshot.components.some(
      (item) =>
        item.definition.id !== "pandrator" &&
        controlsFor(item).selected &&
        selectable(item),
    )
  ) {
    state.selected = true;
    showMessage(
      "Pandrator remains selected because optional engines need the application.",
    );
  } else {
    state.selected = selected;
  }
  if (
    selected &&
    component.definition.id !== "pandrator" &&
    pandrator &&
    selectable(pandrator)
  ) {
    controlsFor(pandrator).selected = true;
    updateComponentCard(pandrator);
  }
  updateComponentCard(component);
  updateSelectionSummary();
}

function capabilityLabels(definition) {
  const userFacingCapabilities = new Set([
    "voice_cloning",
    "prebuilt_voices",
    "voice_conversion",
    "custom_models",
    "transcription",
    "word_timestamps",
    "speaker_diarization",
    "voice_design",
    "emotion_steering",
  ]);
  return (definition.capabilities || [])
    .filter(
      (capability) =>
        capability.available && userFacingCapabilities.has(capability.id),
    )
    .map((capability) => capability.label);
}

function makeCapabilityLine(definition) {
  const labels = capabilityLabels(definition);
  return text(
    "p",
    labels.join(" · "),
    `engine-metadata${labels.length ? "" : " hidden"}`,
  );
}

// The first one that runs well on this computer is offered; if none does, the
// last one, which asks least of it.
const setupChoices = {
  narrate: {
    component: "audio_cpp",
    models: ["qwen3_tts_1_7b_customvoice_q8_0", "kokoro_82m_q8_0"],
  },
  clone: {
    component: "audio_cpp",
    models: ["qwen3_tts_1_7b_base_q8_0", "pocket_tts_english_q8_0"],
  },
  transcribe: { component: "crispasr", models: ["parakeet-tdt-0.6b-v3"] },
};

function setupChoice(goal) {
  const known = setupChoices[goal];
  if (!known) return null;
  const { component, models } = known;
  if (goal === "transcribe")
    return { component, model: byId("setup-transcription-model").value };
  const model =
    models.find((id) => modelVerdict(id).level === "well") || models.at(-1);
  return { component, model };
}

function modelPurpose(model) {
  const row = rowOf(model.id);
  if (row) return PandratorModelGroups.purposePhrase(row);
  const capabilities = new Set(model.capabilities || []);
  if (capabilities.has("speaker_diarization"))
    return "Transcription with speaker identification";
  if (capabilities.has("transcription"))
    return "Transcription · turn recordings into text";
  return "";
}

function selectedModelPackages(component, options) {
  const models = component.definition.models || [];
  if (component.definition.id === "audio_cpp") {
    return models.filter((model) => (options.models || []).includes(model.id));
  }
  if (component.definition.id === "crispasr") {
    return models.filter((model) => model.id === options.engine);
  }
  return [];
}

function chooseSetup(goal) {
  if (activeOperation) return;
  const choice = setupChoice(goal);
  const target = snapshot.components.find(
    (item) => item.definition.id === choice?.component,
  );
  if (
    choice &&
    (!target ||
      !selectable(target) ||
      !(target.definition.models || []).some(
        (item) => item.id === choice.model,
      ))
  )
    return;
  setupGoal = goal;
  if (choice) {
    for (const component of snapshot.components) {
      if (selectable(component))
        controlsFor(component).selected =
          component.definition.id === "pandrator" || component === target;
    }
    const state = controlsFor(target);
    if (choice.component === "audio_cpp") state.options.models = [choice.model];
    else {
      state.options.engine = choice.model;
      state.quantization = choice.model === "whisper-large-v3" ? "f16" : "q8_0";
    }
    if (
      target.compute_choices.some(
        (item) => item.value === "auto" && item.available,
      )
    )
      state.compute = "auto";
    const nodes = componentNodes.get(choice.component);
    if (nodes?.detailsBuilt) {
      for (const option of target.definition.install_options || []) {
        const select = nodes.optionSelects.get(option.key);
        if (select) select.value = selectedOptionValue(state, option);
      }
      const compute = nodes.card.querySelector('[data-role="compute"]');
      if (compute) compute.value = state.compute;
      refreshOptionAvailability(target);
    }
  } else {
    for (const component of snapshot.components) {
      const state = controlsFor(component);
      if (component.definition.id === "audio_cpp" && selectable(component))
        state.options.models = [];
      if (selectable(component))
        state.selected = component.definition.id === "pandrator";
    }
    byId("models-panel").scrollIntoView({ block: "start" });
  }
  if (choice?.component === "audio_cpp") showModelsFor(goal);
  for (const component of snapshot.components) updateComponentCard(component);
  updateSelectionSummary();
  renderApplication();
}

function renderGuidedSetup() {
  const visible = snapshot.application && !snapshot.application.installed;
  byId("guided-setup").classList.toggle("hidden", !visible);
  for (const button of byId("setup-goals").querySelectorAll("button")) {
    const choice = setupChoice(button.dataset.goal);
    const target = snapshot.components.find(
      (item) => item.definition.id === choice?.component,
    );
    const model = target?.definition.models.find(
      (item) => item.id === choice?.model,
    );
    const installed = target?.inspection.state === "present";
    let reason = button.querySelector(".setup-recommendation");
    if (choice && !reason) {
      reason = text("span", "", "setup-recommendation");
      button.append(reason);
    }
    if (model && choice.component === "audio_cpp")
      button.querySelector("small").textContent = namedModels([model.id]);
    if (reason) {
      const fit = modelVerdict(choice.model);
      reason.textContent = installed
        ? "Already installed"
        : fit.level === "unmeasured"
          ? ""
          : fit.text;
      reason.hidden = !reason.textContent;
    }
    button.disabled =
      Boolean(activeOperation) ||
      Boolean(
        choice &&
        (!target ||
          !selectable(target) ||
          !(target.definition.models || []).some(
            (item) => item.id === choice.model,
          )),
      );
    button.setAttribute(
      "aria-pressed",
      String(button.dataset.goal === setupGoal),
    );
  }
  byId("setup-transcription").classList.toggle(
    "hidden",
    setupGoal !== "transcribe",
  );
  byId("setup-transcription-model").disabled = Boolean(activeOperation);
  const summary = byId("setup-selection");
  clear(summary);
  summary.classList.toggle("hidden", !setupGoal);
  if (!setupGoal) return;
  const selected = snapshot.components.filter(
    (item) => selectable(item) && controlsFor(item).selected,
  );
  const included = selected.map((component) => {
    const options = controlsFor(component).options;
    if (component.definition.id === "audio_cpp")
      return `${namedModels(options.models || []) || "no model yet"} (with audio.cpp, the program that runs it)`;
    const model = selectedModelPackages(component, options)[0];
    return model
      ? `${model.label} (with ${component.definition.label}; the model itself is downloaded at first use${model.estimated_download_bytes ? `, about ${bytes(model.estimated_download_bytes)}` : ""})`
      : component.definition.label;
  });
  summary.append(
    text(
      "p",
      included.length
        ? `This installs ${included.join(", ")}.`
        : "Nothing is selected.",
    ),
  );
  if (selected.length < 2)
    summary.append(
      text(
        "p",
        "Choose a model below, or connect an online service in Pandrator later.",
        "meta",
      ),
    );
  else if (["narrate", "clone"].includes(setupGoal))
    summary.append(
      makeButton(
        "Choose another model",
        () => byId("models-panel").scrollIntoView({ block: "start" }),
        "text-button",
      ),
    );
}

function installedModels(component) {
  return component.inspection.installed_model_ids || [];
}

function modelSelectionChanged(component) {
  if (
    component.definition.id !== "audio_cpp" ||
    component.inspection.state !== "present"
  )
    return false;
  const current = new Set(
    component.inspection.installed_model_ids ??
      component.desired?.options?.models ??
      [],
  );
  const selected = controlsFor(component).options.models || [];
  return (
    current.size !== selected.length || selected.some((id) => !current.has(id))
  );
}

function makeModelList(definition) {
  const root = document.createElement("div");
  root.className = "model-list";
  if (definition.id === "audio_cpp") {
    root.append(
      text(
        "p",
        "Models are chosen in the list above. This program runs them and is installed with the first one.",
      ),
    );
    return root;
  }
  for (const item of definition.models || []) {
    const content = document.createElement("div");
    content.className = "model-row model-info";
    if (modelPurpose(item))
      content.append(text("strong", modelPurpose(item), "model-purpose"));
    content.append(text("span", item.label, "model-name"));
    if (item.description) content.append(text("p", item.description));
    if (item.estimated_download_bytes)
      content.append(
        text(
          "p",
          `Model download: about ${bytes(item.estimated_download_bytes)}`,
        ),
      );
    if (item.license_name) {
      const copy = document.createElement("p");
      copy.append(document.createTextNode(`${item.license_name}. `));
      if (item.license_url) {
        const link = text("a", "Review terms");
        link.href = item.license_url;
        link.target = "_blank";
        link.rel = "noreferrer";
        copy.append(link);
      }
      content.append(copy);
    }
    if (item.usage_note) content.append(text("p", item.usage_note));
    root.append(content);
  }
  return root;
}

/** An option that only concerns one model is shown with that model. */
const optionModels = {
  drama3_memory: /^fish_drama3/,
  kokoro_japanese: /^kokoro_82m/,
};

function optionConcerns(option, models) {
  const pattern = optionModels[option.key];
  return !pattern || (models || []).some((id) => pattern.test(id));
}

function buildComponentDetails(component, nodes) {
  if (nodes.detailsBuilt) return;
  const definition = component.definition;
  const state = controlsFor(component);
  const details = document.createElement("div");
  details.className = "engine-details";
  if (definition.guidance || definition.description) {
    details.append(
      text("p", definition.guidance || definition.description, "guidance"),
    );
  }

  if ((definition.languages || []).length) {
    const languageSection = document.createElement("section");
    languageSection.className = "engine-detail-section";
    languageSection.append(
      text("h4", "Languages"),
      text("p", definition.languages.join(", "), "language-copy"),
    );
    details.append(languageSection);
  }

  if ((definition.models || []).length) {
    const modelSection = document.createElement("section");
    modelSection.className = "engine-detail-section";
    modelSection.append(
      text(
        "h4",
        definition.id === "audio_cpp"
          ? "Models"
          : "Available models and licences",
      ),
      makeModelList(definition),
    );
    details.append(modelSection);
  }

  const optionGrid = document.createElement("div");
  optionGrid.className = "option-grid";
  const optionSelects = new Map();
  const computeChoices = component.compute_choices || [];
  if (computeChoices.length > 1) {
    const label = document.createElement("label");
    label.append(document.createTextNode("Use this computer's"));
    const select = document.createElement("select");
    select.dataset.role = "compute";
    for (const choice of computeChoices) {
      const option = text("option", choice.label);
      option.value = choice.value;
      option.disabled = !choice.available;
      option.title = choice.reason || "";
      if (choice.value === state.compute) option.selected = true;
      select.append(option);
    }
    if (![...select.options].some((item) => item.selected && !item.disabled)) {
      const fallback = [...select.options].find((item) => !item.disabled);
      if (fallback) {
        fallback.selected = true;
        state.compute = fallback.value;
      }
    }
    select.addEventListener("change", () => {
      state.compute = select.value;
      setupGoal = "manual";
      if (definition.id === "audio_cpp") {
        renderModelList();
        renderGuidedSetup();
      }
      updateSelectionSummary();
    });
    label.append(
      select,
      text(
        "small",
        "Automatic uses the best compatible runtime detected on this computer.",
      ),
    );
    optionGrid.append(label);
  }

  for (const optionDefinition of definition.install_options || []) {
    const label = document.createElement("label");
    label.append(document.createTextNode(optionDefinition.label));
    const select = document.createElement("select");
    select.dataset.optionKey = optionDefinition.key;
    const current = selectedOptionValue(state, optionDefinition);
    for (const choiceDefinition of optionDefinition.choices || []) {
      const option = text("option", choiceDefinition.label);
      option.value = choiceDefinition.value;
      option.title = choiceDefinition.description || "";
      option.selected = choiceDefinition.value === current;
      select.append(option);
    }
    select.addEventListener("change", () => {
      setSelectedOptionValue(state, optionDefinition, select.value);
      setupGoal = "manual";
      refreshOptionAvailability(component);
      updateSelectionSummary();
    });
    label.append(select);
    if (optionDefinition.description) {
      label.append(text("small", optionDefinition.description));
    }
    label.dataset.optionKey = optionDefinition.key;
    optionGrid.append(label);
    optionSelects.set(optionDefinition.key, select);
  }
  if (optionGrid.childElementCount) details.append(optionGrid);

  const installMeta = document.createElement("div");
  installMeta.className = "install-meta";
  // audio.cpp's own figure is every model together; the list has the sizes.
  if (definition.id !== "audio_cpp") {
    installMeta.append(
      text(
        "span",
        `${definition.size_provenance === "estimate" ? "Estimate" : "Size"}: ${bytes(
          definition.estimated_download_bytes,
        )} download`,
      ),
      text("span", `${bytes(definition.estimated_installed_bytes)} installed`),
    );
    if (definition.size_note)
      installMeta.append(text("p", definition.size_note, "size-note"));
    details.append(installMeta);
  }

  const problem = text("div", "", "problem hidden");
  const unsupported = text(
    "div",
    "This engine is visible for migration and removal, but its manager installation recipe is still being qualified.",
    "unsupported-note hidden",
  );
  const actions = document.createElement("div");
  actions.className = "card-actions";
  details.append(problem, unsupported, actions);

  nodes.card.append(details);
  Object.assign(nodes, {
    details,
    problem,
    unsupported,
    actions,
    optionSelects,
    detailsBuilt: true,
  });
  refreshOptionAvailability(component);
  updateComponentCard(component);
}

function buildComponentCard(component) {
  const definition = component.definition;
  const state = controlsFor(component);
  const card = document.createElement("details");
  card.className = "engine-card";
  card.dataset.componentId = definition.id;
  card.open = state.expanded;

  const summary = document.createElement("summary");
  const selectLabel = document.createElement("label");
  selectLabel.className = "engine-select";
  selectLabel.title = `Select ${definition.label}`;
  selectLabel.addEventListener("click", (event) => event.stopPropagation());
  const checkbox = document.createElement("input");
  checkbox.type = "checkbox";
  checkbox.setAttribute(
    "aria-label",
    `Select ${definition.label} for installation`,
  );
  checkbox.addEventListener("change", () =>
    selectionChanged(component, checkbox.checked),
  );
  selectLabel.append(checkbox);

  const summaryCopy = document.createElement("div");
  summaryCopy.className = "engine-summary-copy";
  const titleLine = document.createElement("div");
  titleLine.className = "engine-title-line";
  const status = text(
    "span",
    componentStateLabel(component.inspection.state),
    `engine-state ${component.inspection.state}`,
  );
  titleLine.append(text("span", definition.label, "engine-title"));
  if (definition.catalogue_role === "compatibility") {
    titleLine.append(text("span", "Older engine", "compatibility-badge"));
  }
  titleLine.append(status);
  summaryCopy.append(
    titleLine,
    text("p", definition.description || "", "engine-summary"),
    makeCapabilityLine(definition),
  );
  const runtimeControl = makeButton(
    "",
    (event) => {
      event.preventDefault();
      event.stopPropagation();
      const serviceId = runtimeControl.dataset.serviceId;
      const action = runtimeControl.dataset.action;
      if (serviceId && action) runtime(serviceId, action);
    },
    "button secondary engine-runtime-action hidden",
  );
  summary.append(
    selectLabel,
    summaryCopy,
    runtimeControl,
    text("span", "⌄", "engine-chevron"),
  );
  card.append(summary);

  const nodes = {
    card,
    checkbox,
    status,
    runtimeControl,
    problem: null,
    unsupported: null,
    actions: null,
    optionSelects: new Map(),
    detailsBuilt: false,
  };
  componentNodes.set(definition.id, nodes);
  card.addEventListener("toggle", () => {
    state.expanded = card.open;
    if (card.open) buildComponentDetails(component, nodes);
  });
  if (card.open) buildComponentDetails(component, nodes);
  return card;
}

function catalogueShape() {
  return JSON.stringify(
    snapshot.components
      .filter((component) => component.definition.id !== "pandrator")
      .map((component) => ({
        definition: component.definition,
        compute_choices: component.compute_choices,
      })),
  );
}

function renderCatalogue() {
  const root = byId("components");
  const catalogueComponents = snapshot.components.filter(
    (component) => component.definition.id !== "pandrator",
  );
  const signature = catalogueShape();
  if (signature === catalogueSignature && componentNodes.size) {
    for (const component of catalogueComponents) {
      updateComponentCard(component);
    }
    updateSelectionSummary();
    return;
  }
  if (
    catalogueSignature &&
    root.contains(document.activeElement) &&
    document.activeElement !== root
  ) {
    // Never replace an open/focused native select during polling.
    for (const component of snapshot.components) updateComponentCard(component);
    return;
  }

  catalogueSignature = signature;
  componentNodes.clear();
  clear(root);
  const groups = new Map();
  for (const component of catalogueComponents) {
    const isCompatibility =
      component.definition.catalogue_role === "compatibility" &&
      !["present", "degraded"].includes(component.inspection.state);
    const section = isCompatibility
      ? "compatibility"
      : component.definition.section || "core";
    if (!groups.has(section)) groups.set(section, []);
    groups.get(section).push(component);
    controlsFor(component);
  }

  if (!selectionInitialized) {
    const pandrator = snapshot.components.find(
      (component) => component.definition.id === "pandrator",
    );
    if (pandrator && selectable(pandrator)) {
      controlsFor(pandrator).selected = true;
    }
    selectionInitialized = true;
    if (!snapshot.application?.installed)
      byId("provider-catalogue").open = false;
  }

  for (const [section, components] of groups.entries()) {
    const presentation = sectionPresentation[section] || {
      title: stateLabel(section),
      description: "",
    };
    const sectionNode = document.createElement("details");
    sectionNode.className = "component-section";
    sectionNode.dataset.section = section;
    sectionNode.open = sectionState.get(section) ?? section !== "compatibility";
    sectionNode.addEventListener("toggle", () => {
      sectionState.set(section, sectionNode.open);
    });
    const summary = document.createElement("summary");
    const copy = document.createElement("div");
    copy.append(
      text("div", presentation.title, "section-title"),
      text("div", presentation.description, "section-description"),
    );
    summary.append(
      copy,
      text(
        "span",
        `${components.length} item${components.length === 1 ? "" : "s"}`,
        "section-count",
      ),
    );
    const grid = document.createElement("div");
    grid.className = "engine-grid";
    for (const component of components) {
      grid.append(buildComponentCard(component));
    }
    sectionNode.append(summary, grid);
    root.append(sectionNode);
  }

  if (!catalogueComponents.length) {
    root.append(text("p", "No speech engines are available.", "muted"));
  }
  for (const component of catalogueComponents) {
    updateComponentCard(component);
  }
  updateSelectionSummary();
}

function updateComponentCard(component) {
  const nodes = componentNodes.get(component.definition.id);
  if (!nodes) return;
  const state = controlsFor(component);
  const definition = component.definition;
  const inspection = component.inspection;
  const supported = new Set(definition.supported_actions || []);
  const canSelect = selectable(component) && !activeOperation;
  if (!selectable(component)) state.selected = false;

  nodes.card.classList.toggle("selected", state.selected && canSelect);
  nodes.checkbox.checked = state.selected && canSelect;
  nodes.checkbox.disabled = !canSelect;
  nodes.checkbox.parentElement.classList.toggle(
    "hidden",
    !selectable(component),
  );
  const runtimeState = componentRuntimeState(component);
  nodes.status.textContent = runtimeState.label;
  nodes.status.className = `engine-state ${runtimeState.state}`;
  nodes.runtimeControl.textContent = runtimeState.actionLabel;
  nodes.runtimeControl.dataset.action = runtimeState.action || "";
  nodes.runtimeControl.dataset.serviceId = runtimeState.serviceId || "";
  nodes.runtimeControl.classList.toggle("hidden", !runtimeState.action);
  nodes.runtimeControl.disabled =
    Boolean(activeOperation) ||
    runtimeBusy.has(runtimeState.serviceId) ||
    !runtimeState.action;
  nodes.runtimeControl.classList.toggle(
    "busy",
    runtimeBusy.has(runtimeState.serviceId),
  );
  nodes.runtimeControl.setAttribute(
    "aria-label",
    runtimeState.action
      ? `${runtimeState.actionLabel} ${definition.label}`
      : `${definition.label}: ${runtimeState.label}`,
  );
  if (!nodes.detailsBuilt) return;
  const packages = definition.id === "audio_cpp";
  if (packages)
    for (const [key, select] of nodes.optionSelects)
      select
        .closest("label")
        .classList.toggle(
          "hidden",
          !optionConcerns({ key }, state.options.models),
        );
  const problems = [...(inspection.problems || [])];
  if (
    definition.id === "audio_cpp" &&
    (state.selected || inspection.state === "present") &&
    !(state.options?.models || []).length
  ) {
    problems.push("Choose at least one model in the list above.");
  }
  nodes.problem.textContent = problems.join(" ");
  nodes.problem.classList.toggle("hidden", !problems.length);
  nodes.unsupported.classList.toggle(
    "hidden",
    !(
      ["absent", "unknown"].includes(inspection.state) &&
      !supported.has("install")
    ),
  );

  clear(nodes.actions);
  if (canSelect) {
    nodes.actions.append(
      makeButton(
        inspection.state === "degraded"
          ? "Select for repair"
          : "Select for installation",
        () => selectionChanged(component, true),
        "button secondary",
      ),
    );
  }
  if (inspection.state === "degraded" && supported.has("repair")) {
    nodes.actions.append(
      makeButton("Review repair", () => planComponent(component, "repair")),
    );
  }
  if (inspection.state === "present" && supported.has("update")) {
    nodes.actions.append(
      makeButton(
        modelSelectionChanged(component)
          ? "Review model changes"
          : "Review update",
        () => planComponent(component, "update"),
      ),
    );
  }
  if (inspection.state === "present" && supported.has("repair")) {
    nodes.actions.append(
      makeButton(
        "Repair installation",
        () => planComponent(component, "repair"),
        "button secondary",
      ),
    );
  }
  if (inspection.state === "present" && supported.has("remove")) {
    nodes.actions.append(
      makeButton(
        "Remove",
        () => planComponent(component, "remove"),
        "button secondary danger",
      ),
    );
  }
  for (const control of nodes.card.querySelectorAll("select")) {
    control.disabled = Boolean(activeOperation);
  }
  for (const button of nodes.actions.querySelectorAll("button")) {
    button.disabled =
      Boolean(activeOperation) ||
      (packages &&
        !(state.options.models || []).length &&
        !button.classList.contains("danger"));
  }
}

/** What the bar at the bottom offers: a first installation or model changes. */
function pendingSelection() {
  const selected = snapshot.components.filter(
    (component) => selectable(component) && controlsFor(component).selected,
  );
  if (selected.length) {
    const names = selected
      .map((component) =>
        component.definition.id === "audio_cpp"
          ? namedModels(controlsFor(component).options.models || []) ||
            "choose a model"
          : component.definition.label,
      )
      .join(" + ");
    return {
      summary:
        selected.length === 1 && selected[0].definition.id === "pandrator"
          ? "Pandrator only. You can add a model now or later."
          : names,
      ready: !selected.some(
        (component) =>
          component.definition.id === "audio_cpp" &&
          !(controlsFor(component).options.models || []).length,
      ),
      review: planSelection,
    };
  }
  const audio = audioComponent();
  if (audio && modelSelectionChanged(audio)) {
    const wanted = controlsFor(audio).options.models || [];
    const installed = installedModels(audio);
    const added = wanted.filter((id) => !installed.includes(id));
    const removed = installed.filter((id) => !wanted.includes(id));
    return {
      summary: [
        added.length ? `Add ${namedModels(added)}` : "",
        removed.length ? `Remove ${namedModels(removed)}` : "",
      ]
        .filter(Boolean)
        .join(" · "),
      ready: wanted.length > 0,
      note: wanted.length
        ? ""
        : "At least one model stays. To remove them all, remove audio.cpp below.",
      review: () => planComponent(audio, "update"),
    };
  }
  return null;
}

function updateSelectionSummary() {
  const pending = pendingSelection();
  byId("selection-bar").classList.toggle("hidden", !pending);
  if (pending)
    byId("selection-count").textContent = [pending.summary, pending.note]
      .filter(Boolean)
      .join(". ");
  const review = byId("review-selection");
  review.disabled = !pending?.ready || Boolean(activeOperation);
  review.textContent = "Review";
  renderModelList();
  renderGuidedSetup();
}

function pandratorComponent() {
  return snapshot.components.find(
    (component) => component.definition.id === "pandrator",
  );
}

async function readUpdates() {
  if (Date.now() - updatesAskedAt < UPDATES_INTERVAL_MS) return;
  updatesAskedAt = Date.now();
  try {
    updates = await requestJson("/v1/updates");
  } catch {
    // Without a connection the page simply does not say.
    return;
  }
  renderApplication();
}

/** What is installed, and whether something newer exists when that is known. */
function versionSentence(product) {
  const known = updates?.[product];
  if (!known?.installed) return "";
  if (known.newer && known.available)
    return `Version ${known.available} is available. You have ${known.installed}.`;
  return `Version ${known.installed}${known.available && known.recent ? ", up to date" : ""}.`;
}

function whatsNewLink() {
  const link = text("a", "What is new");
  link.href = WHATS_NEW;
  link.target = "_blank";
  link.rel = "noreferrer";
  return link;
}

function renderVersion() {
  const line = byId("application-version");
  const sentence = snapshot.application?.installed
    ? versionSentence("pandrator")
    : "";
  line.classList.toggle("hidden", !sentence);
  if (line.dataset.sentence === sentence) return;
  line.dataset.sentence = sentence;
  clear(line);
  line.append(document.createTextNode(`${sentence} `));
  if (updates?.pandrator?.newer) line.append(whatsNewLink());
}

function renderApplicationMaintenance() {
  const component = pandratorComponent();
  const detail = byId("application-maintenance-detail");
  const actions = byId("application-maintenance-actions");
  const managerUpdate = byId("check-manager-update");
  clear(actions);
  managerUpdate.disabled = managerUpdateBusy || Boolean(activeOperation);
  managerUpdate.classList.toggle("busy", managerUpdateBusy);
  const managerNewer = Boolean(updates?.manager?.newer);
  managerUpdate.textContent = managerNewer
    ? "Review update"
    : "Check for an update";
  managerUpdate.classList.toggle("primary", managerNewer);
  managerUpdate.classList.toggle("secondary", !managerNewer);
  if (!managerUpdateBusy && !managerUpdateAnswered)
    byId("manager-update-status").textContent = [
      "This program: it installs, updates and repairs the rest.",
      versionSentence("manager"),
    ]
      .filter(Boolean)
      .join(" ");
  if (!component) {
    detail.textContent = "Checking the Pandrator installation…";
    return;
  }

  const state = component.inspection.state;
  const supported = new Set(component.definition.supported_actions || []);
  if (["absent", "unknown"].includes(state)) {
    detail.textContent =
      "Pandrator is not installed yet. Start from Install & launch.";
    actions.append(
      makeButton(
        "Go to installation",
        () => activateManagerTab("install", { focus: true }),
        "button secondary",
      ),
    );
  } else if (state === "degraded") {
    detail.textContent =
      "The application installation is incomplete. Repair leaves projects and generated media untouched.";
    if (supported.has("repair")) {
      actions.append(
        makeButton(
          "Review repair",
          () => planComponent(component, "repair"),
          "button primary",
        ),
      );
    }
  } else {
    const newer = Boolean(updates?.pandrator?.newer);
    detail.textContent = `${versionSentence("pandrator") || "Pandrator is installed."} An update or a repair leaves your projects as they are.`;
    if (supported.has("update")) {
      actions.append(
        makeButton(
          newer ? "Review update" : "Check for an update",
          () => planComponent(component, "update"),
          `button ${newer ? "primary" : "secondary"}`,
        ),
      );
    }
    if (supported.has("repair")) {
      actions.append(
        makeButton(
          "Repair installation",
          () => planComponent(component, "repair"),
          "button secondary",
        ),
      );
    }
  }
  for (const button of actions.querySelectorAll("button")) {
    button.disabled = Boolean(activeOperation);
  }
}

function setApplicationState(label, state = "") {
  const node = byId("application-state");
  node.textContent = label;
  node.className = `application-state${state ? ` ${state}` : ""}`;
}

function renderMcpAccess() {
  const row = byId("mcp-summary-row");
  const summary = byId("mcp-summary");
  const endpoint = byId("mcp-endpoint");
  const actionButton = byId("mcp-action");
  const current = snapshot.application;
  const service = snapshot.services.find((item) => item.id === "pandrator.mcp");

  row.classList.toggle("hidden", !current?.installed);
  endpoint.textContent = "";
  actionButton.classList.add("hidden");
  actionButton.disabled = true;
  actionButton.classList.remove("busy");
  delete actionButton.dataset.action;

  if (!current?.installed) return;
  if (!current.mcp_available || !service) {
    summary.textContent = "MCP server is not available in this installation";
    return;
  }

  const presentation = serviceRuntimeState(service);
  const control = runtimeControlFor(service, null);
  summary.textContent = `MCP server ${presentation.label.toLowerCase()}`;
  endpoint.textContent = current.mcp_endpoint || service.endpoint || "";
  actionButton.textContent =
    control.action === "restart" ? "Restart MCP" : "Start MCP";
  actionButton.dataset.action = control.action;
  actionButton.classList.remove("hidden");
  const busy = runtimeBusy.has(service.id);
  actionButton.disabled =
    !control.action || Boolean(activeOperation) || applicationBusy || busy;
  actionButton.classList.toggle("busy", busy);
}

function renderApplication() {
  const current = snapshot.application;
  const primary = byId("application-primary");
  const more = byId("application-more");
  const problem = byId("application-problem");
  renderApplicationMaintenance();
  renderVersion();
  renderMcpAccess();
  primary.classList.toggle("busy", applicationBusy);
  primary.disabled = applicationBusy || !current || Boolean(activeOperation);
  problem.classList.add("hidden");
  problem.textContent = "";

  if (!current) {
    setApplicationState("Checking…");
    byId("application-detail").textContent =
      "The manager is inspecting the application.";
    primary.textContent = "Please wait…";
    more.classList.add("hidden");
    return;
  }
  if (!current.installed) {
    setApplicationState("Not installed", "absent");
    byId("application-detail").textContent =
      "The app is your workspace. Local speech models are installed separately, or you can connect a remote provider later.";
    primary.textContent = setupGoal
      ? "Review installation"
      : "Choose your setup";
    primary.dataset.action = "install";
    more.classList.add("hidden");
    return;
  }
  if (current.component_state === "degraded") {
    setApplicationState("Needs repair", "degraded");
    byId("application-detail").textContent =
      "The application installation is incomplete. Your projects remain separate.";
    primary.textContent = "Review repair";
    primary.dataset.action = "repair";
    more.classList.add("hidden");
    problem.textContent = "Repair the application before trying to start it.";
    problem.classList.remove("hidden");
    return;
  }
  if (current.running && current.healthy) {
    setApplicationState("Installed and running", "present");
    byId("application-detail").textContent = "Your browser workspace is ready.";
    primary.textContent = applicationBusy ? "Opening…" : "Open Pandrator";
    primary.dataset.action = "launch";
    more.classList.remove("hidden");
    return;
  }
  if (current.running) {
    setApplicationState("Starting", "degraded");
    byId("application-detail").textContent =
      "The manager will finish starting the application and open it when healthy.";
    primary.textContent = applicationBusy ? "Starting…" : "Finish starting";
    primary.dataset.action = "launch";
    more.classList.remove("hidden");
    return;
  }
  setApplicationState("Installed", "present");
  byId("application-detail").textContent = "The application is stopped.";
  primary.textContent = applicationBusy ? "Starting…" : "Start Pandrator";
  primary.dataset.action = "launch";
  more.classList.add("hidden");
}

function updateNetworkFields() {
  const mode = byId("network-mode").value;
  const remote = mode !== "local";
  const proxy = mode === "https_proxy";
  for (const node of document.querySelectorAll(".network-remote-field")) {
    node.classList.toggle("hidden", !remote);
  }
  for (const node of document.querySelectorAll(".network-password-field")) {
    node.classList.toggle("hidden", !remote);
  }
  for (const node of document.querySelectorAll(".network-proxy-field")) {
    node.classList.toggle("hidden", !proxy);
  }
  const warning = byId("network-warning");
  warning.classList.toggle("hidden", !remote);
  if (mode === "private_network") {
    byId("network-mode-help").textContent =
      "Convenient on a trusted LAN or private VPN; traffic is not encrypted.";
    warning.textContent =
      "Private-network mode uses HTTP. Use it only on a network you trust; use the HTTPS option for public cloud addresses.";
    if (byId("network-bind-host").value === "127.0.0.1") {
      byId("network-bind-host").value = "0.0.0.0";
    }
    const candidates =
      snapshot.network?.application?.private_network_candidates || [];
    if (!byId("network-public-url").value.trim() && candidates.length) {
      byId("network-public-url").value = candidates[0].url;
    }
    byId("network-public-url-help").textContent = candidates.length
      ? "A private address detected on this computer is filled in for you. Change it only if you use another LAN hostname."
      : "No private IPv4 address was detected. Enter the LAN hostname or IP address you use from another device.";
  } else if (proxy) {
    byId("network-mode-help").textContent =
      "Recommended for pods, rented GPU machines, and internet-facing servers.";
    warning.textContent =
      "Only configure the number of reverse proxies you operate. The public URL must already terminate HTTPS.";
    byId("network-public-url-help").textContent =
      "Enter the exact HTTPS origin configured in your proxy or ingress.";
  } else {
    byId("network-mode-help").textContent =
      "Pandrator listens only on this computer.";
    byId("network-bind-host").value = "127.0.0.1";
    byId("network-public-url-help").textContent =
      "Pandrator is not exposed outside this computer.";
  }
  const application = snapshot.network?.application;
  if (application?.owner_authentication_initialized) {
    byId("network-password-help").textContent =
      "Leave blank to keep the current owner password.";
  } else if (mode === "private_network") {
    byId("network-password-help").textContent =
      "For safety, initialize the owner password on the server or use HTTPS; a password cannot be submitted over remote plain HTTP.";
  } else {
    byId("network-password-help").textContent =
      "Required before first network exposure; it is never saved by the manager.";
  }
  const installed = Boolean(snapshot.application?.installed);
  const save = byId("save-network");
  save.disabled =
    networkBusy || Boolean(activeOperation) || (remote && !installed);
  save.classList.toggle("busy", networkBusy);
  save.textContent = networkBusy ? "Saving…" : "Save access settings";
}

function renderNetwork() {
  const current = snapshot.network;
  if (!current) return;
  const application = current.application;
  const manager = current.manager;
  const accessLabel = application.remote_enabled
    ? application.mode === "https_proxy"
      ? "Available through HTTPS"
      : "Available on private network"
    : "This device only";
  byId("network-summary").textContent = accessLabel;
  byId("network-summary").className = `access-value${
    application.remote_enabled ? " remote" : ""
  }`;
  byId("network-maintenance-summary").textContent = accessLabel;
  byId("network-browser-url").textContent = application.remote_enabled
    ? `· ${application.browser_url}`
    : "";
  byId("manager-network-detail").textContent = manager.remote_enabled
    ? `Setup manager remote link: ${manager.browser_url}`
    : "The setup manager is currently available only on the server itself.";

  const editing =
    byId("network-details").contains(document.activeElement) || networkDirty;
  if (!networkInitialized || !editing) {
    byId("network-mode").value = application.mode;
    networkPreviousMode = application.mode;
    byId("network-port").value = String(application.port || 8097);
    byId("network-public-url").value = application.public_url || "";
    byId("network-bind-host").value = application.bind_host || "127.0.0.1";
    byId("network-proxy-hops").value = String(
      Math.max(1, Number(application.proxy_hops || 1)),
    );
    byId("network-trusted-hosts").value = (
      application.trusted_hosts || []
    ).join(", ");
    networkInitialized = true;
  }
  updateNetworkFields();
}

async function saveNetwork() {
  if (networkBusy) return;
  const mode = byId("network-mode").value;
  const remote = mode !== "local";
  const password = byId("network-owner-password").value;
  const confirmation = byId("network-owner-confirm").value;
  if (password !== confirmation) {
    showMessage("The owner password confirmation does not match.", true);
    return;
  }
  if (password && password.length < 10) {
    showMessage(
      "The owner password must contain at least 10 characters.",
      true,
    );
    return;
  }
  const publicUrl = byId("network-public-url").value.trim().replace(/\/+$/, "");
  if (remote) {
    const requiredScheme = mode === "https_proxy" ? "https://" : "http://";
    if (!publicUrl.toLowerCase().startsWith(requiredScheme)) {
      showMessage(
        `${stateLabel(mode)} access requires an address beginning with ${requiredScheme}`,
        true,
      );
      return;
    }
  }
  const port = Number(byId("network-port").value);
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    showMessage("Choose a Pandrator port between 1 and 65535.", true);
    return;
  }
  networkBusy = true;
  updateNetworkFields();
  try {
    const result = await requestJson("/v1/network/application", {
      method: "PUT",
      body: JSON.stringify({
        exposure: {
          mode,
          bind_host: remote ? byId("network-bind-host").value : "127.0.0.1",
          port,
          public_url: remote ? publicUrl : null,
          trusted_hosts: byId("network-trusted-hosts")
            .value.split(",")
            .map((value) => value.trim())
            .filter(Boolean),
          proxy_hops:
            mode === "https_proxy"
              ? Number(byId("network-proxy-hops").value)
              : 0,
          allow_insecure_remote: mode === "private_network",
        },
        owner_password: password || null,
        replace_owner_password: Boolean(
          password &&
          snapshot.network?.application?.owner_authentication_initialized,
        ),
        restart_if_running: true,
      }),
    });
    snapshot.network = result;
    byId("network-owner-password").value = "";
    byId("network-owner-confirm").value = "";
    networkDirty = false;
    await refresh();
    showMessage(
      remote
        ? `Pandrator access is configured at ${result.application.browser_url}.`
        : "Pandrator is restricted to this device.",
    );
  } catch (error) {
    showMessage(error.message, true);
  } finally {
    networkBusy = false;
    renderNetwork();
  }
}

function renderServices() {
  const root = byId("services");
  clear(root);
  for (const service of snapshot.services) {
    const component = snapshot.components.find(
      (item) =>
        item.definition.service_key === service.id ||
        item.definition.id === service.component_id,
    );
    const runtimeState = serviceRuntimeState(
      service,
      component?.inspection.state || "present",
    );
    const runtimeControl = runtimeControlFor(service, component);
    const label =
      {
        "pandrator.api": "Pandrator web app",
        "pandrator.mcp": "Pandrator MCP server",
        "pandrator.worker": "Pandrator background worker",
      }[service.id] ||
      component?.definition.label ||
      service.id;
    const row = document.createElement("div");
    row.className = "service-row";
    const copy = document.createElement("div");
    copy.append(
      text("strong", label),
      text("span", runtimeState.label, `engine-state ${runtimeState.state}`),
      text(
        "div",
        `${service.id}${service.process?.pid ? ` · PID ${service.process.pid}` : ""}`,
        "meta",
      ),
    );
    const controls = document.createElement("div");
    controls.className = "service-controls";
    controls.append(
      text("span", service.endpoint || "No endpoint", "service-endpoint"),
    );
    if (runtimeControl?.action) {
      const button = makeButton(
        runtimeControl.actionLabel,
        () => runtime(runtimeControl.serviceId, runtimeControl.action),
        "button secondary service-runtime-action",
      );
      button.disabled =
        Boolean(activeOperation) || runtimeBusy.has(runtimeControl.serviceId);
      button.classList.toggle(
        "busy",
        runtimeBusy.has(runtimeControl.serviceId),
      );
      button.setAttribute(
        "aria-label",
        `${runtimeControl.actionLabel} ${label}`,
      );
      controls.append(button);
    }
    row.append(copy, controls);
    root.append(row);
  }
  if (!snapshot.services.length) {
    root.append(text("p", "No managed services are registered.", "muted"));
  }
}

function activityLabel(event) {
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

// What a first installation went on without, and why; empty otherwise.
function leftOutMessage(operation) {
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
function failedStart(operation) {
  const failed = operation?.recovery?.failed_start;
  return failed && typeof failed === "object" ? failed : null;
}

function failedStartMessage(operation) {
  const failed = failedStart(operation);
  return failed?.explanation || failed?.message || "Pandrator did not start.";
}

function joinNames(names) {
  return names.length > 1
    ? `${names.slice(0, -1).join(", ")} and ${names.at(-1)}`
    : names[0] || "";
}

/** Whether an installation went on without an engine that failed. */
function wentOnWithout(operation) {
  return (
    operation?.state === "succeeded" &&
    Object.keys(operation.recovery?.left_out || {}).length > 0
  );
}

function renderActivity() {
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
    label: `${stateLabel(operation.kind)} · ${stateLabel(operation.state)} · ${Math.round(operation.progress * 100)}%`,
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
        new Date(second.created_at || 0) - new Date(first.created_at || 0),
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
function renderRemoval() {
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

function renderActiveOperation() {
  const panel = byId("active-operation");
  if (!activeOperation || terminalStates.has(activeOperation.state)) {
    panel.classList.add("hidden");
    document.body.classList.remove("operation-running");
    return;
  }
  panel.classList.remove("hidden");
  document.body.classList.add("operation-running");
  const cancelling = cancelledOperationId === activeOperation.id;
  const undoing = activeOperation.state === "rolling_back";
  byId("operation-title").textContent = cancelling
    ? "Cancelling"
    : operationTitles[activeOperation.kind] || stateLabel(activeOperation.kind);
  byId("operation-detail").textContent = undoing
    ? "Putting back what was there before."
    : activeOperation.recovery?.detail || stateLabel(activeOperation.state);
  byId("operation-progress").value = Number(activeOperation.progress || 0);
  byId("cancel-operation").disabled = cancelling || undoing;
}

function focusActiveOperation() {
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

function failedTask() {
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
function failureOf(operation) {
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

function renderOperationFailure() {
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
  byId("retry-failed").disabled = Boolean(activeOperation);
  byId("failure-code").textContent =
    failure.code || task?.error?.code || "unknown";
  byId("failure-operation-id").textContent = failedOperation.id;
  byId("failure-task").textContent = task
    ? `${task.task?.label || stateLabel(task.task?.id)} (${task.task?.id})`
    : "No failed task was retained";
  panel.classList.remove("hidden");
}

async function updateFailureContext() {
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

async function retryFailedOperation() {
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

function focusOperationFailure() {
  renderOperationFailure();
  const panel = byId("operation-failure");
  if (panel.classList.contains("hidden")) return;
  window.requestAnimationFrame(() => {
    panel.scrollIntoView({ behavior: "smooth", block: "center" });
    panel.focus({ preventScroll: true });
  });
}

function issueSummary() {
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

async function copyIssueSummary() {
  const summary = issueSummary();
  if (!summary) return;
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(summary);
    } else {
      const temporary = document.createElement("textarea");
      temporary.value = summary;
      temporary.setAttribute("readonly", "");
      temporary.style.position = "fixed";
      temporary.style.opacity = "0";
      document.body.append(temporary);
      temporary.select();
      document.execCommand("copy");
      temporary.remove();
    }
    showMessage("Issue summary copied. Attach the diagnostic bundle as well.");
  } catch (error) {
    showMessage(
      `The issue summary could not be copied: ${error.message}`,
      true,
    );
  }
}

async function downloadDiagnostics(event) {
  const button = event?.currentTarget;
  if (button) {
    button.disabled = true;
    button.classList.add("busy");
  }
  try {
    const response = await send("/v1/diagnostics/bundle", {
      headers: { Accept: "application/zip" },
    });
    if (!response.ok) {
      const payload = await response.json().catch(() => ({}));
      throw new Error(
        payload.error?.message || `Manager returned HTTP ${response.status}.`,
      );
    }
    const disposition = response.headers.get("Content-Disposition") || "";
    const match = disposition.match(/filename="?([^";]+)"?/i);
    const filename = match?.[1] || "pandrator-diagnostics.zip";
    const url = URL.createObjectURL(await response.blob());
    const link = document.createElement("a");
    link.href = url;
    link.download = filename;
    document.body.append(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 0);
    showMessage(
      "Diagnostic bundle downloaded. Review it before attaching it to an issue.",
    );
  } catch (error) {
    showMessage(`Diagnostics could not be downloaded: ${error.message}`, true);
  } finally {
    if (button) {
      button.classList.remove("busy");
      button.disabled = false;
    }
  }
}

/**
 * Start Pandrator. Its first start can take minutes and the answer may get
 * lost meanwhile: asking again with the same key starts nothing twice.
 */
async function launchApplication() {
  const key = idempotencyKey();
  const giveUp = Date.now() + 2 * 60 * 1000;
  for (;;) {
    try {
      return await requestJson("/v1/application/launch", {
        method: "POST",
        headers: { "Idempotency-Key": key },
        body: JSON.stringify({}),
      });
    } catch (error) {
      if (error.code !== UNREACHABLE || Date.now() > giveUp) throw error;
      await new Promise((resolve) => window.setTimeout(resolve, 3000));
    }
  }
}

async function finishPendingInstall() {
  if (!pendingInstallOperationId || finishingInstall) return;
  const operation = snapshot.operations.find(
    (item) => item.id === pendingInstallOperationId,
  );
  if (!operation || !terminalStates.has(operation.state)) return;
  if (operation.state !== "succeeded") {
    pendingInstallOperationId = "";
    pendingPostInstallAccess = null;
    // The panel says what happened, and offers to try again.
    showMessage("");
    focusOperationFailure();
    return;
  }
  finishingInstall = true;
  const access = pendingPostInstallAccess;
  pendingInstallOperationId = "";
  pendingPostInstallAccess = null;
  let accessWarning = "";
  try {
    showMessage("Starting Pandrator. The first start can take a few minutes.");
    if (access) {
      try {
        await requestJson("/v1/network/application", {
          method: "PUT",
          body: JSON.stringify(access),
        });
      } catch (error) {
        accessWarning = ` Access settings need attention: ${error.message}`;
      }
    }
    const result = await launchApplication();
    if (wentOnWithout(operation)) {
      // Stay here: this page is where it can be tried again.
      showMessage(
        `Pandrator is installed and running.${accessWarning}`,
        Boolean(accessWarning),
      );
      focusOperationFailure();
      return;
    }
    if (result.launch_url) {
      window.location.assign(result.launch_url);
      return;
    }
    showMessage(`Pandrator is installed and running.${accessWarning}`);
  } catch (error) {
    showMessage(
      `Pandrator is installed, but could not be opened automatically: ${error.message}${accessWarning}`,
      true,
    );
  } finally {
    finishingInstall = false;
  }
}

function renderReleaseStatus() {
  const root = byId("release-status");
  clear(root);
  const current = snapshot.releases?.current || {};
  const labels = Object.values(current)
    .map(
      (release) =>
        `${release.product || "product"} ${release.version || "unknown version"}`,
    )
    .join(" · ");
  root.append(
    text(
      "p",
      labels || "No signed release has been accepted in this workspace.",
      "meta",
    ),
  );
}

/** What the page shows, and where it is read. */
const SOURCES = {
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
const READ_TIMEOUT_MS = 30_000;
/** What the last reading failed with, taken back once one succeeds. */
let readProblem = "";

/**
 * Read everything the page shows. A part that cannot be read keeps its last
 * state, so one slow answer does not stop the progress of an installation.
 */
async function readSnapshot() {
  const names = Object.keys(SOURCES);
  const read = (path) =>
    requestJson(path, { signal: AbortSignal.timeout(READ_TIMEOUT_MS) });
  const [computer, ...answers] = await Promise.all([
    // Only the verdicts need it: the page works without them.
    read("/v1/computer").catch(() => null),
    ...names.map((name) =>
      read(SOURCES[name][0]).then(
        (answer) => ({ value: SOURCES[name][1](answer) }),
        (error) => ({ error }),
      ),
    ),
  ]);
  const failed = answers.map((answer) => answer.error).filter(Boolean);
  const expired = failed.find(
    (error) => error.code === "authentication_required",
  );
  if (expired) throw expired;
  // Without these two there is nothing to say about the Manager or its work,
  // and at first there is no earlier state to keep.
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
  return { next, problem: failed[0]?.message || "" };
}

/** Say what cannot be read, and take it back when it can be read again. */
function showReadProblem(problem) {
  if (problem) showMessage(problem, true);
  else if (readProblem && byId("message").textContent === readProblem)
    showMessage("");
  readProblem = problem;
}

async function refresh() {
  refreshQueued = true;
  if (refreshInFlight) return refreshInFlight;
  refreshInFlight = (async () => {
    try {
      while (refreshQueued) {
        refreshQueued = false;
        const { next, problem } = await readSnapshot();
        snapshot = next;
        showReadProblem(problem);
        const wasChanging = Boolean(activeOperation);
        activeOperation =
          snapshot.operations.find(
            (operation) => !terminalStates.has(operation.state),
          ) || null;
        if (wasChanging && !activeOperation) updatesAskedAt = 0;
        await updateFailureContext();
        byId("status").textContent = JSON.stringify(snapshot.status, null, 2);
        setManagerHealth("ready", "Manager ready");
        renderApplication();
        renderNetwork();
        renderCatalogue();
        renderServices();
        renderActivity();
        renderReleaseStatus();
        renderActiveOperation();
        renderOperationFailure();
        await finishPendingInstall();
      }
    } catch (error) {
      showReadProblem(
        error.code === UNREACHABLE
          ? `${error.message} Trying again every few seconds.`
          : error.message,
      );
      if (error.code === "authentication_required") {
        pollingStopped = true;
        if (refreshTimer) window.clearTimeout(refreshTimer);
        blockManagerAccess(error.message);
      } else {
        setManagerHealth("error", "Manager unavailable");
      }
    } finally {
      refreshInFlight = null;
    }
  })();
  return refreshInFlight;
}

async function poll() {
  if (pollingStopped) return;
  await refresh();
  void readUpdates();
  if (!pollingStopped) {
    refreshTimer = window.setTimeout(poll, 2500);
  }
}

function desiredFor(component, present = true) {
  const state = controlsFor(component);
  const options = {
    ...(component.desired?.options || {}),
    ...state.options,
    start_after_install: present,
  };
  if (Array.isArray(state.options?.models)) {
    options.models = [...state.options.models];
  }
  return {
    present,
    compute: state.compute || component.desired?.compute || "auto",
    quantization: state.quantization || null,
    options,
  };
}

async function createPlan(kind, desired, title) {
  try {
    const operationPlan = await requestJson("/v1/plans", {
      method: "POST",
      body: JSON.stringify({
        kind,
        desired,
        expected_revision: snapshot.status.configuration_revision,
      }),
    });
    showPlan(operationPlan, title);
  } catch (error) {
    showMessage(error.message, true);
  }
}

/** A component as people know it: for audio.cpp that is its model. */
function shortName(component) {
  const models = controlsFor(component).options?.models || [];
  if (component.definition.id !== "audio_cpp" || !models.length)
    return component.definition.label;
  return models.length === 1
    ? rowOf(models[0])?.name || models[0]
    : `${models.length} models`;
}

async function planSelection() {
  const selected = snapshot.components.filter(
    (component) => selectable(component) && controlsFor(component).selected,
  );
  if (!selected.length) {
    showMessage("Select at least one item to install.", true);
    return;
  }
  const desired = Object.fromEntries(
    selected.map((component) => [
      component.definition.id,
      desiredFor(component, true),
    ]),
  );
  await createPlan(
    "install",
    desired,
    selected.length > 2
      ? `Install ${selected.length} programs`
      : `Install ${selected.map(shortName).join(" and ")}`,
  );
}

async function planComponent(component, kind) {
  await createPlan(
    kind,
    {
      [component.definition.id]: desiredFor(component, kind !== "remove"),
    },
    `${stateLabel(kind)} ${component.definition.label}`,
  );
}

function selectedPlanAccessMode() {
  return (
    document.querySelector('input[name="plan-access-mode"]:checked')?.value ||
    "local"
  );
}

function updatePlanAccessFields() {
  const mode = selectedPlanAccessMode();
  byId("plan-lan-fields").classList.toggle(
    "hidden",
    mode !== "private_network",
  );
  byId("plan-https-fields").classList.toggle("hidden", mode !== "https_proxy");
  byId("plan-password-fields").classList.toggle("hidden", mode === "local");
}

function preparePlanAccess() {
  const root = byId("plan-access");
  const includesPandrator =
    selectedPlan?.kind === "install" &&
    Boolean(selectedPlan.desired?.pandrator?.present);
  root.classList.toggle("hidden", !includesPandrator);
  if (!includesPandrator) return;

  const application = snapshot.network?.application || {};
  const currentMode = application.mode || "local";
  const selected =
    document.querySelector(
      `input[name="plan-access-mode"][value="${currentMode}"]`,
    ) ||
    document.querySelector('input[name="plan-access-mode"][value="local"]');
  selected.checked = true;
  byId("plan-remote-access").open = currentMode !== "local";

  const candidates = application.private_network_candidates || [];
  const candidateSelect = byId("plan-lan-candidate");
  clear(candidateSelect);
  if (candidates.length) {
    for (const candidate of candidates) {
      const option = document.createElement("option");
      option.value = candidate.url;
      option.textContent = `${candidate.url} · ${candidate.interface}`;
      candidateSelect.append(option);
    }
  } else {
    const option = document.createElement("option");
    option.value = "";
    option.textContent = "No private IPv4 address detected";
    candidateSelect.append(option);
  }
  byId("plan-lan-url").value =
    currentMode === "private_network" ? application.public_url || "" : "";
  byId("plan-https-url").value =
    currentMode === "https_proxy" ? application.public_url || "" : "";
  byId("plan-owner-password").value = "";
  byId("plan-owner-confirm").value = "";
  updatePlanAccessFields();
}

function collectPlanAccess() {
  if (byId("plan-access").classList.contains("hidden")) return null;
  const mode = selectedPlanAccessMode();
  const application = snapshot.network?.application || {};
  const port = Number(application.port || 8097);
  const password = byId("plan-owner-password").value;
  const confirmation = byId("plan-owner-confirm").value;
  if (password !== confirmation) {
    throw new Error("The owner password confirmation does not match.");
  }
  if (password && password.length < 10) {
    throw new Error("The owner password must contain at least 10 characters.");
  }
  if (
    mode !== "local" &&
    !application.owner_authentication_initialized &&
    !password
  ) {
    throw new Error(
      "Choose an owner password before making Pandrator available to other devices.",
    );
  }

  let publicUrl = null;
  if (mode === "private_network") {
    publicUrl =
      byId("plan-lan-url").value.trim() ||
      byId("plan-lan-candidate").value.trim();
    if (!publicUrl.toLowerCase().startsWith("http://")) {
      throw new Error(
        "Choose a detected LAN address or enter one beginning with http://.",
      );
    }
  } else if (mode === "https_proxy") {
    publicUrl = byId("plan-https-url").value.trim().replace(/\/+$/, "");
    if (!publicUrl.toLowerCase().startsWith("https://")) {
      throw new Error(
        "Enter the HTTPS address provided by your proxy or ingress.",
      );
    }
  }
  return {
    exposure: {
      mode,
      bind_host:
        mode === "private_network"
          ? "0.0.0.0"
          : mode === "https_proxy"
            ? "127.0.0.1"
            : "127.0.0.1",
      port,
      public_url: publicUrl,
      trusted_hosts: [],
      proxy_hops: mode === "https_proxy" ? 1 : 0,
      allow_insecure_remote: mode === "private_network",
    },
    owner_password: password || null,
    replace_owner_password: Boolean(
      password && application.owner_authentication_initialized,
    ),
    restart_if_running: true,
  };
}

function renderPlanItems(plan) {
  const root = byId("plan-items");
  clear(root);
  for (const [id, desired] of Object.entries(plan.desired || {})) {
    const component = snapshot.components.find(
      (item) => item.definition.id === id,
    );
    if (!component || id === "pixi") continue;
    const tasks = (plan.tasks || []).filter((task) => task.component_id === id);
    const item = document.createElement("section");
    item.className = "plan-item";
    item.append(
      text(
        "h3",
        id === "audio_cpp"
          ? "audio.cpp, the program that runs the models"
          : component.definition.label,
      ),
    );
    if (!desired.present || !tasks.length)
      item.append(
        text(
          "p",
          desired.present ? "Already installed, no changes" : "Will be removed",
          "meta",
        ),
      );
    if (desired.present) {
      // Read the immutable plan, never the controls behind the dialog.
      const options = desired.options || {};
      for (const model of selectedModelPackages(component, options)) {
        if (id === "audio_cpp") {
          item.append(planModel(model.id));
          continue;
        }
        item.append(text("strong", model.label, "model-name"));
        if (modelPurpose(model))
          item.append(text("p", modelPurpose(model), "meta"));
        if (id === "crispasr")
          item.append(
            text(
              "p",
              `Downloaded on first use${model.estimated_download_bytes ? ` · model estimate ${bytes(model.estimated_download_bytes)}` : ""}. This is separate from the installation download below.`,
              "meta",
            ),
          );
      }
      if (id === "audio_cpp") {
        const removed = installedModels(component).filter(
          (model) => !(options.models || []).includes(model),
        );
        for (const modelId of removed) {
          item.append(text("p", `Removed: ${namedModels([modelId])}`, "meta"));
        }
      }
      for (const option of component.definition.install_options || []) {
        if (!optionConcerns(option, options.models)) continue;
        const value =
          option.state_field === "quantization"
            ? desired.quantization || option.default
            : options[option.key] || option.default;
        const choice = option.choices.find((entry) => entry.value === value);
        item.append(
          text("p", `${option.label}: ${choice?.label || value}`, "meta"),
        );
      }
      if (id !== "pandrator") {
        const compute = component.compute_choices.find(
          (entry) => entry.value === desired.compute,
        );
        const effective = tasks.find((task) => task.inputs?.effective_compute)
          ?.inputs.effective_compute;
        item.append(
          text(
            "p",
            `Works with: ${effective ? stateLabel(effective).toUpperCase() : compute?.label || desired.compute || "Automatic"}`,
            "meta",
          ),
        );
      }
    }
    root.append(item);
  }
}

/** One model in the review: will it run, and may the result be sold? */
function planModel(modelId) {
  const row = rowOf(modelId);
  const fit = modelVerdict(modelId);
  const node = document.createElement("div");
  node.className = "plan-model";
  node.append(text("strong", namedModels([modelId]), "model-name"));
  if (fit.level === "card")
    node.append(
      text(
        "p",
        `${fit.text}. ${fit.detail}. It will probably stop with an error here.`,
        "problem",
      ),
    );
  else
    node.append(
      text("p", [fit.text, fit.detail].filter(Boolean).join(". "), "meta"),
    );
  const caution = PandratorModelGroups.cautionFor(
    row?.versions.find((item) => item.id === modelId)?.measured,
  );
  if (caution) node.append(text("p", `${caution}.`, "problem"));
  const licence = row?.licence;
  if (licence === "noncommercial")
    node.append(
      text(
        "p",
        `${row.name} is for non-commercial use only. Do not use it for something you sell.`,
        "problem",
      ),
    );
  else if (licence === "permitted_with_attribution")
    node.append(
      text(
        "p",
        "Its licence asks you to name the authors where you publish the result.",
        "meta",
      ),
    );
  else if (licence && licence !== "permitted")
    node.append(
      text(
        "p",
        licence === "conditional"
          ? "Its licence has conditions. Read it before you publish or sell the result."
          : "Its licence is unclear. Ask the authors before you publish or sell the result.",
        "meta",
      ),
    );
  return node;
}

/** Folder, need and free space in one line, red when it does not fit. */
function planSpace(plan) {
  const disk = (plan.preflight || []).find(
    (check) => check.code === "disk.headroom",
  );
  const free = disk?.details?.free_bytes ?? snapshot.computer?.free_bytes;
  const folder = disk?.details?.workspace || snapshot.computer?.workspace;
  const parts = [];
  if (plan.estimated_download_bytes)
    parts.push(`about ${bytes(plan.estimated_download_bytes)} to download`);
  if (plan.estimated_disk_bytes)
    parts.push(`about ${bytes(plan.estimated_disk_bytes)} on the disk`);
  if (free) parts.push(`${bytes(free)} free`);
  if (folder) parts.push(`in ${folder}`);
  if (!parts.length) return null;
  const line = parts.join(" · ");
  return text("div", line.charAt(0).toUpperCase() + line.slice(1));
}

function showPlanError(message) {
  byId("plan-error").textContent = message;
  byId("plan-error").classList.toggle("hidden", !message);
}

function purgeSentence(uninstall) {
  const data = uninstall.user_data || {};
  const what = data.projects
    ? `${data.projects} ${data.projects === 1 ? "project" : "projects"} and all`
    : "all projects,";
  const size = data.bytes
    ? ` (${data.bytes_at_least ? "more than " : ""}${bytes(data.bytes)})`
    : "";
  return `This deletes ${what} voices and recordings${data.path ? ` in ${data.path}` : ""}${size}. It cannot be undone.`;
}

function showPlan(plan, title = "") {
  if (planSubmitting) return;
  selectedPlan = plan;
  selectedPlanAttempt = null;
  selectedPlanTitle = title || stateLabel(plan.kind);
  byId("plan-title").textContent = selectedPlanTitle;
  showPlanError("");
  byId("plan-technical").open = false;
  renderPlanItems(plan);
  preparePlanAccess();
  const summary = byId("plan-summary");
  clear(summary);
  const space = planSpace(selectedPlan);
  if (space) summary.append(space);
  const impacts = selectedPlan.impacts || {};
  if (impacts.release) {
    summary.append(
      text(
        "div",
        `${impacts.release.product} ${impacts.release.version} · sequence ${impacts.release.sequence}`,
      ),
    );
  }
  if (impacts.uninstall) {
    summary.append(
      text(
        "div",
        impacts.uninstall.purge_data
          ? purgeSentence(impacts.uninstall)
          : "Your projects, voices and settings stay on this computer.",
      ),
    );
    if (impacts.uninstall.export_data) {
      summary.append(text("div", `Export: ${impacts.uninstall.export_data}`));
    }
  }

  const tasks = byId("plan-tasks");
  clear(tasks);
  for (const task of selectedPlan.tasks || []) {
    tasks.append(text("li", task.label));
  }
  if (!(selectedPlan.tasks || []).length) {
    tasks.append(text("li", "No changes are required."));
  }

  const confirmations = byId("plan-confirmations");
  clear(confirmations);
  const notices = new Set();
  for (const check of selectedPlan.preflight || []) {
    if (check.status === "pass") continue;
    // What may stop or spoil the installation is read before the button.
    if (check.status === "error" || check.code === "disk.headroom") {
      confirmations.append(text("div", check.message, "problem"));
    } else if (
      !String(check.message).includes("signed, digest-pinned artifact")
    ) {
      notices.add(String(check.message));
    }
  }
  for (const confirmation of selectedPlan.confirmations || []) {
    const row = document.createElement("div");
    row.append(text("div", confirmation.message));
    if (confirmation.url) {
      const link = text("a", "Review licence");
      link.href = confirmation.url;
      link.target = "_blank";
      link.rel = "noreferrer";
      row.append(link);
    }
    confirmations.append(row);
  }
  for (const warning of selectedPlan.warnings || []) {
    const message = String(warning);
    if (!message.includes("signed, digest-pinned artifact")) {
      notices.add(message);
    }
  }
  if (notices.size) {
    const group = document.createElement("details");
    group.className = "plan-notices";
    group.append(
      text(
        "summary",
        `${notices.size} ${notices.size === 1 ? "note" : "notes"} about this installation`,
      ),
    );
    const list = document.createElement("ul");
    for (const notice of notices) list.append(text("li", notice));
    group.append(list);
    confirmations.append(group);
  }
  const purge = Boolean(impacts.uninstall?.purge_data);
  const needsLargerCard = (
    selectedPlan.desired?.audio_cpp?.options?.models || []
  ).some((id) => modelVerdict(id).level === "card");
  byId("confirm-plan").textContent =
    {
      install: needsLargerCard ? "Install anyway" : "Install",
      update: "Apply the changes",
      repair: "Repair",
      remove: "Remove",
      uninstall: purge ? "Delete everything" : "Uninstall Pandrator",
    }[plan.kind] || "Apply the changes";
  byId("confirm-plan").classList.toggle("danger", purge);
  if (purge) {
    const label = text("label", "Type delete to confirm");
    const typed = document.createElement("input");
    typed.id = "confirm-purge";
    typed.autocomplete = "off";
    typed.addEventListener("input", () => {
      byId("confirm-plan").disabled =
        typed.value.trim().toLowerCase() !== "delete";
    });
    label.append(typed);
    confirmations.append(label);
  }
  byId("confirm-plan").disabled =
    purge ||
    !(selectedPlan.tasks || []).length ||
    (selectedPlan.preflight || []).some((check) => check.status === "error");
  byId("plan-dialog").showModal();
}

async function executePlan() {
  if (!selectedPlan || planSubmitting) return;
  let postInstallAccess;
  try {
    postInstallAccess = collectPlanAccess();
  } catch (error) {
    showPlanError(error.message);
    return;
  }
  const body = JSON.stringify({
    plan_id: selectedPlan.id,
    plan_digest: selectedPlan.digest,
    accepted_confirmations: (selectedPlan.confirmations || []).map(
      (confirmation) => confirmation.key,
    ),
  });
  // A manual retry must recover an acceptance whose response may have been lost.
  if (selectedPlanAttempt?.body !== body) {
    selectedPlanAttempt = { body, key: idempotencyKey() };
  }
  showPlanError("");
  planSubmitting = true;
  const dialog = byId("plan-dialog");
  const enabledControls = [
    ...dialog.querySelectorAll("button, input, select"),
  ].filter((control) => !control.disabled);
  for (const control of enabledControls) control.disabled = true;
  dialog.setAttribute("aria-busy", "true");
  const confirm = byId("confirm-plan");
  confirm.classList.add("busy");
  try {
    activeOperation = await requestJson("/v1/operations", {
      method: "POST",
      headers: { "Idempotency-Key": selectedPlanAttempt.key },
      body: selectedPlanAttempt.body,
    });
    const kind = activeOperation.kind;
    if (postInstallAccess) {
      pendingInstallOperationId = activeOperation.id;
      pendingPostInstallAccess = postInstallAccess;
    }
    closePlan({ force: true });
    focusActiveOperation();
    if (kind === "uninstall") {
      pollingStopped = true;
      if (refreshTimer !== null) window.clearTimeout(refreshTimer);
      refreshTimer = null;
      renderRemoval();
    } else {
      showMessage("");
    }
  } catch (error) {
    showPlanError(error.message);
  } finally {
    planSubmitting = false;
    dialog.removeAttribute("aria-busy");
    confirm.classList.remove("busy");
    if (csrf) {
      for (const control of enabledControls) control.disabled = false;
    }
  }
}

function closePlan({ force = false } = {}) {
  if (planSubmitting && !force) return;
  selectedPlan = null;
  selectedPlanAttempt = null;
  selectedPlanTitle = "";
  byId("plan-owner-password").value = "";
  byId("plan-owner-confirm").value = "";
  byId("plan-dialog").close();
}

async function applicationPrimary() {
  const action = byId("application-primary").dataset.action;
  if (action === "install") {
    if (
      !setupGoal &&
      !snapshot.components.some(
        (item) =>
          item.definition.id !== "pandrator" && controlsFor(item).selected,
      )
    ) {
      byId("guided-setup").scrollIntoView({
        behavior: "smooth",
        block: "start",
      });
      byId("setup-goals")
        .querySelector("button:not(:disabled)")
        ?.focus({ preventScroll: true });
      return;
    }
    const component = pandratorComponent();
    if (component) {
      controlsFor(component).selected = true;
      updateSelectionSummary();
      await planSelection();
    }
    return;
  }
  if (action === "repair") {
    const component = pandratorComponent();
    if (component) await planComponent(component, "repair");
    return;
  }
  if (action === "launch") {
    await applicationAction("launch");
  }
}

async function applicationAction(action) {
  if (applicationBusy) return;
  applicationBusy = true;
  renderApplication();
  try {
    const result =
      action === "launch"
        ? await launchApplication()
        : await requestJson(`/v1/application/${action}`, {
            method: "POST",
            body: JSON.stringify({}),
          });
    if (action === "launch" && result.launch_url) {
      // Same-tab navigation is reliable even when popup blockers reject a
      // window opened after an asynchronous start.
      window.location.assign(result.launch_url);
      return;
    }
    await refresh();
    showMessage(
      action === "stop"
        ? "Pandrator stopped. The manager remains available."
        : `Pandrator ${action} completed.`,
    );
  } catch (error) {
    const repairHint =
      error.code === "application_runtime_missing"
        ? " Review a Pandrator repair below to create its private runtime."
        : "";
    showMessage(`${error.message}${repairHint}`, true);
    await refresh();
  } finally {
    applicationBusy = false;
    renderApplication();
  }
}

async function runtime(serviceId, action) {
  if (runtimeBusy.has(serviceId)) return;
  runtimeBusy.add(serviceId);
  renderMcpAccess();
  renderCatalogue();
  renderServices();
  try {
    await requestJson(`/v1/runtime/${action}`, {
      method: "POST",
      body: JSON.stringify({ service_ids: [serviceId] }),
    });
    await refresh();
    const component = snapshot.components.find(
      (item) =>
        item.definition.service_key === serviceId ||
        item.definition.id ===
          snapshot.services.find((service) => service.id === serviceId)
            ?.component_id,
    );
    const label =
      {
        "pandrator.api": "Pandrator web app",
        "pandrator.mcp": "Pandrator MCP server",
        "pandrator.worker": "Pandrator background worker",
      }[serviceId] ||
      component?.definition.label ||
      serviceId;
    showMessage(
      action === "stop" ? `${label} stopped.` : `${label} is starting.`,
    );
  } catch (error) {
    showMessage(error.message, true);
    await refresh();
  } finally {
    runtimeBusy.delete(serviceId);
    renderMcpAccess();
    renderCatalogue();
    renderServices();
  }
}

async function cancelOperation() {
  if (!activeOperation) return;
  const id = activeOperation.id;
  cancelledOperationId = id;
  renderActiveOperation();
  try {
    await requestJson(
      `/v1/operations/${encodeURIComponent(activeOperation.id)}/cancel`,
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

function count(number, one, many) {
  return `${number} ${number === 1 ? one : many}`;
}

function renderDoctor(report) {
  const root = byId("doctor-summary");
  clear(root);
  root.classList.remove("muted");
  root.append(
    text(
      "p",
      report.healthy
        ? "Nothing is broken."
        : `${count(report.summary?.error || 0, "problem", "problems")} to repair.`,
    ),
  );
  const actionable = (report.checks || []).filter(
    (check) => check.status !== "pass",
  );
  for (const check of actionable) {
    const row = document.createElement("div");
    row.className = `diagnostic-row ${check.status}`;
    const copy = document.createElement("div");
    copy.append(
      text("strong", check.status === "error" ? "Problem" : "Worth knowing"),
      text("p", check.message, "meta"),
    );
    row.append(copy);
    if (
      check.repairable &&
      String(check.repair_target || "").startsWith("component:")
    ) {
      const componentId = check.repair_target.slice("component:".length);
      const component = snapshot.components.find(
        (item) => item.definition.id === componentId,
      );
      if (
        component &&
        component.definition.supported_actions.includes("repair")
      ) {
        row.append(
          makeButton(
            "Review repair",
            () => planComponent(component, "repair"),
            "button secondary",
          ),
        );
      }
    }
    const details = document.createElement("details");
    details.append(
      text("summary", "Details"),
      text(
        "pre",
        `${check.id}\n${JSON.stringify(check.details || {}, null, 2)}`,
      ),
    );
    row.append(details);
    root.append(row);
  }
  if (!actionable.length) {
    root.append(text("p", "Every check passed.", "muted"));
  }
}

async function runDoctor() {
  try {
    const report = await requestJson("/v1/doctor");
    renderDoctor(report);
    showMessage(
      report.healthy
        ? "Diagnostics completed without errors."
        : "Diagnostics found issues. Review the details and repair targets.",
      !report.healthy,
    );
  } catch (error) {
    showMessage(error.message, true);
  }
}

function renderLegacy(payload) {
  const root = byId("legacy-status");
  clear(root);
  const report = payload?.report;
  if (!payload?.available || !report) {
    root.append(text("p", "No older installation was found.", "muted"));
    return;
  }
  root.append(
    text(
      "p",
      report.valid
        ? `Recognised: ${count(report.positively_identified?.length || 0, "component", "components")}`
        : "Its settings file is damaged and can only be set aside",
    ),
  );
  const data = report.legacy_data || {};
  if (!data.error) {
    root.append(
      text(
        "p",
        `Your files there: ${data.file_count || 0}, ${bytes(data.size_bytes || 0)}. They stay where they are.`,
        "meta",
      ),
    );
  }
  const identified = report.positively_identified || [];
  if (report.valid && identified.length) {
    const review = document.createElement("div");
    review.className = "legacy-review";
    review.append(text("h4", "Detected components"));
    const list = document.createElement("ul");
    list.className = "legacy-component-list";
    for (const componentId of identified) {
      const component = snapshot.components.find(
        (item) => item.definition?.id === componentId,
      );
      const desired = report.desired?.[componentId] || {};
      const details = [];
      if (desired.compute)
        details.push(stateLabel(desired.compute).toUpperCase());
      if (desired.quantization)
        details.push(String(desired.quantization).toUpperCase());
      if (desired.options?.model_size) {
        details.push(String(desired.options.model_size).toUpperCase());
      }
      if (
        Array.isArray(desired.options?.models) &&
        desired.options.models.length
      ) {
        details.push(desired.options.models.join(", "));
      }
      if (desired.options?.engine)
        details.push(stateLabel(desired.options.engine));
      const item = document.createElement("li");
      item.append(
        text("strong", component?.definition?.label || stateLabel(componentId)),
      );
      if (details.length)
        item.append(text("span", details.join(" · "), "meta"));
      list.append(item);
    }
    review.append(list);
    root.append(review);
  }
  for (const warning of report.warnings || []) {
    root.append(text("p", warning, "problem"));
  }
  const unknown = report.unknown_paths || [];
  if (unknown.length) {
    const details = document.createElement("details");
    details.className = "legacy-unknown";
    const summary = text(
      "summary",
      `Not recognised, left as they are: ${unknown.length}`,
    );
    details.append(summary);
    const list = document.createElement("ul");
    for (const path of unknown) list.append(text("li", path));
    details.append(list);
    root.append(details);
  }
  if (report.already_imported) {
    root.append(
      text("p", "This installation has already been imported.", "meta"),
    );
    return;
  }
  root.append(
    makeButton(
      report.valid ? "Import it" : "Set the damaged file aside",
      () => importLegacy(report),
      "button secondary",
    ),
  );
}

async function inspectLegacy() {
  try {
    renderLegacy(await requestJson("/v1/legacy"));
  } catch (error) {
    showMessage(error.message, true);
  }
}

async function importLegacy(report) {
  if (
    !window.confirm(
      report.valid
        ? "Take over what this older installation has?"
        : "Set the damaged settings file aside?",
    )
  ) {
    return;
  }
  try {
    const result = await requestJson("/v1/legacy/import", {
      method: "POST",
      body: JSON.stringify({
        source_digest: report.source_digest,
        confirmed: true,
      }),
    });
    renderLegacy({
      available: true,
      report: { ...result.report, already_imported: true },
    });
    await refresh();
    showMessage(
      result.restart_manager_required
        ? "Imported. Restart the Manager before starting what was imported."
        : "Imported.",
    );
  } catch (error) {
    showMessage(error.message, true);
  }
}

async function reviewRelease() {
  const selected = byId("release-manifest").files?.[0];
  if (!selected) {
    showMessage("Choose the release file first.", true);
    return;
  }
  if (selected.size > 1024 * 1024) {
    showMessage("This is not a release file: it is larger than 1 MB.", true);
    return;
  }
  try {
    const manifest = JSON.parse(await selected.text());
    if (!manifest || Array.isArray(manifest) || typeof manifest !== "object") {
      throw new Error("This is not a release file.");
    }
    const operationPlan = await requestJson("/v1/releases/plans", {
      method: "POST",
      body: JSON.stringify({
        manifest,
        expected_revision: snapshot.status.configuration_revision,
        offline: byId("release-offline").checked,
        start_after_activation: !byId("release-keep-stopped").checked,
      }),
    });
    showPlan(operationPlan, "Activate signed update");
  } catch (error) {
    showMessage(error.message, true);
  }
}

async function checkManagerUpdate() {
  const status = byId("manager-update-status");
  if (managerUpdateBusy || activeOperation) return;
  managerUpdateBusy = true;
  managerUpdateAnswered = true;
  renderApplicationMaintenance();
  status.textContent = "Looking for a newer version…";
  try {
    const update = await requestJson("/v1/releases/manager-update");
    if (update.status !== "available" || !update.manifest) {
      status.textContent = `Version ${update.current_version}, up to date.`;
      return;
    }
    status.textContent = `Version ${update.version} is available.`;
    const operationPlan = await requestJson("/v1/releases/plans", {
      method: "POST",
      body: JSON.stringify({
        manifest: update.manifest,
        expected_revision: snapshot.status.configuration_revision,
        offline: false,
        start_after_activation: true,
      }),
    });
    showPlan(operationPlan, `Update Manager to ${update.version}`);
  } catch (error) {
    status.textContent = "The update check did not complete.";
    showMessage(error.message, true);
  } finally {
    managerUpdateBusy = false;
    renderApplicationMaintenance();
  }
}

async function reviewUninstall() {
  try {
    const exportValue = byId("uninstall-export").value.trim();
    const operationPlan = await requestJson("/v1/uninstall/plans", {
      method: "POST",
      body: JSON.stringify({
        expected_revision: snapshot.status.configuration_revision,
        purge_data: byId("uninstall-purge").checked,
        export_data: exportValue || null,
      }),
    });
    showPlan(operationPlan, "Uninstall Pandrator");
  } catch (error) {
    showMessage(error.message, true);
  }
}

async function signOutBrowser() {
  try {
    await requestJson("/v1/session", { method: "DELETE" });
    window.location.reload();
  } catch (error) {
    showMessage(error.message, true);
  }
}

async function forgetAuthorizedBrowsers() {
  if (
    !window.confirm(
      "Forget every browser authorized for this manager, including this one?",
    )
  ) {
    return;
  }
  try {
    await requestJson("/v1/browser-sessions", { method: "DELETE" });
    window.location.reload();
  } catch (error) {
    showMessage(error.message, true);
  }
}

document.addEventListener("DOMContentLoaded", async () => {
  for (const tab of document.querySelectorAll(".manager-tab")) {
    tab.addEventListener("click", () => activateManagerTab(tab.dataset.tab));
    tab.addEventListener("keydown", handleManagerTabKeydown);
  }
  activateManagerTab(activeManagerTab);
  for (const button of byId("setup-goals").querySelectorAll("button")) {
    button.addEventListener("click", () => chooseSetup(button.dataset.goal));
  }
  byId("refresh").addEventListener("click", refresh);
  byId("open-network-settings").addEventListener("click", openNetworkSettings);
  byId("open-software-maintenance").addEventListener(
    "click",
    openSoftwareMaintenance,
  );
  byId("setup-transcription-model").addEventListener("change", () =>
    chooseSetup("transcribe"),
  );
  byId("review-selection").addEventListener("click", () =>
    pendingSelection()?.review(),
  );
  byId("application-primary").addEventListener("click", applicationPrimary);
  byId("application-restart").addEventListener("click", () =>
    applicationAction("restart"),
  );
  byId("application-stop").addEventListener("click", () =>
    applicationAction("stop"),
  );
  byId("mcp-action").addEventListener("click", (event) => {
    const action = event.currentTarget.dataset.action;
    if (action) runtime("pandrator.mcp", action);
  });
  byId("network-mode").addEventListener("change", (event) => {
    const mode = event.target.value;
    const bind = byId("network-bind-host");
    if (
      mode === "https_proxy" &&
      networkPreviousMode !== "https_proxy" &&
      ["0.0.0.0", "::"].includes(bind.value)
    ) {
      bind.value = "127.0.0.1";
    } else if (
      mode === "private_network" &&
      networkPreviousMode !== "private_network" &&
      bind.value === "127.0.0.1"
    ) {
      bind.value = "0.0.0.0";
    }
    networkPreviousMode = mode;
    networkDirty = true;
    updateNetworkFields();
  });
  for (const control of byId("network-details").querySelectorAll(
    "select, input",
  )) {
    control.addEventListener("input", () => {
      networkDirty = true;
      updateNetworkFields();
    });
    control.addEventListener("change", () => {
      networkDirty = true;
      updateNetworkFields();
    });
  }
  byId("save-network").addEventListener("click", saveNetwork);
  for (const option of document.querySelectorAll(
    'input[name="plan-access-mode"]',
  )) {
    option.addEventListener("change", updatePlanAccessFields);
  }
  byId("confirm-plan").addEventListener("click", executePlan);
  byId("retry-failed").addEventListener("click", retryFailedOperation);
  byId("model-show-all").addEventListener("click", () => {
    showEveryRow = true;
    renderModelList();
  });
  byId("plan-dialog").addEventListener("cancel", (event) => {
    event.preventDefault();
    closePlan();
  });
  byId("close-plan").addEventListener("click", closePlan);
  byId("cancel-plan").addEventListener("click", closePlan);
  byId("cancel-operation").addEventListener("click", cancelOperation);
  byId("run-doctor").addEventListener("click", runDoctor);
  byId("download-diagnostics").addEventListener("click", downloadDiagnostics);
  byId("download-failure-diagnostics").addEventListener(
    "click",
    downloadDiagnostics,
  );
  byId("copy-failure-summary").addEventListener("click", copyIssueSummary);
  byId("dismiss-failure").addEventListener("click", () => {
    dismissedFailureOperationId = failedOperation?.id || "";
    renderOperationFailure();
  });
  byId("inspect-legacy").addEventListener("click", inspectLegacy);
  byId("review-release").addEventListener("click", reviewRelease);
  byId("check-manager-update").addEventListener("click", checkManagerUpdate);
  byId("review-uninstall").addEventListener("click", reviewUninstall);
  byId("sign-out-session").addEventListener("click", signOutBrowser);
  byId("forget-browser-sessions").addEventListener(
    "click",
    forgetAuthorizedBrowsers,
  );
  try {
    await establishBrowserSession();
    await refresh();
    void readUpdates();
    refreshTimer = window.setTimeout(poll, 2500);
  } catch (error) {
    showMessage(error.message, true);
    blockManagerAccess(error.message);
  }
});

window.addEventListener("pagehide", () => {
  if (refreshTimer !== null) window.clearTimeout(refreshTimer);
});
