import assert from 'node:assert/strict';
import { globSync, readFileSync } from 'node:fs';
import test from 'node:test';

const root = new URL('../src/', import.meta.url);
const sources = globSync('**/*.{svelte,css,ts}', { cwd: root }).map((name) => [
  name,
  readFileSync(new URL(name, root), 'utf8')
]);

test('every colour and size a component asks for is defined', () => {
  // Asking with a fallback, var(--name, red), does not define the name.
  const definedIn = (text) =>
    [
      ...text
        .replace(/var\(\s*--[\w-]+/g, '')
        .matchAll(/(--[a-z][\w-]*)["']?\s*[:,=]/gi)
    ].map((m) => m[1]);
  // A component's own names count there; app.css and scripts set them for all.
  const shared = new Set(
    sources
      .filter(([name]) => !name.endsWith('.svelte'))
      .flatMap(([, text]) => definedIn(text))
  );
  // One without a definition makes the browser drop the whole declaration, so
  // an error looks like ordinary text. A fallback after a comma is fine.
  const missing = sources.flatMap(([name, text]) => {
    const own = new Set(definedIn(text));
    return [...text.matchAll(/var\(\s*(--[a-z][\w-]*)\s*\)/gi)]
      .map((m) => m[1])
      .filter((variable) => !shared.has(variable) && !own.has(variable))
      .map((variable) => `${name}: ${variable}`);
  });
  assert.deepEqual(missing, []);
});

test('both themes name the same colours', () => {
  const css = readFileSync(new URL('app.css', root), 'utf8');
  const names = (selector) => {
    const block = css.slice(css.indexOf(selector) + selector.length);
    return [...block.slice(0, block.indexOf('}')).matchAll(/(--[\w-]+):/g)]
      .map((m) => m[1])
      .sort();
  };
  assert.deepEqual(names(":root[data-theme='dark'] {"), names(':root {'));
});

const themes = () => {
  const css = readFileSync(new URL('app.css', root), 'utf8');
  return [':root {', ":root[data-theme='dark'] {"].map((selector) => {
    const block = css.slice(css.indexOf(selector) + selector.length);
    return Object.fromEntries(
      [
        ...block
          .slice(0, block.indexOf('}'))
          .matchAll(/(--[\w-]+): (#[0-9a-f]{6});/g)
      ].map((m) => [m[1], m[2]])
    );
  });
};
const light = (hex) => {
  const [r, g, b] = [1, 3, 5].map((at) => {
    const c = parseInt(hex.slice(at, at + 2), 16) / 255;
    return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
};
const contrast = (a, b) => {
  const [low, high] = [light(a), light(b)].sort((x, y) => x - y);
  return (high + 0.05) / (low + 0.05);
};

test('text and field outlines stand out in both themes', () => {
  const pairs = [
    ...[
      '--ink',
      '--muted',
      '--accent',
      '--success',
      '--warning',
      '--danger'
    ].flatMap((text) =>
      ['--paper', '--paper-strong'].map((page) => [text, page, 4.5])
    ),
    ['--ink', '--surface-soft', 4.5],
    ['--muted', '--surface-soft', 4.5],
    ['--accent', '--accent-soft', 4.5],
    ['--success', '--success-soft', 4.5],
    ['--warning', '--warning-soft', 4.5],
    ['--danger', '--danger-soft', 4.5],
    ['--field-line', '--paper-strong', 3]
  ];
  const weak = themes().flatMap((theme, index) =>
    pairs
      .map(([a, b, least]) => [a, b, least, contrast(theme[a], theme[b])])
      .filter(([, , least, found]) => found < least)
      .map(
        ([a, b, , found]) =>
          `${index ? 'dark' : 'light'}: ${a} on ${b} ${found.toFixed(2)}`
      )
  );
  assert.deepEqual(weak, []);
});

test('pages take their colours and capitals from the theme', () => {
  const stray = sources.flatMap(([name, text]) =>
    name.endsWith('.svelte')
      ? [
          ...text.matchAll(
            /\b(?:bg|text|border)-(?:red|amber|yellow|green|emerald|blue|violet|gray|slate|zinc)-\d+|\buppercase\b/g
          )
        ].map((m) => `${name}: ${m[0]}`)
      : []
  );
  assert.deepEqual(stray, []);
});

test('a page does not draw the fields again', () => {
  // `.input` in app.css is the one field. A search bar draws its frame itself.
  const own = sources.flatMap(([name, text]) => {
    const style = text.slice(text.lastIndexOf('<style'));
    if (!name.endsWith('.svelte') || !text.includes('<style')) return [];
    return [...style.matchAll(/([^{}]+)\{([^{}]*)\}/g)]
      .filter(
        ([, selector, body]) =>
          /(^|[\s,>])(\.input|select|textarea|input)(?=[\s,:]|$)/m.test(
            selector.trim()
          ) && /border: 1px|background: var\(--paper/.test(body)
      )
      .map(([, selector]) => `${name}: ${selector.trim()}`);
  });
  assert.deepEqual(own, []);
});
