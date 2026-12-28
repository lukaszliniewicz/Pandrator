// The model list: what this computer can run and what to install. The rules
// (verdicts, filters, versions) are shared with Pandrator's web app and come
// from web/src/lib/model-chooser.ts through model-groups.js.

import {
  byId,
  bytes,
  clear,
  controlsFor,
  installedModels,
  makeButton,
  renderGuidedSetup,
  selectable,
  selectionChanged,
  showMessage,
  text,
  updateComponentCard,
  updateSelectionSummary,
} from "./app.js";
import { runtimeState, snapshot } from "./store.js";


const modelFilters = {
  purpose: "voices",
  language: "",
  runs: "slow",
  commercial: false,
  search: "",
};
const FIRST_ROWS = 12;
const CHOSEN_MEMORY_KEY = "pandrator-manager.graphics-memory";
const modelRowNodes = new Map();
/** @type {{key: string, rows: any[]}} */
let modelRowsCache = { key: "", rows: [] };
let showEveryRow = false;
let modelListReady = false;

export function audioComponent() {
  return snapshot.components.find((item) => item.definition.id === "audio_cpp");
}

function chooserRows() {
  const models = audioComponent()?.definition.models || [];
  // The catalogue changes with the Manager only, but every poll brings a copy.
  const key = `${snapshot.status?.manager_version}:${models.length}`;
  if (modelRowsCache.key !== key)
    modelRowsCache = { key, rows: globalThis.PandratorModelGroups.modelRows(models) };
  return modelRowsCache.rows;
}

export function rowOf(modelId) {
  return chooserRows().find((row) =>
    row.versions.some((version) => version.id === modelId),
  );
}

/** The card with the most memory of its own; an integrated one does not count. */
function detectedCard() {
  const cards = snapshot.computer?.graphics || [];
  const own = cards.filter((card) => !card.integrated);
  return own.reduce(
    (best, card) =>
      !best || (card.memory_bytes || 0) > (best.memory_bytes || 0)
        ? card
        : best,
    null,
  );
}

function chosenMemory() {
  try {
    const value = window.localStorage.getItem(CHOSEN_MEMORY_KEY);
    return value === null ? null : Number(value);
  } catch {
    return null;
  }
}

/** The first look for graphics cards can take longer than a page waits. */
function stillLooking() {
  return !snapshot.computer?.graphics;
}

/** Without a driver audio.cpp can use, a card in the computer changes nothing. */
function worksOnProcessor() {
  const component = audioComponent();
  if (!component) return false;
  const chosen = controlsFor(component).compute;
  const choice = (component.compute_choices || []).find(
    (item) => item.value === chosen,
  );
  return (chosen === "auto" ? choice?.resolved : chosen) === "cpu";
}

/** What verdicts are given for: the detected computer, or the person's choice. */
function computerForVerdicts() {
  const chosen = chosenMemory();
  const card = detectedCard();
  return {
    graphicsName: card?.name || "",
    graphicsBytes:
      chosen !== null && Number.isFinite(chosen)
        ? chosen * 1024 ** 3
        : card
          ? (card.memory_bytes ?? null)
          : stillLooking()
            ? null
            : 0,
    processorOnly: chosen === null && worksOnProcessor(),
    processorThreads: snapshot.computer?.processor_threads || 8,
    memoryBytes: snapshot.computer?.memory_bytes ?? null,
  };
}

export function modelVerdict(modelId) {
  const version = rowOf(modelId)?.versions.find((item) => item.id === modelId);
  return globalThis.PandratorModelGroups.verdictFor(
    version?.measured,
    computerForVerdicts(),
    snapshot.measurements?.graphics_card,
  );
}

