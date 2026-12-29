// What every part of the page builds and renews itself with. The page reads the
// Manager again every few seconds, so whatever has not changed is left alone:
// a button that is made again takes the keyboard's place on the page with it,
// and a screen reader reads a rewritten notice out again.

/** @type {(id: string) => any} */
export const byId = (id) => document.getElementById(id);

export function clear(node) {
  while (node.firstChild) node.removeChild(node.firstChild);
}

export function text(tag, value, className = "") {
  const node = document.createElement(tag);
  node.textContent = String(value ?? "");
  if (className) node.className = className;
  return node;
}

export function setText(node, value) {
  const wanted = String(value ?? "");
  if (node.textContent !== wanted) node.textContent = wanted;
}

/** The name a screen reader says for the node. */
export function setName(node, name) {
  if (node.getAttribute("aria-label") !== name)
    node.setAttribute("aria-label", name);
}

/** Show this text in the node, or hide the node when there is none. */
export function setNotice(node, value) {
  setText(node, value);
  node.classList.toggle("hidden", !value);
}

/** Say what went wrong where the person can see it: it may be under the edge. */
export function showProblem(node, value) {
  setNotice(node, value);
  node.scrollIntoView({ block: "nearest" });
}

/** @type {WeakMap<Element, string>} */
const drawn = new WeakMap();

/** Draw a part of the page again only when what it shows has changed. */
export function redraw(root, value, draw) {
  const signature = JSON.stringify(value);
  if (drawn.get(root) === signature) return;
  drawn.set(root, signature);
  clear(root);
  draw(root);
}

/** These nodes in this order; one that is in its place is not touched. */
export function arrange(root, nodes) {
  for (const child of [...root.children])
    if (!nodes.includes(child)) child.remove();
  nodes.forEach((node, index) => {
    if (root.children[index] !== node)
      root.insertBefore(node, root.children[index] || null);
  });
}

/** @type {WeakMap<Element, {label: string, disabled: boolean, busy: boolean, running: boolean, runningLabel: string}>} */
const buttons = new WeakMap();

function stateOf(button) {
  let state = buttons.get(button);
  if (!state) {
    state = {
      label: button.textContent.trim(),
      disabled: button.disabled,
      busy: false,
      running: false,
      runningLabel: "",
    };
    buttons.set(button, state);
  }
  return state;
}

let locked = false;

/** Nothing can be done any more, because this browser may not. */
export function lockButtons() {
  locked = true;
}

/** A busy button stays where the keyboard is; it only does nothing more. */
function drawButton(button) {
  const state = stateOf(button);
  const busy = state.busy || state.running;
  setText(button, (state.running && state.runningLabel) || state.label);
  button.classList.toggle("busy", busy);
  button.disabled = locked || (state.disabled && !busy);
  if (busy) button.setAttribute("aria-disabled", "true");
  else button.removeAttribute("aria-disabled");
}

/**
 * Run the action on a click, and show that it runs until it has ended.
 * @param {any} button
 * @param {(event: Event) => unknown} action
 * @param {string} [runningLabel]
 */
export function onPress(button, action, runningLabel = "") {
  const state = stateOf(button);
  state.runningLabel = runningLabel;
  button.addEventListener("click", async (event) => {
    if (state.busy || state.running) {
      event.preventDefault();
      return;
    }
    const result = action(event);
    if (!(result instanceof Promise)) return;
    state.running = true;
    drawButton(button);
    try {
      await result;
    } finally {
      state.running = false;
      drawButton(button);
    }
  });
}

/**
 * @param {any} button
 * @param {{label?: string, disabled?: boolean, busy?: boolean, name?: string}} wanted
 */
export function updateButton(button, { label, disabled, busy, name }) {
  const state = stateOf(button);
  if (label !== undefined) state.label = label;
  if (disabled !== undefined) state.disabled = disabled;
  if (busy !== undefined) state.busy = busy;
  drawButton(button);
  if (name !== undefined) setName(button, name);
}

export function makeButton(label, action, className = "button secondary") {
  const node = /** @type {any} */ (text("button", label, className));
  node.type = "button";
  onPress(node, action);
  return node;
}

/** @type {WeakMap<Element, Map<string, {node: any, action: (event: Event) => unknown}>>} */
const buttonRows = new WeakMap();

/**
 * Show these buttons in this order. One with the same key stays the same button.
 * @param {any} root
 * @param {Array<{key: string, label: string, action: (event: Event) => unknown,
 *   className?: string, disabled?: boolean, busy?: boolean, name?: string}>} wanted
 */
export function showButtons(root, wanted) {
  const known = buttonRows.get(root) || new Map();
  buttonRows.set(root, known);
  for (const key of [...known.keys()])
    if (!wanted.some((item) => item.key === key)) known.delete(key);
  arrange(
    root,
    wanted.map((item) => {
      let entry = known.get(item.key);
      if (!entry) {
        const created = { node: null, action: item.action };
        created.node = makeButton(item.label, (event) => created.action(event));
        known.set(item.key, created);
        entry = created;
      }
      entry.action = item.action;
      entry.node.className = item.className || "button secondary";
      updateButton(entry.node, {
        label: item.label,
        disabled: Boolean(item.disabled),
        busy: Boolean(item.busy),
        name: item.name,
      });
      return entry.node;
    }),
  );
}
