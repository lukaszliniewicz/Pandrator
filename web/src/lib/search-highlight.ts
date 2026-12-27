/**
 * Shows a found passage without moving the focus or selecting anything.
 * A selected passage in a focused field is replaced by the next key press.
 */
const NAME = 'search-match';
const COPIED_STYLES = [
  'padding',
  'font',
  'letterSpacing',
  'wordSpacing',
  'textIndent',
  'textTransform',
  'textAlign',
  'direction',
  'tabSize'
] as const;

let undo: (() => void) | null = null;

export function clearShownMatch() {
  undo?.();
  undo = null;
}

/** `target` is a text field, or an element whose text contains the match. */
export function showMatch(
  target: HTMLElement | null | undefined,
  match: { start: number; end: number },
  words = ''
) {
  clearShownMatch();
  if (!target) return;
  if (target instanceof HTMLTextAreaElement) markField(target, match);
  else markText(target, match, words);
  target.scrollIntoView({ block: 'center', behavior: 'smooth' });
}

/** Put the cursor into the field, with the found words selected. */
export function editMatch(
  field: HTMLTextAreaElement | null | undefined,
  match: { start: number; end: number }
) {
  clearShownMatch();
  field?.scrollIntoView({ block: 'center', behavior: 'smooth' });
  field?.focus({ preventScroll: true });
  field?.setSelectionRange(match.start, match.end);
}

/**
 * A text field cannot mark words of its own. The same text is laid out in a
 * hidden element to see where they are, and drawn there as a background.
 */
function markField(
  field: HTMLTextAreaElement,
  match: { start: number; end: number }
) {
  const style = getComputedStyle(field);
  const copy = document.createElement('div');
  for (const name of COPIED_STYLES) copy.style[name] = style[name];
  Object.assign(copy.style, {
    position: 'absolute',
    visibility: 'hidden',
    boxSizing: 'border-box',
    width: `${field.clientWidth}px`,
    whiteSpace: 'pre-wrap',
    overflowWrap: 'break-word'
  });
  const words = document.createElement('span');
  words.textContent = field.value.slice(match.start, match.end);
  // The words after the match count too: they decide where its line breaks.
  copy.append(
    field.value.slice(0, match.start),
    words,
    field.value.slice(match.end)
  );
  (field.closest('dialog') ?? document.body).append(copy);
  const origin = copy.getBoundingClientRect();
  const boxes = [...words.getClientRects()].map((box) => ({
    left: box.left - origin.left,
    top: box.top - origin.top,
    width: box.width,
    height: box.height
  }));
  copy.remove();
  if (!boxes.length) return;
  Object.assign(field.style, {
    backgroundImage: boxes
      .map(() => 'linear-gradient(var(--search-match), var(--search-match))')
      .join(','),
    backgroundPosition: boxes
      .map((box) => `${box.left}px ${box.top}px`)
      .join(','),
    backgroundSize: boxes
      .map((box) => `${box.width}px ${box.height}px`)
      .join(','),
    backgroundRepeat: 'no-repeat',
    backgroundAttachment: 'local'
  });
  field.scrollTop = Math.max(0, boxes[0].top - field.clientHeight / 2);
  field.addEventListener('input', clearShownMatch);
  undo = () => {
    field.removeEventListener('input', clearShownMatch);
    for (const property of [
      'image',
      'position',
      'size',
      'repeat',
      'attachment'
    ])
      field.style.removeProperty(`background-${property}`);
  };
}

function markText(
  element: HTMLElement,
  match: { start: number; end: number },
  words: string
) {
  if (typeof Highlight === 'undefined' || !CSS.highlights) return;
  const range = document.createRange();
  const texts = document.createTreeWalker(
    element,
    NodeFilter.SHOW_TEXT,
    (node) =>
      node.parentElement?.closest('[data-speech-decoration]')
        ? NodeFilter.FILTER_REJECT
        : NodeFilter.FILTER_ACCEPT
  );
  let offset = 0;
  let found = '';
  for (let node = texts.nextNode(); node; node = texts.nextNode()) {
    const text = node.nodeValue ?? '';
    const from = Math.max(0, match.start - offset);
    const to = Math.min(text.length, match.end - offset);
    if (from < to) {
      if (!found) range.setStart(node, from);
      range.setEnd(node, to);
      found += text.slice(from, to);
    }
    offset += text.length;
  }
  // The row can show the other text, spoken or written, at these places.
  if (found !== words) return;
  CSS.highlights.set(NAME, new Highlight(range));
  undo = () => CSS.highlights.delete(NAME);
}
