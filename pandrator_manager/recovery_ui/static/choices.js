// What a person has chosen for each component and not applied yet. Only the
// change itself is kept here; everything else is read from the Manager's latest
// answer, which other clients (Pandrator, an assistant, a second tab) change too.

import { snapshot } from "./store.js";

/**
 * @typedef {{
 *   selected: boolean,
 *   expanded: boolean,
 *   values: Map<string, {value: any, saved: any}>,
 *   added: Set<string>,
 *   removed: Set<string>,
 * }} Draft
 */

/** @type {Map<string, Draft>} */
const drafts = new Map();

function draftOf(id) {
  let draft = drafts.get(id);
  if (!draft) {
    draft = {
      selected: false,
      expanded: false,
      values: new Map(),
      added: new Set(),
      removed: new Set(),
    };
    drafts.set(id, draft);
  }
  return draft;
}

export function componentById(id) {
  return snapshot.components.find((item) => item.definition.id === id);
}

export function selectable(component) {
  const state = component.inspection.state;
  const supported = new Set(component.definition.supported_actions || []);
  return (
    (["absent", "unknown"].includes(state) && supported.has("install")) ||
    (state === "degraded" && supported.has("repair"))
  );
}

/** The models that are there, or that were there before the damage. */
function savedModels(component) {
  const desired = component.desired || {};
  const wanted =
    desired.present === false ? undefined : desired.options?.models;
  const {
    installed_model_ids: installed,
    resolved,
    state,
  } = component.inspection;
  const models =
    (state === "present" ? (installed ?? wanted) : wanted) ??
    resolved?.options?.models;
  return Array.isArray(models)
    ? [...new Set(models.map(String).filter(Boolean))]
    : [];
}

/** What the Manager has for a component, without what was changed on this page. */
export function savedChoices(component) {
  const desired = component.desired || {};
  const options = { ...(desired.options || {}) };
  let quantization = desired.quantization || null;
  for (const option of component.definition.install_options || []) {
    if (option.state_field === "quantization") quantization ||= option.default;
    else if (!options[option.key]) options[option.key] = option.default;
  }
  if (component.definition.id === "audio_cpp")
    options.models = savedModels(component);
  const compute = component.compute_choices || [];
  return {
    compute:
      desired.compute ||
      component.inspection.resolved?.compute ||
      compute.find((choice) => choice.value === "auto")?.value ||
      compute.find((choice) => choice.available)?.value ||
      "cpu",
    quantization,
    options,
  };
}

/** The saved choices with the person's changes applied to them. */
export function choicesFor(component) {
  const draft = draftOf(component.definition.id);
  const choices = savedChoices(component);
  const { options } = choices;
  if (options.models)
    options.models = [
      ...options.models.filter((id) => !draft.removed.has(id)),
      ...[...draft.added].filter((id) => !options.models.includes(id)),
    ];
  for (const [name, { value, saved }] of draft.values) {
    const place = ["compute", "quantization"].includes(name)
      ? choices
      : options;
    // Somebody has saved another value since: the newer one counts.
    if (place[name] === saved) place[name] = value;
  }
  return { ...choices, selected: draft.selected, expanded: draft.expanded };
}

/**
 * Remember a change. Setting something back to what is saved forgets it.
 * @param {any} component
 * @param {{selected?: boolean, expanded?: boolean, compute?: string,
 *   quantization?: string | null, models?: string[], options?: Record<string, any>}} change
 */
export function choose(component, change) {
  const draft = draftOf(component.definition.id);
  if (change.selected !== undefined) draft.selected = change.selected;
  if (change.expanded !== undefined) draft.expanded = change.expanded;
  const saved = savedChoices(component);
  const set = (name, value, before) => {
    if (value === before) draft.values.delete(name);
    else draft.values.set(name, { value, saved: before });
  };
  if (change.compute !== undefined)
    set("compute", change.compute, saved.compute);
  if (change.quantization !== undefined)
    set("quantization", change.quantization, saved.quantization);
  for (const [name, value] of Object.entries(change.options || {}))
    set(name, value, saved.options[name]);
  const { models } = change;
  if (models) {
    const before = saved.options.models || [];
    draft.added = new Set(models.filter((id) => !before.includes(id)));
    draft.removed = new Set(before.filter((id) => !models.includes(id)));
  }
}

/**
 * After an answer of the Manager: forget what has been done in the meantime.
 * @param {(id: string) => any} rowOf the line of the list that offers a model
 */
export function settleChoices(rowOf) {
  for (const component of snapshot.components) {
    const draft = drafts.get(component.definition.id);
    if (!draft) continue;
    if (!selectable(component)) draft.selected = false;
    const saved = savedChoices(component);
    const models = saved.options.models || [];
    // A line has one version. One that has been installed elsewhere stays.
    const taken = new Set(
      models.filter((id) => !draft.removed.has(id)).map(rowOf),
    );
    for (const id of [...draft.added]) {
      const row = rowOf(id);
      if (models.includes(id) || (row && taken.has(row)))
        draft.added.delete(id);
    }
    for (const id of [...draft.removed])
      if (!models.includes(id)) draft.removed.delete(id);
    for (const [name, value] of [...draft.values]) {
      const now =
        name === "compute" || name === "quantization"
          ? saved[name]
          : saved.options[name];
      if (now !== value.saved) draft.values.delete(name);
    }
  }
}

/** Whether models are ticked that are not there, or the other way round. */
export function modelsChanged(component) {
  if (
    component.definition.id !== "audio_cpp" ||
    component.inspection.state !== "present"
  )
    return false;
  const draft = draftOf("audio_cpp");
  return draft.added.size > 0 || draft.removed.size > 0;
}
