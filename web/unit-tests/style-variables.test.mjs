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