function renderComputerLine() {
  const line = byId("computer-line");
  const computer = snapshot.computer;
  const chosen = chosenMemory();
  const card = detectedCard();
  const parts = [];
  if (chosen === 0) parts.push("processor only (your choice)");
  else if (chosen) parts.push(`${chosen} GB graphics card (your choice)`);
  else if (stillLooking()) parts.push("graphics card not checked yet");
  else if (!card) parts.push("no separate graphics card");
  else
    parts.push(
      card.memory_bytes
        ? `${card.name}, ${bytes(card.memory_bytes)}`
        : card.name,
    );
  if (chosen === null && card && worksOnProcessor())
    parts.push("models work on the processor");
  if (computer?.processor_threads)
    parts.push(`${computer.processor_threads} processor threads`);
  if (computer?.free_bytes) parts.push(`${bytes(computer.free_bytes)} free`);
  line.textContent = parts.join(" · ");
  const unknown = Boolean(
    chosen === null && computer && card && !card.memory_bytes,
  );
  byId("computer-unknown").classList.toggle("hidden", !unknown);
  byId("computer-memory").value = chosen === null ? "" : String(chosen);
}

function chooseComputer(value) {
  try {
    if (value === "") window.localStorage.removeItem(CHOSEN_MEMORY_KEY);
    else window.localStorage.setItem(CHOSEN_MEMORY_KEY, value);
  } catch {
    showMessage("This browser does not keep the choice.", true);
  }
  renderModelList();
  renderGuidedSetup();
}

export function setModelSelected(modelId, selected) {
  const component = audioComponent();
  if (!component || runtimeState.activeOperation) return;
  const state = controlsFor(component);
  const row = rowOf(modelId);
  const versions = new Set((row?.versions || []).map((item) => item.id));
  versions.add(modelId);
  // A row stands for all versions of its model, of which one is selected.
  const others = (state.options.models || []).filter((id) => !versions.has(id));
  state.options.models = selected ? [...others, modelId] : others;
  runtimeState.setupGoal = "manual";
  if (selectable(component))
    selectionChanged(component, state.options.models.length > 0);
  else {
    updateComponentCard(component);
    updateSelectionSummary();
  }
}

function languageList(row, limit) {
  const names = row.languages.map((code) => {
    try {
      return new Intl.DisplayNames(["en"], { type: "language" }).of(code);
    } catch {
      return code;
    }
  });
  const chosen = modelFilters.language;
  if (names.length <= limit) return names.join(", ");
  const first = chosen ? names[row.languages.indexOf(chosen)] : "";
  return first
    ? `${first} and ${names.length - 1} more languages`
    : `${names.length} languages`;
}

function buildModelRow({ row, version, verdict }) {
  const { licencePhrase, purposePhrase } = globalThis.PandratorModelGroups;
  const node = document.createElement("li");
  node.className = "model-item";
  const label = document.createElement("label");
  label.className = "model-main";
  const checkbox = document.createElement("input");
  checkbox.type = "checkbox";
  const copy = document.createElement("span");
  copy.className = "model-copy";
  const name = text("strong", row.name);
  const mark = text("span", "", "model-mark");
  const facts = text(
    "span",
    [purposePhrase(row), languageList(row, 3), licencePhrase(row.licence)]
      .filter(Boolean)
      .join(" · "),
    "model-facts",
  );
  const heading = document.createElement("span");
  heading.className = "model-heading";
  heading.append(name, mark);
  copy.append(heading, facts);
  label.append(checkbox, copy);

  const fit = document.createElement("div");
  const fitText = text("strong", "");
  const fitDetail = text("span", "");
  const caution = text("span", "", "model-caution");
  fit.append(fitText, fitDetail, caution);
  const size = text("span", "", "model-size");

  const more = document.createElement("details");
  more.className = "model-more";
  const summary = text("summary", "Details");
  summary.setAttribute("aria-label", `Details of ${row.name}`);
  more.append(summary);
  node.append(label, fit, size, more);

  const nodes = {
    node,
    checkbox,
    mark,
    fit,
    fitText,
    fitDetail,
    caution,
    size,
    versionId: version.id,
    versionSelect: null,
  };
  checkbox.addEventListener("change", () =>
    setModelSelected(nodes.versionId, checkbox.checked),
  );
  more.addEventListener("toggle", () => {
    if (more.open && more.childElementCount === 1)
      more.append(buildModelDetails(row, nodes));
  });
  updateModelRow(nodes, { row, version, verdict });
  return nodes;
}

function versionLabel(version) {
  const fit = modelVerdict(version.id);
  return [
    version.label || version.id,
    version.bytes ? bytes(version.bytes) : "",
    fit.level === "unmeasured" ? "" : fit.text.toLowerCase(),
  ]
    .filter(Boolean)
    .join(" · ");
}

