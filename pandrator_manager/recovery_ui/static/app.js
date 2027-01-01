import {
  choicesFor,
  choose,
  componentById,
  modelsChanged,
  savedChoices,
  selectable,
  settleChoices,
} from "./choices.js";
import {
  arrange,
  byId,
  clear,
  lockButtons,
  makeButton,
  onPress,
  redraw,
  setName,
  setNotice,
  setText,
  showButtons,
  showProblem,
  text,
  updateButton,
} from "./dom.js";
import {
  hasCsrf,
  idempotencyKey,
  requestJson,
  send,
  setChangeListener,
  setCsrf,
  setSessionExpiredHandler,
  setSessionResumer,
  UNREACHABLE,
} from "./request.js";
import {
  BUSY_POLL_MS,
  hurryPoll,
  IDLE_POLL_MS,
  isPollingStopped,
  pausePolling,
  READ_TIMEOUT_MS,
  readSnapshot,
  replaceSnapshot,
  resumePolling,
  runtimeState,
  schedulePoll,
  snapshot,
  stopPolling,
  terminalStates,
} from "./store.js";
import {
  audioComponent,
  modelVerdict,
  namedModels,
  renderModelList,
  rowOf,
  showAllModels,
  showModelsFor,
} from "./models.js";
import {
  cancelOperation,
  dismissFailedOperation,
  dismissSpeechCheck,
  finishUndoing,
  focusActiveOperation,
  focusOperationFailure,
  focusSpeechCheck,
  issueSummary,
  renderActiveOperation,
  renderActivity,
  renderOperationFailure,
  renderRemoval,
  renderSpeechCheck,
  retryFailedOperation,
  speechCheckOf,
  updateActiveComponents,
  updateFailureContext,
  wentOnWithout,
} from "./operations.js";
import { checkLibrary, readLibraryCheck } from "./library-check.js";

// Kept apart from the snapshot: asked for every half hour, not at every poll.
const UPDATES_INTERVAL_MS = 30 * 60 * 1000;
const WHATS_NEW = "https://github.com/lukaszliniewicz/Pandrator/releases";
let selectedPlan = null;
let selectedPlanTitle = "";
let selectedPlanAttempt = null;
let planSubmitting = false;
let refreshInFlight = null;
let refreshQueued = false;
let connectionLost = false;
let catalogueSignature = "";
let selectionInitialized = false;
let applicationBusy = false;
let planning = false;
let autostartBusy = false;
let removalStarted = false;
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