function buildModelDetails(row, nodes) {
  const body = document.createElement("div");
  body.className = "model-details";
  if (row.recommendedFor)
    body.append(text("p", `Recommended for: ${row.recommendedFor}`));
  if (row.description) body.append(text("p", row.description));
  if (row.languages.length)
    body.append(text("p", `Languages: ${languageList(row, 200)}`));
  if (row.versions.length > 1) {
    const label = text("label", "Version");
    const select = document.createElement("select");
    for (const version of row.versions)
      select.append(new Option(versionLabel(version), version.id));
    select.value = nodes.versionId;
    select.addEventListener("change", () => {
      const wasSelected = nodes.checkbox.checked;
      nodes.versionId = select.value;
      nodes.pinned = true;
      if (wasSelected) setModelSelected(select.value, true);
      else renderModelList();
    });
    nodes.versionSelect = select;
    label.append(select);
    body.append(label);
  }
  const licence = document.createElement("p");
  licence.append(
    document.createTextNode(`Licence: ${row.licenceName || "not stated"}. `),
  );
  if (row.licenceUrl) {
    const link = text("a", "Read it");
    link.href = row.licenceUrl;
    link.target = "_blank";
    link.rel = "noreferrer";
    link.setAttribute("aria-label", `Read the licence of ${row.name}`);
    licence.append(link);
  }
  nodes.packageId = text("p", nodes.versionId, "model-package-id");
  body.append(licence, nodes.packageId);
  return body;
}

function updateModelRow(nodes, { row, version, verdict }) {
  const component = audioComponent();
  const selected = new Set(controlsFor(component).options.models || []);
  const installed = new Set(installedModels(component));
  const chosen =
    row.versions.find((item) => selected.has(item.id)) ||
    (nodes.pinned &&
      row.versions.find((item) => item.id === nodes.versionId)) ||
    row.versions.find((item) => installed.has(item.id)) ||
    version;
  const fit = chosen === version ? verdict : modelVerdict(chosen.id);
  nodes.versionId = chosen.id;
  nodes.checkbox.checked = selected.has(chosen.id);
  nodes.checkbox.disabled = Boolean(runtimeState.activeOperation);
  const present = row.versions.some((item) => installed.has(item.id));
  const wanted = row.versions.some((item) => selected.has(item.id));
  nodes.mark.textContent = present
    ? wanted
      ? "Installed"
      : "Will be removed"
    : wanted
      ? "Selected"
      : "";
  nodes.mark.classList.toggle("removal", present && !wanted);
  nodes.node.classList.toggle("selected", wanted);
  nodes.fit.className = `model-fit ${fit.level}`;
  nodes.fitText.textContent = fit.text;
  nodes.fitDetail.textContent = fit.detail;
  nodes.caution.textContent = globalThis.PandratorModelGroups.cautionFor(
    chosen.measured,
    modelFilters.language,
  );
  nodes.size.textContent = chosen.bytes ? bytes(chosen.bytes) : "";
  if (nodes.versionSelect) {
    row.versions.forEach((item, index) => {
      const option = nodes.versionSelect.options[index];
      const label = versionLabel(item);
      if (option.text !== label) option.text = label;
    });
    nodes.versionSelect.value = chosen.id;
  }
  if (nodes.packageId) nodes.packageId.textContent = chosen.id;
}

/** The filters as the end of a sentence: " for cloning a voice in Polish". */
function describeFilters() {
  const purpose = globalThis.PandratorModelGroups.PURPOSES.find(
    (item) => item.id === modelFilters.purpose,
  );
  const language = byId("model-language").selectedOptions[0];
  const search = modelFilters.search.trim();
  return [
    purpose?.phrase,
    modelFilters.language ? `in ${language.textContent}` : "",
    modelFilters.commercial ? "whose results may be sold" : "",
    search ? `matching “${search}”` : "",
  ]
    .filter(Boolean)
    .map((part) => ` ${part}`)
    .join("");
}

function renderModelCount(result) {
  const count = byId("model-count");
  clear(count);
  const { slow, card } = result.hidden;
  const asked = describeFilters();
  const total = result.rows.length;
  count.append(
    document.createTextNode(
      total
        ? `${total} ${total === 1 ? "model" : "models"}${asked}. `
        : `No model${asked} suits this computer. `,
    ),
  );
  if (slow || card) {
    const hidden = [
      slow ? `${slow} that would be slow here` : "",
      card ? `${card} that ${card === 1 ? "needs" : "need"} a larger card` : "",
    ]
      .filter(Boolean)
      .join(" and ");
    count.append(
      makeButton(
        `Also show ${hidden}`,
        () => {
          byId("model-runs").value = "all";
          modelFilters.runs = "all";
          renderModelList();
        },
        "text-button",
      ),
    );
  }
}

function fillLanguages() {
  const select = byId("model-language");
  const languages = globalThis.PandratorModelGroups.chooserLanguages(
    chooserRows(),
    navigator.languages || [],
  );
  if (select.options.length === languages.length + 1) return;
  clear(select);
  select.append(new Option("Any language", ""));
  for (const { code, label } of languages)
    select.append(new Option(label, code));
  select.value = modelFilters.language;
}

function prepareModelList() {
  if (modelListReady) return;
  modelListReady = true;
  const purpose = byId("model-purpose");
  for (const option of globalThis.PandratorModelGroups.PURPOSES)
    purpose.append(new Option(option.label, option.id));
  purpose.value = modelFilters.purpose;
  const bind = (id, event, apply) =>
    byId(id).addEventListener(event, (change) => {
      apply(change.currentTarget);
      showEveryRow = false;
      renderModelList();
    });
  bind("model-purpose", "change", (node) => {
    modelFilters.purpose = node.value;
  });
  bind("model-language", "change", (node) => {
    modelFilters.language = node.value;
  });
  bind("model-runs", "change", (node) => {
    modelFilters.runs = node.value;
  });
  bind("model-commercial", "change", (node) => {
    modelFilters.commercial = node.checked;
  });
  bind("model-search", "input", (node) => {
    modelFilters.search = node.value;
  });
  byId("computer-memory").addEventListener("change", (event) =>
    chooseComputer(event.currentTarget.value),
  );
}

export function renderModelList() {
  const component = audioComponent();
  byId("models-panel").classList.toggle("hidden", !component);
  if (!component) return;
  prepareModelList();
  fillLanguages();
  renderComputerLine();
  const state = controlsFor(component);
  const keep = new Set([
    ...installedModels(component),
    ...(state.options.models || []),
  ]);
  const result = globalThis.PandratorModelGroups.chooseModels(
    chooserRows(),
    modelFilters,
    computerForVerdicts(),
    keep,
  );
  renderModelCount(result);
  const list = byId("model-rows");
  const shown = showEveryRow
    ? result.rows
    : result.rows.filter(
        (item, index) => index < FIRST_ROWS || keep.has(item.version.id),
      );
  const ordered = shown.map((item) => {
    let nodes = modelRowNodes.get(item.row.id);
    if (nodes) updateModelRow(nodes, item);
    else {
      nodes = buildModelRow(item);
      modelRowNodes.set(item.row.id, nodes);
    }
    return nodes.node;
  });
  // Moving a node takes the focus from it, so only a changed order is applied.
  if (
    ordered.length !== list.children.length ||
    ordered.some((node, index) => list.children[index] !== node)
  )
    list.replaceChildren(...ordered);
  const rest = result.rows.length - shown.length;
  const more = byId("model-show-all");
  more.classList.toggle("hidden", !rest);
  more.textContent = `Show ${rest} more`;
}

/** The list opens for what the person said they want to do. */
export function showModelsFor(goal) {
  modelFilters.purpose = goal === "clone" ? "clone" : "voices";
  if (modelListReady) byId("model-purpose").value = modelFilters.purpose;
}

/** Model names with sizes for a selection, as "A · 190 MB + B · 2.6 GB". */
export function namedModels(ids) {
  return ids
    .map((id) => {
      const row = rowOf(id);
      const version = row?.versions.find((item) => item.id === id);
      return `${row?.name || id}${version?.bytes ? ` · ${bytes(version.bytes)}` : ""}`;
    })
    .join(", ");
}

export function showAllModels() {
  showEveryRow = true;
  renderModelList();
}