const componentNodes = new Map();
const sectionState = new Map();
const runtimeBusy = new Set();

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
  documents: {
    title: "Documents",
    description: "Read the text of scanned books.",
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

function blockManagerAccess(message) {
  stopPolling();
  setCsrf("");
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
  lockButtons();
  for (const control of /** @type {any} */ (
    document.querySelectorAll("main button, main input, main select")
  )) {
    if (!control.matches(".manager-tab, #dismiss-message"))
      control.disabled = true;
  }
  if (byId("plan-dialog").open) closePlan({ force: true });
  showMessage(message, true);
}

function setManagerHealth(state, label) {
  const health = byId("manager-health");
  health.dataset.state = state;
  setName(health, label);
  setText(byId("manager-health-text"), label);
  setText(byId("manager-health-tooltip"), label);
}

function activateManagerTab(name, { focus = false } = {}) {
  const selected = /** @type {any} */ (
    document.querySelector(`.manager-tab[data-tab="${name}"]`)
  );
  if (!selected) return;
  activeManagerTab = name;
  for (const tab of /** @type {any} */ (
    document.querySelectorAll(".manager-tab")
  )) {
    const active = tab === selected;
    tab.setAttribute("aria-selected", String(active));
    tab.tabIndex = active ? 0 : -1;
  }
  for (const panel of /** @type {any} */ (
    document.querySelectorAll(".tab-panel")
  )) {
    panel.hidden = panel.dataset.panel !== name;
  }
  if (focus) selected.focus();
}

function handleManagerTabKeydown(event) {
  const tabs = /** @type {any[]} */ ([
    ...document.querySelectorAll(".manager-tab"),
  ]);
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

function showMessage(message, error = false) {
  // Always written, so that the same answer to a second try is read out too.
  byId("message").textContent = message;
  const box = byId("message-box");
  box.classList.toggle("error", error);
  box.classList.toggle("hidden", !message);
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

/** Without an owner password nobody else may come in, and it is never sent in the clear. */
function passwordCannotBeSet() {
  return (
    privateHttpWorkstation() &&
    !snapshot.network?.application?.owner_authentication_initialized
  );
}

const PASSWORD_ELSEWHERE =
  "To let other devices in, Pandrator needs an owner password, and this connection is not encrypted. Open the Manager on the computer itself, or through HTTPS, to set one.";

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

setSessionExpiredHandler(() => renderBrowserSession(null));

async function resumeBrowserSession() {
  const response = await fetch("/v1/session", {
    headers: { Accept: "application/json" },
  });
  const payload = await response.json().catch(() => ({}));
  if (response.ok) {
    setCsrf(payload.csrf_token);
    renderBrowserSession(payload);
    return true;
  }
  return false;
}

// The tray and the launcher open a new tab each time, which takes over the
// session. This tab asks for it once more before it gives up.
setSessionResumer(resumeBrowserSession);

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
  setCsrf(payload.csrf_token);
  renderBrowserSession(payload);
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

const workingOnComponent = {
  install: "Installing",
  update: "Being changed",
  repair: "Being repaired",
  remove: "Being removed",
  uninstall: "Being removed",
};

function componentRuntimeState(component) {
  const definition = component.definition;
  const inspectionState = component.inspection.state;
  // Until the operation has ended, what is stored says nothing yet.
  if (runtimeState.activeComponents.has(definition.id))
    return {
      state: "starting",
      label:
        workingOnComponent[runtimeState.activeOperation?.kind] ||
        "Being changed",
      action: null,
      actionLabel: "",
      serviceId: "",
    };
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

function serviceLabel(serviceId, component) {
  return (
    {
      "pandrator.api": "Pandrator web app",
      "pandrator.mcp": "Pandrator MCP server",
      "pandrator.worker": "Pandrator background worker",
    }[serviceId] ||
    component?.definition.label ||
    serviceId
  );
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

function selectedOptionValue(choices, option) {
  return option.state_field === "quantization"
    ? choices.quantization || option.default
    : choices.options[option.key] || option.default;
}

function chooseOption(component, option, value) {
  choose(
    component,
    option.state_field === "quantization"
      ? { quantization: value }
      : { options: { [option.key]: value } },
  );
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
  const definitions = component.definition.install_options || [];

  // Two passes are enough for the current shallow option dependencies and make
  // a CustomVoice selection immediately move Qwen to its valid 1.7B size.
  for (let pass = 0; pass < 2; pass += 1) {
    const choices = choicesFor(component);
    const values = Object.fromEntries(
      definitions.map((option) => [
        option.key,
        selectedOptionValue(choices, option),
      ]),
    );
    for (const option of definitions) {
      const select = nodes.optionSelects.get(option.key);
      if (!select) continue;
      if (select.value !== values[option.key])
        select.value = values[option.key];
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
        chooseOption(component, option, firstAvailable);
      }
    }
  }
}

function selectionChanged(component, selected) {
  runtimeState.setupGoal = "manual";
  const pandrator = pandratorComponent();
  if (
    component.definition.id === "pandrator" &&
    !selected &&
    snapshot.components.some(
      (item) =>
        item.definition.id !== "pandrator" &&
        choicesFor(item).selected &&
        selectable(item),
    )
  ) {
    choose(component, { selected: true });
    showMessage(
      "Pandrator remains selected because optional engines need the application.",
    );
  } else {
    choose(component, { selected });
  }
  if (
    selected &&
    component.definition.id !== "pandrator" &&
    pandrator &&
    selectable(pandrator)
  ) {
    choose(pandrator, { selected: true });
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
  if (row) return globalThis.PandratorModelGroups.purposePhrase(row);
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
  if (runtimeState.activeOperation) return;
  const choice = setupChoice(goal);
  const target = componentById(choice?.component);
  if (
    choice &&
    (!target ||
      !selectable(target) ||
      !(target.definition.models || []).some(
        (item) => item.id === choice.model,
      ))
  )
    return;
  runtimeState.setupGoal = goal;
  if (choice) {
    for (const component of snapshot.components) {
      if (selectable(component))
        choose(component, {
          selected:
            component.definition.id === "pandrator" || component === target,
        });
    }
    if (choice.component === "audio_cpp")
      choose(target, { models: [choice.model] });
    else
      choose(target, {
        options: { engine: choice.model },
        quantization: choice.model === "whisper-large-v3" ? "f16" : "q8_0",
      });
    if (
      target.compute_choices.some(
        (item) => item.value === "auto" && item.available,
      )
    )
      choose(target, { compute: "auto" });
  } else {
    for (const component of snapshot.components) {
      if (!selectable(component)) continue;
      choose(component, {
        selected: component.definition.id === "pandrator",
        ...(component.definition.id === "audio_cpp" ? { models: [] } : {}),
      });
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
    const target = componentById(choice?.component);
    const model = target?.definition.models.find(
      (item) => item.id === choice?.model,
    );
    const installed = target?.inspection.state === "present";
    let reason = button.querySelector(".setup-recommendation");
    if (choice && !reason) {
      reason = text("span", "", "setup-recommendation");
      button.append(reason);
    }
    if (model && choice?.component === "audio_cpp")
      setText(button.querySelector("small"), namedModels([model.id]));
    if (reason) {
      const fit = modelVerdict(choice?.model);
      setText(
        reason,
        installed
          ? "Already installed"
          : fit.level === "unmeasured"
            ? ""
            : fit.text,
      );
      reason.hidden = !reason.textContent;
    }
    button.disabled =
      Boolean(runtimeState.activeOperation) ||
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
      String(button.dataset.goal === runtimeState.setupGoal),
    );
  }
  byId("setup-transcription").classList.toggle(
    "hidden",
    runtimeState.setupGoal !== "transcribe",
  );
  byId("setup-transcription-model").disabled = Boolean(
    runtimeState.activeOperation,
  );
  const summary = byId("setup-selection");
  summary.classList.toggle("hidden", !runtimeState.setupGoal);
  const selected = snapshot.components.filter(
    (item) => selectable(item) && choicesFor(item).selected,
  );
  const included = selected.map((component) => {
    const { options } = choicesFor(component);
    if (component.definition.id === "audio_cpp")
      return `${namedModels(options.models || []) || "no model yet"} (with audio.cpp, the program that runs it)`;
    const model = selectedModelPackages(component, options)[0];
    return model
      ? `${model.label} (with ${component.definition.label}; the model itself is downloaded at first use${model.estimated_download_bytes ? `, about ${bytes(model.estimated_download_bytes)}` : ""})`
      : component.definition.label;
  });
  const sentences = [
    included.length
      ? `This installs ${included.join(", ")}.`
      : "Nothing is selected.",
  ];
  if (selected.length < 2)
    sentences.push(
      "Choose a model below, or connect an online service in Pandrator later.",
    );
  const another =
    selected.length > 1 &&
    ["narrate", "clone"].includes(runtimeState.setupGoal);
  redraw(summary, runtimeState.setupGoal ? [sentences, another] : null, () => {
    if (!runtimeState.setupGoal) return;
    summary.append(text("p", sentences[0]));
    if (sentences[1]) summary.append(text("p", sentences[1], "meta"));
    if (another)
      summary.append(
        makeButton(
          "Choose another model",
          () => byId("models-panel").scrollIntoView({ block: "start" }),
          "text-button",
        ),
      );
  });
}

function installedModels(component) {
  return component.inspection.installed_model_ids || [];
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
  const choices = choicesFor(component);
  // The page reads the components again and again; a listener needs the latest.
  const latest = () => componentById(definition.id) || component;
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
      if (choice.value === choices.compute) option.selected = true;
      select.append(option);
    }
    if (![...select.options].some((item) => item.selected && !item.disabled)) {
      const fallback = [...select.options].find((item) => !item.disabled);
      if (fallback) {
        fallback.selected = true;
        choose(component, { compute: fallback.value });
      }
    }
    select.addEventListener("change", () => {
      choose(latest(), { compute: select.value });
      runtimeState.setupGoal = "manual";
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
    const current = selectedOptionValue(choices, optionDefinition);
    for (const choiceDefinition of optionDefinition.choices || []) {
      const option = text("option", choiceDefinition.label);
      option.value = choiceDefinition.value;
      option.title = choiceDefinition.description || "";
      option.selected = choiceDefinition.value === current;
      select.append(option);
    }
    select.addEventListener("change", () => {
      chooseOption(latest(), optionDefinition, select.value);
      runtimeState.setupGoal = "manual";
      refreshOptionAvailability(latest());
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
  const latest = () => componentById(definition.id) || component;
  const card = document.createElement("details");
  card.className = "engine-card";
  card.dataset.componentId = definition.id;
  card.open = choicesFor(component).expanded;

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
    selectionChanged(latest(), checkbox.checked),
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
      if (serviceId && action) void runtime(serviceId, action);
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
    choose(latest(), { expanded: card.open });
    if (card.open) buildComponentDetails(latest(), nodes);
  });
  if (card.open) buildComponentDetails(component, nodes);
  return card;
}

/** Of each list of components, which stays the same one until it changes. */
const catalogueShapes = new WeakMap();

function catalogueShape() {
  let shape = catalogueShapes.get(snapshot.components);
  if (shape === undefined) {
    shape = shapeOfComponents();
    catalogueShapes.set(snapshot.components, shape);
  }
  return shape;
}

function shapeOfComponents() {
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
  }

  if (!selectionInitialized) {
    const pandrator = pandratorComponent();
    if (pandrator && selectable(pandrator)) {
      choose(pandrator, { selected: true });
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
  const choices = choicesFor(component);
  const definition = component.definition;
  const inspection = component.inspection;
  const supported = new Set(definition.supported_actions || []);
  const working = Boolean(runtimeState.activeOperation);
  const canSelect = selectable(component) && !working;

  nodes.card.classList.toggle("selected", choices.selected && canSelect);
  nodes.checkbox.checked = choices.selected && canSelect;
  nodes.checkbox.disabled = !canSelect;
  nodes.checkbox.parentElement.classList.toggle(
    "hidden",
    !selectable(component),
  );
  const componentRuntime = componentRuntimeState(component);
  setText(nodes.status, componentRuntime.label);
  nodes.status.className = `engine-state ${componentRuntime.state}`;
  nodes.runtimeControl.dataset.action = componentRuntime.action || "";
  nodes.runtimeControl.dataset.serviceId = componentRuntime.serviceId || "";
  nodes.runtimeControl.classList.toggle("hidden", !componentRuntime.action);
  updateButton(nodes.runtimeControl, {
    label: componentRuntime.actionLabel,
    disabled: !componentRuntime.action,
    busy: runtimeBusy.has(componentRuntime.serviceId),
    name: componentRuntime.action
      ? `${componentRuntime.actionLabel} ${definition.label}`
      : `${definition.label}: ${componentRuntime.label}`,
  });
  if (!nodes.detailsBuilt) return;
  const packages = definition.id === "audio_cpp";
  const models = choices.options.models || [];
  if (packages)
    for (const [key, select] of nodes.optionSelects)
      select
        .closest("label")
        .classList.toggle("hidden", !optionConcerns({ key }, models));
  refreshOptionAvailability(component);
  const compute = nodes.card.querySelector('[data-role="compute"]');
  if (compute && compute.value !== choices.compute)
    compute.value = choices.compute;
  const problems = [...(inspection.problems || [])];
  if (
    packages &&
    (choices.selected || inspection.state === "present") &&
    !models.length
  ) {
    problems.push("Choose at least one model in the list above.");
  }
  setNotice(nodes.problem, problems.join(" "));
  nodes.unsupported.classList.toggle(
    "hidden",
    !(
      ["absent", "unknown"].includes(inspection.state) &&
      !supported.has("install")
    ),
  );

  const present = inspection.state === "present";
  const withoutModel = packages && !models.length;
  const actions = [];
  if (canSelect)
    actions.push({
      key: "select",
      label:
        inspection.state === "degraded"
          ? "Select for repair"
          : "Select for installation",
      action: () => selectionChanged(component, true),
      disabled: withoutModel,
    });
  if (present && supported.has("update"))
    actions.push({
      key: "update",
      label: modelsChanged(component)
        ? "Review model changes"
        : "Review update",
      action: () => planComponent(component, "update"),
      disabled: working || withoutModel,
    });
  if (
    ["present", "degraded"].includes(inspection.state) &&
    supported.has("repair")
  )
    actions.push({
      key: "repair",
      label: present ? "Repair installation" : "Review repair",
      action: () => planComponent(component, "repair"),
      disabled: working,
    });
  if (present && supported.has("remove"))
    actions.push({
      key: "remove",
      label: "Remove",
      action: () => planComponent(component, "remove"),
      className: "button secondary danger",
      disabled: working,
    });
  showButtons(nodes.actions, actions);
  for (const control of nodes.card.querySelectorAll("select")) {
    control.disabled = working;
  }
}

/** What the bar at the bottom offers: a first installation or model changes. */
function pendingSelection() {
  const selected = snapshot.components.filter(
    (component) => selectable(component) && choicesFor(component).selected,
  );
  if (selected.length) {
    const names = selected
      .map((component) =>
        component.definition.id === "audio_cpp"
          ? namedModels(choicesFor(component).options.models || []) ||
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
          !(choicesFor(component).options.models || []).length,
      ),
      review: planSelection,
    };
  }
  const audio = audioComponent();
  if (audio && modelsChanged(audio)) {
    const wanted = choicesFor(audio).options.models || [];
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
    setText(
      byId("selection-count"),
      [pending.summary, pending.note].filter(Boolean).join(". "),
    );
  updateButton(byId("review-selection"), {
    label: "Review",
    disabled: !pending?.ready || Boolean(runtimeState.activeOperation),
  });
  renderModelList();
  renderGuidedSetup();
}

function pandratorComponent() {
  return componentById("pandrator");
}

async function readUpdates() {
  if (Date.now() - runtimeState.updatesAskedAt < UPDATES_INTERVAL_MS) return;
  runtimeState.updatesAskedAt = Date.now();
  try {
    runtimeState.updates = await requestJson("/v1/updates");
  } catch {
    // Without a connection the page simply does not say.
    return;
  }
  renderApplication();
}

/** What is installed, and whether something newer exists when that is known. */
function versionSentence(product) {
  const known = runtimeState.updates?.[product];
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
  const newer = Boolean(runtimeState.updates?.pandrator?.newer);
  redraw(line, [sentence, newer], () => {
    line.append(document.createTextNode(`${sentence} `));
    if (newer) line.append(whatsNewLink());
  });
}

function renderApplicationMaintenance() {
  const component = pandratorComponent();
  const detail = byId("application-maintenance-detail");
  const working = Boolean(runtimeState.activeOperation);
  const managerUpdate = byId("check-manager-update");
  const managerNewer = Boolean(runtimeState.updates?.manager?.newer);
  updateButton(managerUpdate, {
    label: managerNewer ? "Review update" : "Check for an update",
    disabled: working,
    busy: managerUpdateBusy,
  });
  managerUpdate.classList.toggle("primary", managerNewer);
  managerUpdate.classList.toggle("secondary", !managerNewer);
  if (!managerUpdateBusy && !managerUpdateAnswered)
    setText(
      byId("manager-update-status"),
      [
        "This program: it installs, updates and repairs the rest.",
        versionSentence("manager"),
      ]
        .filter(Boolean)
        .join(" "),
    );
  if (!component) {
    setText(detail, "Checking the Pandrator installation…");
    return;
  }

  const state = component.inspection.state;
  const supported = new Set(component.definition.supported_actions || []);
  const actions = [];
  if (["absent", "unknown"].includes(state)) {
    setText(
      detail,
      "Pandrator is not installed yet. Start from Install & launch.",
    );
    actions.push({
      key: "install",
      label: "Go to installation",
      action: () => activateManagerTab("install", { focus: true }),
    });
  } else if (state === "degraded") {
    setText(
      detail,
      "The application installation is incomplete. Repair leaves projects and generated media untouched.",
    );
    if (supported.has("repair"))
      actions.push({
        key: "repair",
        label: "Review repair",
        action: () => planComponent(component, "repair"),
        className: "button primary",
      });
  } else {
    const newer = Boolean(runtimeState.updates?.pandrator?.newer);
    setText(
      detail,
      `${versionSentence("pandrator") || "Pandrator is installed."} An update or a repair leaves your projects as they are.`,
    );
    if (supported.has("update"))
      actions.push({
        key: "update",
        label: newer ? "Review update" : "Check for an update",
        action: () => planComponent(component, "update"),
        className: `button ${newer ? "primary" : "secondary"}`,
      });
    if (supported.has("repair"))
      actions.push({
        key: "repair",
        label: "Repair installation",
        action: () => planComponent(component, "repair"),
      });
  }
  showButtons(
    byId("application-maintenance-actions"),
    actions.map((item) => ({ ...item, disabled: working })),
  );
}

function setApplicationState(label, state = "") {
  const node = byId("application-state");
  setText(node, label);
  node.className = `application-state${state ? ` ${state}` : ""}`;
}

function renderMcpAccess() {
  const row = byId("mcp-summary-row");
  const summary = byId("mcp-summary");
  const endpoint = byId("mcp-endpoint");
  const actionButton = byId("mcp-action");
  const current = snapshot.application;
  const service = snapshot.services.find((item) => item.id === "pandrator.mcp");
  const available = Boolean(
    current?.installed && current.mcp_available && service,
  );
  const control = available ? runtimeControlFor(service, null) : null;

  row.classList.toggle("hidden", !current?.installed);
  actionButton.classList.toggle("hidden", !control?.action);
  actionButton.dataset.action = control?.action || "";
  if (!current?.installed) return;
  setText(
    summary,
    available
      ? `MCP server ${serviceRuntimeState(service).label.toLowerCase()}`
      : "MCP server is not available in this installation",
  );
  setText(
    endpoint,
    available ? current.mcp_endpoint || service.endpoint || "" : "",
  );
  updateButton(actionButton, {
    label: control?.action === "restart" ? "Restart MCP" : "Start MCP",
    disabled: !control?.action || applicationBusy,
    busy: available && runtimeBusy.has(service.id),
  });
}

const workingOnPandrator = {
  install: ["Installing", "Installing…"],
  update: ["Updating", "Updating…"],
  repair: ["Being repaired", "Repairing…"],
  remove: ["Being removed", "Removing…"],
  uninstall: ["Being removed", "Removing…"],
};

/** What the panel says and offers: [state, its colour, sentence, button, action, problem]. */
function applicationView(current) {
  if (!current)
    return {
      label: "Checking…",
      detail: "The manager is inspecting the application.",
      primary: "Please wait…",
    };
  const operation = runtimeState.activeOperation;
  if (operation && runtimeState.activeComponents.has("pandrator")) {
    const [label, primary] = workingOnPandrator[operation.kind] || [
      "Being changed",
      "Please wait…",
    ];
    // The present version goes on working until the new one is there.
    const open = current.running && current.healthy;
    return {
      label,
      state: "degraded",
      detail: open
        ? "You can go on working until the new version is ready. How far it is stands at the top of this page."
        : "You can see how far it is at the top of this page.",
      primary: open ? "Open Pandrator" : primary,
      action: open ? "launch" : undefined,
    };
  }
  if (!current.installed)
    return {
      label: "Not installed",
      state: "absent",
      detail:
        "The app is your workspace. Local speech models are installed separately, or you can connect a remote provider later.",
      primary: runtimeState.setupGoal
        ? "Review installation"
        : "Choose your setup",
      action: "install",
    };
  if (current.component_state === "degraded")
    return {
      label: "Needs repair",
      state: "degraded",
      detail:
        "The application installation is incomplete. Your projects remain separate.",
      primary: "Review repair",
      action: "repair",
      problem: "Repair the application before trying to start it.",
    };
  const failed = snapshot.services
    .filter(
      (service) =>
        service.component_id === "pandrator" && service.id !== "pandrator.mcp",
    )
    .map(serviceFailure)
    .find(Boolean);
  if (current.running && current.healthy)
    return {
      label: "Installed and running",
      state: "present",
      detail: "Your browser workspace is ready.",
      primary: applicationBusy ? "Opening…" : "Open Pandrator",
      action: "launch",
      more: true,
    };
  if (current.running)
    return {
      label: "Starting",
      state: "degraded",
      detail:
        "The manager will finish starting the application and open it when healthy.",
      primary: applicationBusy ? "Starting…" : "Finish starting",
      action: "launch",
      problem: failed,
      more: true,
    };
  return {
    label: applicationBusy ? "Starting" : "Installed",
    state: applicationBusy ? "degraded" : "present",
    detail: applicationBusy
      ? "The first start can take a few minutes."
      : "The application is stopped.",
    primary: applicationBusy ? "Starting…" : "Start Pandrator",
    action: "launch",
    problem: applicationBusy ? "" : failed,
  };
}

function renderApplication() {
  const current = snapshot.application;
  const primary = byId("application-primary");
  renderApplicationMaintenance();
  renderVersion();
  renderMcpAccess();
  const view = applicationView(current);
  setApplicationState(view.label, view.state);
  setText(byId("application-detail"), view.detail);
  primary.dataset.action = view.action || "";
  updateButton(primary, {
    label: view.primary,
    // Pandrator can be started and opened while something is downloaded beside it.
    disabled:
      !view.action ||
      (Boolean(runtimeState.activeOperation) && view.action !== "launch"),
    busy: applicationBusy,
  });
  byId("application-more").classList.toggle("hidden", !view.more);
  setNotice(byId("application-problem"), view.problem || "");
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
  const application = snapshot.network?.application;
  const locked = passwordCannotBeSet();
  for (const option of byId("network-mode").options)
    option.disabled = locked && option.value !== "local";
  const candidates = application?.private_network_candidates || [];
  if (mode === "private_network") {
    setText(
      byId("network-mode-help"),
      "Convenient on a trusted LAN or private VPN; traffic is not encrypted.",
    );
    setText(
      byId("network-public-url-help"),
      candidates.length
        ? "A private address detected on this computer is filled in for you. Change it only if you use another LAN hostname."
        : "No private IPv4 address was detected. Enter the LAN hostname or IP address you use from another device.",
    );
  } else if (proxy) {
    setText(
      byId("network-mode-help"),
      "Recommended for pods, rented GPU machines, and internet-facing servers.",
    );
    setText(
      byId("network-public-url-help"),
      "Enter the exact HTTPS origin configured in your proxy or ingress.",
    );
  } else {
    setText(
      byId("network-mode-help"),
      locked ? PASSWORD_ELSEWHERE : "Pandrator listens only on this computer.",
    );
  }
  setNotice(
    byId("network-warning"),
    mode === "private_network"
      ? "Private-network mode uses HTTP. Use it only on a network you trust; use the HTTPS option for public cloud addresses."
      : proxy
        ? "Only configure the number of reverse proxies you operate. The public URL must already terminate HTTPS."
        : "",
  );
  const unencrypted = privateHttpWorkstation();
  for (const id of ["network-owner-password", "network-owner-confirm"])
    byId(id).disabled = unencrypted;
  setText(
    byId("network-password-help"),
    unencrypted
      ? "The password can be changed on the computer itself, or through HTTPS."
      : application?.owner_authentication_initialized
        ? "Leave blank to keep the current owner password."
        : "Required before first network exposure; it is never saved by the manager.",
  );
  const installed = Boolean(snapshot.application?.installed);
  updateButton(byId("save-network"), {
    label: networkBusy ? "Saving…" : "Save access settings",
    disabled: Boolean(runtimeState.activeOperation) || (remote && !installed),
    busy: networkBusy,
  });
}

/** What another way of access needs, filled in when it is chosen and not later. */
function networkModeChanged() {
  const mode = byId("network-mode").value;
  const bind = byId("network-bind-host");
  if (
    mode === "https_proxy" &&
    networkPreviousMode !== "https_proxy" &&
    ["0.0.0.0", "::"].includes(bind.value)
  ) {
    bind.value = "127.0.0.1";
  } else if (mode === "private_network" && bind.value === "127.0.0.1") {
    bind.value = "0.0.0.0";
  }
  const address = byId("network-public-url");
  const [candidate] =
    snapshot.network?.application?.private_network_candidates || [];
  if (mode === "private_network" && !address.value.trim() && candidate)
    address.value = candidate.url;
  networkPreviousMode = mode;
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
  setText(byId("network-summary"), accessLabel);
  byId("network-summary").className = `access-value${
    application.remote_enabled ? " remote" : ""
  }`;
  setText(byId("network-maintenance-summary"), accessLabel);
  setText(
    byId("network-browser-url"),
    application.remote_enabled ? `· ${application.browser_url}` : "",
  );
  setText(
    byId("manager-network-detail"),
    manager.remote_enabled
      ? `Setup manager remote link: ${manager.browser_url}`
      : "The setup manager is currently available only on the server itself.",
  );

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

function buildExposure({
  mode,
  port,
  publicUrl = "",
  bindHost = "",
  trustedHosts = [],
  proxyHops = 1,
  password = "",
  confirmation = "",
  application = null,
}) {
  const state = /** @type {any} */ (application || {});
  if (password !== confirmation) {
    throw new Error("The owner password confirmation does not match.");
  }
  if (password && password.length < 10) {
    throw new Error("The owner password must contain at least 10 characters.");
  }
  const remote = mode !== "local";
  const normalizedUrl = String(publicUrl || "")
    .trim()
    .replace(/\/+$/, "");
  if (remote) {
    const requiredScheme = mode === "https_proxy" ? "https://" : "http://";
    if (!normalizedUrl.toLowerCase().startsWith(requiredScheme)) {
      throw new Error(
        `${stateLabel(mode)} access requires an address beginning with ${requiredScheme}`,
      );
    }
  }
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    throw new Error("Choose a Pandrator port between 1 and 65535.");
  }
  if (
    mode !== "local" &&
    !state.owner_authentication_initialized &&
    !password
  ) {
    throw new Error(
      "Choose an owner password before making Pandrator available to other devices.",
    );
  }
  return {
    exposure: {
      mode,
      bind_host: remote ? bindHost : "127.0.0.1",
      port,
      public_url: remote ? normalizedUrl : null,
      trusted_hosts: trustedHosts
        .map((value) => String(value).trim())
        .filter(Boolean),
      proxy_hops: mode === "https_proxy" ? proxyHops : 0,
      allow_insecure_remote: mode === "private_network",
    },
    owner_password: password || null,
    replace_owner_password: Boolean(
      password && state.owner_authentication_initialized,
    ),
    restart_if_running: true,
  };
}

async function saveNetwork() {
  if (networkBusy) return;
  const problem = byId("network-error");
  setNotice(problem, "");
  const mode = byId("network-mode").value;
  const remote = mode !== "local";
  let payload;
  try {
    payload = buildExposure({
      mode,
      port: Number(byId("network-port").value),
      publicUrl: byId("network-public-url").value,
      bindHost: byId("network-bind-host").value,
      trustedHosts: byId("network-trusted-hosts").value.split(","),
      proxyHops: Number(byId("network-proxy-hops").value),
      password: byId("network-owner-password").value,
      confirmation: byId("network-owner-confirm").value,
      application: snapshot.network?.application || {},
    });
  } catch (error) {
    showProblem(problem, error.message);
    return;
  }
  networkBusy = true;
  updateNetworkFields();
  try {
    const result = await requestJson("/v1/network/application", {
      method: "PUT",
      body: JSON.stringify(payload),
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
    showProblem(problem, error.message);
  } finally {
    networkBusy = false;
    renderNetwork();
  }
}

/** Why a service does not run as it should, in the Manager's words. */
function serviceFailure(service) {
  if (!["failed", "unhealthy", "degraded"].includes(service.health?.state))
    return "";
  return service.failure || service.health.message || "";
}

function restartSentence(service) {
  const restart = service.last_unrequested_restart;
  if (!restart) return "";
  const at = new Date(restart.at).toLocaleString([], {
    dateStyle: "medium",
    timeStyle: "short",
  });
  return `The Manager started it again on ${at}. ${restart.reason}`.trim();
}

/** @type {Map<string, any>} */
const serviceRows = new Map();

function buildServiceRow(serviceId) {
  const item = document.createElement("div");
  item.className = "service-item";
  const row = document.createElement("div");
  row.className = "service-row";
  const copy = document.createElement("div");
  const title = document.createElement("div");
  title.className = "service-title";
  const label = text("strong", "");
  const state = text("span", "", "engine-state");
  const meta = text("div", "", "meta");
  title.append(label, state);
  copy.append(title, meta);
  const controls = document.createElement("div");
  controls.className = "service-controls";
  const endpoint = text("span", "", "service-endpoint");
  const button = makeButton(
    "",
    () => void runtime(serviceId, button.dataset.action),
    "button secondary service-runtime-action",
  );
  controls.append(endpoint, button);
  row.append(copy, controls);
  const failure = text("p", "", "problem hidden");
  const restart = text("p", "", "meta hidden");
  const log = document.createElement("details");
  log.className = "service-log";
  const lines = document.createElement("pre");
  lines.tabIndex = 0;
  log.append(text("summary", "Log"), lines);
  log.addEventListener("toggle", async () => {
    if (!log.open) return;
    setText(lines, "Reading…");
    try {
      const answer = await requestJson(
        `/v1/logs?service_id=${encodeURIComponent(serviceId)}&bytes=16384`,
      );
      setText(lines, answer.tail?.trim() || "Nothing has been written yet.");
      lines.scrollTop = lines.scrollHeight;
    } catch (error) {
      setText(lines, error.message);
    }
  });
  item.append(row, failure, restart, log);
  return { item, label, state, meta, endpoint, button, failure, restart, log };
}

function renderServices() {
  const root = byId("services");
  const items = snapshot.services.map((service) => {
    let row = serviceRows.get(service.id);
    if (!row) {
      row = buildServiceRow(service.id);
      serviceRows.set(service.id, row);
    }
    const component = snapshot.components.find(
      (item) =>
        item.definition.service_key === service.id ||
        item.definition.id === service.component_id,
    );
    const serviceState = serviceRuntimeState(
      service,
      component?.inspection.state || "present",
    );
    const control = runtimeControlFor(service, component);
    const label = serviceLabel(service.id, component);
    setText(row.label, label);
    setText(row.state, serviceState.label);
    row.state.className = `engine-state ${serviceState.state}`;
    setText(
      row.meta,
      `${service.id}${service.process?.pid ? ` · PID ${service.process.pid}` : ""}`,
    );
    setText(row.endpoint, service.endpoint || "No endpoint");
    setNotice(row.failure, serviceFailure(service));
    setNotice(row.restart, restartSentence(service));
    setName(row.log.firstElementChild, `Log of ${label}`);
    row.button.classList.toggle("hidden", !control?.action);
    row.button.dataset.action = control?.action || "";
    updateButton(row.button, {
      label: control?.actionLabel || "",
      // Also during an operation: while it only downloads, services start and stop
      // as usual, and after that the Manager says why it does not.
      disabled: false,
      busy: runtimeBusy.has(service.id),
      name: `${control?.actionLabel || ""} ${label}`,
    });
    return row.item;
  });
  if (!items.length) {
    if (!root.querySelector(".no-services"))
      root.replaceChildren(
        text("p", "No managed services are registered.", "muted no-services"),
      );
    return;
  }
  arrange(root, items);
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

async function downloadDiagnostics() {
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
    showMessage("The report is saved. Read it before you send it to somebody.");
  } catch (error) {
    showMessage(`The report could not be made. ${error.message}`, true);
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

async function finishPendingInstall(
  operationId = pendingInstallOperationId,
  access = pendingPostInstallAccess,
) {
  if (!operationId || finishingInstall || autostartBusy) return;
  if (operationId !== pendingInstallOperationId) {
    pendingInstallOperationId = operationId;
    pendingPostInstallAccess = access;
  }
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
  applicationBusy = true;
  pendingInstallOperationId = "";
  pendingPostInstallAccess = null;
  renderApplication();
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
        accessWarning =
          error.code === "network_change_incomplete"
            ? ` ${error.message}`
            : ` It is open to this device only: ${error.message} You can change it under Maintenance.`;
      }
    }
    const result = await launchApplication();
    // Stay here when something is left to do: this is the page for it.
    if (wentOnWithout(operation)) {
      showMessage(
        `Pandrator is installed and running.${accessWarning}`,
        Boolean(accessWarning),
      );
      focusOperationFailure();
      return;
    }
    if (speechCheckOf(operation) && !accessWarning) {
      showMessage("");
      focusSpeechCheck();
      return;
    }
    if (result.launch_url && !accessWarning) {
      window.location.assign(result.launch_url);
      return;
    }
    showMessage(
      `Pandrator is installed and running.${accessWarning}`,
      Boolean(accessWarning),
    );
  } catch (error) {
    showMessage(
      `Pandrator is installed, but could not be opened automatically: ${error.message}${accessWarning}`,
      true,
    );
  } finally {
    finishingInstall = false;
    applicationBusy = false;
    renderApplication();
    void refresh();
  }
}

function renderAutostart() {
  const autostart = snapshot.autostart;
  const box = byId("start-at-login");
  byId("login-panel").classList.toggle("hidden", !autostart?.supported);
  if (!autostart || autostartBusy) return;
  box.checked = Boolean(autostart.enabled);
}

async function saveAutostart(enabled) {
  const problem = byId("start-at-login-error");
  setNotice(problem, "");
  autostartBusy = true;
  byId("start-at-login").disabled = true;
  try {
    snapshot.autostart = await requestJson("/v1/autostart", {
      method: "PUT",
      body: JSON.stringify({ enabled }),
    });
  } catch (error) {
    showProblem(problem, error.message);
    // A refusal can come after a part of the change was made.
    snapshot.autostart = await requestJson("/v1/autostart", {
      signal: AbortSignal.timeout(READ_TIMEOUT_MS),
    }).catch(() => snapshot.autostart);
    return error.message;
  } finally {
    autostartBusy = false;
    byId("start-at-login").disabled = false;
    renderAutostart();
  }
}

function renderReleaseStatus() {
  const current = snapshot.releases?.current || {};
  const labels = Object.values(current)
    .map(
      (release) =>
        `${release.product || "product"} ${release.version || "unknown version"}`,
    )
    .join(" · ");
  setText(
    byId("release-status"),
    labels || "No signed Manager release has been accepted in this workspace.",
  );
}

/** After an update of the Manager this page still runs the older one's code. */
let loadedVersion = "";

function reloadAfterManagerUpdate() {
  const version = snapshot.status?.manager_version || "";
  loadedVersion ||= version;
  if (version === loadedVersion || networkDirty || finishingInstall) return;
  if (document.querySelector("dialog[open]") || pendingInstallOperationId)
    return;
  window.location.reload();
}

async function refresh() {
  refreshQueued = true;
  if (refreshInFlight) return refreshInFlight;
  refreshInFlight = (async () => {
    try {
      while (refreshQueued) {
        refreshQueued = false;
        const { next, problem } = await readSnapshot();
        connectionLost = Boolean(problem);
        replaceSnapshot(next);
        settleChoices(rowOf);
        setNotice(byId("connection-problem"), problem);
        const wasChanging = Boolean(runtimeState.activeOperation);
        runtimeState.activeOperation =
          snapshot.operations.find(
            (operation) => !terminalStates.has(operation.state),
          ) || null;
        if (wasChanging && !runtimeState.activeOperation)
          runtimeState.updatesAskedAt = 0;
        await updateActiveComponents();
        await updateFailureContext();
        setText(byId("status"), JSON.stringify(snapshot.status, null, 2));
        setManagerHealth("ready", "Manager ready");
        renderApplication();
        renderNetwork();
        renderCatalogue();
        renderServices();
        renderActivity();
        renderAutostart();
        renderReleaseStatus();
        renderActiveOperation();
        renderOperationFailure();
        renderSpeechCheck();
        void finishPendingInstall();
        reloadAfterManagerUpdate();
      }
    } catch (error) {
      connectionLost = true;
      if (error.code === "authentication_required") {
        blockManagerAccess(error.message);
        return;
      }
      setNotice(
        byId("connection-problem"),
        error.code === UNREACHABLE
          ? `${error.message} Trying again every few seconds.`
          : error.message,
      );
      setManagerHealth("error", "Manager unavailable");
    } finally {
      refreshInFlight = null;
    }
  })();
  return refreshInFlight;
}

/** An installation that this page still has to finish, also while hidden. */
function mustKeepWatching() {
  return Boolean(pendingInstallOperationId) || finishingInstall;
}

function somethingUnderWay() {
  return Boolean(
    runtimeState.activeOperation ||
    mustKeepWatching() ||
    applicationBusy ||
    autostartBusy ||
    planning ||
    networkBusy ||
    managerUpdateBusy ||
    runtimeBusy.size ||
    connectionLost ||
    snapshot.services.some(
      (service) =>
        service.health?.state === "starting" ||
        (service.desired_running &&
          !service.process &&
          service.health?.state !== "failed"),
    ),
  );
}

function scheduleNextPoll() {
  if (document.hidden && !mustKeepWatching()) return pausePolling();
  schedulePoll(poll, somethingUnderWay() ? BUSY_POLL_MS : IDLE_POLL_MS);
}

async function poll() {
  if (isPollingStopped()) return;
  await refresh();
  void readUpdates();
  scheduleNextPoll();
}

/** What a plan asks for. A repair restores what is saved and changes nothing. */
function desiredFor(component, kind) {
  const present = kind !== "remove";
  const { compute, quantization, options } =
    kind === "repair" ? savedChoices(component) : choicesFor(component);
  return {
    present,
    compute: compute || "auto",
    quantization: quantization || null,
    options: { ...options, start_after_install: present },
  };
}

async function createPlan(kind, desired, title) {
  // A second click, or a click elsewhere while the first plan is being made.
  if (planning) return;
  planning = true;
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
  } finally {
    planning = false;
  }
}

/** A component as people know it: for audio.cpp that is its model. */
function shortName(component) {
  const models = choicesFor(component).options.models || [];
  if (component.definition.id !== "audio_cpp" || !models.length)
    return component.definition.label;
  return models.length === 1
    ? rowOf(models[0])?.name || models[0]
    : `${models.length} models`;
}

async function planSelection() {
  const selected = snapshot.components.filter(
    (component) => selectable(component) && choicesFor(component).selected,
  );
  if (!selected.length) {
    showMessage("Select at least one item to install.", true);
    return;
  }
  const desired = Object.fromEntries(
    selected.map((component) => [
      component.definition.id,
      desiredFor(component, "install"),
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
      [component.definition.id]: desiredFor(component, kind),
    },
    `${stateLabel(kind)} ${component.definition.label}`,
  );
}

function selectedPlanAccessMode() {
  const selected = /** @type {any} */ (
    document.querySelector('input[name="plan-access-mode"]:checked')
  );
  return selected?.value || "local";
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

/** Whether Pandrator is to be opened to other devices once it is installed. */
function changesAccess(access) {
  const mode = snapshot.network?.application?.mode || "local";
  return Boolean(
    access && !(access.exposure.mode === "local" && mode === "local"),
  );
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
  const selected = /** @type {any} */ (
    document.querySelector(
      `input[name="plan-access-mode"][value="${currentMode}"]`,
    ) || document.querySelector('input[name="plan-access-mode"][value="local"]')
  );
  selected.checked = true;
  byId("plan-remote-access").open = currentMode !== "local";
  const locked = passwordCannotBeSet();
  for (const option of /** @type {any} */ (
    document.querySelectorAll('input[name="plan-access-mode"]')
  ))
    option.disabled = locked && option.value !== "local";
  setNotice(byId("plan-access-locked"), locked ? PASSWORD_ELSEWHERE : "");
  byId("plan-start-at-login").checked = false;
  byId("plan-start-at-login-row").classList.toggle(
    "hidden",
    !snapshot.autostart?.supported,
  );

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
  let publicUrl = "";
  if (mode === "private_network") {
    publicUrl =
      byId("plan-lan-url").value.trim() ||
      byId("plan-lan-candidate").value.trim();
  } else if (mode === "https_proxy") {
    publicUrl = byId("plan-https-url").value.trim();
  }
  return buildExposure({
    mode,
    port: Number(application.port || 8097),
    publicUrl,
    bindHost: mode === "private_network" ? "0.0.0.0" : "127.0.0.1",
    trustedHosts: [],
    proxyHops: 1,
    password: byId("plan-owner-password").value,
    confirmation: byId("plan-owner-confirm").value,
    application,
  });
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
    if (id === "pandrator")
      for (const extra of plan.impacts?.downloads || [])
        item.append(
          text(
            "p",
            `Also downloaded once: ${extra.label} (${bytes(extra.bytes)})`,
            "meta",
          ),
        );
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
  const caution = globalThis.PandratorModelGroups.cautionFor(
    row?.versions.find((item) => item.id === modelId)?.measured,
  );
  if (caution) node.append(text("p", `${caution}.`, "problem"));
  const licence = row?.licence;
  if (licence === "noncommercial")
    node.append(
      text(
        "p",
        `${row?.name || modelId} is for non-commercial use only. Do not use it for something you sell.`,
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

function keptSentence(uninstall) {
  return `Your projects, voices and settings stay on this computer${uninstall.data_path ? `, in ${uninstall.data_path}` : ""}.`;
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
          : keptSentence(impacts.uninstall),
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
  let loginProblem = "";
  try {
    runtimeState.activeOperation = await requestJson("/v1/operations", {
      method: "POST",
      headers: { "Idempotency-Key": selectedPlanAttempt.key },
      body: selectedPlanAttempt.body,
    });
    const kind = runtimeState.activeOperation.kind;
    if (postInstallAccess) {
      pendingInstallOperationId = runtimeState.activeOperation.id;
      pendingPostInstallAccess = changesAccess(postInstallAccess)
        ? postInstallAccess
        : null;
      if (byId("plan-start-at-login").checked)
        loginProblem = (await saveAutostart(true)) || "";
    }
    setText(
      byId("operation-note"),
      pendingPostInstallAccess
        ? "Keep this page open. It lets your other devices in when the installation has finished."
        : "You can close this page. The work goes on without it.",
    );
    const removed = selectedPlan.impacts?.uninstall;
    closePlan({ force: true });
    focusActiveOperation();
    if (kind === "uninstall") {
      stopPolling();
      removalStarted = true;
      renderRemoval(
        removed && !removed.purge_data ? keptSentence(removed) : "",
      );
    } else {
      showMessage(
        loginProblem &&
          `The setting for starting at login was not saved: ${loginProblem} You can look at it again under Maintenance.`,
        Boolean(loginProblem),
      );
    }
  } catch (error) {
    showPlanError(error.message);
  } finally {
    planSubmitting = false;
    dialog.removeAttribute("aria-busy");
    confirm.classList.remove("busy");
    if (hasCsrf()) {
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
      !runtimeState.setupGoal &&
      !snapshot.components.some(
        (item) =>
          item.definition.id !== "pandrator" && choicesFor(item).selected,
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
      choose(component, { selected: true });
      updateSelectionSummary();
      const pending = pendingSelection();
      if (pending && !pending.ready) {
        showMessage(
          "Choose a model first, or go on with Pandrator alone.",
          true,
        );
        byId("models-panel").scrollIntoView({
          behavior: "smooth",
          block: "start",
        });
        return;
      }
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

/** Says what is running and asks; null when the person would rather wait. */
async function mayInterrupt(action) {
  const { items, wait_seconds } = await requestJson("/v1/application/work");
  if (!items.length) return 0;
  const later =
    action === "restart"
      ? "pauses after the present passage and goes on after the restart"
      : "pauses after the present passage, and you can go on with it later";
  const lines = items.map((item) => {
    const project = item.project ? ` of “${item.project}”` : "";
    const note = item.note ? `; ${item.note}` : "";
    const end = item.pauses
      ? later
      : "is broken off and has to be started again";
    return `• ${item.label}${project}, ${Math.round(100 * item.progress)} %: ${end}${note}`;
  });
  const agreed = window.confirm(
    `Pandrator is working:\n\n${lines.join("\n")}\n\n${
      action === "restart" ? "Restart" : "Stop"
    } it now?`,
  );
  if (!agreed) return null;
  return items.some((item) => item.pauses) ? wait_seconds : 0;
}

/** Tells every few seconds how long the wait for the passage can still last. */
function sayHowLong(seconds) {
  if (!seconds) return () => {};
  const until = Date.now() + 1000 * seconds;
  const say = () => {
    const left = Math.round((until - Date.now()) / 1000);
    showMessage(
      left > 0
        ? `Waiting for the end of the passage, at most ${left} seconds more.`
        : "Ending Pandrator…",
    );
    byId("end-waiting").classList.toggle("hidden", left <= 0);
  };
  say();
  const timer = setInterval(say, 10_000);
  return () => {
    clearInterval(timer);
    byId("end-waiting").classList.add("hidden");
  };
}

async function applicationAction(action) {
  if (applicationBusy) return;
  applicationBusy = true;
  renderApplication();
  let quiet = () => {};
  try {
    if (action === "stop" || action === "restart") {
      const waits = await mayInterrupt(action);
      if (waits === null) return;
      quiet = sayHowLong(waits);
    }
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
    quiet();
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
    quiet();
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
    const label = serviceLabel(serviceId, component);
    showMessage(
      action === "stop" ? `${label} stopped.` : `${label} is running.`,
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
        : `${count(report.summary?.error || 0, "problem", "problems")} found.`,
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
    const target = String(check.repair_target || "");
    if (check.repairable && target.startsWith("service:")) {
      const serviceId = target.slice("service:".length);
      row.append(
        makeButton(
          "Start",
          async () => {
            await runtime(serviceId, "start");
            await runDoctor();
          },
          "button secondary",
        ),
      );
    }
    if (check.repairable && target.startsWith("component:")) {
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
  const root = byId("doctor-summary");
  root.classList.add("muted");
  root.replaceChildren(text("p", "Checking what the Manager installed…"));
  try {
    renderDoctor(await requestJson("/v1/doctor"));
  } catch (error) {
    root.replaceChildren(text("p", error.message, "problem"));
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
  const root = byId("legacy-status");
  root.replaceChildren(text("p", "Looking…", "muted"));
  try {
    renderLegacy(await requestJson("/v1/legacy"));
  } catch (error) {
    root.replaceChildren(text("p", error.message, "problem"));
  }
}

/** What this installation had already, so that the older file was only put beside it. */
function renderImportConflicts(conflicts) {
  if (!conflicts.length) return;
  const root = byId("legacy-status");
  const library = conflicts.find((item) =>
    /pandrator\.sqlite3$/.test(item.existing || ""),
  );
  if (library) {
    root.append(
      text(
        "p",
        `The older projects are not in Pandrator's list: this installation has a library of its own already. The older one was kept as ${library.preserved_as}.`,
        "problem",
      ),
    );
  }
  const others = conflicts.filter((item) => item !== library);
  if (!others.length) return;
  const details = document.createElement("details");
  details.className = "legacy-unknown";
  details.append(
    text(
      "summary",
      `Already here, so the older copy was put aside: ${count(others.length, "file", "files")}`,
    ),
  );
  const list = document.createElement("ul");
  for (const item of others) list.append(text("li", item.preserved_as));
  details.append(list);
  root.append(details);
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
    renderImportConflicts(result.conflicts || []);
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
  const problem = byId("release-error");
  setNotice(problem, "");
  const selected = byId("release-manifest").files?.[0];
  if (!selected) {
    setNotice(problem, "Choose the release file first.");
    return;
  }
  if (selected.size > 1024 * 1024) {
    setNotice(problem, "This is not a release file: it is larger than 1 MB.");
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
      }),
    });
    showPlan(operationPlan, "Activate signed Manager update");
  } catch (error) {
    showProblem(problem, error.message);
  }
}

async function checkManagerUpdate() {
  const status = byId("manager-update-status");
  if (managerUpdateBusy || runtimeState.activeOperation) return;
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
  const problem = byId("uninstall-error");
  setNotice(problem, "");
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
    showProblem(problem, error.message);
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
  for (const tab of /** @type {any} */ (
    document.querySelectorAll(".manager-tab")
  )) {
    tab.addEventListener("click", () => activateManagerTab(tab.dataset.tab));
    tab.addEventListener("keydown", handleManagerTabKeydown);
  }
  activateManagerTab(activeManagerTab);
  for (const button of /** @type {any} */ (
    byId("setup-goals").querySelectorAll("button")
  )) {
    button.addEventListener("click", () => chooseSetup(button.dataset.goal));
  }
  byId("refresh").addEventListener("click", refresh);
  byId("dismiss-message").addEventListener("click", () => showMessage(""));
  byId("open-network-settings").addEventListener("click", openNetworkSettings);
  byId("open-software-maintenance").addEventListener(
    "click",
    openSoftwareMaintenance,
  );
  byId("setup-transcription-model").addEventListener("change", () =>
    chooseSetup("transcribe"),
  );
  onPress(byId("review-selection"), () => pendingSelection()?.review());
  onPress(byId("application-primary"), applicationPrimary);
  onPress(byId("application-restart"), () => applicationAction("restart"));
  onPress(byId("application-stop"), () => applicationAction("stop"));
  onPress(byId("end-waiting"), () =>
    requestJson("/v1/application/work/end-wait", {
      method: "POST",
      body: JSON.stringify({}),
    }).catch((error) => showMessage(error.message, true)),
  );
  onPress(byId("mcp-action"), () => {
    const { action } = byId("mcp-action").dataset;
    if (action) void runtime("pandrator.mcp", action);
  });
  byId("network-mode").addEventListener("change", networkModeChanged);
  for (const control of byId("network-details").querySelectorAll(
    "select, input",
  )) {
    for (const event of ["input", "change"])
      control.addEventListener(event, () => {
        networkDirty = true;
        setNotice(byId("network-error"), "");
        updateNetworkFields();
      });
  }
  onPress(byId("save-network"), saveNetwork);
  byId("start-at-login").addEventListener("change", (event) =>
    saveAutostart(event.currentTarget.checked),
  );
  for (const option of document.querySelectorAll(
    'input[name="plan-access-mode"]',
  )) {
    option.addEventListener("change", updatePlanAccessFields);
  }
  byId("confirm-plan").addEventListener("click", executePlan);
  onPress(byId("retry-failed"), retryFailedOperation);
  onPress(byId("finish-undo"), finishUndoing);
  byId("model-show-all").addEventListener("click", () => {
    showAllModels();
  });
  byId("plan-dialog").addEventListener("cancel", (event) => {
    event.preventDefault();
    closePlan();
  });
  byId("close-plan").addEventListener("click", () => closePlan());
  byId("cancel-plan").addEventListener("click", () => closePlan());
  onPress(byId("cancel-operation"), cancelOperation);
  onPress(byId("run-doctor"), runDoctor, "Checking…");
  onPress(byId("check-library"), checkLibrary);
  for (const id of ["download-diagnostics", "download-failure-diagnostics"])
    onPress(byId(id), downloadDiagnostics, "Collecting…");
  byId("copy-failure-summary").addEventListener("click", copyIssueSummary);
  byId("dismiss-failure").addEventListener("click", dismissFailedOperation);
  byId("dismiss-speech-check").addEventListener("click", dismissSpeechCheck);
  onPress(byId("inspect-legacy"), inspectLegacy, "Looking…");
  onPress(byId("review-release"), reviewRelease);
  onPress(byId("check-manager-update"), checkManagerUpdate);
  onPress(byId("review-uninstall"), reviewUninstall);
  onPress(byId("sign-out-session"), signOutBrowser);
  onPress(byId("forget-browser-sessions"), forgetAuthorizedBrowsers);
  try {
    await establishBrowserSession();
    await refresh();
    void readUpdates();
    void readLibraryCheck();
    // A change asked for is followed closely from its start.
    setChangeListener(() => hurryPoll(poll));
    scheduleNextPoll();
  } catch (error) {
    showMessage(error.message, true);
    blockManagerAccess(error.message);
  }
});

document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    if (!mustKeepWatching()) pausePolling();
  } else if (!isPollingStopped() && hasCsrf() && !removalStarted) {
    void poll();
    void readLibraryCheck();
  }
});

window.addEventListener("pagehide", () => {
  stopPolling();
});

// A page that comes back with the browser's Back button goes on where it was.
window.addEventListener("pageshow", (event) => {
  if (!event.persisted || !hasCsrf() || removalStarted) return;
  resumePolling();
  void poll();
});

window.addEventListener("beforeunload", (event) => {
  if (pendingPostInstallAccess) event.preventDefault();
});

export {
  bytes,
  finishPendingInstall,
  installedModels,
  pendingSelection,
  renderApplication,
  renderCatalogue,
  renderGuidedSetup,
  renderNetwork,
  selectionChanged,
  setManagerHealth,
  showMessage,
  showPlan,
  stateLabel,
  updateComponentCard,
  updateSelectionSummary,
};
